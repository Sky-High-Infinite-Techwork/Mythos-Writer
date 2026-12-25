"""Guards for mythos-engine-lanes.yml and mythos-engine-keyless.yml (static checks + behaviour tests).

Run: python3 .github/scripts/test_engine_lanes_workflow.py   (CI: ci.yml lint job)
PyYAML is required: without it this file fails (exit 2), it never skips.
Behaviour tests run the workflows' own step scripts under bash with a stub `gh`, fake engine scripts and local git
remotes (a `git` on PATH that adds url.insteadOf on the command line for every git call except a get-url query, so
the workflows' own rewrite checks still see clean config), so nothing here reaches the network or needs a token.
R6: the workflows run git and gh as /usr/bin/git and /usr/bin/gh under `env -i` (CLEANTOOLS). Box.bash points those
two fixed paths at the box's own shims (sys/git: the local-remote map; sys/gh: the stub, which reads its fixture
from a file because env -i drops every FAKE_* variable). Nothing else in a step's text is rewritten.
"""
from __future__ import annotations

import ast
import glob
import json
import os
import py_compile
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import warnings

try:
    import yaml
except ImportError:
    sys.stderr.write("test_engine_lanes_workflow: PyYAML is required (python3-yaml); failing, not skipping\n")
    sys.exit(2)

HERE = os.path.dirname(os.path.abspath(__file__))
WF = os.path.join(os.path.dirname(HERE), "workflows")
LANES = os.path.join(WF, "mythos-engine-lanes.yml")
KEYLESS = os.path.join(WF, "mythos-engine-keyless.yml")
CI = os.path.join(WF, "ci.yml")
# Workflows the no-early-exit-pipe rule scans in full. ci.yml is scanned too, but only its pipefail steps (an
# explicit `shell: bash`, step or defaults, or a `pipefail` in the run): see test_no_early_exit_grep_in_a_pipeline.
GUARDED_WORKFLOWS = (LANES, KEYLESS)
PIPEFAIL_SCOPED_WORKFLOWS = (CI,)
WRITER = "Sky-High-Infinite-Techwork/Mythos-Writer"
ENGINE = "SkyyPlayz/Mythos-Engine"
OPS = "SkyyPlayz/Mythos-Ops"
DATA_EXPR = "${{ vars.MYTHOS_DATA_REPO || 'SkyyPlayz/Mythos-Ops' }}"
DATA_TOKEN = "${{ secrets.MYTHOS_DATA_TOKEN }}"
STATE_JOBS = ("tick", "gate", "plan", "fix", "build", "watch")  # jobs that pack and persist engine-state
LOG_JOBS = ("tick", "gate", "plan", "publish", "act", "fix")  # jobs that run engine scripts (+ keyless tests)
LOGIN_STEPS = ("Login checks (Claude, Codex)", "Login check (Claude)")  # fixed-text prints the watcher reads


def load(path):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    return text, yaml.safe_load(text)


LANES_TEXT, LANES_DOC = load(LANES)
KEYLESS_TEXT, KEYLESS_DOC = load(KEYLESS)


def on_of(doc):
    return doc.get("on", doc.get(True))


def all_steps(doc):
    for name, job in doc["jobs"].items():
        for st in job.get("steps") or []:
            yield name, job, st


def step(doc, job, key):
    """The step of `job` whose id is key, or whose name starts with key."""
    for st in doc["jobs"][job]["steps"]:
        if st.get("id") == key or str(st.get("name") or "").startswith(key):
            return st
    raise AssertionError(f"no step {key!r} in {job}")


def cond(job):
    return " ".join(str(job.get("if") or "").split())


def logical_lines(run):
    out, cur = [], ""
    for line in run.splitlines():
        if line.rstrip().endswith("\\"):
            cur += line.rstrip()[:-1] + " "
            continue
        out.append(cur + line)
        cur = ""
    if cur:
        out.append(cur)
    return out

_GREPS = ("grep", "egrep", "fgrep", "rg", "ggrep", "gegrep", "gfgrep", "bsdgrep")
_GREP_ARG_OPTS = ("-e", "-f", "-A", "-B", "-C", "-d", "-D", "--regexp", "--file", "--context", "--after-context",
                  "--before-context", "--directories", "--devices", "--label", "--include", "--exclude",
                  "--exclude-dir", "--color", "--colour", "--binary-files")
_GREP_EXIT_LONG = ("--quiet", "--silent", "--max-count", "--files-with-matches", "--files-without-match")
# every GNU grep long option: getopt takes any unambiguous prefix (--qui, --max=1), so a prefix is read as the option
_GREP_LONG = _GREP_EXIT_LONG + (
    "--after-context", "--basic-regexp", "--before-context", "--binary", "--binary-files", "--byte-offset", "--color",
    "--colour", "--context", "--count", "--dereference-recursive", "--devices", "--directories", "--exclude",
    "--exclude-dir", "--exclude-from", "--extended-regexp", "--file", "--fixed-strings", "--help", "--ignore-case",
    "--include", "--initial-tab", "--invert-match", "--label", "--line-buffered", "--line-number", "--line-regexp",
    "--no-filename", "--no-ignore-case", "--no-messages", "--null", "--null-data", "--only-matching",
    "--perl-regexp", "--recursive", "--regexp", "--text", "--version", "--with-filename", "--word-regexp")
# rg options that take the next word (on top of the grep ones it shares)
_RG_ARG_OPTS = ("-g", "--glob", "-t", "--type", "-T", "--type-not", "-r", "--replace", "-M", "--max-columns",
                "-j", "--threads", "-E", "--encoding", "--iglob", "--pre", "--sort", "--sortr")


def _long_option(name):
    """The GNU grep long option a --word names: itself, or the options it is a prefix of."""
    return (name,) if name in _GREP_LONG else tuple(o for o in _GREP_LONG if o.startswith(name))


def _grep_early_exit_flag(argv_text, prog="grep"):
    """The early-exit option in a grep argv, else None. GNU grep takes options anywhere before `--` (also after the
    pattern), so every word is read: -q, -m, -l or -L in any short cluster, and the long forms. Words are split as
    the shell splits them (quotes kept together and removed): `grep 'a -q b'` has no -q, `grep "-q" x` does."""
    try:
        tokens = shlex.split(argv_text)
    except ValueError:  # an unbalanced quote (a fragment of a larger line): fall back to whitespace words
        tokens = argv_text.split()
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t == "--":
            return None
        if t in _GREP_ARG_OPTS or (prog == "rg" and t in _RG_ARG_OPTS):
            i += 2  # an option that takes the next word (that word is never an option)
            continue
        if t.startswith("--"):
            names = _long_option(t.split("=", 1)[0])
            if names and all(n in _GREP_EXIT_LONG for n in names):
                return t
        elif t.startswith("-") and len(t) > 1:
            # Short cluster: -q, -qxF, -Fq, -m, -m1, -l, -lF, -L. An arg option (e, f, A, B, C, d, D) ends the cluster.
            for ch in t[1:]:
                if ch in "qmlL":
                    return t
                if ch in "efABCdD":
                    break
        i += 1
    return None


def _substitutions(line):
    r"""The bodies of every $( ... ) in line, nested ones too (outermost first), and of every `...`.
    Single-quoted text and escaped \$( / \` are not substitutions."""
    out, i, q = [], 0, None
    while i < len(line):
        c = line[i]
        if q == "'":
            if c == "'":
                q = None
            i += 1
            continue
        if c == "\\" and i + 1 < len(line):
            i += 2
            continue
        if q == '"':
            if c == '"':
                q = None
                i += 1
                continue
        elif c in "'\"":
            q = c
            i += 1
            continue
        if line.startswith("$(", i):
            body, j = _dollar_body(line, i + 2)
            out.append(body)
            out.extend(_substitutions(body))
            i = j
            continue
        if c == "`":
            j = _closing_backtick(line, i + 1)
            if j != -1:
                body = line[i + 1:j]
                out.append(body)
                out.extend(_substitutions(body))
                i = j + 1
                continue
        i += 1
    return out


def _dollar_body(line, start):
    """(body, index after the closing ')') of a $( ... ) opened at start, quote-aware."""
    depth, q, i = 1, None, start
    while i < len(line):
        c = line[i]
        if q == "'":
            if c == "'":
                q = None
            i += 1
            continue
        if c == "\\" and i + 1 < len(line):
            i += 2
            continue
        if q == '"':
            if c == '"':
                q = None
            i += 1
            continue
        if c in "'\"":
            q = c
            i += 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return line[start:i], i + 1
        i += 1
    return line[start:], len(line)


def _closing_backtick(line, start):
    """Index of the next unescaped backtick, or -1."""
    i = start
    while i < len(line):
        if line[i] == "\\" and i + 1 < len(line):
            i += 2
            continue
        if line[i] == "`":
            return i
        i += 1
    return -1


def _strip_substitutions(line):
    """line with every $( ... ) and `...` removed (balanced, quote-aware): their exit status is not the line's condition."""
    out, i, q = [], 0, None
    while i < len(line):
        c = line[i]
        if q == "'":
            out.append(c)
            if c == "'":
                q = None
            i += 1
            continue
        if c == "\\" and i + 1 < len(line):
            out.append(line[i:i + 2])
            i += 2
            continue
        if q == '"':
            if c == '"':
                q = None
            elif line.startswith("$(", i):
                _, i = _dollar_body(line, i + 2)
                continue
            elif c == "`":
                j = _closing_backtick(line, i + 1)
                i = (j + 1) if j != -1 else i + 1
                continue
            out.append(c)
            i += 1
            continue
        if c in "'\"":
            q = c
            out.append(c)
            i += 1
            continue
        if line.startswith("$(", i):
            _, i = _dollar_body(line, i + 2)
            continue
        if c == "`":
            j = _closing_backtick(line, i + 1)
            i = (j + 1) if j != -1 else i + 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


_ASSIGN_CONDITION = re.compile(
    r"""(?:^|[;\s])(?:if|elif|while|until)\s+(?:!\s*)?(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*[A-Za-z_][A-Za-z0-9_]*=["']?(?:\$\(|`)""")
# bash / sh -c '<script>' (with -o pipefail or not): the script is a step's code too
_SHELL_C = re.compile(r"""(?:^|[\s|;&(])(?:bash|sh|dash|zsh)(?:\s+-[A-Za-z]+(?:\s+[a-z]+)?)*?\s+-[A-Za-z]*c\s+(?:'([^']*)'|"((?:[^"\\]|\\.)*)")""")
_CONDITION = re.compile(r"(?:^|[;\s])(?:if|elif|while|until)\s|&&|\|\||^\s*!\s")
# a sed q / Q command: bare or after a line address (5q, $q), or after a /re/ address (then it must end the command)
_SED_Q = re.compile(r"""(?:^|[;{}'"\s$\d])[qQ]\d*(?=[\s;}'">]|$)|/[qQ]\d*(?=[;}'"]|$)""")


def _pipelines(line):
    """The pipelines of a shell line, each a list of stage texts. Quote-aware: | and |& split stages; ; & && || and
    a closing ) end a pipeline; nothing inside '...' or "..." splits."""
    out, stages, cur, q, i = [], [], "", None, 0
    while i < len(line):
        c = line[i]
        if q:
            cur += c
            if c == q:
                q = None
            elif c == "\\" and q == '"' and i + 1 < len(line):
                cur += line[i + 1]
                i += 1
        elif c in "'\"":
            q = c
            cur += c
        elif c == "\\" and i + 1 < len(line):
            cur += line[i:i + 2]
            i += 1
        elif line.startswith("||", i) or line.startswith("&&", i) or c in ";&)":
            stages.append(cur)
            out.append(stages)
            stages, cur = [], ""
            i += 2 if line.startswith(("||", "&&"), i) else 1
            continue
        elif c == "|":
            stages.append(cur)
            cur = ""
            i += 2 if line.startswith("|&", i) else 1
            continue
        else:
            cur += c
        i += 1
    stages.append(cur)
    out.append(stages)
    return [p for p in out if any(st.strip() for st in p)]


_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=\S*$")
# wrappers that run the next word as the program: name -> options that take a value
_WRAPPERS = {"command": (), "builtin": (), "exec": ("-a",), "env": ("-u", "--unset", "-C", "--chdir", "-S"),
             "timeout": ("-k", "--kill-after", "-s", "--signal"), "nice": ("-n", "--adjustment"),
             "stdbuf": ("-i", "-o", "-e", "--input", "--output", "--error"), "nohup": (), "time": (),
             "sudo": ("-u", "--user", "-g", "--group", "-C", "--close-from", "-D", "--chdir", "-h", "--host", "-p",
                      "--prompt", "-r", "--role", "-t", "--type", "-U", "--other-user", "-T", "--command-timeout"),
             "busybox": (), "doas": ("-a", "-u", "-C"), "eval": (), "coproc": (),
             "ionice": ("-c", "--class", "-n", "--classdata", "-p", "--pid")}
# A coproc NAME is not a known command or builtin (`coproc echo grep -q` runs echo).
_COPROC_NOT_NAME = frozenset(_WRAPPERS) | frozenset(_GREPS) | {
    "echo", "printf", "test", "true", "false", "cd", "pwd", "export", "unset",
    "read", "wait", "shift", "set", "source", "alias", "type", "hash", "kill",
    "let", "local", "declare", "typeset", "readonly", "getopts", "umask",
    "head", "awk", "gawk", "mawk", "perl", "sed", "cat", "tee"}


def _decoded_token(words, i):
    """(plain, next_i) of words[i]: surrounding quotes dropped and interior space trimmed, so a quoted
    path with a trailing space (`"/usr/bin/doas "`) is the same word as /usr/bin/doas. split() breaks
    that token; the pieces are rejoined."""
    if i >= len(words):
        return "", i
    w = words[i]
    # ANSI-C / locale quoting: $'...' or $"..." (split() breaks these the same way as '...')
    if w.startswith("$'") or w.startswith('$"'):
        q = w[1]
        rest = w[2:]
        if len(w) >= 3 and rest.endswith(q):
            return rest[:-1], i + 1
        parts, j = [rest], i + 1
        while j < len(words):
            piece = words[j]
            j += 1
            if piece.endswith(q):
                parts.append("" if piece == q else piece[:-1])
                break
            parts.append(piece)
        return " ".join(parts), j
    q = w[:1]
    if q in "'\"":
        if len(w) >= 2 and w[-1] == q:
            return w[1:-1].strip(), i + 1
        parts, j = [w[1:]], i + 1
        while j < len(words):
            piece = words[j]
            j += 1
            if piece.endswith(q):
                parts.append("" if piece == q else piece[:-1])
                break
            parts.append(piece)
        return " ".join(parts).strip(), j
    return w.strip("'\"").strip(), i + 1


def _after_wrapper_opts(words, i, takes):
    """Index after a wrapper's options. A short cluster is split: if a letter takes a value, the rest of
    the cluster is that value (`-nuroot`) or the next word is (`-nu root`, `-a style`). Long options that
    take a value and have no `=` consume the next word."""
    while i < len(words) and words[i].startswith("-") and words[i] != "-":
        opt = words[i]
        if opt == "--":
            return i + 1
        if opt.startswith("--"):
            name, eq, _ = opt.partition("=")
            i += 2 if (not eq and name in takes) else 1
            continue
        chars = opt[1:]
        k, take_next = 0, False
        while k < len(chars):
            if ("-" + chars[k]) in takes:
                take_next = not chars[k + 1:]  # attached value if anything remains
                break
            k += 1
        i += 2 if take_next and i + 1 < len(words) else 1
    return i


def _sudo_edit_mode(words, start, end):
    """True if sudo's option words include -e / --edit (sudoedit: the rest is a file, not a command)."""
    takes = _WRAPPERS["sudo"]
    i = start
    while i < end:
        opt = words[i]
        if opt == "--":
            return False
        if opt.startswith("--"):
            if opt.partition("=")[0] == "--edit":
                return True
            i += 1
            continue
        if opt.startswith("-") and opt != "-":
            chars = opt[1:]
            k = 0
            while k < len(chars):
                if ("-" + chars[k]) in takes:
                    break  # rest of the cluster is that option's value (`-ue` is user e, not -e)
                if chars[k] == "e":
                    return True
                k += 1
        i += 1
    return False


def _stage_program(stage):
    r"""(program, rest) of a pipeline stage. Leading VAR=val words and wrappers (command, builtin, exec, env, timeout
    with its duration, nice, stdbuf, nohup, time, sudo, busybox, doas) and their options are skipped; a wrapper may be
    path-prefixed, quoted or backslash-escaped (/usr/bin/sudo, /bin/busybox, /usr/bin/doas, "env", \timeout), including a quoted
    path with trailing space. The program word loses
    a leading backslash, quotes and its directory (\grep, "grep", /usr/bin/grep -> grep). ggrep is also grep."""
    words = stage.split()
    i = 0
    while i < len(words):
        w = words[i]
        if w in ("{", "("):  # a group: { grep -q x; } or ( grep -q x )
            i += 1
            continue
        if w[:1] in "({" and len(w) > 1:
            words[i] = w = w[1:]
        if _ASSIGN.match(w):
            i += 1
            continue
        plain, j = _decoded_token(words, i)
        bare = os.path.basename(plain.lstrip("\\"))
        if bare in _WRAPPERS:
            takes = _WRAPPERS[bare]
            i = _after_wrapper_opts(words, j, takes)
            if bare == "env":
                while i < len(words) and _ASSIGN.match(words[i]):
                    i += 1
            if bare == "timeout" and i < len(words):
                i += 1  # the duration
            if bare == "sudo" and _sudo_edit_mode(words, j, i):
                return "", ""
            # S33 / S34: re-scan every decoded eval operand (quoted, ANSI-C $'...', or 'grep' '-q' x)
            if bare == "eval" and i < len(words):
                parts, k = [], i
                while k < len(words):
                    nxt = k
                    plain, k = _decoded_token(words, k)
                    if k <= nxt:
                        k = nxt + 1
                    parts.append(plain)
                words[i:] = " ".join(parts).split()
            # optional coproc NAME when the next word is the program, and this word is not a command
            # (not `coproc grep -q`, and not `coproc echo grep -q`, which runs echo)
            if bare == "coproc" and i + 1 < len(words):
                name_plain, _ = _decoded_token(words, i)
                name = os.path.basename(name_plain.lstrip("\\"))
                nxt_plain, _ = _decoded_token(words, i + 1)
                nxt = os.path.basename(nxt_plain.lstrip("\\"))
                if (re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
                        and name not in _COPROC_NOT_NAME and not _is_grep(name)
                        and (nxt in _WRAPPERS or _is_grep(nxt) or nxt in (
                            "{", "(", "head", "read", "awk", "gawk", "mawk", "perl", "sed"))):
                    i += 1
            continue
        break
    if i >= len(words):
        return "", ""
    plain, j = _decoded_token(words, i)
    return os.path.basename(plain.lstrip("\\")), " ".join(words[j:])


def _awk_code(rest):
    """awk / perl argv with -v / --assign values dropped and "..." string and /regex/ literals inside '...' programs
    blanked (-v e=exit, print "exit" and /exit/ are not an exit)."""
    rest = re.sub(r"(?:^|(?<=\s))(?:-v\s*|--assign[=\s])\S+", " ", rest)  # -v name=value is data, not code
    def blank(m):
        prog = re.sub(r'"(?:[^"\\]|\\.)*"', '""', m.group(0))
        # a /regex/ where a pattern can start ('/x/', $1 ~ /x/, (/x/), print if /x/): its text is not an exit
        return re.sub(r"((?:^'|[~(,{;!&|]|\b(?:if|unless))\s*)/(?:\\.|[^/\\\n])*/", r"\1//", prog)
    return re.sub(r"'[^']*'", blank, rest)


def _sed_code(rest):
    """sed argv with s/// and y/// commands blanked (their text is not a q command); any delimiter."""
    return re.sub(r"""(?:^|(?<=[;{}'"\s\d$]))[sy]([^\w\s\\])(?:\\.|(?!\1).)*\1(?:\\.|(?!\1).)*\1[gpiImMe\d]*""", " ", rest)


def _is_grep(prog):
    """grep / egrep / fgrep / ggrep / gegrep / gfgrep / bsdgrep / rg, or a variable holding one ($GREP, ${GREP}, $grep_cmd: any name with grep in it)."""
    if prog in _GREPS:
        return True
    m = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", prog)
    return bool(m and "grep" in m.group(1).lower())


def _strip_comment(line):
    r"""line without an unquoted # comment (a # at the start or after a blank; $#, ${#x}, \# and quoted # stay).
    A backslash escapes the next char outside quotes and inside "..." (so "a\" # " is still one string)."""
    q, prev, i = None, " ", 0
    while i < len(line):
        c = line[i]
        if c == "\\" and q != "'":
            prev = line[i + 1:i + 2] or c
            i += 2
            continue
        if q:
            if c == q:
                q = None
        elif c in "'\"":
            q = c
        elif c == "#" and prev in " \t":
            return line[:i].rstrip()
        prev = c
        i += 1
    return line


def early_exit_hits(run):
    """Every early-exit pipe the rule finds in a step's run text."""
    return [h for h in map(early_exit_pipe_grep, pipeline_lines(run)) if h]


def pipeline_lines(run):
    r"""The logical lines the no-early-exit-pipe rule reads: comments dropped, then a line ending in \ (continued),
    |, |&, && or || is joined with the next one (a pipe or list continued over lines)."""
    out, cur = [], ""
    for raw in run.splitlines():
        line = _strip_comment(raw).rstrip()
        if line.endswith("\\"):
            cur += line[:-1] + " "
            continue
        if re.search(r"(?:\||\|&|&&)$", line):
            cur += line + " "
            continue
        out.append(cur + line)
        cur = ""
    if cur:
        out.append(cur)
    return out


def _groups_after_pipes(line):
    """Each command of a { ... } or ( ... ) group that reads a pipe, as a synthetic "x | cmd" line: every command of
    the group reads the pipe, not only the first (`| { cat; grep -q x; }`)."""
    out = []
    for m in re.finditer(r"(?:\|&|(?<!\|)\|(?!\|))\s*([({])", line):
        opener = m.group(1)
        closer = "}" if opener == "{" else ")"
        depth, q, k = 0, None, m.start(1)
        while k < len(line):
            c = line[k]
            if c == "\\" and q != "'":
                k += 2
                continue
            if q:
                if c == q:
                    q = None
            elif c in "'\"":
                q = c
            elif c == opener:
                depth += 1
            elif c == closer:
                depth -= 1
                if depth == 0:
                    break
            k += 1
        body = line[m.start(1) + 1:k]
        for cmd in re.split(r";|&&|\|\||\n", body):
            if cmd.strip():
                out.append("x | " + cmd.strip())
    return out


def early_exit_pipe_grep(line):
    r"""An early-exit reader in a pipeline, else None. Under pipefail it can SIGPIPE the writer, and a condition on the
    pipeline then reads false.
    - grep / egrep / fgrep (also wrapped, \grep, "grep", /usr/bin/grep, $GREP) after `|` or `|&` with -q, --quiet,
      --silent, -m, --max-count, -l, -L or the long forms, anywhere in its argv; also inside any $( ) (quoted or
      nested) and as any command of a { } / ( ) group the pipe feeds: (flag, stage). rg too; sudo / busybox are
      wrappers (path-prefixed too: /usr/bin/sudo, /bin/busybox, /usr/bin/env, /usr/bin/doas); ggrep, gegrep, gfgrep and bsdgrep
      count as grep; a GNU long-option prefix
      (--qui, --max=1) counts; a bash/sh -c '...' script is read the same way.
    - a `| while` / `| until` loop on a line with a break.
    - head, read, `awk`/`perl ... exit` or `sed ... q` in a pipeline that is a condition (if / elif / while / until,
      !, && / ||), outside $( ) or inside one (nested too) assigned in the condition: (program, line)."""
    for m in _SHELL_C.finditer(line):
        body = m.group(1) if m.group(1) is not None else re.sub(r"\\(.)", r"\1", m.group(2))
        hit = early_exit_pipe_grep(body)
        if hit:
            return hit
    subs = _substitutions(line)
    texts = [line] + subs
    texts += [g for t in texts for g in _groups_after_pipes(t)]
    for pipeline in [p for text in texts for p in _pipelines(text)]:
        for stage in pipeline[1:]:
            prog, rest = _stage_program(stage)
            if _is_grep(prog):
                flag = _grep_early_exit_flag(rest, prog)
                if flag:
                    return flag, f"{prog} {rest}"
            if prog in ("while", "until") and re.search(r"\bbreak\b", line):
                return "loop break", line  # `| while read -r l; do ...; break; done` stops reading early
    bare = _strip_substitutions(line)
    if not _CONDITION.search(bare):
        return None
    # `if v="$(a | head -1)"`: the assignment's status is the substitution's, so its pipeline is the condition too
    scans = [bare] + (subs if _ASSIGN_CONDITION.search(line) else [])
    scans += [g for t in scans for g in _groups_after_pipes(t)]
    for pipeline in [p for text in scans for p in _pipelines(text)]:
        for stage in pipeline[1:]:
            prog, rest = _stage_program(stage)
            if prog in ("head", "read"):
                return prog, line
            if prog in ("awk", "gawk", "mawk", "perl") and re.search(r"\bexit\b", _awk_code(rest)):
                return f"{prog} exit", line
            if prog == "sed" and _SED_Q.search(_sed_code(rest)):
                return "sed q", line
    return None


def pipefail_steps(doc):
    """Steps of a workflow that run bash with pipefail: `shell: bash` (GitHub runs it as bash -eo pipefail; the
    default is bash -e) or a custom shell string with pipefail, on the step, the job's or the workflow's defaults,
    or a pipefail in the run text."""
    wf_shell = ((doc.get("defaults") or {}).get("run") or {}).get("shell")
    for name, job, st in all_steps(doc):
        shell = st.get("shell") or ((job.get("defaults") or {}).get("run") or {}).get("shell") or wf_shell
        shell = str(shell or "")
        run = str(st.get("run") or "")
        if run and (shell == "bash" or "pipefail" in shell or "pipefail" in run):
            yield name, job, st


def between(text, begin, end):
    i, j = text.index(begin), text.index(end)
    return text[i:j + len(end)]


SHARED_BLOCKS = ("CLEANTOOLS", "HOSTCHECK", "ENVPOLICY")  # R6: shared step text, each pinned identical everywhere


def without_blocks(run, tags=SHARED_BLOCKS):
    """run with every R6 shared block (BEGIN..END lines) cut out."""
    for tag in tags:
        run = re.sub(rf"[ \t]*# {tag}-BEGIN.*?# {tag}-END[^\n]*\n?", "", run, flags=re.S)
    return run


def clean_block(run, tag="CLEANTOOLS"):
    """The one shared block of a step's run text, dedented ('' if absent)."""
    m = re.search(rf"[ \t]*# {tag}-BEGIN.*?# {tag}-END[^\n]*\n", run, re.S)
    return textwrap.dedent(m.group(0)) if m else ""


CLEAN_BLOCK = clean_block(LANES_DOC["jobs"]["admit"]["steps"][0]["run"])  # R6: the one CLEANTOOLS text
# fix4 split: the older lanes and keyless copies are main's text (env -i); only the copies the new build-scan, build
# and watch jobs add carry xclean (FB-5 for the older copies moves to its own follow-up PR)
NEW_JOBS = ("build-scan", "build", "watch")
CLEAN_BLOCK_NEW = clean_block(LANES_DOC["jobs"]["build-scan"]["steps"][[s.get("id") for s in LANES_DOC["jobs"]["build-scan"]["steps"]].index("privlog")]["run"])


def want_clean(job):
    return CLEAN_BLOCK_NEW if job in NEW_JOBS else CLEAN_BLOCK


def without_clean(text):
    """text with its CLEANTOOLS block removed, so copies that differ only by env -i vs xclean compare equal."""
    b = clean_block(text)
    return text.replace(b.strip(), "") if b else text


# ---------------------------------------------------------------- sandbox for behaviour tests
GH_STUB = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
# R6: the steps run gh under env -i, so the fixture (FAKE_*) comes from the box's file; the real env wins if set.
FIX = "@FAKE_ENV_FILE@"
real_env = dict(os.environ)
env = dict(json.load(open(FIX))) if os.path.exists(FIX) else {}
env.update(real_env)
os.environ.update(env)
if os.path.exists("@REC_ON@"):
    with open("@REC@", "a") as f:
        f.write(json.dumps({"tool": "gh", "argv": args, "env": real_env}) + "\n")
with open(os.environ["FAKE_GH_LOG"], "a") as f:
    f.write(" ".join(args) + "\n")
url = next((a for a in args if a.startswith("repos/")), "")
def out(key):
    rc = int(os.environ.get(key + "_RC", "0"))
    if rc:
        sys.stderr.write("gh: Not Found (HTTP 404)\n"); sys.exit(rc)
    sys.stdout.write(os.environ.get(key, ""))
def jq_on(body):
    jq = next((args[i+1] for i, a in enumerate(args) if a == "--jq" and i+1 < len(args)), "")
    import subprocess
    p = subprocess.run(["/usr/bin/jq", "-r", jq], input=body, text=True, capture_output=True)
    sys.stdout.write(p.stdout); sys.stderr.write(p.stderr); sys.exit(p.returncode)
if args[:2] == ["workflow", "run"]:
    sys.exit(int(os.environ.get("FAKE_GH_WFRUN_RC", "0")))
if "/environments/" in url:
    # R6 (S1): the lanes environment and its deployment-branch policies, as GitHub returns them (fixture JSON)
    if int(os.environ.get("FAKE_GH_ENV_RC", "0")):
        sys.stderr.write("gh: Not Found (HTTP 404)\n"); sys.exit(1)
    if url.split("?")[0].endswith("/deployment-branch-policies"):
        jq_on(os.environ.get("FAKE_GH_ENVPOL_JSON",
                             '{"total_count": 1, "branch_policies": [{"id": 1, "name": "main", "type": "branch"}]}'))
    jq_on(os.environ.get("FAKE_GH_ENV_JSON", '{"name": "lanes", "deployment_branch_policy": '
                         '{"protected_branches": false, "custom_branch_policies": true}}'))
if "/actions/variables" in url:
    if int(os.environ.get("FAKE_GH_VARS_RC", "0")):
        sys.stderr.write("gh: Not Found (HTTP 404)\n"); sys.exit(1)
    # R5: admit's own --jq runs against fixture JSON (a list of name/value pairs), as gh --jq would (raw strings).
    jq = next((args[i+1] for i, a in enumerate(args) if a == "--jq" and i+1 < len(args)), "")
    import json, subprocess
    body = json.dumps({"variables": [{"name": n, "value": v} for n, v in json.loads(os.environ["FAKE_GH_VARS_JSON"])]})
    p = subprocess.run(["jq", "-r", jq], input=body, text=True, capture_output=True)
    sys.stdout.write(p.stdout); sys.stderr.write(p.stderr); sys.exit(p.returncode)
elif "/actions/workflows/" in url:
    wf = url.split("/actions/workflows/")[1].split("/")[0]
    if not os.path.isfile(os.path.join(os.environ["FAKE_WF_DIR"], wf)):
        sys.stderr.write("gh: Not Found (HTTP 404)\n"); sys.exit(1)
    if "status=in_progress" in url:
        out("FAKE_GH_RUNS")
    else:
        out("FAKE_GH_NONE")
elif "/jobs" in url:
    out("FAKE_GH_JOBS")
elif url.count("/") == 2 and url.startswith("repos/"):  # repos/<owner>/<repo>
    if int(os.environ.get("FAKE_GH_REPO_RC", "0")):
        sys.stderr.write("gh: Not Found (HTTP 404)\n"); sys.exit(1)
    body = os.environ.get("FAKE_GH_REPO_JSON")
    if body is not None:  # Probe f3: run the step's own --jq against fixture JSON, not a canned string
        jq = next((args[i+1] for i, a in enumerate(args) if a == "--jq" and i+1 < len(args)), "")
        if not jq:
            sys.stdout.write(body); sys.exit(0)
        import subprocess
        p = subprocess.run(["jq", "-r", jq], input=body, text=True, capture_output=True)
        sys.stdout.write(p.stdout); sys.exit(p.returncode)
    sys.stdout.write(os.environ.get("FAKE_GH_REPO", url[len("repos/"):] + " true SkyyPlayz"))
else:
    sys.exit(9)
'''

# Engine's engine_state.py CLI contract (scripts/engine_state.py main: apply takes no --root and writes to
# MYTHOS_DATA_ROOT; exit 2 refused, 3 conflict). Files under data/<producer>/ belong to that producer.
FAKE_STATE = r'''#!/usr/bin/env python3
import argparse, json, os, shutil, subprocess, sys
ap = argparse.ArgumentParser()
sub = ap.add_subparsers(dest="cmd", required=True)
p = sub.add_parser("pack"); p.add_argument("--root", required=True); p.add_argument("--base", required=True)
p.add_argument("--out", required=True); p.add_argument("--producer", default="gate")
p = sub.add_parser("apply"); p.add_argument("--delta", required=True); p.add_argument("--producer", default="gate")
p = sub.add_parser("list"); p.add_argument("--root", required=True); p.add_argument("--producer", default="engine")
p.add_argument("-z", action="store_true")
p = sub.add_parser("wake"); p.add_argument("--root", required=True); p.add_argument("--job", required=True)
a = ap.parse_args()
def mine(rel, prod):
    return rel.startswith(f"data/{prod}/")
if a.cmd == "pack":
    os.makedirs(a.out, exist_ok=True)
    names = subprocess.run(["git", "-C", a.root, "ls-files", "-mo", "--exclude-standard"], capture_output=True,
                           text=True, check=True).stdout.split()
    names += subprocess.run(["git", "-C", a.root, "diff", "--name-only", a.base], capture_output=True, text=True,
                            check=True).stdout.split()
    ents = []
    for i, rel in enumerate(sorted(set(n for n in names if mine(n, a.producer)))):
        data = open(os.path.join(a.root, rel), "rb").read()
        kind = "append" if rel.endswith(".jsonl") else "replace"
        if kind == "append":
            old = subprocess.run(["git", "-C", a.root, "show", f"{a.base}:{rel}"], capture_output=True).stdout
            if not data.startswith(old):
                print("engine_state pack: refused: rewritten log"); sys.exit(3)
            data = data[len(old):]
        open(os.path.join(a.out, f"blob-{i}"), "wb").write(data)
        ents.append({"path": rel, "blob": f"blob-{i}", "kind": kind})
    json.dump({"entries": ents}, open(os.path.join(a.out, "manifest.json"), "w"))
    print(f"engine_state pack ({a.producer}): {len(ents)} PRIVATE-PACK-PATHS")
elif a.cmd == "apply":
    root = os.environ.get("MYTHOS_DATA_ROOT")
    if not root:
        print("engine_state apply: refused: MYTHOS_DATA_ROOT unset"); sys.exit(2)
    man = os.path.join(a.delta, "manifest.json")
    if not os.path.isfile(man):
        print("engine_state apply: refused: no delta"); sys.exit(2)
    for e in json.load(open(man))["entries"]:
        dst = os.path.join(root, e["path"]); os.makedirs(os.path.dirname(dst), exist_ok=True)
        blob = open(os.path.join(a.delta, e["blob"]), "rb").read()
        if e.get("kind") == "append":  # blind append, as Engine's apply (no de-dup)
            with open(dst, "ab") as f:
                f.write(blob)
        else:
            open(dst, "wb").write(blob)
    print("engine_state apply: PRIVATE-APPLY-PATHS")
    sys.exit(int(os.environ.get("FAKE_APPLY_RC", "0")))
elif a.cmd == "list":
    got = []
    for d, _, fs in os.walk(os.path.join(a.root, "data")):
        for f in fs:
            rel = os.path.relpath(os.path.join(d, f), a.root)
            if a.producer == "engine" or mine(rel, a.producer):
                got.append(rel)
    got += [x for x in os.environ.get("FAKE_LIST_EXTRA", "").split("|") if x]  # a path git add then refuses
    sys.stdout.write("".join(r + ("\0" if a.z else "\n") for r in sorted(got)))
    sys.exit(int(os.environ.get("FAKE_LIST_RC", "0")))
elif a.cmd == "wake":
    print("::warning title=Engine WAKE (x)::ALERT PRIVATE-WAKE-TEXT")
'''

# Any other engine script: prints private text on both streams, plus the lines a step parses.
FAKE_SCRIPT = r'''#!/usr/bin/env python3
import os, sys
name = os.path.basename(sys.argv[0])
sys.stdout.write(f"PRIVATE-STDOUT {name} verdict text\n")
sys.stderr.write(f"PRIVATE-STDERR {name}\n")
sys.stdout.write("::error title=Claude login failed::PRIVATE-ANNOTATION-BODY\n")
for line in os.environ.get("FAKE_LINES", "").split("|"):
    if line:
        print(line)
sys.exit(int(os.environ.get("FAKE_RC", "0")))
'''


class Box:
    """A temp workspace: stub gh on PATH, fake code/scripts, GITHUB_OUTPUT/ENV files, local git config."""

    def __init__(self):
        self.root = tempfile.mkdtemp(prefix="lanes-test-")
        self.bin = os.path.join(self.root, "bin")
        os.makedirs(self.bin)
        # The network: a git after bin on PATH that maps https://github.com/<repo>.git to a local bare repo with a
        # command-line url.insteadOf, except for `remote get-url` / `ls-remote --get-url` (the workflows' rewrite checks
        # see only real config). Test wrappers in bin exec self.netgit, never the system git, so they keep the map.
        self.netbin = os.path.join(self.root, "netbin")
        os.makedirs(self.netbin)
        self.remotes = os.path.join(self.root, "remotes.tsv")
        open(self.remotes, "w").close()
        self.netgit = os.path.join(self.netbin, "git")
        with open(self.netgit, "w") as f:
            f.write(f'#!/bin/bash\nreal={shutil.which("git")}\nfor a in "$@"; do\n'
                    '  case "$a" in get-url|--get-url) exec "$real" "$@" ;; esac\ndone\n'
                    'args=(-c protocol.file.allow=always -c init.defaultBranch=main)\n'
                    f'while IFS=$\'\\t\' read -r u b; do args+=(-c "url.file://$b.insteadOf=$u"); done < {self.remotes}\n'
                    'exec "$real" "${args[@]}" "$@"\n')
        os.chmod(self.netgit, 0o755)
        self.fake_env = os.path.join(self.root, "fake-env.json")
        self.py = os.path.join(self.root, "pybin", "python3")  # the box's $PY: the real interpreter plus the fixture
        os.makedirs(os.path.dirname(self.py))
        with open(self.py, "w") as f:
            f.write(f"#!{sys.executable}\nimport os, sys\n" + self.py_fixture()
                    + f"os.execv({sys.executable!r}, [{sys.executable!r}] + sys.argv[1:])\n")
        os.chmod(self.py, 0o755)
        self.rec, self.rec_on = os.path.join(self.root, "tool-env.rec"), os.path.join(self.root, "tool-env.on")
        stub = (GH_STUB.replace("/usr/bin/env python3", sys.executable, 1).replace("@FAKE_ENV_FILE@", self.fake_env)
                .replace("@REC_ON@", self.rec_on).replace("@REC@", self.rec))
        gh = os.path.join(self.bin, "gh")
        with open(gh, "w") as f:
            f.write(stub)
        os.chmod(gh, 0o755)
        # R6: what the steps' /usr/bin/git and /usr/bin/gh run here (Box.bash maps the two fixed paths, nothing else).
        # leak-global / leak-system model git config the step cannot scrub (sys/git exports it after env -i):
        # leak-system stands in for /etc/gitconfig (GIT_CONFIG_NOSYSTEM hides it), leak-global for any config git
        # still reads (the step's own -c values must still win over it).
        self.sys = os.path.join(self.root, "sys")
        os.makedirs(self.sys)
        self.sysgh, self.sysgit = os.path.join(self.sys, "gh"), os.path.join(self.sys, "git")
        self.leak_global, self.leak_system = os.path.join(self.root, "leak-global"), os.path.join(self.root, "leak-system")
        with open(self.sysgh, "w") as f:
            f.write(stub)
        self.sysgit_text = (f'#!/bin/bash\nif [ -e {self.rec_on} ]; then {{ printf "== git"; printf " %q" "$@"; echo; '
                            f'/usr/bin/env; echo "== end"; }} >> {self.rec}; fi\n'
                            f'[ -s {self.leak_global} ] && export GIT_CONFIG_GLOBAL={self.leak_global}\n'
                            f'[ -s {self.leak_system} ] && export GIT_CONFIG_SYSTEM={self.leak_system}\n'
                            f'[ -x {self.bin}/git ] && exec {self.bin}/git "$@"\n'  # a test's own spy (it execs netgit)
                            f'exec {self.netgit} "$@"\n')
        with open(self.sysgit, "w") as f:
            f.write(self.sysgit_text)
        for p in (self.sysgh, self.sysgit):
            os.chmod(p, 0o755)
        self.sleeps = os.path.join(self.root, "sleep-log")
        with open(os.path.join(self.bin, "sleep"), "w") as f:  # backoff is recorded, never waited
            f.write(f'#!/bin/sh\necho "$1" >> {self.sleeps}\n')
        os.chmod(os.path.join(self.bin, "sleep"), 0o755)
        scripts = os.path.join(self.root, "code", "scripts")
        os.makedirs(os.path.join(scripts, "watch"))
        os.makedirs(os.path.join(scripts, "tests"))
        with open(os.path.join(scripts, "engine_state.py"), "w") as f:
            f.write(FAKE_STATE)
        for n in ("nogrok_final_gate.py", "nogrok_engine_plan.py", "nogrok_engine_proof.py", "nogrok_engine_arm.py",
                  "nogrok_flow_step.py", "nogrok_gate_publish.py", "nogrok_autofix.py", "engine_host.py",
                  "actions_runtime.py", "electron_cache.py", "watch/brother_watch.py", "tests/run_suite_clean.py"):
            with open(os.path.join(scripts, n), "w") as f:
                f.write(FAKE_SCRIPT)
        # keyless runs from inside the Engine checkout (working-directory: code)
        self.out = os.path.join(self.root, "gh-output")
        self.envf = os.path.join(self.root, "gh-env")
        self.ghlog = os.path.join(self.root, "gh-log")
        self.log = os.path.join(self.root, "lanes-log")
        os.makedirs(self.log, mode=0o700)
        self.tmp = os.path.join(self.root, "runner-temp")
        os.makedirs(self.tmp)
        self.gitconfig = os.path.join(self.root, "gitconfig")
        with open(self.gitconfig, "w") as f:
            f.write("[user]\n\tname = t\n\temail = t@example.invalid\n[init]\n\tdefaultBranch = main\n"
                    "[protocol \"file\"]\n\tallow = always\n[advice]\n\tdetachedHead = false\n")
        for p in (self.out, self.envf, self.ghlog):
            open(p, "w").close()
        self.sys_map = {}  # R5 (FB-5): more fixed paths a test points at its own spies (absolute path -> spy)
        # #1969 fix1: no test touches the real /var/tmp/nogrok-wt (shared box). The build job's worktree root is pointed
        # at a per-test path inside this box, which does not exist yet, like a fresh runner.
        # fix6 (Critic): the whole of /var/tmp is pointed at a per-test directory, so no cleanup row's find walks the real
        # /var/tmp. The worktree root is <that dir>/nogrok-wt. /tmp and /dev/shm are cleanup search roots too (fix6 item 5).
        self.var_tmp = os.path.join(self.root, "var-tmp")
        os.makedirs(self.var_tmp)
        self.sys_map["/var/tmp"] = self.var_tmp
        self.wt_root = os.path.join(self.var_tmp, "nogrok-wt")
        self.sys_map["/var/tmp/nogrok-wt"] = self.wt_root
        for real in ("/tmp", "/dev/shm"):
            d = os.path.join(self.root, real.strip("/").replace("/", "-"))
            os.makedirs(d)
            self.sys_map[real] = d

    def py_fixture(self):
        return PY_FIXTURE.replace("@FAKE_ENV_FILE@", repr(self.fake_env))

    def close(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def git(self, *args, cwd=None, check=True):
        return subprocess.run(["git", *args], cwd=cwd or self.root, env=self.env({}), capture_output=True, text=True,
                              check=check)

    def remote(self, name, repo):
        """A bare repo standing in for https://github.com/<repo>.git (the netgit map, no network). It serves
        partial fetches (--filter), as GitHub does."""
        bare = os.path.join(self.root, name + ".git")
        subprocess.run(["git", "init", "-q", "--bare", bare], check=True, env=self.env({}))
        subprocess.run(["git", "--git-dir", bare, "config", "uploadpack.allowFilter", "true"], check=True, env=self.env({}))
        with open(self.remotes, "a") as f:
            f.write(f"https://github.com/{repo}.git\t{bare}\n")
        return bare

    def env(self, extra):
        e = {
            "PATH": os.pathsep.join((self.bin, self.netbin, os.environ.get("PATH", "/usr/bin:/bin"))),
            "HOME": self.root, "GIT_CONFIG_GLOBAL": self.gitconfig, "GIT_CONFIG_NOSYSTEM": "1",
            "GITHUB_OUTPUT": self.out, "GITHUB_ENV": self.envf, "RUNNER_TEMP": self.tmp, "LANES_LOG": self.log,
            "FAKE_GH_LOG": self.ghlog, "FAKE_WF_DIR": WF, "PY": self.py, "LANG": "C.UTF-8",
            "GITHUB_WORKSPACE": self.root, "DATA_REPO": OPS,
            # R6 (C2): every write step re-reads MYTHOS_LANES_HOST with the control token; by default it is writer
            "CONTROL": "ctl-token", "FAKE_GH_VARS_JSON": json.dumps([["MYTHOS_LANES_HOST", "writer"]]),
        }
        e.update(extra)
        return e

    SYS_TOOL = re.compile(r"/usr/bin/(git|gh)\b")

    def bash(self, script, extra=None, cwd=None, flags=("-e",), spawn=False, preexec_fn=None):
        self.assert_no_expr(script)
        path = os.path.join(self.root, "step.sh")
        text = script
        # fix6: one pass, longest path first, so a replacement (under the box, in /tmp) is never rewritten again
        if self.sys_map:
            keys = sorted(self.sys_map, key=len, reverse=True)
            text = re.sub("|".join(re.escape(k) + r"(?![\w.-])" for k in keys), lambda m: self.sys_map[m.group(0)], text)
        text = self.SYS_TOOL.sub(lambda m: os.path.join(self.sys, m.group(1)), text)  # fix6: after sys_map, so a mapped /tmp never rewrites the spy paths
        with open(path, "w") as f:
            f.write(text)
        env = self.env(extra or {})
        with open(self.fake_env, "w") as f:
            fix = {k: v for k, v in env.items() if k.startswith("FAKE_")}
            if "PYTHONPATH" in env:
                fix["FAKE_PYTHONPATH"] = env["PYTHONPATH"]
            json.dump(fix, f)
        if spawn:  # R5: a step a test drives while it runs (a FIFO, a file-size limit)
            return subprocess.Popen(["bash", "--noprofile", "--norc", *flags, path], cwd=cwd or self.root, env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, preexec_fn=preexec_fn)
        return subprocess.run(["bash", "--noprofile", "--norc", *flags, path], cwd=cwd or self.root,
                              env=env, capture_output=True, text=True, timeout=120)

    def tool_calls(self):
        """(tool, argv text, env) for every git and gh call a step made since the last read (record on first)."""
        if not os.path.exists(self.rec):
            return []
        calls, cur = [], None
        for line in open(self.rec, errors="replace").read().splitlines():
            if line.startswith("{"):
                d = json.loads(line)
                calls.append(("gh", " ".join(d["argv"]), d["env"]))
            elif line.startswith("== git"):
                cur = ("git", line[len("== git"):].strip(), {})
            elif line == "== end" and cur:
                calls.append(cur)
                cur = None
            elif cur is not None and "=" in line:
                k, v = line.split("=", 1)
                cur[2][k] = v
        os.remove(self.rec)
        return calls

    def run_step(self, st, extra=None, job_env=None, **kw):
        env = dict(job_env or {})
        env.update({k: str(v) for k, v in (st.get("env") or {}).items() if "${{" not in str(v)})
        env.update(extra or {})
        cwd = os.path.join(self.root, st["working-directory"]) if st.get("working-directory") else self.root
        flags = ("-eo", "pipefail") if st.get("shell") == "bash" else ("-e",)
        return self.bash(st["run"], env, cwd=cwd, flags=flags, **kw)

    @staticmethod
    def assert_no_expr(script):
        if "${{" in script:
            raise AssertionError("a behaviour-tested run block must not inline ${{ }} expressions")

    def outputs(self):
        got = {}
        for line in open(self.out).read().splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                got[k] = v
        return got

    def logs_text(self):
        text = ""
        for n in sorted(os.listdir(self.log)):
            text += open(os.path.join(self.log, n), errors="replace").read()
        return text


class Sandboxed(unittest.TestCase):
    def setUp(self):
        self.box = Box()
        self.addCleanup(self.box.close)


# ================================================================ static: triggers, environment, admit guards
class LanesStatic(unittest.TestCase):
    doc, text = LANES_DOC, LANES_TEXT

    def test_triggers_are_main_schedule_and_manual_only(self):
        on = on_of(self.doc)
        self.assertEqual(set(on), {"schedule", "workflow_dispatch"})
        on_block = self.text.split("\npermissions:", 1)[0]
        self.assertNotRegex(on_block, r"(?m)^  (pull_request(_target)?|push)\s*:")

    def test_workflow_permissions_start_empty(self):
        self.assertEqual(self.doc["permissions"], {})

    def test_no_workflow_level_concurrency_and_per_job_groups(self):
        self.assertNotIn("concurrency", self.doc)  # H5: a 350-min gate must not queue every other stage
        for name in ("tick", "gate", "plan", "act", "fix"):
            c = self.doc["jobs"][name].get("concurrency") or {}
            self.assertEqual(c.get("group"), f"mythos-engine-{name}", name)
            self.assertIs(c.get("cancel-in-progress"), False, name)

    def test_admit_and_every_job_use_the_lanes_environment(self):
        jobs = self.doc["jobs"]
        self.assertEqual(jobs["admit"]["environment"], "lanes")
        for name, job in jobs.items():
            if name == "admit":
                continue
            self.assertEqual(job.get("environment"), "lanes", name)
            c = cond(job)
            self.assertIn("needs.admit.outputs.enabled == 'true'", c, name)
            self.assertIn("github.ref == 'refs/heads/main'", c, name)

    def test_admit_reads_no_variable_silently(self):
        run = step(self.doc, "admit", "gate")["run"]
        block = between(run, "# ADMIT-BEGIN", "# ADMIT-END")
        self.assertNotIn("|| true", block)
        self.assertNotRegex(block, r"(?m)^\s*exit 0\s*$(?![\s\S]*enabled=true)")
        self.assertIn("::error", block)

    def test_tick_takes_mode_and_pr_from_admit_only(self):
        st = step(self.doc, "tick", "mode")
        self.assertEqual(st["env"]["IN_MODE"], "${{ needs.admit.outputs.mode }}")
        self.assertEqual(st["env"]["IN_PR"], "${{ needs.admit.outputs.pr }}")
        self.assertNotIn("=~", st["run"])  # one validator (admit)
        self.assertNotIn("inputs.", json.dumps(self.doc["jobs"]["tick"]))

    def test_no_secret_echo(self):
        for name, _, st in all_steps(self.doc):
            run = st.get("run") or ""
            self.assertNotRegex(run, r"echo \"?\$(CONTROL|DATA_TOKEN|CLAUDE|MYTHOS_WRITE_TOKEN)", name)
            self.assertNotRegex(run, r"\$\{\{\s*secrets\.", (name, st.get("name")))


# ================================================================ static: checkouts, tokens, data repo (F1, Probe 5)
class CheckoutsAndTokens(unittest.TestCase):
    def checkouts(self, doc):
        for name, job, st in all_steps(doc):
            if "actions/checkout@" in str(st.get("uses") or ""):
                yield name, st, st.get("with") or {}

    def test_every_checkout_keeps_no_credentials(self):
        for doc in (LANES_DOC, KEYLESS_DOC):
            for name, st, w in self.checkouts(doc):
                self.assertIs(w.get("persist-credentials"), False, (name, st.get("name")))
                self.assertNotIn("github.event.pull_request", str(w), (name, st.get("name")))

    def test_checkout_repos_paths_and_tokens_are_fixed(self):
        for doc in (LANES_DOC, KEYLESS_DOC):
            for name, st, w in self.checkouts(doc):
                repo, path = w.get("repository"), w.get("path")
                if repo == ENGINE:  # Engine is read-only: its code, plus the tick's cutover-guard reference
                    self.assertEqual(w.get("token"), "${{ secrets.MYTHOS_ENGINE_READ_TOKEN }}")
                    if path == "engine-ref":
                        self.assertEqual((name, w.get("ref"), w.get("fetch-depth")), ("tick", "engine-state", 1000))
                    else:
                        self.assertEqual(path, "code", (name, st.get("name")))
                        # R5 (Codex Shield 1, replaces S3's floating main): pinned to the one reviewed ENGINE_SHA.
                        self.assertEqual(w.get("ref"), "${{ env.ENGINE_SHA }}", (name, st.get("name")))
                elif repo == "${{ env.DATA_REPO }}":
                    self.assertIn(path, ("state", "notes"), (name, st.get("name")))
                    self.assertEqual(w.get("token"), DATA_TOKEN)
                else:
                    self.fail(f"unexpected checkout repo {repo!r} in {name} {st.get('name')}")

    def test_state_checkouts_are_the_data_repo_engine_state_never_engine(self):
        seen = set()
        for name, st, w in self.checkouts(LANES_DOC):
            if w.get("path") == "state":
                seen.add(name)
                self.assertEqual(w.get("repository"), "${{ env.DATA_REPO }}", name)
                self.assertEqual(w.get("ref"), "engine-state", name)
                self.assertEqual(w.get("token"), DATA_TOKEN, name)
            if w.get("path") == "notes":
                self.assertEqual(w.get("ref"), "main", name)
        self.assertEqual(seen, {"tick", "gate", "plan", "publish", "act", "fix", "build-scan", "build", "watch"})

    def test_data_repo_defaults_to_ops_and_never_falls_back_to_engine(self):
        for doc in (LANES_DOC, KEYLESS_DOC):
            self.assertEqual(doc["env"]["DATA_REPO"], DATA_EXPR)
        self.assertEqual(LANES_DOC["env"]["MYTHOS_DATA_REPO"], DATA_EXPR)
        notes_jobs = {n for n, st, w in self.checkouts(LANES_DOC) if w.get("path") == "notes"}
        self.assertEqual(notes_jobs, {"gate", "plan", "fix", "build-scan", "build"})
        self.assertIn("MYTHOS_NOTES_ROOT=$GITHUB_WORKSPACE/notes", LANES_TEXT)
        for text in (LANES_TEXT, KEYLESS_TEXT):
            self.assertIn('remote add origin "https://github.com/$DATA_REPO.git"', text)

    def test_data_token_only_in_checkouts_and_the_push_steps(self):
        for doc in (LANES_DOC, KEYLESS_DOC):
            holders = []
            for name, _, st in all_steps(doc):
                env = st.get("env") or {}
                for k, v in env.items():
                    if str(v) == "${{ secrets.MYTHOS_DATA_TOKEN != '' }}":
                        continue  # a presence check (true/false), never the value
                    if "MYTHOS_DATA_TOKEN" in str(v):
                        holders.append((name, st.get("id")))
                        self.assertEqual(k, "DATA_TOKEN")
                        if (name, st.get("id")) == ("admit", "gate"):
                            # R2 must-fix 3: admit reads the data repo back with it, one gh call, no git, no script
                            run = without_blocks(between(st["run"], "# ADMIT-BEGIN", "# ADMIT-END"))
                            self.assertEqual(run.count('"$DATA_TOKEN"'), 1, run)  # the value goes to one gh read only
                            self.assertIn('GH_TOKEN="$DATA_TOKEN" gh api "repos/$DATA_REPO_VAR"', run)
                            self.assertNotIn("nogrok_", run)
                            self.assertNotRegex(run, r"\bpython|\$PY|\bgit ")
                            continue
                        self.assertIn(st.get("id"), ("persist", "privlog"), (name, st.get("name")))
                        run = st["run"]
                        self.assertNotIn("nogrok_", run)  # never next to a model or PR-code step
                        self.assertIn("-c credential.helper= ", run)
                        self.assertIn('echo "password=$DATA_TOKEN"', run)
                        self.assertNotIn("extraheader", run)
                        self.assertNotRegex(run, r"https://[^\"\s]*@")  # never in a remote URL
                if "MYTHOS_DATA_TOKEN" in str(st.get("with") or {}):
                    self.assertIn("actions/checkout@", str(st.get("uses")))
            self.assertNotIn("MYTHOS_DATA_TOKEN", str(doc.get("env") or {}))  # workflow level: every step would hold it
            for name, job in doc["jobs"].items():
                self.assertNotIn("MYTHOS_DATA_TOKEN", str(job.get("env") or {}), name)
            self.assertTrue(holders)


# ================================================================ cutover marker / guard (R2)
MARKER_CMD = "/usr/bin/python3 code/scripts/data_repo_cutover.py marker --root state"
GUARD_CMD = "/usr/bin/python3 code/scripts/data_repo_cutover.py guard --reference engine-ref --data state"
REF_STEP = "Engine state reference (cutover guard, read only)"


def state_checkout_index(steps):
    """Index of the job's Ops engine-state checkout (path state), else None."""
    for i, st in enumerate(steps):
        w = st.get("with") or {}
        if "actions/checkout@" in str(st.get("uses") or "") and w.get("path") == "state":
            return i
    return None


def raw_step_if_lines(text, job, name):
    """Step-level `if:` lines in the raw YAML of `job`'s step `name`.

    yaml.safe_load keeps the last key when a second `if:` is inserted. The cutover
    mismatch-if mutant does that when `id:` precedes `if:` (gate marker, tick guard),
    so the parsed step's `if` is not enough: the raw step must have exactly the same
    `if:` lines as the state checkout it follows.
    """
    lines = text.splitlines()
    start = next(i for i, l in enumerate(lines) if l == f"  {job}:")
    end = next((j for j in range(start + 1, len(lines)) if re.match(r"^  [A-Za-z][A-Za-z0-9_-]*:\s*$", lines[j])),
               len(lines))
    block = lines[start:end]
    idxs = [i for i, l in enumerate(block) if l.startswith("      - name:")]
    want = f"      - name: {name}"
    hits = [block[i:idxs[n + 1] if n + 1 < len(idxs) else len(block)]
            for n, i in enumerate(idxs) if block[i] == want]
    if len(hits) != 1:
        raise AssertionError((job, name, len(hits)))
    return [l.strip() for l in hits[0] if l.startswith("        if:")]


class CutoverGuard(unittest.TestCase):
    """Engine's cutover marker (every job) and guard (tick) follow each Ops engine-state checkout (R2)."""

    def test_every_ops_state_checkout_is_followed_by_the_marker_or_guard(self):
        seen = set()
        for name, job in LANES_DOC["jobs"].items():
            steps = job.get("steps") or []
            i = state_checkout_index(steps)
            if i is None:
                continue
            seen.add(name)
            checkout = steps[i]
            self.assertEqual(checkout["with"]["repository"], "${{ env.DATA_REPO }}", name)
            self.assertEqual(checkout["with"]["ref"], "engine-state", name)
            if name == "tick":  # the guard needs Engine's own engine-state beside it (read only)
                self.assertEqual(steps[i + 1].get("name"), REF_STEP)
                self.assertEqual(steps[i + 1].get("if"), checkout.get("if"))
                chk = steps[i + 2]
            else:
                chk = steps[i + 1]  # the very next step: no notes checkout, setup or engine script reads state first
            self.assertEqual(chk.get("if"), checkout.get("if"), (name, chk.get("name")))
            run = chk.get("run") or ""
            self.assertIn(GUARD_CMD if name == "tick" else MARKER_CMD, run, (name, chk.get("name")))
            self.assertIn('>>"$LANES_LOG/cutover.log" 2>&1 || rc=$?', run, name)
            self.assertIn('exit "$rc"', run, name)  # a non-zero exit fails the job
            self.assertNotIn("|| true", run, name)
            self.assertNotIn("::notice", run, name)
            for bad in ("continue-on-error", "shell"):
                self.assertNotIn(bad, chk, name)
        self.assertEqual(seen, {"tick", "gate", "plan", "publish", "act", "fix", "build-scan", "build", "watch"})

    def test_the_marker_and_guard_raw_if_matches_the_state_checkout(self):
        # pins the raw `if:` so a second `if: always()` above `id:` (hidden by yaml.safe_load) is red
        for name, job in LANES_DOC["jobs"].items():
            steps = job.get("steps") or []
            i = state_checkout_index(steps)
            if i is None:
                continue
            checkout = steps[i]
            targets = (steps[i + 1], steps[i + 2]) if name == "tick" else (steps[i + 1],)
            want = raw_step_if_lines(LANES_TEXT, name, checkout["name"])
            for st in targets:
                got = raw_step_if_lines(LANES_TEXT, name, st["name"])
                self.assertEqual(got, want, (name, st.get("name"), got, want))
                self.assertEqual(len(got), 0 if checkout.get("if") is None else 1, (name, st.get("name"), got))

    def test_the_tick_reference_checkout_is_engines_engine_state_read_only(self):
        steps = LANES_DOC["jobs"]["tick"]["steps"]
        ref = steps[state_checkout_index(steps) + 1]
        w = ref["with"]
        self.assertEqual((w["repository"], w["ref"], w["path"], w["fetch-depth"], w["persist-credentials"]),
                         (ENGINE, "engine-state", "engine-ref", 1000, False))
        self.assertEqual(w["token"], "${{ secrets.MYTHOS_ENGINE_READ_TOKEN }}")  # never the data token

    def test_engines_code_is_checked_out_before_the_marker_in_every_job(self):
        for name, job in LANES_DOC["jobs"].items():
            steps = job.get("steps") or []
            i = state_checkout_index(steps)
            if i is not None:
                code = [k for k, s in enumerate(steps) if (s.get("with") or {}).get("path") == "code"]
                self.assertTrue(code and code[0] < i, name)  # Engine code at ENGINE_SHA (R5), before the marker

    def run_step(self, job, key, rc):
        """The step's own script against a fake data_repo_cutover.py that prints a detail line and exits rc."""
        box = Box()
        try:
            with open(os.path.join(box.root, "code", "scripts", "data_repo_cutover.py"), "w") as f:
                f.write("import sys\nprint('DETAIL ' + ' '.join(sys.argv[1:]))\n"
                        f"sys.stderr.write('STDERR-DETAIL\\n')\nsys.exit({rc})\n")
            script = step(LANES_DOC, job, key)["run"].replace("/usr/bin/python3", sys.executable)
            r = box.bash(script, flags=("-eo", "pipefail"))
            return r, box.logs_text()
        finally:
            box.close()

    def test_marker_and_guard_fail_the_job_with_the_exit_code_and_keep_detail_private(self):
        for job, key, title in (("tick", "Cutover guard", "Cutover guard"), ("gate", "Cutover marker", "Cutover marker"),
                                ("plan", "Cutover marker", "Cutover marker"), ("publish", "Cutover marker", "Cutover marker"),
                                ("act", "Cutover marker", "Cutover marker"), ("fix", "Cutover marker", "Cutover marker")):
            for rc in (4, 1, 2):
                r, log = self.run_step(job, key, rc)
                self.assertEqual(r.returncode, rc, (job, rc, r.stdout, r.stderr))
                self.assertIn(f"::error title={title}::", r.stdout)
                self.assertNotIn("DETAIL", r.stdout + r.stderr, job)
                self.assertIn("DETAIL", log, job)  # kept, in the private log
            ok, log = self.run_step(job, key, 0)
            self.assertEqual((ok.returncode, ok.stdout, ok.stderr), (0, "", ""), job)

    def test_marker_and_guard_call_engines_script_with_the_exact_args(self):
        _, log = self.run_step("gate", "Cutover marker", 0)
        self.assertIn("DETAIL marker --root state\n", log)
        _, log = self.run_step("tick", "Cutover guard", 0)
        self.assertIn("DETAIL guard --reference engine-ref --data state\n", log)


# ================================================================ static: lanes wiring (H1-H5)
class Wiring(unittest.TestCase):
    jobs = LANES_DOC["jobs"]

    def test_in_flight_check_reads_this_workflow(self):
        run = step(LANES_DOC, "tick", "busy")["run"]
        m = re.search(r"\bwf=(\S+)", run)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), os.path.basename(LANES))
        self.assertTrue(os.path.isfile(os.path.join(WF, m.group(1))))
        self.assertIn("actions/workflows/$wf/runs", run)
        for stage in ("gate", "plan", "fix"):
            self.assertIn(stage, self.jobs)
            self.assertNotIn("name", self.jobs[stage])  # the API job name is the id the check greps
            self.assertIn(f"grep -x {stage} >/dev/null", run)
        self.assertNotIn("persist-tick", run)

    def test_pack_and_persist_share_one_delta_dir_per_job(self):
        names = set()
        for job in STATE_JOBS:
            d = self.jobs[job]["env"]["DELTA_NAME"]
            self.assertEqual(d, f"{job}-delta")
            names.add(d)
            pack = step(LANES_DOC, job, "pack")["run"]
            self.assertIn('--out "$RUNNER_TEMP/$DELTA_NAME"', pack)
            self.assertIn('"$RUNNER_TEMP/$DELTA_NAME/manifest.json"', pack)
            persist = step(LANES_DOC, job, "persist")["run"]
            self.assertIn('delta="$RUNNER_TEMP/$DELTA_NAME"', persist)
            self.assertIn('--delta "$delta"', persist)
            self.assertEqual(step(LANES_DOC, job, "persist")["env"]["PRODUCER"], job)
            self.assertIn(f"--producer {job} ", pack)
        self.assertEqual(len(names), 6)  # + build, watch
        self.assertNotRegex(LANES_TEXT, r"RUNNER_TEMP/(tick-|plan-|fix-|gate-)?delta\b")

    def test_stages_start_only_on_a_positive_not_busy_after_a_good_tick(self):
        for job in ("gate", "plan", "fix"):
            c = cond(self.jobs[job])
            self.assertIn(f"needs.tick.outputs.{job}_busy == 'false'", c, job)
            self.assertNotIn("_busy != 'true'", c, job)
        for job in ("gate", "plan"):
            self.assertIn("needs.tick.result == 'success'", cond(self.jobs[job]), job)
        self.assertEqual(self.jobs["tick"]["outputs"]["fix_busy"], "${{ steps.busy.outputs.fix }}")

    def test_every_persist_step_sets_the_data_root_and_the_run_attempt(self):
        for job in STATE_JOBS:
            env = step(LANES_DOC, job, "persist")["env"]
            self.assertEqual(env.get("MYTHOS_DATA_ROOT"), "${{ github.workspace }}/state", job)
            self.assertTrue(env["RUN_URL"].endswith("/actions/runs/${{ github.run_id }}/attempts/${{ github.run_attempt }}"), job)
            self.assertIn('msg="engine: $PRODUCER state ($RUN_URL)"', step(LANES_DOC, job, "persist")["run"])

    def test_persist_is_one_text_with_engines_retry_loop(self):
        texts = {without_abs_tools(without_clean(between(step(LANES_DOC, j, "persist")["run"], "# PERSIST-BEGIN", "# PERSIST-END")))
                 for j in STATE_JOBS}
        self.assertEqual(len(texts), 1)  # fix4 split: apart from CLEANTOOLS (env -i in older jobs, xclean in build/watch); fix6: and /usr/bin/ on the new copies' bare tools
        t = texts.pop()
        self.assertIn("for try in 1 2 3 4 5; do", t)
        # after both resets (S7): one sync_state (fetch, reset, clean) used for the first fetch and every re-fetch
        self.assertEqual(t.count("pgit clean -ffdxq"), 1)
        self.assertEqual(t.count("if ! sync_state >>\"$log\" 2>&1; then"), 2)
        self.assertNotIn("git -C state clean", t)
        self.assertIn('sleep "$(( try * 3 + RANDOM % 5 ))"', t)
        self.assertIn("MYTHOS_DATA_ROOT", str(step(LANES_DOC, "gate", "persist")["env"]))
        self.assertNotRegex(t, r"engine_state\.py apply [^\n]*--root")  # Engine's apply has no --root
        # S17: git log is captured (a failure is an explicit error), then matched off the text
        self.assertIn('if ! subjects=$(pgit log -n 50 --format=%s FETCH_HEAD 2>>"$log"); then', t)
        self.assertIn("::error title=Persist::cannot read landed-push subjects from $STATE_BRANCH; the push may have "
                      'landed: check $STATE_BRANCH for \\"$msg\\" before re-running', t)
        self.assertNotRegex(t, r"git (-C state )?log[^\n]*\|\s*grep")

    def test_publish_and_chain_wait_for_pushed_state(self):
        self.assertIn("needs.gate.outputs.pushed == 'true'", cond(self.jobs["publish"]))
        c = cond(self.jobs["chain"])
        for j in ("gate", "plan", "fix"):
            self.assertIn(f"needs.{j}.outputs.changed == 'true' && needs.{j}.outputs.pushed == 'true'", c)
            self.assertEqual(self.jobs[j]["outputs"]["pushed"], "${{ steps.persist.outputs.pushed }}")

    def test_chain_and_fix_behind_engine_switches(self):
        self.assertIn("needs.admit.outputs.chain == 'on'", cond(self.jobs["chain"]))
        self.assertIn("needs.admit.outputs.fix == 'on'", cond(self.jobs["fix"]))
        self.assertEqual(step(LANES_DOC, "tick", "fix")["env"]["FIX_ON"], "${{ needs.admit.outputs.fix }}")
        q = step(LANES_DOC, "chain", "Queue the next engine run")["run"]
        m = re.search(r"gh workflow run (\S+) ", q)
        self.assertEqual(m.group(1), os.path.basename(LANES))
        self.assertIn("-f chained=true", q)
        self.assertIn("chained", on_of(LANES_DOC)["workflow_dispatch"]["inputs"])
        self.assertEqual(self.jobs["admit"]["outputs"]["chain"], "${{ steps.gate.outputs.chain }}")
        self.assertEqual(self.jobs["admit"]["outputs"]["fix"], "${{ steps.gate.outputs.fix }}")

    def test_ci_runs_this_file(self):
        ci = yaml.safe_load(open(CI, encoding="utf-8"))
        runs = [st.get("run") or "" for st in ci["jobs"]["lint"]["steps"]]
        self.assertTrue(any("python3 .github/scripts/test_engine_lanes_workflow.py" in r for r in runs))
        for st in ci["jobs"]["lint"]["steps"]:
            if "test_engine_lanes_workflow" in str(st.get("run")):
                self.assertNotIn("continue-on-error", st)
                self.assertNotIn("if", st)  # an `if:` could switch the guard off (silent skip)
                self.assertNotIn("||", st["run"])

    def test_missing_pyyaml_fails_not_skips(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "yaml.py"), "w") as f:
                f.write("raise ImportError('no yaml here')\n")
            r = subprocess.run([sys.executable, os.path.abspath(__file__)], env=dict(os.environ, PYTHONPATH=d),
                               capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("PyYAML is required", r.stderr)


# ================================================================ static: public logs (F2)
INVOKE = re.compile(r'(?:"\$PY"|\$PY|/usr/bin/python3|python3)\s+(?:-u\s+)?(?:code/scripts/\S+\.py|scripts/tests/\S+\.py)')


class PublicLogs(unittest.TestCase):
    def test_every_engine_script_call_writes_to_the_private_log(self):
        for doc in (LANES_DOC, KEYLESS_DOC):
            for name, _, st in all_steps(doc):
                run = st.get("run") or ""
                for line in logical_lines(run):
                    if INVOKE.search(line):
                        ok = re.search(r'>>?"\$LANES_LOG/[a-z0-9-]+\.log"', line) or (
                            re.search(r'>>?"\$log"', line) and re.search(r'(?m)^\s*log="\$LANES_LOG/[a-z0-9-]+\.log"$', run))
                        self.assertTrue(ok, (name, st.get("name"), line))
                if st.get("working-directory") == "code/scripts" and st.get("name") not in LOGIN_STEPS:
                    self.assertIn(') >>"$LANES_LOG/', run, (name, st.get("name")))
                    self.assertRegex(run, r'"\$PY" - (2>>"\$LANES_LOG/\S+" )?<<')
                for bad in ("tee /dev/stderr", "printf '%s\\n' \"$out\"", "cat state", "cat \"$LANES_LOG", "set -x"):
                    self.assertNotIn(bad, run, (name, st.get("name")))

    def test_each_job_saves_its_log_privately_with_one_text(self):
        texts = set()
        for doc, jobs in ((LANES_DOC, LOG_JOBS), (KEYLESS_DOC, ("tests",))):
            for job in jobs:
                steps = doc["jobs"][job]["steps"]
                ids = [s.get("id") for s in steps]
                self.assertIn("privlog", ids, job)
                pl = steps[ids.index("privlog")]
                self.assertEqual(pl["if"], "always()")
                self.assertEqual(steps[-1]["name"], "Public result (pass/fail only)", job)
                self.assertEqual(ids.index("privlog"), len(steps) - 2, job)
                texts.add(between(pl["run"], "# PRIVLOG-BEGIN", "# PRIVLOG-END"))
                first = steps[0]["run"]
                self.assertIn('echo "LANES_LOG=$RUNNER_TEMP/lanes-log" >> "$GITHUB_ENV"', first)
        self.assertEqual(len(texts), 1)
        self.assertIn("Public logs print only pass or fail", LANES_TEXT)

    def test_no_public_artifacts_and_each_job_prints_pass_or_fail(self):
        for text in (LANES_TEXT, KEYLESS_TEXT):
            self.assertNotIn("upload-artifact", text)
            self.assertNotIn("download-artifact", text)
            self.assertNotIn("continue-on-error", text)
        for name in ("tick", "gate", "plan", "publish", "act", "fix", "chain"):
            names = [st.get("name") for st in LANES_DOC["jobs"][name]["steps"]]
            self.assertIn("Public result (pass/fail only)", names, name)


# ================================================================ keyless static
class KeylessStatic(unittest.TestCase):
    def test_triggers_and_guards(self):
        self.assertEqual(set(on_of(KEYLESS_DOC)), {"schedule", "workflow_dispatch"})
        self.assertEqual(KEYLESS_DOC["permissions"], {})
        tests = KEYLESS_DOC["jobs"]["tests"]
        self.assertEqual(tests["environment"], "lanes")
        c = cond(tests)
        self.assertIn("needs.admit.outputs.enabled == 'true'", c)
        self.assertIn("github.ref == 'refs/heads/main'", c)

    def test_engine_checkout_read_only_and_no_model_secrets(self):
        tests = KEYLESS_DOC["jobs"]["tests"]
        checkout = next(st for st in tests["steps"] if "actions/checkout@" in str(st.get("uses")))
        self.assertEqual(checkout["with"]["repository"], ENGINE)
        self.assertEqual(checkout["with"]["token"], "${{ secrets.MYTHOS_ENGINE_READ_TOKEN }}")
        self.assertIs(checkout["with"]["persist-credentials"], False)
        for s in ("CLAUDE_CODE_OAUTH_TOKEN", "CODEX_AUTH_JSON", "MYTHOS_WRITE_TOKEN", "MYTHOS_CONTROL_READ_TOKEN"):
            self.assertNotIn(s, KEYLESS_TEXT)
        names = [st.get("name") for st in tests["steps"]]
        self.assertLess(names.index("Secrets present (fail loud, never skip)"),
                        names.index("Check out private Engine at ENGINE_SHA (read-only token)"))

    def test_suite_failure_is_never_swallowed(self):
        st = step(KEYLESS_DOC, "tests", "Run the engine test suite")
        self.assertNotIn("continue-on-error", st)
        self.assertNotIn("|| true", st["run"])
        self.assertIn('exit "$rc"', st["run"])


# ================================================================ behaviour: admit (H6, H4, S2, S3)
class AdmitBehaviour(Sandboxed):
    BASE = {"REPO": WRITER, "REF": "refs/heads/main", "EVENT": "schedule", "MODE": "", "PR": "", "CHAINED": "",
            "CONTROL": "ctl-token", "DATA_REPO_VAR": OPS, "DATA_TOKEN": "data-SENTINEL-7"}

    def admit(self, vars_=None, gh_rc=0, **kw):
        env = dict(self.BASE)
        env.update(kw)
        pairs = list(vars_.items()) if isinstance(vars_, dict) else list(vars_ or ())
        env.update({"FAKE_GH_VARS_JSON": json.dumps(pairs), "FAKE_GH_VARS_RC": str(gh_rc)})
        st = step(LANES_DOC, "admit", "gate")
        open(self.box.out, "w").close()
        r = self.box.run_step(st, {k: v for k, v in env.items()})
        return r, self.box.outputs()

    LIVE = {"MYTHOS_LANES_HOST": "writer", "MYTHOS_ENGINE_SCHEDULE": "on"}

    def test_rejects_other_repo_ref_event(self):
        for kw in ({"REPO": "someone/fork"}, {"REF": "refs/heads/feature"}, {"REF": "refs/pull/1/merge"},
                   {"EVENT": "pull_request"}, {"EVENT": "pull_request_target"}, {"EVENT": "push"}):
            r, out = self.admit(self.LIVE, **kw)
            self.assertEqual(r.returncode, 1, kw)
            self.assertNotIn("enabled", out, kw)

    def test_missing_control_token_fails_loud(self):
        r, out = self.admit(self.LIVE, CONTROL="")
        self.assertEqual(r.returncode, 1)
        self.assertIn("::error title=Lanes admit::MYTHOS_CONTROL_READ_TOKEN", r.stdout)
        self.assertNotIn("enabled", out)

    def test_failed_variable_read_fails_loud(self):
        r, out = self.admit(self.LIVE, gh_rc=1)
        self.assertEqual(r.returncode, 1)
        self.assertIn("::error title=Lanes admit::cannot read", r.stdout)
        self.assertNotIn("ctl-token", r.stdout + r.stderr)
        self.assertNotIn("enabled", out)

    def test_host_not_writer_is_a_green_no_op(self):
        for v in ({"MYTHOS_LANES_HOST": "engine", "MYTHOS_ENGINE_SCHEDULE": "on"}, {"MYTHOS_ENGINE_SCHEDULE": "on"}):
            r, out = self.admit(v)
            self.assertEqual(r.returncode, 0, v)
            self.assertNotIn("enabled", out)
            self.assertIn("not writer", r.stdout)

    def test_writer_without_data_repo_var_fails(self):
        r, out = self.admit(self.LIVE, DATA_REPO_VAR="")
        self.assertEqual(r.returncode, 1)
        self.assertIn("MYTHOS_DATA_REPO", r.stdout)
        self.assertNotIn("enabled", out)

    def test_schedule_needs_schedule_on(self):
        r, out = self.admit({"MYTHOS_LANES_HOST": "writer", "MYTHOS_ENGINE_SCHEDULE": "off"})
        self.assertEqual(r.returncode, 0)
        self.assertNotIn("enabled", out)
        r, out = self.admit({"MYTHOS_LANES_HOST": "writer"})
        self.assertNotIn("enabled", out)
        r, out = self.admit(self.LIVE)
        self.assertEqual(r.returncode, 0)
        self.assertEqual((out.get("enabled"), out.get("mode")), ("true", "pass"))

    def test_manual_runs_default_dry_run_and_skip_the_schedule_switch(self):
        r, out = self.admit({"MYTHOS_LANES_HOST": "writer"}, EVENT="workflow_dispatch")
        self.assertEqual((r.returncode, out.get("enabled"), out.get("mode")), (0, "true", "dry-run"))
        r, out = self.admit({"MYTHOS_LANES_HOST": "writer"}, EVENT="workflow_dispatch", MODE="selftest", PR="1958")
        self.assertEqual((out.get("mode"), out.get("pr")), ("selftest", "1958"))

    def test_bad_mode_or_pr_rejected(self):
        for kw in ({"MODE": "rm -rf"}, {"PR": "0"}, {"PR": "12a"}, {"PR": "12345678"}, {"PR": "1;id"}):
            r, out = self.admit({"MYTHOS_LANES_HOST": "writer"}, EVENT="workflow_dispatch", **kw)
            self.assertEqual(r.returncode, 1, kw)
            self.assertNotIn("enabled", out, kw)

    def test_chained_run_needs_chain_and_schedule_on(self):
        base = {"MYTHOS_LANES_HOST": "writer"}
        cases = (({"MYTHOS_ENGINE_SCHEDULE": "on"}, None), ({"MYTHOS_ENGINE_CHAIN": "on"}, None),
                 ({"MYTHOS_ENGINE_SCHEDULE": "on", "MYTHOS_ENGINE_CHAIN": "on"}, "true"))
        for extra, want in cases:
            r, out = self.admit(dict(base, **extra), EVENT="workflow_dispatch", MODE="pass", CHAINED="true")
            self.assertEqual(r.returncode, 0, extra)
            self.assertEqual(out.get("enabled"), want, extra)

    def test_chain_and_fix_switches_exact_on_default_off(self):
        r, out = self.admit(self.LIVE)
        self.assertEqual((out.get("chain"), out.get("fix")), ("off", "off"))
        r, out = self.admit(dict(self.LIVE, MYTHOS_ENGINE_CHAIN="ON", MYTHOS_ENGINE_FIX="yes"))
        self.assertEqual((out.get("chain"), out.get("fix")), ("off", "off"))
        r, out = self.admit(dict(self.LIVE, MYTHOS_ENGINE_CHAIN="on", MYTHOS_ENGINE_FIX="on"))
        self.assertEqual((out.get("chain"), out.get("fix")), ("on", "on"))

    def test_keyless_admit_rejects_other_repo_ref_event(self):
        st = step(KEYLESS_DOC, "admit", "gate")
        for kw, rc in (({}, 0), ({"REPO": "x/y"}, 1), ({"REF": "refs/heads/dev"}, 1), ({"EVENT": "pull_request"}, 1)):
            env = {"REPO": WRITER, "REF": "refs/heads/main", "EVENT": "schedule"}
            env.update(kw)
            open(self.box.out, "w").close()
            r = self.box.run_step(st, env)
            self.assertEqual(r.returncode, rc, kw)
            self.assertEqual(self.box.outputs().get("enabled"), "true" if rc == 0 else None, kw)


# ================================================================ behaviour: in-flight check (H1)
class BusyBehaviour(Sandboxed):
    def busy(self, **fake):
        st = step(LANES_DOC, "tick", "busy")
        env = {"REPO": WRITER, "RUN_ID": "100", "GH_TOKEN": "x", "MODE": "pass"}
        env.update(fake)
        open(self.box.out, "w").close()
        return self.box.run_step(st, env), self.box.outputs()

    def test_idle_means_nothing_busy(self):
        r, out = self.busy()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((out["gate"], out["plan"], out["fix"]), ("false", "false", "false"))
        self.assertIn("actions/workflows/mythos-engine-lanes.yml/runs", open(self.box.ghlog).read())

    def test_a_live_gate_elsewhere_holds_only_the_gate(self):
        r, out = self.busy(FAKE_GH_RUNS="77\n", FAKE_GH_JOBS="tick\ngate\n")
        self.assertEqual(r.returncode, 0)
        self.assertEqual((out["gate"], out["plan"], out["fix"]), ("true", "false", "false"))
        r, out = self.busy(FAKE_GH_RUNS="77\n", FAKE_GH_JOBS="plan\nfix\n")
        self.assertEqual((out["gate"], out["plan"], out["fix"]), ("false", "true", "true"))

    def test_unreadable_runs_fail_loud_never_busy(self):
        for fake in ({"FAKE_GH_NONE_RC": "1"}, {"FAKE_GH_RUNS": "77\n", "FAKE_GH_JOBS_RC": "1"}):
            r, out = self.busy(**fake)
            self.assertNotEqual(r.returncode, 0, fake)
            self.assertIn("::error title=In-flight check::", r.stdout)
            # red AND closed: all three stages read as busy even if a job condition forgets tick success (H8)
            self.assertEqual((out.get("gate"), out.get("plan"), out.get("fix")), ("true", "true", "true"), fake)


# ---------------------------------------------------------------- a small evaluator for the jobs' `if:` text
_TOK = re.compile(r"\s*(?:(\'(?:[^']|'')*\')|(==|!=|&&|\|\||!|\(|\))|([A-Za-z_][A-Za-z0-9_.\-]*)(\(\))?)")


def gh_if(expr, ctx, failed=False, cancelled=False):
    """Evaluate a GitHub `if:` (the subset these workflows use) against ctx (dotted name -> string). A missing name is
    '' as on GitHub; == and != compare strings case-insensitively; && and || return an operand. failed: an earlier
    step of the job failed (success() is false, failure() is true). cancelled: the run was cancelled (cancelled() is
    true, success() and failure() are false; always() stays true: that is why a write job must not use it)."""
    toks, pos, expr = [], 0, expr.strip()
    while pos < len(expr):
        m = _TOK.match(expr, pos)
        if not m or m.end() == pos:
            raise AssertionError(f"cannot parse {expr[pos:]!r}")
        pos = m.end()
        if m.group(1) is not None:
            toks.append(("s", m.group(1)[1:-1].replace("''", "'")))
        elif m.group(2):
            toks.append(("op", m.group(2)))
        elif m.group(4):
            fn = m.group(3)
            if fn not in ("always", "cancelled", "success", "failure"):
                raise AssertionError(f"unknown function {fn}")
            toks.append(("s", {"always": True, "cancelled": cancelled, "success": not failed and not cancelled,
                               "failure": failed and not cancelled}[fn]))
        else:
            name = m.group(3)
            if name in ("true", "false"):
                toks.append(("s", name == "true"))
            else:
                toks.append(("s", ctx.get(name, "")))
    i = 0

    def peek():
        return toks[i] if i < len(toks) else (None, None)

    def take():
        nonlocal i
        i += 1
        return toks[i - 1]

    def primary():
        k, v = take()
        if (k, v) == ("op", "("):
            r = orx()
            assert take() == ("op", ")")
            return r
        if (k, v) == ("op", "!"):
            return not primary()
        assert k == "s", (k, v)
        return v

    def cmp():
        a = primary()
        while peek() in (("op", "=="), ("op", "!=")):
            op = take()[1]
            b = primary()
            eq = str(a).lower() == str(b).lower() if not isinstance(a, bool) and not isinstance(b, bool) else a == b
            a = eq if op == "==" else not eq
        return a

    def andx():
        a = cmp()
        while peek() == ("op", "&&"):
            take()
            b = cmp()
            a = b if a else a
        return a

    def orx():
        a = andx()
        while peek() == ("op", "||"):
            take()
            b = andx()
            a = a if a else b
        return a

    r = orx()
    assert i == len(toks), toks[i:]
    return bool(r)


_STATUS_FN = re.compile(r"\b(?:always|success|failure|cancelled)\s*\(\s*\)")


def job_runs(expr, ctx, needs_ok=True, cancelled=False):
    """Whether a job runs. As on GitHub, a job `if:` with no status function gets an implicit success(): it is
    skipped when a job it needs failed."""
    if not _STATUS_FN.search(expr):
        expr = f"success() && ({expr})"
    return gh_if(expr, ctx, failed=not needs_ok, cancelled=cancelled)


def step_runs(st, ctx, failed=False, cancelled=False):
    """Whether a step runs. As on GitHub, an `if:` with no status function gets an implicit success(): after an
    earlier failure in the job it is skipped."""
    expr = str(st.get("if") or "true")
    if not _STATUS_FN.search(expr):
        expr = f"success() && ({expr})"
    return gh_if(expr, ctx, failed, cancelled)


class StageConditions(Sandboxed):
    """H9: in every manual mode the tick's outputs must open the gate job; plan and fix only in pass mode; a busy read
    error closes every stage. The tick's own step conditions and the busy step's real script decide the outputs."""

    def tick_outputs(self, mode, failed_before_busy=False, **fake):
        """failed_before_busy: an earlier tick step failed (Gate App key, publish, scan) before the busy step."""
        b = self.box
        sctx = {"steps.mode.outputs.mode": mode}
        tick = LANES_DOC["jobs"]["tick"]
        if gh_if(str(step(LANES_DOC, "tick", "ready")["if"]), sctx):
            sctx["steps.ready.outputs.ok"] = "true"
        for sid, key in (("scan", "work"), ("plan", "plan"), ("fix", "fix")):
            if gh_if(str(step(LANES_DOC, "tick", sid)["if"]), sctx):
                sctx[f"steps.{sid}.outputs.{key}"] = "true"  # there is work of each kind
        tick_ok = not failed_before_busy
        st = step(LANES_DOC, "tick", "busy")
        if step_runs(st, sctx, failed_before_busy):
            open(b.out, "w").close()
            env = {"REPO": WRITER, "RUN_ID": "100", "GH_TOKEN": "x", "MODE": mode}
            env.update(fake)
            r = b.run_step(st, env)
            tick_ok = tick_ok and r.returncode == 0
            for k, v in b.outputs().items():
                sctx[f"steps.busy.outputs.{k}"] = v
        outs = {}
        for k, v in tick["outputs"].items():
            m = re.fullmatch(r"\$\{\{\s*(steps\.[\w.\-]+)\s*\}\}", str(v))
            self.assertIsNotNone(m, (k, v))
            outs[k] = sctx.get(m.group(1), "")
        return outs, tick_ok

    def runs(self, job, outs, tick_ok=True):
        ctx = {"needs.admit.result": "success", "needs.admit.outputs.enabled": "true", "needs.admit.outputs.fix": "on",
               "github.ref": "refs/heads/main", "needs.tick.result": "success" if tick_ok else "failure"}
        ctx.update({f"needs.tick.outputs.{k}": v for k, v in outs.items()})
        return job_runs(str(LANES_DOC["jobs"][job]["if"]), ctx, needs_ok=tick_ok)

    def test_gate_runs_in_every_mode_plan_and_fix_only_in_pass(self):
        want = {"pass": (True, True, True), "dry-run": (True, False, False), "selftest": (True, False, False)}
        for mode, exp in want.items():
            outs, ok = self.tick_outputs(mode)
            self.assertTrue(ok, mode)
            got = tuple(self.runs(j, outs, ok) for j in ("gate", "plan", "fix"))
            self.assertEqual(got, exp, (mode, outs))

    def test_manual_modes_read_nothing(self):
        for mode in ("dry-run", "selftest"):
            open(self.box.ghlog, "w").close()
            outs, ok = self.tick_outputs(mode, FAKE_GH_NONE_RC="1")  # a read would fail: none is made
            self.assertTrue(ok, mode)
            self.assertEqual((outs["gate_busy"], outs["plan_busy"], outs["fix_busy"]), ("false",) * 3, mode)
            self.assertEqual(open(self.box.ghlog).read(), "", mode)

    def test_pass_mode_stays_fail_closed(self):
        for fake in ({"FAKE_GH_NONE_RC": "1"}, {"FAKE_GH_RUNS": "77\n", "FAKE_GH_JOBS_RC": "1"}):
            outs, ok = self.tick_outputs("pass", **fake)
            self.assertFalse(ok, fake)
            self.assertEqual([self.runs(j, outs, ok) for j in ("gate", "plan", "fix")], [False] * 3, fake)
        outs, ok = self.tick_outputs("pass", FAKE_GH_RUNS="77\n", FAKE_GH_JOBS="gate\nfix\n")
        self.assertEqual([self.runs(j, outs, ok) for j in ("gate", "plan", "fix")], [False, True, False])
        # no busy output at all (the check skipped or lost) never opens a stage in pass mode
        outs, ok = self.tick_outputs("pass")
        for j in ("gate", "plan", "fix"):
            self.assertFalse(self.runs(j, dict(outs, **{f"{j}_busy": ""}), ok), j)

    def test_off_and_a_failed_tick_open_nothing(self):
        outs, ok = self.tick_outputs("off")
        self.assertEqual([self.runs(j, outs, ok) for j in ("gate", "plan", "fix")], [False] * 3)
        for mode in ("pass", "dry-run", "selftest"):
            outs, _ = self.tick_outputs(mode)
            self.assertFalse(self.runs("gate", outs, False), mode)
            self.assertFalse(self.runs("plan", outs, False), mode)

    def test_a_tick_that_fails_before_the_busy_step_keeps_fix_closed(self):
        # HARD-I: the header's claim. fix's own `if:` has !cancelled() and no tick-success term, so this holds only because
        # the busy step is skipped after an earlier failure (fix_busy stays empty). A status function on it would
        # run it anyway, write all false and open fix after a red tick.
        busy_if = str(step(LANES_DOC, "tick", "busy")["if"])
        self.assertNotRegex(busy_if, _STATUS_FN, "the busy step must keep the implicit success()")
        self.assertIsNone(step(LANES_DOC, "tick", "busy").get("continue-on-error"))
        open(self.box.ghlog, "w").close()
        outs, ok = self.tick_outputs("pass", failed_before_busy=True, FAKE_GH_RUNS="", FAKE_GH_JOBS="")
        self.assertFalse(ok)
        self.assertEqual((outs["gate_busy"], outs["plan_busy"], outs["fix_busy"]), ("", "", ""), outs)
        self.assertEqual(open(self.box.ghlog).read(), "")
        self.assertEqual([self.runs(j, outs, ok) for j in ("gate", "plan", "fix")], [False] * 3)
        # the same tick without the earlier failure does open fix (the case above is not vacuous)
        outs, ok = self.tick_outputs("pass", FAKE_GH_RUNS="", FAKE_GH_JOBS="")
        self.assertTrue(ok)
        self.assertTrue(self.runs("fix", outs, ok))

    def test_a_tick_that_fails_after_the_busy_step_still_lets_fix_run(self):
        # Intended (Probe S20): fix's `if:` has no needs.tick.result term, on purpose. Engine's fix ran after a red
        # tick; this workflow keeps fix closed only when the tick fails before the in-flight check (no positive
        # not-busy, test above). A tick that fails after it (WAKE, pack or its own persist) still lets fix run: fix
        # reads the newest persisted engine-state itself, and a long or failed tick must not block fixes.
        self.assertNotIn("needs.tick.result", cond(LANES_DOC["jobs"]["fix"]))
        # S24 (Probe): both directions. runs() applies GitHub's implicit success() on a job `if:` without a status
        # function, so dropping fix's !cancelled() (fix would then skip after a red tick) fails the assertTrue below.
        outs, ok = self.tick_outputs("pass", FAKE_GH_RUNS="", FAKE_GH_JOBS="")
        self.assertTrue(ok)
        self.assertTrue(self.runs("fix", outs, tick_ok=False))  # the tick went red after the check
        self.assertFalse(self.runs("gate", outs, tick_ok=False))
        self.assertFalse(self.runs("plan", outs, tick_ok=False))

    def test_a_not_ready_pass_tick_is_red_and_reads_nothing(self):
        # HARD-J: pass mode with ready != true must end red (never a silent green with every stage closed).
        # S2: and it must not read the API (the busy step needs ready itself, not only the stages).
        st = step(LANES_DOC, "tick", "Not ready fails the tick")
        self.assertIsNone(st.get("continue-on-error"))
        not_ready = {"steps.mode.outputs.mode": "pass", "steps.ready.outputs.ok": "false"}
        self.assertTrue(step_runs(st, not_ready))
        self.assertTrue(step_runs(st, {"steps.mode.outputs.mode": "pass"}))  # ready output missing: still red
        for ctx in ({"steps.mode.outputs.mode": "pass", "steps.ready.outputs.ok": "true"},
                    {"steps.mode.outputs.mode": "dry-run"}, {"steps.mode.outputs.mode": "selftest"},
                    {"steps.mode.outputs.mode": "off"}):
            self.assertFalse(step_runs(st, ctx), ctx)  # never a false red
        r = self.box.run_step(st, {})
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(step_runs(step(LANES_DOC, "tick", "busy"), not_ready), "S2: no API read when not ready")
        self.assertEqual(LANES_DOC["jobs"]["tick"]["outputs"]["ready"], "${{ steps.ready.outputs.ok }}")
        for j in ("gate", "plan", "fix"):
            self.assertFalse(self.runs(j, {"mode": "pass", "ready": "false", "work": "true", "plan": "true",
                                           "fix": "true"}, False), j)

    def test_busy_step_gets_the_mode(self):
        # run_step drops ${{ }} env, so pin it: without MODE the step dies on `set -u` in every mode
        self.assertEqual(step(LANES_DOC, "tick", "busy")["env"]["MODE"], "${{ steps.mode.outputs.mode }}")

    def test_plan_and_fix_need_pass_mode_themselves(self):
        # defence in depth: even if a manual-mode tick reported ready/plan/fix, plan and fix stay closed
        outs, ok = self.tick_outputs("pass")
        for mode in ("dry-run", "selftest", "off"):
            forged = dict(outs, mode=mode)
            self.assertFalse(self.runs("plan", forged, ok), mode)
            self.assertFalse(self.runs("fix", forged, ok), mode)

    def test_evaluator_basics(self):
        c = {"a": "x", "b": ""}
        self.assertTrue(gh_if("a == 'X' && b == ''", c))
        self.assertFalse(gh_if("a != 'x' || !always()", c))
        self.assertTrue(gh_if("!cancelled() && (b == 'y' || a == 'x')", c))
        self.assertFalse(gh_if("missing == 'false'", c))
        # the implicit success() on a job `if:` (S24)
        self.assertTrue(job_runs("a == 'x'", c))
        self.assertFalse(job_runs("a == 'x'", c, needs_ok=False))
        self.assertTrue(job_runs("always() && a == 'x'", c, needs_ok=False))
        self.assertTrue(job_runs("!cancelled() && a == 'x'", c, needs_ok=False))
        # a cancelled run (R3): always() is still true, cancelled() is true, success() and failure() are false
        self.assertTrue(gh_if("always()", c, cancelled=True))
        self.assertFalse(gh_if("!cancelled()", c, cancelled=True))
        self.assertTrue(gh_if("!cancelled()", c))
        self.assertFalse(job_runs("a == 'x'", c, cancelled=True))
        self.assertFalse(gh_if("success() || failure()", c, cancelled=True))
        self.assertFalse(gh_if("failure()", c, failed=True, cancelled=True))



# ================================================================ R3: a failed guard stops every state step; a cancelled run stops writes
LOG_ONLY = ("privlog", "Public result (pass/fail only)")  # the two steps that may follow a failed guard or marker


def step_key(st):
    return st.get("id") or st.get("name")


def written_outputs(st):
    """The output names a step writes to $GITHUB_OUTPUT (assumed 'true' in the simulations: the worst case)."""
    run = st.get("run") or ""
    return set(re.findall(r'echo "(\w+)=', run)) if "GITHUB_OUTPUT" in run else set()


def base_ctx():
    """Everything fine around the job: admitted, a ready pass tick with work of every kind, gate pushed."""
    ctx = {"github.ref": "refs/heads/main", "needs.admit.result": "success", "needs.admit.outputs.enabled": "true",
           "needs.admit.outputs.fix": "on", "needs.tick.result": "success", "needs.gate.result": "success",
           "needs.publish.result": "success", "needs.gate.outputs.changed": "true", "needs.gate.outputs.pushed": "true",
           "steps.mode.outputs.mode": "pass", "steps.ready.outputs.ok": "true"}
    for k in ("mode", "ready", "act", "plan", "fix", "work"):
        ctx[f"needs.tick.outputs.{k}"] = "pass" if k == "mode" else "true"
    for k in ("gate_busy", "plan_busy", "fix_busy"):
        ctx[f"needs.tick.outputs.{k}"] = "false"
    return ctx


def simulate(job, fail_at=None, cancel_after=None):
    """Walk one job's steps with GitHub's rules. Every step that runs succeeds and (worst case) sets each of its
    outputs to 'true'. fail_at: a substring of the step's script; that step fails and later steps see failed.
    cancel_after: same, but the run is cancelled right after that step. Returns the keys of the steps that ran."""
    ctx, failed, cancelled, ran = base_ctx(), False, False, []
    for st in LANES_DOC["jobs"][job]["steps"]:
        key = step_key(st)
        if not step_runs(st, ctx, failed, cancelled):
            if st.get("id"):
                ctx[f"steps.{st['id']}.outcome"] = "skipped"
            continue
        ran.append(key)
        run = st.get("run") or ""
        bad = fail_at is not None and fail_at in run
        if st.get("id"):
            ctx[f"steps.{st['id']}.outcome"] = "failure" if bad else "success"
            if not bad:
                for name in written_outputs(st):
                    # R6 (C1): rc is an exit code; the worst case for the write steps after it is a clean 0
                    ctx.setdefault(f"steps.{st['id']}.outputs.{name}", "0" if name == "rc" else "true")
        failed = failed or bad
        cancelled = cancelled or (cancel_after is not None and cancel_after in run)
    return ran


class GuardStopsState(unittest.TestCase):
    """R3 (Critic must-fix 1, Shield-Codex must-fix 4, Critic S2): a failed cutover guard or marker hard-stops every
    step that reads, packs, persists or posts from the data repo's engine-state. Only the private log and the public
    pass/fail line may still run."""

    JOBS = {"tick": "data_repo_cutover.py guard", "gate": "data_repo_cutover.py marker", "plan": "data_repo_cutover.py marker",
            "fix": "data_repo_cutover.py marker", "publish": "data_repo_cutover.py marker", "act": "data_repo_cutover.py marker"}

    def test_every_job_that_touches_state_has_a_guard_or_marker_step_with_an_id(self):
        for job, needle in self.JOBS.items():
            hits = [s for s in LANES_DOC["jobs"][job]["steps"] if needle in (s.get("run") or "")]
            self.assertEqual(len(hits), 1, job)
            self.assertEqual(hits[0].get("id"), "guard" if job == "tick" else "marker", job)

    def test_after_a_failed_guard_or_marker_only_the_log_and_the_result_run(self):
        for job, needle in self.JOBS.items():
            ran = simulate(job, fail_at=needle)
            self.assertTrue(set(ran) & {"privlog"}, (job, ran))  # the failure is still logged privately
            extra = [k for k in ran[ran.index("guard" if job == "tick" else "marker") + 1:] if k not in LOG_ONLY]
            self.assertEqual(extra, [], (job, "ran after the failed guard/marker", extra))

    def test_the_same_jobs_do_persist_and_post_when_the_guard_passes(self):
        # the simulation is not vacuous: without the failure the state steps run
        want = {"tick": ("WAKE lines (to logs/engine/wake.jsonl + annotations)", "pack", "persist"),
                "gate": ("pass", "pack", "persist"), "plan": ("pass", "pack", "persist"),
                "fix": ("round", "push", "pack", "persist"),
                "publish": ("Publish mythos/final-gate", "WAKE lines (annotations only; the next tick's publish persists its alert record)"),
                "act": ("proof", "Arm auto-merge (gate-green, non-protected Writer PRs; scripts/nogrok_engine_arm.py)")}
        for job, keys in want.items():
            ran = simulate(job)
            for k in keys:
                self.assertIn(k, ran, (job, ran))

    def test_pack_and_persist_each_need_the_guard_or_marker_themselves(self):
        # defence in depth: persist does not rely on pack alone
        for job in ("tick", "gate", "plan", "fix"):
            gate_id = "guard" if job == "tick" else "marker"
            for key in ("pack", "persist"):
                self.assertIn(f"steps.{gate_id}.outcome == 'success'", str(step(LANES_DOC, job, key)["if"]), (job, key))
        for key in ("WAKE lines (to logs/engine/wake.jsonl + annotations)",):
            self.assertIn("steps.guard.outcome == 'success'", str(step(LANES_DOC, "tick", key)["if"]))
        self.assertIn("steps.marker.outcome == 'success'", str(step(LANES_DOC, "fix", "WAKE lines")["if"]))

    def test_the_guard_error_no_longer_claims_nothing_is_written(self):
        run = step(LANES_DOC, "tick", "guard")["run"]
        self.assertNotIn("nothing read or written", run)
        self.assertIn("reads, packs and persists no engine state", run)


class CancelledRun(unittest.TestCase):
    """R3 (Critic must-fix 2): a cancelled run starts no fix round, PROOF post, auto-merge arm or check-run publish."""

    def ctx(self):
        return base_ctx()

    def test_fix_act_and_publish_do_not_use_always(self):
        for job in ("fix", "act", "publish"):
            self.assertNotIn("always()", cond(LANES_DOC["jobs"][job]), job)
            self.assertIn("!cancelled()", cond(LANES_DOC["jobs"][job]), job)

    def test_a_cancelled_run_starts_none_of_them_but_a_red_tick_still_does(self):
        for job in ("fix", "act", "publish"):
            expr = str(LANES_DOC["jobs"][job]["if"])
            for needs_ok in (True, False):
                self.assertFalse(job_runs(expr, self.ctx(), needs_ok, cancelled=True), (job, needs_ok))
            self.assertTrue(job_runs(expr, self.ctx(), needs_ok=False), job)  # the `!cancelled()` reading of always()
            self.assertTrue(job_runs(expr, self.ctx(), needs_ok=True), job)

    def test_gate_plan_and_chain_were_already_cancel_safe(self):
        for job in ("gate", "plan", "chain"):
            self.assertNotIn("always()", cond(LANES_DOC["jobs"][job]), job)
            self.assertIn("!cancelled()", cond(LANES_DOC["jobs"][job]), job)

    def test_a_cancel_inside_a_job_stops_its_write_steps(self):
        writes = {"act": ("proof", "Arm auto-merge (gate-green, non-protected Writer PRs; scripts/nogrok_engine_arm.py)"),
                  "publish": ("Publish mythos/final-gate",),
                  "fix": ("round", "push")}
        cancel_after = {"act": "data_repo_cutover.py marker", "publish": "data_repo_cutover.py marker",
                        "fix": "data_repo_cutover.py marker"}
        for job, steps in writes.items():
            full = simulate(job)
            for k in steps:
                self.assertIn(k, full, (job, k))  # not vacuous
            ran = simulate(job, cancel_after=cancel_after[job])
            for k in steps:
                self.assertNotIn(k, ran, (job, k, "ran after a cancel"))
        # act: a cancel after PROOF started must not arm (the Arm step used always())
        ran = simulate("act", cancel_after="nogrok_engine_proof.py")
        self.assertIn("proof", ran)
        self.assertNotIn("Arm auto-merge (gate-green, non-protected Writer PRs; scripts/nogrok_engine_arm.py)", ran)
        # while a failed PROOF step still lets arming run (the step's own intent)
        ran = simulate("act", fail_at="nogrok_engine_proof.py")
        self.assertIn("Arm auto-merge (gate-green, non-protected Writer PRs; scripts/nogrok_engine_arm.py)", ran)

    def test_state_is_still_saved_after_a_cancel(self):
        # a cancel is not a guard failure: the jobs that persist their own state still do (their steps keep always())
        ran = simulate("gate", cancel_after="nogrok_final_gate.py")
        self.assertIn("persist", ran)


class StaticPins(unittest.TestCase):
    """R3 softs: Critic S1 (the admit DATA_REPO_VAR mapping) and S4 (every job's permissions)."""

    def test_admit_maps_the_writer_variable_for_the_empty_check(self):
        env = step(LANES_DOC, "admit", "gate")["env"]
        self.assertEqual(env["DATA_REPO_VAR"], "${{ vars.MYTHOS_DATA_REPO }}")  # no fallback: unset means red
        self.assertEqual(LANES_DOC["env"]["DATA_REPO"], "${{ vars.MYTHOS_DATA_REPO || 'SkyyPlayz/Mythos-Ops' }}")
        self.assertEqual(LANES_DOC["env"]["MYTHOS_DATA_REPO"], LANES_DOC["env"]["DATA_REPO"])

    def test_admit_maps_its_secrets(self):
        # Probe soft (f3-admit-token-env-dropped): without DATA_TOKEN admit would only ever fail closed (liveness), so
        # the mapping was untested. Pin both secrets and that no other secret reaches the admit step.
        env = step(LANES_DOC, "admit", "gate")["env"]
        self.assertEqual(env["DATA_TOKEN"], "${{ secrets.MYTHOS_DATA_TOKEN }}")
        self.assertEqual(env["CONTROL"], "${{ secrets.MYTHOS_CONTROL_READ_TOKEN }}")
        self.assertEqual({k for k, v in env.items() if "secrets." in str(v)}, {"DATA_TOKEN", "CONTROL"})

    def test_every_state_job_needs_admit(self):
        # S2b / I10: dropping needs: admit from a job that consumes state (or from chain / keyless) must go red
        for name in ("tick", "gate", "plan", "publish", "act", "fix", "chain"):
            self.assertIn("admit", LANES_DOC["jobs"][name].get("needs") or [], name)
        self.assertIn("admit", KEYLESS_DOC["jobs"]["tests"].get("needs") or [])

    def test_every_state_job_requires_the_admit_job_to_have_succeeded(self):
        # Probe soft: `needs.admit.result == 'success'` in each job's `if:`. Redundant with enabled == 'true' today
        # (admit writes enabled last), but it is the stated contract, so dropping it must go red. Each job runs
        # with admit green and with every other admit result it must not run on.
        base = {"needs.admit.result": "success", "needs.admit.outputs.enabled": "true",
                "needs.admit.outputs.fix": "on", "needs.admit.outputs.chain": "on", "github.ref": "refs/heads/main",
                "needs.tick.result": "success", "needs.tick.outputs.mode": "pass", "needs.tick.outputs.ready": "true",
                "needs.tick.outputs.work": "true", "needs.tick.outputs.plan": "true", "needs.tick.outputs.fix": "true",
                "needs.tick.outputs.act": "true", "needs.tick.outputs.pr": "", "needs.tick.outputs.gate_busy": "false",
                "needs.tick.outputs.plan_busy": "false", "needs.tick.outputs.fix_busy": "false",
                "needs.publish.result": "success", "needs.act.result": "success", "needs.gate.result": "success",
                "needs.gate.outputs.changed": "true", "needs.gate.outputs.pushed": "true"}
        jobs = [(LANES_DOC, n) for n in ("tick", "gate", "plan", "publish", "act", "fix", "chain")] + [(KEYLESS_DOC, "tests")]
        self.assertEqual(len(jobs), 8)
        for doc, name in jobs:
            expr = str(doc["jobs"][name]["if"])
            with self.subTest(job=name):
                self.assertIn("needs.admit.result == 'success'", expr)
                # the evaluator has no contains(fromJSON(..)): chain's two `[success, skipped]` terms are spelled out
                expr = re.sub(r"""contains\(fromJSON\('\["success","skipped"\]'\),\s*([\w.]+)\)""",
                              r"(\1 == 'success' || \1 == 'skipped')", expr)
                self.assertNotIn("fromJSON", expr)
                self.assertTrue(job_runs(expr, base), "vacuous: the job must run with admit green")
                for result in ("failure", "skipped", "cancelled", ""):
                    self.assertFalse(job_runs(expr, dict(base, **{"needs.admit.result": result})), result)
                # and enabled stays a separate, required term
                self.assertFalse(job_runs(expr, dict(base, **{"needs.admit.outputs.enabled": "false"})))

    def test_the_fail_closed_steps_keep_their_exact_if_guards(self):
        # Probe HARD-1: nothing evaluated the step-level `if:` of the steps that fail a job, so making one never run
        # (or deleting its guard) stayed green. Pin each guard exactly, then evaluate it both ways.
        def norm(st):
            return " ".join(str(st["if"]).split()) if "if" in st else None

        # (job, step key, exact guard, ctx where it runs, ctx where it must not run)
        pr = lambda sid: ({f"steps.{sid}.outcome": "success"},
                               [{f"steps.{sid}.outcome": o} for o in ("failure", "skipped", "cancelled", "")])
        GATE_KEY_IF = ("(steps.mode.outputs.mode == 'pass' && steps.ready.outputs.ok == 'true') || "
                       "steps.mode.outputs.mode == 'selftest'")
        cases = [
            ("gate", "Pass result", "steps.pass.outcome == 'success'", *pr("pass")),
            ("plan", "Pass result", "steps.pass.outcome == 'success'", *pr("pass")),
            ("fix", "Round result", "steps.round.outcome == 'success'", *pr("round")),
            ("fix", "Preflight", "steps.token.outputs.ok == 'true'", {"steps.token.outputs.ok": "true"},
             [{"steps.token.outputs.ok": v} for v in ("false", "")]),
            ("tick", "Selftest", "steps.mode.outputs.mode == 'selftest'", {"steps.mode.outputs.mode": "selftest"},
             [{"steps.mode.outputs.mode": m} for m in ("pass", "dry-run", "off", "")]),
            # the tick's Gate App key (Probe's f1-gate-preflight-step-if-weakened hit this one): live pass and selftest
            ("tick", "Gate App key", GATE_KEY_IF, {"steps.mode.outputs.mode": "pass", "steps.ready.outputs.ok": "true"},
             [{"steps.mode.outputs.mode": "pass", "steps.ready.outputs.ok": ""}, {"steps.mode.outputs.mode": "dry-run"},
              {"steps.mode.outputs.mode": "off"}, {}]),
            ("tick", "Gate App key", GATE_KEY_IF, {"steps.mode.outputs.mode": "selftest"},
             [{"steps.mode.outputs.mode": "dry-run", "steps.ready.outputs.ok": "true"}]),
            # the gate Preflight has no guard at all: it runs in every mode, so no `if:` may be added
            ("gate", "Preflight", None, {}, []),
        ]
        for job, key, want, runs_ctx, skip_ctxs in cases:
            st = step(LANES_DOC, job, key)
            with self.subTest(job=job, step=key):
                self.assertEqual(norm(st), want)
                self.assertTrue(step_runs(st, runs_ctx), "the step must run when its guard holds")
                for c in skip_ctxs:
                    self.assertFalse(step_runs(st, c), c)
                # an earlier failure in the job skips it (implicit success()); none of them uses a status function
                self.assertFalse(step_runs(st, runs_ctx, failed=True))
                self.assertNotRegex(str(st.get("if") or ""), _STATUS_FN)
                self.assertIsNone(st.get("continue-on-error"))
        # the Pass/Round result steps are the ones that turn rc != 0 into a red job
        for job, key in (("gate", "Pass result"), ("plan", "Pass result"), ("fix", "Round result")):
            self.assertIn('[ "$RC" = 0 ]', step(LANES_DOC, job, key)["run"], job)

    def test_every_checkout_action_is_pinned_to_a_commit_sha(self):
        # Probe soft (unpin-engine-ref-checkout-action): `uses: actions/checkout@v4` on any step stayed green. Every
        # checkout in both workflows must be one full 40-hex commit sha, the same one throughout.
        seen = set()
        for doc in (LANES_DOC, KEYLESS_DOC):
            for name, _job, st in all_steps(doc):
                uses = str(st.get("uses") or "")
                if uses.startswith("actions/checkout@"):
                    self.assertRegex(uses, r"^actions/checkout@[0-9a-f]{40}$", (name, st.get("name")))
                    seen.add(uses)
        self.assertEqual(len(seen), 1, seen)

    def test_every_jobs_permissions_are_pinned(self):
        want = {"admit": {}, "tick": {"contents": "read", "actions": "read"}, "gate": {"contents": "read"},
                "plan": {"contents": "read"}, "publish": {"contents": "read"}, "act": {"contents": "read"},
                "fix": {"contents": "read"}, "build-scan": {"contents": "read"}, "build": {"contents": "read"}, "watch": {"contents": "read"}, "chain": {"actions": "write"}}
        self.assertEqual({n: (j.get("permissions") if "permissions" in j else None) for n, j in LANES_DOC["jobs"].items()}, want)
        self.assertEqual({n: j.get("permissions") for n, j in KEYLESS_DOC["jobs"].items()},
                         {"admit": {}, "tests": {"contents": "read"}})
        self.assertEqual(LANES_DOC["permissions"], {})
        self.assertEqual(KEYLESS_DOC["permissions"], {})


# ================================================================ behaviour: pack -> persist round trip (H2, H3, F1)
class PersistFixture(Sandboxed):
    """A bare data repo with a seeded engine-state and a state clone; runs a job's pack + persist steps."""

    def setUp(self):
        super().setUp()
        b = self.box
        self.bare = b.remote("data", OPS)
        seed = os.path.join(b.root, "seed")
        b.git("clone", "-q", f"https://github.com/{OPS}.git", seed)
        b.git("checkout", "-q", "--orphan", "engine-state", cwd=seed)
        os.makedirs(os.path.join(seed, "data", "other"))
        with open(os.path.join(seed, "data", "other", "x.json"), "w") as f:
            f.write("{}\n")
        b.git("add", "-A", cwd=seed)
        b.git("commit", "-q", "-m", "seed", cwd=seed)
        b.git("push", "-q", "origin", "HEAD:engine-state", cwd=seed)
        self.seed = seed
        self.state = os.path.join(b.root, "state")
        b.git("clone", "-q", "-b", "engine-state", f"https://github.com/{OPS}.git", self.state)

    def hook(self, reject):
        h = os.path.join(self.bare, "hooks", "pre-receive")
        cnt = os.path.join(self.box.root, "push-count")
        with open(h, "w") as f:
            f.write(f"#!/bin/sh\nn=$(cat {cnt} 2>/dev/null || echo 0); n=$((n+1)); echo $n > {cnt}\n"
                    f"[ $n -gt {reject} ] || {{ echo rejected >&2; exit 1; }}\n")
        os.chmod(h, 0o755)

    def write(self, job, name="new.json", body='{"v": 1}\n'):
        d = os.path.join(self.state, "data", job)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, name), "w") as f:
            f.write(body)

    def pack_and_persist(self, job, extra=None):
        b = self.box
        job_env = dict(LANES_DOC["jobs"][job].get("env") or {})
        base = b.git("rev-parse", "HEAD", cwd=self.state).stdout.strip()
        open(b.out, "w").close()
        r = b.run_step(step(LANES_DOC, job, "pack"), {"BASE": base}, job_env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(b.outputs().get("changed"), "true")
        self.assertNotIn("PRIVATE", r.stdout + r.stderr)
        open(b.out, "w").close()
        env = {"STATE_BRANCH": "engine-state", "RUN_URL": "https://example.invalid/run/1",
               "MYTHOS_DATA_ROOT": self.state, "DATA_TOKEN": "tok-SENTINEL-123"}
        env.update(extra or {})
        return b.run_step(step(LANES_DOC, job, "persist"), env, job_env), b.outputs()

    def origin_has(self, rel):
        r = subprocess.run(["git", "--git-dir", self.bare, "show", f"engine-state:{rel}"], capture_output=True,
                           text=True, env=self.box.env({}))
        return r.returncode == 0


class PersistBehaviour(PersistFixture):

    def test_each_job_round_trips_its_state(self):
        for job in STATE_JOBS:
            with self.subTest(job=job):
                self.box.git("fetch", "-q", "origin", cwd=self.state)
                self.box.git("reset", "-q", "--hard", "origin/engine-state", cwd=self.state)
                self.write(job)
                r, out = self.pack_and_persist(job)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(out.get("pushed"), "true")
                self.assertTrue(self.origin_has(f"data/{job}/new.json"))
                self.assertTrue(self.origin_has("data/other/x.json"))
                self.assertNotIn("PRIVATE", r.stdout + r.stderr)
                self.assertNotIn("tok-SENTINEL", r.stdout + r.stderr)

    def test_rejected_pushes_are_retried_onto_the_newest_state(self):
        # another job pushed after this checkout was made
        with open(os.path.join(self.seed, "data", "other", "y.json"), "w") as f:
            f.write("{}\n")
        self.box.git("add", "-A", cwd=self.seed)
        self.box.git("commit", "-q", "-m", "other job", cwd=self.seed)
        self.box.git("push", "-q", "origin", "HEAD:engine-state", cwd=self.seed)
        self.hook(reject=3)
        self.write("gate")
        r, out = self.pack_and_persist("gate")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(out.get("pushed"), "true")
        self.assertTrue(self.origin_has("data/gate/new.json"))
        self.assertTrue(self.origin_has("data/other/y.json"))
        self.assertEqual(len(open(self.box.sleeps).read().split()), 3)  # one backoff per rejected push

    def origin_text(self, rel):
        return subprocess.run(["git", "--git-dir", self.bare, "show", f"engine-state:{rel}"], capture_output=True,
                              text=True, env=self.box.env({})).stdout

    def test_untracked_files_outside_the_delta_are_never_pushed(self):
        b = self.box
        job_env = LANES_DOC["jobs"]["gate"]["env"]
        self.write("gate")
        base = b.git("rev-parse", "HEAD", cwd=self.state).stdout.strip()
        r = b.run_step(step(LANES_DOC, "gate", "pack"), {"BASE": base}, job_env)
        self.assertEqual(r.returncode, 0)
        self.write("gate", "stray.json", '{"not": "in the delta"}\n')  # written after the pack
        open(b.out, "w").close()
        r = b.run_step(step(LANES_DOC, "gate", "persist"), {"STATE_BRANCH": "engine-state", "RUN_URL": "u",
                       "MYTHOS_DATA_ROOT": self.state, "DATA_TOKEN": "t"}, job_env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.origin_has("data/gate/new.json"))
        self.assertFalse(self.origin_has("data/gate/stray.json"))

    def test_a_new_append_file_lands_once(self):
        self.write("gate", "rows.jsonl", '{"a": 1}\n{"a": 2}\n')
        r, out = self.pack_and_persist("gate")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.origin_text("data/gate/rows.jsonl"), '{"a": 1}\n{"a": 2}\n')

    def test_a_new_append_file_lands_once_after_a_retry(self):
        self.hook(reject=1)
        self.write("fix", "rows.jsonl", '{"a": 1}\n')
        r, out = self.pack_and_persist("fix")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.origin_text("data/fix/rows.jsonl"), '{"a": 1}\n')

    def test_a_grown_append_file_gets_only_the_new_lines(self):
        self.write("tick", "rows.jsonl", '{"a": 1}\n')
        self.box.git("add", "-A", cwd=self.state)
        self.box.git("commit", "-q", "-m", "base", cwd=self.state)
        self.box.git("push", "-q", "origin", "HEAD:engine-state", cwd=self.state)
        self.write("tick", "rows.jsonl", '{"a": 1}\n{"a": 2}\n')
        r, out = self.pack_and_persist("tick")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.origin_text("data/tick/rows.jsonl"), '{"a": 1}\n{"a": 2}\n')

    def test_an_earlier_attempts_commit_is_not_taken_as_this_attempts_push(self):
        url1, url2 = "https://example.invalid/run/9/attempts/1", "https://example.invalid/run/9/attempts/2"
        with open(os.path.join(self.seed, "data", "other", "z.json"), "w") as f:
            f.write("{}\n")
        self.box.git("add", "-A", cwd=self.seed)
        self.box.git("commit", "-q", "-m", f"engine: gate state ({url1})", cwd=self.seed)
        self.box.git("push", "-q", "origin", "HEAD:engine-state", cwd=self.seed)
        self.hook(reject=1)
        self.write("gate")
        r, out = self.pack_and_persist("gate", {"RUN_URL": url2})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.origin_has("data/gate/new.json"))

    def test_a_landed_push_is_found_under_a_long_history(self):
        # git log writes one subject at a time; the check must read past the match. An early-exit `grep -q` under
        # pipefail makes the writer die of SIGPIPE, so a landed push reads as "not landed" and is applied again.
        for n in range(60):
            self.box.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", f"old {n}",
                         cwd=self.seed)
        self.box.git("push", "-q", "origin", "HEAD:engine-state", cwd=self.seed)
        real = self.box.netgit
        flag = os.path.join(self.box.root, "push-lied")
        wrapper = os.path.join(self.box.bin, "git")
        with open(wrapper, "w") as f:
            f.write(f'#!/bin/bash\nfor a in "$@"; do\n  if [ "$a" = push ] && [ ! -e {flag} ]; then\n'
                    f'    : > {flag}; {real} "$@"; echo "timed out" >&2; exit 1\n  fi\n'
                    f'  if [ "$a" = log ]; then\n    set -o pipefail\n'
                    f'    {real} "$@" | while IFS= read -r l; do printf "%s\\n" "$l" || exit 141; /bin/sleep 0.02; done\n'
                    f'    exit $?\n  fi\ndone\nexec {real} "$@"\n')
        os.chmod(wrapper, 0o755)
        self.write("fix")
        r, out = self.pack_and_persist("fix")
        os.unlink(wrapper)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(os.path.exists(flag))
        self.assertEqual(out.get("pushed"), "true", r.stdout + r.stderr)
        msgs = subprocess.run(["git", "--git-dir", self.bare, "log", "--format=%s", "engine-state"],
                              capture_output=True, text=True, env=self.box.env({})).stdout.splitlines()
        self.assertEqual(msgs.count("engine: fix state (https://example.invalid/run/1)"), 1)

    def clean_fails(self, on_call):
        """A git wrapper whose `clean` fails on call number on_call (1 = the first fetch, 2 = the re-fetch)."""
        real = self.box.netgit
        cnt = os.path.join(self.box.root, "clean-count")
        wrapper = os.path.join(self.box.bin, "git")
        with open(wrapper, "w") as f:
            f.write(f'#!/bin/bash\nfor a in "$@"; do\n  if [ "$a" = clean ]; then\n'
                    f'    n=$(cat {cnt} 2>/dev/null || echo 0); n=$((n+1)); echo $n > {cnt}\n'
                    f'    if [ $n -eq {on_call} ]; then echo "clean failed" >&2; exit 1; fi\n  fi\ndone\n'
                    f'exec {real} "$@"\n')
        os.chmod(wrapper, 0o755)
        self.addCleanup(lambda: os.path.exists(wrapper) and os.unlink(wrapper))

    def test_a_failed_clean_fails_the_step_before_anything_is_pushed(self):
        self.clean_fails(1)
        self.write("gate")
        r, out = self.pack_and_persist("gate")
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("::error title=Persist::cannot fetch", r.stdout)
        self.assertFalse(self.origin_has("data/gate/new.json"))
        self.assertNotEqual(out.get("pushed"), "true")

    def test_a_failed_clean_after_a_rejected_push_fails_the_step(self):
        self.hook(reject=1)
        self.clean_fails(2)
        self.write("plan")
        r, out = self.pack_and_persist("plan")
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("::error title=Persist::cannot re-fetch", r.stdout)
        self.assertFalse(self.origin_has("data/plan/new.json"))

    def test_no_early_exit_grep_in_a_pipeline(self):
        # Widened: -q in any short cluster, -q as its own token, --quiet, -m / --max-count.
        self.assertIsNotNone(early_exit_pipe_grep('git log | grep -qxF -- "$msg"'))
        self.assertIsNotNone(early_exit_pipe_grep('git log | grep -x -q -- "$msg"'))
        self.assertIsNotNone(early_exit_pipe_grep('git log | grep --quiet -xF -- "$msg"'))
        self.assertIsNotNone(early_exit_pipe_grep('git log | grep -m1 -xF -- "$msg"'))
        self.assertIsNotNone(early_exit_pipe_grep('git log | grep --max-count=1 -xF -- "$msg"'))
        self.assertIsNone(early_exit_pipe_grep('git log | grep -xF -- "$msg" >/dev/null'))
        # R2 (Critic-Codex must-fix 5): quoted words are one word, as in the shell
        self.assertIsNone(early_exit_pipe_grep("gh pr list | grep 'release -q candidate' >/dev/null"))
        self.assertIsNone(early_exit_pipe_grep('gh pr list | grep "a -m b" -- >/dev/null'))
        self.assertIsNotNone(early_exit_pipe_grep('gh pr list | grep "-q" x'))
        self.assertIsNotNone(early_exit_pipe_grep("gh pr list | grep 'x' -q"))
        self.assertIsNone(early_exit_pipe_grep(r"""printf '%s\n' "$names" | grep -x gate >/dev/null"""))
        # S16 (Probe): the forms that bypassed the fold-4 rule, and the safe forms that must stay allowed
        self.assertIsNotNone(early_exit_pipe_grep('if git log | grep -x -q -- "$msg"; then :; fi'))
        self.assertIsNotNone(early_exit_pipe_grep('if git log | grep --quiet -- "$msg"; then :; fi'))
        self.assertIsNotNone(early_exit_pipe_grep('if git log | grep -m1 -- "$msg" >/dev/null; then :; fi'))
        self.assertIsNotNone(early_exit_pipe_grep('if git log | grep -e "$msg" -q; then :; fi'))
        self.assertIsNotNone(early_exit_pipe_grep('if git log | head -1 | grep -xF -- "$msg" >/dev/null; then :; fi'))
        self.assertIsNotNone(early_exit_pipe_grep('git log | head -n 1 >/dev/null && echo landed'))
        self.assertIsNone(early_exit_pipe_grep('if [ -z "$(find "$d" -type f | head -n 1)" ]; then :; fi'))
        self.assertIsNone(early_exit_pipe_grep('x="$(ls a | head -1)"'))
        self.assertIsNone(early_exit_pipe_grep('var() { printf a | sed -n "s/^$1=//p" | head -n 1; }'))
        self.assertIsNone(early_exit_pipe_grep('git log | grep -e -q >/dev/null'))  # -q is the pattern here
        # S20 (Critic) / S16b (Probe): grep options anywhere before --, every early-exit flag, the grep variants and
        # wrappers, |&, and awk exit / sed q as pipe conditions
        for form in ('if ls | grep --silent x; then :; fi', 'if ls | grep x -q; then :; fi',
                     'if ls | grep -F x --quiet; then :; fi',
                     'if ls | egrep -q x; then :; fi', 'if ls | fgrep -q x; then :; fi',
                     'if ls | command grep -q x; then :; fi', 'if ls | /usr/bin/grep -q x; then :; fi',
                     'if ls | grep -l x >/dev/null; then :; fi', 'if ls | grep -L x >/dev/null; then :; fi',
                     'if ls | grep --files-with-matches x >/dev/null; then :; fi', 'if ls |& grep -q x; then :; fi',
                     'if ls | grep -m 1 x >/dev/null; then :; fi',
                     "if ls | awk '/x/{f=1; exit} END{exit !f}'; then :; fi", "ls | awk '/x/{exit}' && echo y",
                     "if ls | sed -n '/x/{p;q}' >/dev/null; then :; fi", "while ls | sed '/x/q' >/dev/null; do :; done",
                     "if ! ls | head -1 >/dev/null; then :; fi"):
            self.assertIsNotNone(early_exit_pipe_grep(form), form)
        # S23 (Critic): wrapper prefixes, a backslash / quoted / variable grep, sed Nq then a redirect, an assignment
        # from $( ) as the condition, and pipes or lists continued over lines; comments are not code
        hits = early_exit_hits
        for form in ('if ls | env grep -q x; then :; fi', 'if ls | env -u A LC_ALL=C grep -q x; then :; fi',
                     'if ls | LC_ALL=C grep -q x; then :; fi', 'if ls | timeout 5 grep -q x; then :; fi',
                     'if ls | timeout -k 2 -s KILL 5 grep -q x; then :; fi', 'if ls | nice -n 5 grep -q x; then :; fi',
                     'if ls | stdbuf -oL grep -q x; then :; fi', 'if ls | stdbuf -o L grep -q x; then :; fi',
                     'if ls | \\grep -q x; then :; fi', 'if ls | "grep" -q x; then :; fi',
                     "if ls | 'egrep' -q x; then :; fi", 'if ls | $GREP -q x; then :; fi',
                     'if ls | "${GREP}" -q x; then :; fi', 'if ls | env timeout 5 nice grep -q x; then :; fi',
                     'if ls | sed 5q >/dev/null; then :; fi', "if ls | sed '/x/q' >/dev/null; then :; fi",
                     'if first="$(ls | head -n 1)"; then :; fi', 'while ! v=$(ls | sed 1q); do :; done',
                     'if ls |\n    grep -q x; then :; fi', 'if ls |&\n    grep -q x; then :; fi',
                     'ls | head -n 1 >/dev/null &&\n  echo y', 'if ls \\\n  | grep -q x; then :; fi',
                     'if echo "a # b" | grep -q a; then :; fi', 'if [ $# -gt 0 ] && ls | grep -q x; then :; fi',
                     'v="${x#p}"; if ls | grep -q x; then :; fi',
                     'if ls | sed 1q; then :; fi', 'if ls | sed -e q; then :; fi', 'if ls | sed -n 1q >/dev/null; then :; fi',
                     'if ls | sed -e "s/a/b/;q"; then :; fi', 'if ls | { grep -q x; }; then :; fi',
                     'if ls | (grep -q x); then :; fi', 'if ls | ( grep -q x ); then :; fi', 'if ls | read -r v; then :; fi',
                     "if ls | perl -ne 'exit 0 if /x/'; then :; fi", "if ls | awk '{print \"x\"; exit}'; then :; fi"):
            self.assertTrue(hits(form), form)
        for form in ('# if ls | grep -q x; then', 'echo a  # | grep -q x', 'if ls | timeout 5 grep -x y >/dev/null; then :; fi',
                     'if LC_ALL=C printf a | grep -x a >/dev/null; then :; fi', 'first="$(ls | head -n 1)"',
                     "if ls | sed 's/x/q/' >/dev/null; then :; fi", "if ls | sed 's/x/q y/' >/dev/null; then :; fi",
                     'n="${#rc}"; echo "$# $n" | tr -d " "', 'echo "a # b" | grep -x a >/dev/null',
                     'if ls |\n    grep -x y >/dev/null; then :; fi', 'v="${x#pre}"; echo "$v" | cat',
                     'if ls | $SED -n p >/dev/null; then :; fi',
                     # S26 (Probe): text inside s/// and awk string literals is not a q or an exit
                     "if ls | sed -e 's/q;/x/' >/dev/null; then :; fi", "if ls | sed 's|q|x|g' >/dev/null; then :; fi",
                     "if ls | sed -n 's/a/q/p' >/dev/null; then :; fi", "if ls | awk '{print \"exit\"}'; then :; fi",
                     "if ls | perl -ne 'print \"exit\"'; then :; fi", 'if ls | grep -x "a q" >/dev/null; then :; fi'):
            self.assertFalse(hits(form), form)
        # S25-S27 (Critic @6a3c0261): grep inside a quoted or nested $( ), an escaped quote before a #, any
        # command of a { } / ( ) group the pipe feeds; awk -v values are data
        for form in ('if v="$(git log | grep -m1 x)"; then :; fi', 'if v="$(git log | grep -q x)"; then :; fi',
                     'if v="$(echo "$(git log | head -1)")"; then :; fi',
                     'if v="$(echo "$(git log | grep -q x)")"; then :; fi',
                     'echo "a\\" # " | grep -q x && echo y',
                     'if git log | { cat; grep -q x; }; then :; fi', 'if git log | ( read -r a; grep -q x ); then :; fi',
                     'if git log | { cat; head -n 1; } >/dev/null; then :; fi',
                     'if git log | { grep -x "}" >/dev/null; grep -q x; }; then :; fi',
                     'git log | { cat; (grep -q x); }',
                     'if git log | { cat; { grep -q x; }; }; then :; fi'):
            self.assertTrue(hits(form), form)
        # S27-S29 (Probe @6a3c0261): long-option prefixes, rg, sudo / busybox, bash -c, loop break, a later
        # assignment; one pinned form per wrapper (builtin, nohup, time, exec)
        for form in ('if ls | grep --qui x; then :; fi', 'if ls | grep --max=1 x >/dev/null; then :; fi',
                     'if ls | grep --files-with-match x; then :; fi', 'ls | grep --sil x && echo y',
                     'if ls | sudo grep -q x; then :; fi', 'if ls | sudo -u root grep -q x; then :; fi',
                     'if ls | busybox grep -q x; then :; fi', 'if ls | rg -q x; then :; fi',
                     'if ls | rg -g "*.md" -m1 x >/dev/null; then :; fi',
                     "bash -o pipefail -c 'git log | grep -q x'", 'sh -c "git log | grep -q \\"x\\""',
                     "bash -euo pipefail -c 'if git log | head -1 >/dev/null; then :; fi'",
                     'git log | while read -r l; do [ "$l" = x ] && break; done',
                     'if x=1 v="$(git log | head -1)"; then :; fi', 'if ls | grep -E -q x; then :; fi',
                     'sh -c "if v=\\"\\$(git log | head -1)\\"; then :; fi"',
                     'if ls | builtin read -r v; then :; fi', 'if ls | nohup grep -q x; then :; fi',
                     'if ls | time -p grep -q x; then :; fi', 'if ls | time grep -q x; then :; fi',
                     'if ls | exec grep -q x; then :; fi',
                     # S30 (Critic @0149c891): path-prefixed wrappers, and ggrep
                     'if ls | /usr/bin/sudo grep -q x; then :; fi',
                     'if ls | /usr/bin/sudo -u root grep -q x; then :; fi',
                     'if ls | /bin/busybox grep -q x; then :; fi',
                     'if ls | ggrep -q x; then :; fi', 'if ls | /usr/bin/ggrep -q x; then :; fi',
                     'if ls | /usr/bin/env grep -q x; then :; fi',
                     'if ls | /usr/bin/env LC_ALL=C grep -q x; then :; fi',
                     'if ls | /usr/bin/timeout 5 grep -q x; then :; fi',
                     # S30 (Probe @0149c891): more path-prefixed wrappers, and gegrep / gfgrep / bsdgrep
                     'if ls | /bin/sudo grep -q x; then :; fi',
                     'if ls | /usr/bin/busybox grep -q x; then :; fi',
                     'if ls | /usr/bin/nice grep -q x; then :; fi',
                     'if ls | /usr/bin/stdbuf -oL grep -q x; then :; fi',
                     'if ls | /usr/bin/nohup grep -q x; then :; fi',
                     'if ls | /usr/bin/time -p grep -q x; then :; fi',
                     'if ls | command -p /usr/bin/sudo grep -q x; then :; fi',
                     'if ls | gegrep -q x; then :; fi', 'if ls | gfgrep -q x; then :; fi',
                     'if ls | bsdgrep -q x; then :; fi', 'if ls | /usr/bin/gegrep -q x; then :; fi',
                     'if ls | /usr/bin/env /usr/bin/grep -q x; then :; fi',
                     'if ls | env /usr/bin/timeout 5 grep -q x; then :; fi',
                     # S30 leftover (Probe @6b32aabe): doas, including a path prefix
                     'if ls | doas grep -q x; then :; fi',
                     'if ls | doas -u root grep -q x; then :; fi',
                     'if ls | /usr/bin/doas grep -q x; then :; fi',
                     'if ls | /usr/bin/doas -u root grep -q x; then :; fi',
                     # S32 (Critic @bff3050d): doas -a style, and clustered shorts whose last letter takes a value
                     'if ls | doas -a pam grep -q x; then :; fi',
                     'if ls | doas -a style grep -q x; then :; fi',
                     'if ls | /usr/bin/doas -a pam grep -q x; then :; fi',
                     'if ls | doas -apam grep -q x; then :; fi',
                     'if ls | doas -nu root grep -q x; then :; fi',
                     'if ls | doas -nuroot grep -q x; then :; fi',
                     'if ls | sudo -nu root grep -q x; then :; fi',
                     # Probe @bff3050d: quoted wrapper path with a trailing space; backtick assignment; eval / coproc / ionice
                     'if ls | "/usr/bin/doas " grep -q x; then :; fi',
                     'if ls | "/usr/bin/sudo " grep -q x; then :; fi',
                     "if ls | '/usr/bin/doas ' grep -q x; then :; fi",
                     'if v="`git log | grep -q x`"; then :; fi',
                     'if v=`git log | head -1`; then :; fi',
                     'if ls | eval grep -q x; then :; fi',
                     'if ls | coproc grep -q x; then :; fi',
                     'if ls | ionice -c 3 grep -q x; then :; fi',
                     # S33 (Critic @89396cfb): quoted eval operand re-scanned; optional coproc NAME
                     "if ls | eval 'grep -q x'; then :; fi",
                     'if ls | eval "grep -q x"; then :; fi',
                     "if ls | eval 'command grep -q x'; then :; fi",
                     'if ls | coproc NAME grep -q x; then :; fi',
                     'if ls | coproc NAME /usr/bin/grep -q x; then :; fi',
                     'if ls | coproc NAME { grep -q x; }; then :; fi',
                     'if ls | sudo -ue grep -q x; then :; fi',
                     # S34 (Critic @26703d88): ANSI-C eval; joined eval operands
                     "if ls | eval $'grep -q x'; then :; fi",
                     "if ls | eval $'command grep -q x'; then :; fi",
                     "if ls | eval 'grep' '-q' x; then :; fi"):
            self.assertTrue(hits(form), form)
        for form in ("if ls | awk '/exit/' >/dev/null; then :; fi", "if ls | awk '$1 ~ /exit/' >/dev/null; then :; fi",
                     "if ls | perl -ne 'print if /exit/' >/dev/null; then :; fi",
                     "if ls | awk '!/exit|q/ {print}' >/dev/null; then :; fi",
                     'if ls | grep --fi=p x >/dev/null; then :; fi', 'if ls | grep --line x >/dev/null; then :; fi',
                     'if ls | rg -E utf8 x >/dev/null; then :; fi', 'if ls | rg -g -q x >/dev/null; then :; fi', 'git log | while read -r l; do echo "$l"; done',
                     'for x in a b; do ls | grep -x "$x" >/dev/null || break; done',
                     "bash -c 'git log | grep -x a >/dev/null'", 'if x=1 v="$(git log | grep -c a)"; then :; fi',
                     'if ls | /usr/bin/sudoedit grep -q x; then :; fi',
                     'if ls | /opt/mysudo grep -q x; then :; fi',
                     'if ls | gsudo grep -q x; then :; fi',
                     'if ls | mytimeout 5 grep -q x; then :; fi',
                     'if ls | /opt/mytimeout 5 grep -q x; then :; fi',
                     'if ls | doasedit grep -q x; then :; fi',
                     'if ls | "/opt/mysudo " grep -q x; then :; fi',
                     # S33 controls: quoted eval whose command is not an early-exit reader; echo strings
                     "if ls | eval 'echo grep -q x' >/dev/null; then :; fi",
                     "if ls | eval 'grep -x x' >/dev/null; then :; fi",
                     "if ls | echo \"eval 'grep -q x'\" >/dev/null; then :; fi",
                     'if ls | echo "coproc NAME grep -q x" >/dev/null; then :; fi',
                     # Probe @89396cfb: single-quoted backticks are not substitutions; sudo -e is sudoedit
                     "if echo '`git log | grep -q x`' >/dev/null; then :; fi",
                     "if ls | echo '`git log | grep -q x`' >/dev/null; then :; fi",
                     r"if echo '\`git log | grep -q x\`' >/dev/null; then :; fi",
                     'if ls | sudo -e grep -q x; then :; fi',
                     'if ls | sudo --edit grep -q x; then :; fi',
                     'if ls | /usr/bin/sudo -e grep -q x; then :; fi',
                     'if ls | sudo -ne grep -q x; then :; fi',
                     # S34: coproc echo/printf are the command, not a NAME; eval of a variable stays a miss
                     'if ls | coproc echo grep -q x; then :; fi',
                     'if ls | coproc printf grep -q x; then :; fi',
                     'if ls | eval "$x" >/dev/null; then :; fi',
                     "if ls | eval \"echo 'grep -q x'\" >/dev/null; then :; fi"):
            self.assertFalse(hits(form), form)
        for form in ("if ls | awk '/x/ {exit}'; then :; fi", "if ls | perl -ne 'exit if /x/'; then :; fi",
                     "if ls | awk '$1 ~ /x/ {exit}'; then :; fi"):
            self.assertTrue(hits(form), form)
        for form in ("if ls | awk -v e=exit '{print e}' >/dev/null; then :; fi",
                     "if ls | awk --assign=e=exit '{print e}' >/dev/null; then :; fi",
                     'if [ -n "$(git log | grep x)" ]; then :; fi', 'if v="$(git log | grep -c x)"; then :; fi',
                     'if git log | { cat; } >/dev/null; then :; fi', 'echo "a\\"b" | grep -x a >/dev/null || true',
                     r'echo a\#b | grep -x a >/dev/null', r'echo a\" # | grep -q x', r"echo 'a\' # | grep -q x", 'echo "a\\" # | grep -q x"', 'x=1 # \\"; ls | grep -q x'):
            self.assertFalse(hits(form), form)
        synthetic = {"jobs": {
            "a": {"steps": [{"name": "custom", "shell": "bash --noprofile --norc -eo pipefail {0}", "run": "x"},
                            {"name": "plain-e", "shell": "bash -e {0}", "run": "x"},
                            {"name": "default", "run": "x"}, {"name": "inline", "run": "set -o pipefail; x"}]},
            "b": {"defaults": {"run": {"shell": "bash"}}, "steps": [{"name": "job-default", "run": "x"}]}}}
        self.assertEqual([st["name"] for _, _, st in pipefail_steps(synthetic)], ["custom", "inline", "job-default"])
        for form in ('if ls | grep -c x >/dev/null; then :; fi', 'if ls | grep -x -- -q >/dev/null; then :; fi',
                     'if ls || grep -q x f; then :; fi', "x=\"$(ls | awk '{print; exit}')\"",
                     "if ls | sed 's/q/x/' >/dev/null; then :; fi", "ls | awk '{print}' | tail -n 1",
                     'if ls | grep -e -l -F >/dev/null; then :; fi'):
            self.assertIsNone(early_exit_pipe_grep(form), form)
        # Scope: lanes and keyless in full, and every pipefail step of ci.yml (explicit shell: bash, or a pipefail
        # in the run). ci.yml's default-shell steps run bash -e with no pipefail, so a SIGPIPE cannot turn a
        # condition false there (the preexisting `git ls-files | grep -Pq` in lint is one).
        self.assertEqual([os.path.basename(p) for p in GUARDED_WORKFLOWS],
                         ["mythos-engine-lanes.yml", "mythos-engine-keyless.yml"])
        self.assertEqual([os.path.basename(p) for p in PIPEFAIL_SCOPED_WORKFLOWS], ["ci.yml"])
        with open(CI, encoding="utf-8") as f:
            ci_doc = yaml.safe_load(f)
        docs = {LANES: LANES_DOC, KEYLESS: KEYLESS_DOC, CI: ci_doc}
        scanned = [(p, list(all_steps(docs[p]))) for p in GUARDED_WORKFLOWS]
        scanned += [(p, list(pipefail_steps(docs[p]))) for p in PIPEFAIL_SCOPED_WORKFLOWS]
        self.assertGreater(len(scanned[-1][1]), 10, "ci.yml's pipefail steps (build-windows, notes-windows) scanned")
        for path, steps in scanned:
            for name, _, st in steps:
                found = early_exit_hits(str(st.get("run") or ""))
                self.assertEqual(found, [], (os.path.basename(path), name, st.get("name")))

    def test_a_git_log_failure_in_the_landed_check_fails_loud(self):
        # A git log failure must not read as "not landed": that would re-apply and (with one
        # rejection already used) push on the next try. Fail the step with an explicit error.
        self.hook(reject=1)
        real = self.box.netgit
        wrapper = os.path.join(self.box.bin, "git")
        with open(wrapper, "w") as f:
            f.write(f'#!/bin/bash\nfor a in "$@"; do\n'
                    f'  if [ "$a" = log ]; then echo "fatal: bad FETCH_HEAD" >&2; exit 128; fi\n'
                    f'done\nexec {real} "$@"\n')
        os.chmod(wrapper, 0o755)
        self.addCleanup(lambda: os.path.exists(wrapper) and os.unlink(wrapper))
        self.write("fix")
        r, out = self.pack_and_persist("fix")
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("::error title=Persist::cannot read landed-push subjects", r.stdout)
        self.assertIn("before re-running", r.stdout)  # S21: tells the operator to check the state branch first
        self.assertNotIn("fatal: bad FETCH_HEAD", r.stdout + r.stderr)  # git log's stderr stays private
        self.assertIn("fatal: bad FETCH_HEAD", self.box.logs_text())
        self.assertFalse(self.origin_has("data/fix/new.json"))
        self.assertNotEqual(out.get("pushed"), "true")

    def test_a_lied_push_then_a_git_log_failure_is_red_and_not_applied_twice(self):
        # HARD-H (Probe's S17 repro): the push lands but reports failure, then the landed check's git log fails. That
        # must not read as "not landed" (re-apply onto the newest state, a second commit, a doubled append row, green).
        # Every job's persist copy is run, so a revert in any one of the four is caught by behaviour, not only text.
        real = self.box.netgit
        wrapper = os.path.join(self.box.bin, "git")
        self.addCleanup(lambda: os.path.exists(wrapper) and os.unlink(wrapper))
        for job in STATE_JOBS:
            with self.subTest(job=job):
                flag = os.path.join(self.box.root, f"push-lied-{job}")
                with open(wrapper, "w") as f:
                    f.write(f'#!/bin/sh\nfor a in "$@"; do\n'
                            f'  if [ "$a" = push ] && [ ! -e {flag} ]; then\n'
                            f'    : > {flag}; {real} "$@"; echo "timed out" >&2; exit 1\n  fi\n'
                            f'  if [ "$a" = log ] && [ -e {flag} ]; then echo "fatal: bad object FETCH_HEAD" >&2; exit 128; fi\n'
                            f'done\nexec {real} "$@"\n')
                os.chmod(wrapper, 0o755)
                self.write(job, "rows.jsonl", '{"a": 1}\n')  # an append row: a re-apply would double it
                r, out = self.pack_and_persist(job)
                os.unlink(wrapper)
                self.assertTrue(os.path.exists(flag))
                self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("::error title=Persist::cannot read landed-push subjects", r.stdout)
                self.assertIn(f'the push may have landed: check engine-state for "engine: {job} state '
                              f'(https://example.invalid/run/1)" before re-running', r.stdout)
                self.assertNotIn("bad object FETCH_HEAD", r.stdout + r.stderr)
                self.assertNotEqual(out.get("pushed"), "true")
                msgs = subprocess.run(["git", "--git-dir", self.bare, "log", "--format=%s", "engine-state"],
                                      capture_output=True, text=True, env=self.box.env({})).stdout.splitlines()
                self.assertEqual(msgs.count(f"engine: {job} state (https://example.invalid/run/1)"), 1, msgs)
                self.assertEqual(self.origin_text(f"data/{job}/rows.jsonl"), '{"a": 1}\n')
                # the next job starts from the newest state, as a real run would
                self.box.git("fetch", "-q", "origin", "engine-state", cwd=self.state)
                self.box.git("reset", "-q", "--hard", "FETCH_HEAD", cwd=self.state)

    def test_a_push_that_landed_but_reported_failure_is_not_applied_twice(self):
        real = self.box.netgit
        flag = os.path.join(self.box.root, "push-lied")
        wrapper = os.path.join(self.box.bin, "git")
        with open(wrapper, "w") as f:
            f.write(f'#!/bin/sh\nfor a in "$@"; do\n  if [ "$a" = push ] && [ ! -e {flag} ]; then\n'
                    f'    : > {flag}; {real} "$@"; echo "timed out" >&2; exit 1\n  fi\ndone\nexec {real} "$@"\n')
        os.chmod(wrapper, 0o755)
        self.write("fix")
        r, out = self.pack_and_persist("fix")
        os.unlink(wrapper)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(os.path.exists(flag))
        self.assertEqual(out.get("pushed"), "true")
        msgs = subprocess.run(["git", "--git-dir", self.bare, "log", "--format=%s", "engine-state"],
                              capture_output=True, text=True, env=self.box.env({})).stdout.splitlines()
        self.assertEqual(msgs.count("engine: fix state (https://example.invalid/run/1)"), 1)

    def test_five_rejections_fail_loud(self):
        self.hook(reject=99)
        self.write("plan")
        r, out = self.pack_and_persist("plan")
        self.assertEqual(r.returncode, 1)
        self.assertIn("::error title=Persist::push to engine-state failed 5 times", r.stdout)
        self.assertNotEqual(out.get("pushed"), "true")

    def test_conflict_rc3_still_pushes_then_fails(self):
        self.write("gate")
        r, out = self.pack_and_persist("gate", {"FAKE_APPLY_RC": "3"})
        self.assertEqual(r.returncode, 3)
        self.assertEqual(out.get("pushed"), "true")
        self.assertTrue(self.origin_has("data/gate/new.json"))

    def test_refused_apply_stops(self):
        self.write("fix")
        r, out = self.pack_and_persist("fix", {"FAKE_APPLY_RC": "2"})
        self.assertEqual(r.returncode, 2)
        self.assertNotEqual(out.get("pushed"), "true")

    def test_a_data_repo_that_is_not_private_and_ours_gets_nothing_pushed(self):
        # R3 (Shield-Codex must-fix 3): name, visibility and owner are read back with the data token first
        bad = ({"FAKE_GH_REPO": f"{OPS} false SkyyPlayz"},          # public
               {"FAKE_GH_REPO": "SkyyPlayz/Mythos-Other true SkyyPlayz"},  # another repo answered
               {"FAKE_GH_REPO": f"{OPS} true SomeoneElse"},         # not this owner
               {"FAKE_GH_REPO": ""},                                # nothing readable
               {"FAKE_GH_REPO_RC": "1"})                            # the read failed
        for job in STATE_JOBS:
            for fake in bad:
                with self.subTest(job=job, fake=fake):
                    self.box.git("fetch", "-q", "origin", cwd=self.state)
                    self.box.git("reset", "-q", "--hard", "origin/engine-state", cwd=self.state)
                    self.write(job, name=f"blocked-{len(fake)}.json")
                    r, out = self.pack_and_persist(job, fake)
                    self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                    self.assertIn("::error title=Persist::the data repo is not a private SkyyPlayz repo", r.stdout)
                    self.assertNotIn("pushed", out)
                    self.assertFalse(self.origin_has(f"data/{job}/blocked-{len(fake)}.json"))
                    self.assertNotIn("tok-SENTINEL", r.stdout + r.stderr)
        self.assertIn(f"api repos/{OPS}", open(self.box.ghlog).read())

    def test_the_data_repo_check_ignores_case_and_lets_a_private_ours_through(self):
        self.write("gate")
        r, out = self.pack_and_persist("gate", {"FAKE_GH_REPO": f"{OPS.lower()} true skyyplayz"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(out.get("pushed"), "true")

    def test_nothing_new_is_pushed_false(self):
        # the same bytes are already on engine-state: nothing to commit, green, pushed=false
        self.write("tick")
        self.box.git("add", "-A", cwd=self.state)
        self.box.git("commit", "-q", "-m", "already", cwd=self.state)
        self.box.git("push", "-q", "origin", "HEAD:engine-state", cwd=self.state)
        base = self.box.git("rev-parse", "HEAD~1", cwd=self.state).stdout.strip()
        job_env = LANES_DOC["jobs"]["gate"]["env"]
        self.write("gate")
        r = self.box.run_step(step(LANES_DOC, "gate", "pack"), {"BASE": base}, job_env)
        self.assertEqual(r.returncode, 0)
        subprocess.run(["git", "-C", self.state, "push", "-q", "origin", "HEAD:engine-state"], env=self.box.env({}))
        self.box.git("add", "-A", cwd=self.state)
        self.box.git("commit", "-q", "-m", "gate already", cwd=self.state)
        self.box.git("push", "-q", "origin", "HEAD:engine-state", cwd=self.state)
        open(self.box.out, "w").close()
        r = self.box.run_step(step(LANES_DOC, "gate", "persist"),
                              {"STATE_BRANCH": "engine-state", "RUN_URL": "u", "MYTHOS_DATA_ROOT": self.state,
                               "DATA_TOKEN": "t"}, job_env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.box.outputs().get("pushed"), "false")

    def test_token_never_lands_in_git_config(self):
        self.write("gate")
        r, _ = self.pack_and_persist("gate")
        self.assertEqual(r.returncode, 0)
        for d, _, fs in os.walk(os.path.join(self.state, ".git")):
            for f in fs:
                if f in ("config", "FETCH_HEAD") or d.endswith(".git"):
                    with open(os.path.join(d, f), "rb") as fh:
                        self.assertNotIn(b"tok-SENTINEL", fh.read(), os.path.join(d, f))


# ================================================================ behaviour: private log + redaction (F2)
PRIVLOG_HOST_RECHECK = """  if ! still_writer; then
    echo "private log: the lanes host switched; nothing pushed"; exit 0
  fi
"""


class PrivateLogBehaviour(Sandboxed):
    def setUp(self):
        super().setUp()
        self.bare = self.box.remote("ops", OPS)

    def privlog(self, job, doc=LANES_DOC, token="t", key="5-1"):
        st = step(doc, job, "privlog")
        env = {"DATA_TOKEN": token, "RUN_KEY": key, "DATA_REPO": OPS, "LOG_BRANCH": "lanes-logs"}
        return self.box.run_step(st, env)

    def logged(self, rel):
        """rel is runs/<key>/<job>/<file>; the branch keeps it under runs/<YYYY-MM-DD>/<key>/<job>/<file>.
        The day dir is matched by shape, not recomputed here, so a run across local midnight cannot flake (S15)."""
        r = subprocess.run(["git", "--git-dir", self.bare, "ls-tree", "-r", "--name-only", "lanes-logs"],
                           capture_output=True, text=True, env=self.box.env({}))
        if r.returncode != 0:
            return None
        want = re.compile(r"runs/\d{4}-\d{2}-\d{2}/" + re.escape(rel[len("runs/"):]))
        hits = [p for p in r.stdout.splitlines() if want.fullmatch(p)]
        if not hits:
            return None
        self.assertEqual(len(hits), 1, hits)
        r = subprocess.run(["git", "--git-dir", self.bare, "show", f"lanes-logs:{hits[0]}"], capture_output=True,
                           text=True, env=self.box.env({}))
        return r.stdout if r.returncode == 0 else None

    def test_every_private_log_is_keyed_by_run_and_attempt(self):
        # a re-run attempt must never overwrite attempt 1's logs (HARD-G)
        n = 0
        for doc in (LANES_DOC, KEYLESS_DOC):
            for name, _, st in all_steps(doc):
                if st.get("id") == "privlog":
                    n += 1
                    self.assertEqual(st["env"]["RUN_KEY"], "${{ github.run_id }}-${{ github.run_attempt }}", name)
                    self.assertIn('dest="runs/$day/$RUN_KEY/$JOB"', st["run"], name)
                    self.assertRegex(st["run"], re.escape('if ! day="$(TZ=America/Denver ') + "(?:/usr/bin/)?" + re.escape('date +%F)" || [[ ! "$day" =~ '), name)
        self.assertEqual(n, 10)

    def test_a_second_attempt_keeps_the_first_attempts_logs(self):
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("attempt one\n")
        self.assertEqual(self.privlog("tick", key="5-1").returncode, 0)
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("attempt two\n")
        self.assertEqual(self.privlog("tick", key="5-2").returncode, 0)
        self.assertEqual(self.logged("runs/5-1/tick/scan.log"), "attempt one\n")
        self.assertEqual(self.logged("runs/5-2/tick/scan.log"), "attempt two\n")

    def test_empty_logs_commit_nothing(self):
        open(os.path.join(self.box.log, "mode.log"), "w").close()
        r = self.privlog("tick")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("private log: nothing to save", r.stdout)
        r = subprocess.run(["git", "--git-dir", self.bare, "rev-parse", "--verify", "-q", "lanes-logs"],
                           capture_output=True, env=self.box.env({}))
        self.assertNotEqual(r.returncode, 0)

    def test_empty_logs_are_left_out_and_retries_back_off(self):
        open(os.path.join(self.box.log, "mode.log"), "w").close()
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("x\n")
        h = os.path.join(self.bare, "hooks", "pre-receive")
        cnt = os.path.join(self.box.root, "log-push-count")
        with open(h, "w") as f:
            f.write(f"#!/bin/sh\nn=$(cat {cnt} 2>/dev/null || echo 0); n=$((n+1)); echo $n > {cnt}\n[ $n -gt 2 ] || exit 1\n")
        os.chmod(h, 0o755)
        r = self.privlog("plan")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.logged("runs/5-1/plan/scan.log"), "x\n")
        self.assertIsNone(self.logged("runs/5-1/plan/mode.log"))
        self.assertEqual(len(open(self.box.sleeps).read().split()), 2)

    def test_full_output_goes_private_and_public_gets_titles_only(self):
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("PRIVATE-LINE crew/probe/v1-abcdef12-gate.md\n::error title=Claude login failed::PRIVATE-BODY\n"
                    "::warning title=bad $(id) `x`::PRIVATE-2\n")
        r = self.privlog("tick")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("::error title=Claude login failed::details are in the private log", r.stdout)
        self.assertNotIn("PRIVATE", r.stdout + r.stderr)
        self.assertNotIn("$(id)", r.stdout)
        self.assertIn("PRIVATE-LINE", self.logged("runs/5-1/tick/scan.log"))
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("second job\n")
        r = self.privlog("gate", key="5-1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("PRIVATE-LINE", self.logged("runs/5-1/tick/scan.log"))
        self.assertEqual(self.logged("runs/5-1/gate/scan.log"), "second job\n")

    def privlogs(self):
        for job in LOG_JOBS:
            yield job, LANES_DOC, job
        yield "tests", KEYLESS_DOC, "keyless"

    def test_a_data_repo_that_is_not_private_and_ours_gets_no_log(self):
        # R3 (Shield-Codex must-fix 3): all seven private-log steps read the repo back before they push
        bad = ({"FAKE_GH_REPO": f"{OPS} false SkyyPlayz"}, {"FAKE_GH_REPO": f"{OPS} true SomeoneElse"},
               {"FAKE_GH_REPO": "SkyyPlayz/Mythos-Other true SkyyPlayz"}, {"FAKE_GH_REPO": ""}, {"FAKE_GH_REPO_RC": "1"})
        n = 0
        for job, doc, _ in self.privlogs():
            for fake in bad:
                n += 1
                with open(os.path.join(self.box.log, "scan.log"), "w") as f:
                    f.write("PRIVATE-LINE\n")
                st = step(doc, job, "privlog")
                env = {"DATA_TOKEN": "tok-SENTINEL-9", "RUN_KEY": "9-1", "DATA_REPO": OPS, "LOG_BRANCH": "lanes-logs"}
                env.update(fake)
                r = self.box.run_step(st, env)
                self.assertEqual(r.returncode, 1, (job, fake, r.stdout, r.stderr))
                self.assertIn("::error title=Private log::the data repo is not a private SkyyPlayz repo", r.stdout)
                self.assertNotIn("PRIVATE", r.stdout + r.stderr)
                self.assertNotIn("tok-SENTINEL", r.stdout + r.stderr)
        self.assertEqual(n, 35)
        r = subprocess.run(["git", "--git-dir", self.bare, "rev-parse", "--verify", "-q", "lanes-logs"],
                           capture_output=True, env=self.box.env({}))
        self.assertNotEqual(r.returncode, 0)  # nothing was pushed by any of them

    def test_only_fixed_allowlisted_titles_are_public(self):
        # R3 (Shield-Codex must-fix 1): a title that fits the old character class but is data stays private
        lines = ("::error title=Alice Smith notes::PRIVATE-1\n"
                 "::warning title=src/hooks/useMiniAgentChat.ts::PRIVATE-2\n"
                 "::error title=PROOF author::PRIVATE-3\n"
                 "::warning title=Engine WAKE (gate)::PRIVATE-4\n"
                 "::error title=Data repo engine-state is behind Engine's::PRIVATE-5\n"
                 "::error title=Claude login failed ::PRIVATE-6\n"      # a trailing space is another title
                 "::error title=proof author::PRIVATE-7\n"              # case matters
                 "::error title=PROOF author and more::PRIVATE-8\n")
        for job, doc, jobname in self.privlogs():
            with open(os.path.join(self.box.log, "scan.log"), "w") as f:
                f.write(lines)
            r = self.privlog(job, doc=doc, key=f"7-{job}")
            self.assertEqual(r.returncode, 0, (job, r.stdout, r.stderr))
            self.assertEqual(sorted(l for l in r.stdout.splitlines() if l.startswith("::")),
                             ["::error title=Data repo engine-state is behind Engine's::details are in the private log",
                              "::error title=PROOF author::details are in the private log",
                              "::warning title=Engine WAKE (gate)::details are in the private log"], job)
            self.assertNotIn("PRIVATE", r.stdout + r.stderr, job)
            self.assertNotIn("Alice", r.stdout, job)
            self.assertIn("Alice Smith notes", self.logged(f"runs/7-{job}/{jobname}/scan.log"))  # private copy is whole

    def test_every_allowlisted_title_is_fixed_text_and_the_same_in_all_privlog_steps(self):  # fix6: covers all 10 privlog copies
        # #1967 round 3 (Shield FB-10): the added build-scan/build/watch copies re-check the host before each push;
        # apart from that pinned block their private-log text is the same as every other copy.
        texts = {(between(st["run"], "# PRIVLOG-BEGIN", "# PRIVLOG-END").replace(between(st["run"], "# HOSTCHECK-BEGIN", "# HOSTCHECK-END") + "\n", "")
                  if "# HOSTCHECK-BEGIN" in st["run"] else between(st["run"], "# PRIVLOG-BEGIN", "# PRIVLOG-END")).replace(PRIVLOG_HOST_RECHECK, "")
                 for doc in (LANES_DOC, KEYLESS_DOC) for _, _, st in all_steps(doc) if st.get("id") == "privlog"}
        texts = {without_abs_tools(without_clean(t)) for t in texts}  # fix4 split: apart from CLEANTOOLS; fix6: and /usr/bin/ on new copies
        self.assertEqual(len(texts), 1)
        text = texts.pop()
        self.assertNotIn("[A-Za-z0-9 ()._/-]", text)  # the old character class republished any such title
        case = text[text.index("case \"$title\" in"):text.index("echo \"${line}")]
        titles = re.findall(r'"([^"]+)"', case)
        self.assertGreaterEqual(len(titles), 10)
        for tt in titles[1:]:
            self.assertNotRegex(tt, r"[$`*?\[\]\\]", tt)

    def test_missing_token_fails_loud(self):
        with open(os.path.join(self.box.log, "a.log"), "w") as f:
            f.write("x\n")
        r = self.privlog("act", token="")
        self.assertEqual(r.returncode, 1)
        self.assertIn("::error title=Private log::MYTHOS_DATA_TOKEN is not set", r.stdout)

    def test_large_logs_keep_the_tail(self):
        with open(os.path.join(self.box.log, "gate-pass.log"), "w") as f:
            f.write("HEAD-LINE\n" + "x" * (6 * 1024 * 1024) + "\nTAIL-LINE\n")
        r = self.privlog("gate")
        self.assertEqual(r.returncode, 0, r.stderr)
        got = self.logged("runs/5-1/gate/gate-pass.log")
        self.assertEqual(len(got.encode()), 5 * 1024 * 1024)
        self.assertTrue(got.endswith("TAIL-LINE\n"))

    def test_keyless_saves_its_suite_log(self):
        with open(os.path.join(self.box.log, "suite.log"), "w") as f:
            f.write("test_secret_name ... ok\n")
        r = self.privlog("tests", doc=KEYLESS_DOC)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("test_secret_name", self.logged("runs/5-1/keyless/suite.log"))


class RedactionBehaviour(Sandboxed):
    """The named steps run against fake scripts that print private text: none reaches the public log."""

    def setUp(self):
        super().setUp()
        st = os.path.join(self.box.root, "state")
        self.box.git("init", "-q", st)
        self.box.git("commit", "-q", "--allow-empty", "-m", "s", cwd=st)

    def check(self, job, key, extra=None, doc=LANES_DOC, rc=0, stdout_logged=True):
        env = {"MYTHOS_DATA_ROOT": os.path.join(self.box.root, "state"), "JOB_T0": str(int(time.time())),
               "MODE": "pass", "PR": "", "HAS_WRITE_TOKEN": "true", "FIX_ON": "on", "BASE": "HEAD",
               "GATE_APP_ID": "1", "INSTALLATION_ID": "2", "ROUND_RC": "0"}
        env.update(extra or {})
        open(self.box.out, "w").close()
        r = self.box.run_step(step(doc, job, key), env, doc["jobs"][job].get("env"))
        self.assertEqual(r.returncode, rc, (job, key, r.stdout, r.stderr))
        self.assertNotIn("PRIVATE", r.stdout + r.stderr, (job, key))
        if stdout_logged:  # a count step keeps stdout (one number) and logs stderr
            self.assertIn("PRIVATE-STDOUT", self.box.logs_text(), (job, key))
        self.assertIn("PRIVATE-STDERR", self.box.logs_text(), (job, key))
        return r, self.box.outputs()

    def test_scan(self):
        r, out = self.check("tick", "scan", {"FAKE_LINES": "#12 abc: candidate|#13 def: waiting (ci)"})
        self.assertEqual(out.get("work"), "true")
        self.assertIn("scan: 1 candidate(s), 1 waiting", r.stdout)

    def test_plan_scan(self):
        r, out = self.check("tick", "plan", {"FAKE_LINES": "work=2"})
        self.assertEqual(out.get("plan"), "true")

    def test_a_failing_fix_scan_prints_a_fixed_warning_and_keeps_its_output_private(self):
        # R3 (Shield-Codex must-fix 2): the warning had printed the captured stdout before it was validated
        r, out = self.check("tick", "fix", {"FAKE_RC": "3", "FAKE_LINES": "PRIVATE-PATH crew/x/secret.md"})
        self.assertIn("::warning title=Fix scan::exit 3; details are in the private log", r.stdout)
        self.assertNotIn("counted", r.stdout)
        self.assertEqual(out.get("fix"), "false")
        self.assertIn("PRIVATE-PATH", self.box.logs_text())  # kept, in the private log
        self.assertIn("PRIVATE-STDOUT", self.box.logs_text())

    def test_act_scan(self):
        r, out = self.check("tick", "act", {"FAKE_LINES": "3|#5: ready to arm"})
        self.assertEqual(out.get("act"), "true")

    def test_brother_seen_list_reason_stays_private(self):
        r, _ = self.check("tick", "Brother seen list")
        self.assertIn("refresh: no", r.stdout)

    def test_fix_scan_and_flow_and_publish(self):
        self.check("tick", "fix", stdout_logged=False)
        self.check("tick", "Flow step")
        self.check("tick", "Publish mythos/final-gate")
        self.check("publish", "Publish mythos/final-gate")

    def test_final_gate_pass(self):
        r, out = self.check("gate", "pass")
        self.assertEqual(out.get("rc"), "0")
        r, out = self.check("gate", "pass", {"FAKE_RC": "4"})
        self.assertEqual(out.get("rc"), "4")

    def test_plan_pass_fix_round_and_push(self):
        self.check("plan", "pass")
        self.check("fix", "round")
        os.makedirs(os.path.join(self.box.tmp, "fix-stage"))
        open(os.path.join(self.box.tmp, "fix-stage", "round.json"), "w").close()
        self.check("fix", "push")

    def test_act_steps(self):
        self.check("act", "proof")
        self.check("act", "Arm auto-merge")

    def test_keyless_suite_output_private_and_failure_loud(self):
        code = os.path.join(self.box.root, "code")
        st = step(KEYLESS_DOC, "tests", "Run the engine test suite")
        r = self.box.run_step(st)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("PRIVATE", r.stdout + r.stderr)
        self.assertIn("PRIVATE-STDOUT", self.box.logs_text())
        r = self.box.run_step(st, {"FAKE_RC": "1"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("engine suite: exit 1", r.stdout)
        self.assertTrue(os.path.isdir(code))

    def test_keyless_missing_secret_fails_loud(self):
        st = step(KEYLESS_DOC, "tests", "Secrets present")
        for read, data in (("false", "true"), ("true", "false")):
            r = self.box.run_step(st, {"HAS_READ": read, "HAS_DATA": data})
            self.assertEqual(r.returncode, 1)
            self.assertIn("::error title=Keyless secrets::", r.stdout)
        r = self.box.run_step(st, {"HAS_READ": "true", "HAS_DATA": "true"})
        self.assertEqual(r.returncode, 0)


# ================================================================ R2 (gate @ ec9c0868): fail-closed lines, each red on delete
# A script that records its argv and prints exactly FAKE_STDOUT (no private text): for argv and count checks.
ARGV_SCRIPT = r"""import json, os, sys
with open(os.environ["FAKE_ARGV_LOG"], "a") as f:
    f.write(json.dumps([os.path.basename(sys.argv[0])] + sys.argv[1:]) + "\n")
sys.stdout.write(os.environ.get("FAKE_STDOUT", ""))
sys.exit(int(os.environ.get("FAKE_RC", "0")))
"""

# $PY for steps that run inline heredocs: `$PY -` reads the heredoc and fails (FAKE_HEREDOC_RC) when it contains one
# of the |-separated FAKE_HEREDOC_FAIL markers, else passes; any other argv runs the real interpreter.
# R7: steps hand Engine scripts a scrubbed env (XPY: env -i), so the box's $PY loads the test fixture (FAKE_* and a
# test's PYTHONPATH, saved by Box.bash) from the box's file; a value the real env sets wins. No other name is loaded.
PY_FIXTURE = r"""import json as _json, os as _os
try:
    _fix = _json.load(open(@FAKE_ENV_FILE@))
except (OSError, ValueError):
    _fix = {}
for _k, _v in _fix.items():
    if _k == "FAKE_PYTHONPATH":
        _os.environ.setdefault("PYTHONPATH", _v)
    elif _k.startswith("FAKE_"):
        _os.environ.setdefault(_k, _v)
"""

FAKE_PY = r"""import os, sys
if sys.argv[1:2] == ["-"]:
    src = sys.stdin.read()
    for frag in os.environ.get("FAKE_HEREDOC_FAIL", "").split("|"):
        if frag and frag in src:
            print("heredoc failed: " + frag)
            sys.exit(int(os.environ.get("FAKE_HEREDOC_RC", "1")))
    print("heredoc ok")
    sys.exit(0)
os.execv(REAL, [REAL] + sys.argv[1:])
"""

# Imported by every Python the steps start (PYTHONPATH): records whether a token sentinel is in that process's env.
SITECUSTOMIZE = r"""import os, sys
_log = os.environ.get("FAKE_ENV_LOG")
if _log:
    seen = any("SENTINEL" in v for v in os.environ.values())
    with open(_log, "a") as f:
        f.write(f"{os.path.basename(sys.argv[0] if sys.argv and sys.argv[0] else '-')} {'seen' if seen else 'clean'}\n")
"""


class FailClosedFixture(Sandboxed):
    """FailClosedBehaviour's sandbox: a state repo, fake $PY, argv-logging scripts, run_named (no tests here)."""

    def setUp(self):
        super().setUp()
        b = self.box
        st = os.path.join(b.root, "state")
        b.git("init", "-q", st)
        b.git("commit", "-q", "--allow-empty", "-m", "s", cwd=st)
        self.argv_log = os.path.join(b.root, "argv-log")
        self.fakepy = os.path.join(b.bin, "fakepy")
        with open(self.fakepy, "w") as f:
            f.write(f"#!{sys.executable}\nREAL = {sys.executable!r}\n" + b.py_fixture() + FAKE_PY)
        os.chmod(self.fakepy, 0o755)
        with open(os.path.join(b.root, "code", "scripts", "nogrok_exec.py"), "w") as f:
            f.write("import os, sys\nprint('selftest')\nsys.exit(int(os.environ.get('FAKE_EXEC_RC', '0')))\n")

    def script(self, rel, body=ARGV_SCRIPT):
        with open(os.path.join(self.box.root, "code", "scripts", rel), "w") as f:
            f.write(body)

    def run_named(self, job, key, extra=None):
        env = {"MYTHOS_DATA_ROOT": os.path.join(self.box.root, "state"), "JOB_T0": str(int(time.time())),
               "MODE": "pass", "PR": "", "FIX_ON": "on", "FAKE_ARGV_LOG": self.argv_log,
               "GATE_APP_ID": "1", "INSTALLATION_ID": "2", "ROUND_RC": "0"}
        env.update(extra or {})
        open(self.box.out, "w").close()
        return self.box.run_step(step(LANES_DOC, job, key), env, LANES_DOC["jobs"][job].get("env"))

    def argvs(self):
        if not os.path.exists(self.argv_log):
            return []
        with open(self.argv_log) as f:
            got = [json.loads(l) for l in f.read().splitlines()]
        os.remove(self.argv_log)
        return got



class FailClosedBehaviour(FailClosedFixture):
    """Probe must-fix 1-4 and Critic/Shield must-fix 1, 2, 4: each fail-closed line has a behaviour test that goes red
    when the line is deleted (tools/mutants: writer1958-r2 proof)."""

    # ---- must-fix 1: preflight / selftest subshells
    def preflight(self, job, key, **fake):
        env = {"PY": self.fakepy, "MYTHOS_DATA_ROOT": os.path.join(self.box.tmp, "pre"), "NOGROK_HOME": self.box.root}
        env.update(fake)
        return self.run_named(job, key, env)

    def test_a_failed_preflight_check_is_never_masked_by_a_later_passing_one(self):
        # gate: sandbox selftest, then the pidfd assertion, then the Probe boundary (the last one passes)
        for fake, rc in (({}, 0), ({"FAKE_EXEC_RC": "5"}, 5), ({"FAKE_HEREDOC_FAIL": "group_pidfd_ok"}, 1),
                         ({"FAKE_HEREDOC_FAIL": "PT.preflight", "FAKE_HEREDOC_RC": "3"}, 3)):
            with self.subTest(job="gate", fake=fake):
                r = self.preflight("gate", "Preflight", **fake)
                self.assertEqual(r.returncode, rc, (r.stdout, r.stderr))
                self.assertIn(f"preflight: exit {rc}", r.stdout)
                self.assertNotIn("heredoc", r.stdout)  # output stays in the private log
        for (job, key, mark, word) in (("fix", "Preflight", "launch_ok", "preflight"),
                                       ("tick", "Selftest", "load_app", "selftest")):
            for fake, rc in (({}, 0), ({"FAKE_HEREDOC_FAIL": mark, "FAKE_HEREDOC_RC": "4"}, 4)):
                with self.subTest(job=job, fake=fake):
                    r = self.preflight(job, key, **fake)
                    self.assertEqual(r.returncode, rc, (r.stdout, r.stderr))
                    self.assertIn(f"{word}: exit {rc}", r.stdout)  # S7: set +e must stay, or this echo never runs

    def test_no_set_e_subshell_is_tested_by_or_and(self):
        # bash ignores `set -e` inside a ( ) that is the left side of || / && or an if/while condition
        n = 0
        for doc in (LANES_DOC, KEYLESS_DOC):
            for name, _, st in all_steps(doc):
                lines = (st.get("run") or "").splitlines()
                for i, line in enumerate(lines):
                    if line.strip().startswith("( set -e"):
                        n += 1
                        self.assertNotRegex("\n".join(lines[max(0, i - 1):i + 1]), r"\b(if|while|until)\b|&&\s*$|\|\|\s*$",
                                            (name, st.get("name")))
                        close = next(l for l in lines[i + 1:] if l.startswith(")"))
                        self.assertNotRegex(close, r"\|\||&&", (name, st.get("name")))
        self.assertEqual(n, 3)

    def test_preflight_and_selftest_heredocs_keep_their_asserts(self):
        # The behaviour tests use a fake $PY that does not execute the heredoc body, so deleting an assert
        # inside one stays green unless we pin the text. These are the fail-closed checks a live runner runs.
        # Each pin is a LINE-ANCHORED regex (a heredoc body sits at column 0 in the parsed `run`): a substring
        # test passes on `# assert ...`, which keeps the text and disables the check (Probe HARD-2).
        def has_assert(run, tail):
            return re.search(r"(?m)^[ \t]*assert " + tail, run) is not None

        gate = step(LANES_DOC, "gate", "Preflight")["run"]
        tick = step(LANES_DOC, "tick", "Selftest")["run"]
        fix = step(LANES_DOC, "fix", "Preflight")["run"]
        pins = (
            (gate, r'ok or not cfg\["parallel"\], "parallel mode needs Linux >= 6\.9 group pidfd signals; nothing gated"$'),
            (gate, r'ok, "Probe sandbox boundary: " \+ "; "\.join\(fails\[:8\]\)$'),
            (tick, r'isinstance\(pulls, list\), f"gh_ro read failed \(\{gh_ro\.LAST_ERROR\[0\]\}\)"$'),
            (tick, r"tok, why$"),
            (fix, r'E\.launch_ok\(run=True\), "nogrok_exec sandbox selftest failed; no fix round"$'),
        )
        for run, tail in pins:
            with self.subTest(tail=tail):
                self.assertTrue(has_assert(run, tail), tail)
        # the matcher itself: a commented-out, indented-comment or neutered line must not count, a real one must
        probe = 'assert ok or not cfg["parallel"], "m"'
        tail = r'ok or not cfg\["parallel"\], "m"$'
        for text, want in ((probe, True), ("  " + probe, True), ("# " + probe, False), ("  # " + probe, False),
                           ("#" + probe, False), ("assert True  # " + probe[7:], False), ("x = '" + probe, False)):
            self.assertEqual(has_assert("a\n" + text + "\nb", tail), want, text)

    # ---- Probe must-fix 1: host check
    def test_another_engine_host_turns_a_pass_off(self):
        self.script("engine_host.py", 'import os\nprint(os.environ["FAKE_HOST"])\n')
        for mode, host, want in (("pass", "box", "off"), ("pass", "actions", "pass"), ("dry-run", "box", "dry-run")):
            with self.subTest(mode=mode, host=host):
                r = self.run_named("tick", "mode", {"IN_MODE": mode, "IN_PR": "", "FAKE_HOST": host})
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(self.box.outputs().get("mode"), want)
                self.assertEqual("Engine host is box" in r.stdout, want == "off")

    def test_the_tick_mode_step_carries_the_pr(self):
        # HARD-2 / f2-mode-step-pr-dropped: `echo "pr=$pr"` must write admit's PR, not an empty value
        self.script("engine_host.py", 'print("actions")\n')
        st = step(LANES_DOC, "tick", "mode")
        self.assertEqual(st["env"]["IN_PR"], "${{ needs.admit.outputs.pr }}")
        for pr in ("1958", ""):
            with self.subTest(pr=pr):
                r = self.run_named("tick", "mode", {"IN_MODE": "pass", "IN_PR": pr})
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(self.box.outputs().get("pr"), pr)
                self.assertEqual(self.box.outputs().get("mode"), "pass")

    # ---- Probe must-fix 2: exit codes pass up
    def test_engine_script_exit_codes_fail_the_step(self):
        os.makedirs(os.path.join(self.box.tmp, "fix-stage"))
        open(os.path.join(self.box.tmp, "fix-stage", "round.json"), "w").close()
        cases = (("tick", "Flow step", "flow step"), ("tick", "Publish mythos/final-gate", "publish"),
                 ("publish", "Publish mythos/final-gate", "publish"), ("act", "proof", "proof"),
                 ("act", "Arm auto-merge", "arm"), ("fix", "push", "fix push"))
        for job, key, word in cases:
            for rc in ("0", "5"):
                with self.subTest(job=job, key=key, rc=rc):
                    r = self.run_named(job, key, {"FAKE_RC": rc})
                    self.assertEqual(r.returncode, int(rc), (r.stdout, r.stderr))
                    self.assertIn(f"{word}: exit {rc}", r.stdout)

    # ---- Probe must-fix 3: result steps
    def test_result_steps_fail_on_a_failed_pass(self):
        for job, key in (("gate", "Pass result"), ("plan", "Pass result"), ("fix", "Round result")):
            for rc, want in (("0", 0), ("4", 1), ("", 1)):
                with self.subTest(job=job, rc=rc):
                    r = self.run_named(job, key, {"RC": rc})
                    self.assertEqual(r.returncode, want, (r.stdout, r.stderr))
        r = self.run_named("plan", "Pass result", {"RC": "0", "PLAN_CLAUDE_LOGIN": "failed"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("::error title=Claude login failed::", r.stdout)

    # ---- must-fix 4: a failed fix scan never opens the fix job
    def test_a_failed_fix_scan_never_emits_fix_true(self):
        self.script("nogrok_autofix.py")
        for out, rc, want in (("3\n", "0", "true"), ("3\n", "2", "false"), ("0\n", "0", "false"), ("x\n", "0", "false")):
            with self.subTest(out=out, rc=rc):
                r = self.run_named("tick", "fix", {"FAKE_STDOUT": out, "FAKE_RC": rc})
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(self.box.outputs().get("fix"), want)
                self.assertEqual("::warning title=Fix scan::" in r.stdout, rc != "0")

    # ---- must-fix 2: a one-PR dispatch touches only that PR
    PR_CALLS = (("tick", "Flow step", "nogrok_flow_step.py", ["--live"]),
                ("tick", "act", "nogrok_engine_arm.py", []),
                ("tick", "fix", "nogrok_autofix.py", ["--count"]),
                ("tick", "scan", "nogrok_final_gate.py", ["scan"]),
                ("gate", "pass", "nogrok_final_gate.py", ["--live"]),
                ("act", "proof", "nogrok_engine_proof.py", ["--post"]),
                ("act", "Arm auto-merge", "nogrok_engine_arm.py", ["--live"]),
                ("fix", "round", "nogrok_autofix.py", ["--live", "--stage", "<stage>"]))

    def test_a_one_pr_pass_gives_every_live_script_that_pr(self):
        for job, key, script, args in self.PR_CALLS:
            self.script(script)
            self.script("nogrok_engine_proof.py")
            for pr in ("1958", ""):
                with self.subTest(job=job, key=key, pr=pr):
                    r = self.run_named(job, key, {"PR": pr, "FAKE_STDOUT": "0\n"})
                    self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                    got = [a for a in self.argvs() if a[0] == script]
                    self.assertEqual(len(got), 1, got)
                    want = [script] + [os.path.join(self.box.tmp, "fix-stage") if a == "<stage>" else a for a in args]
                    self.assertEqual(got[0], want + (["--pr", pr] if pr else []))
        for job, key, _, _ in self.PR_CALLS:  # the PR value is admit's (via the tick), never a second input
            src = step(LANES_DOC, job, key)["env"]["PR"]
            self.assertEqual(src, "${{ steps.mode.outputs.pr }}" if job == "tick" else "${{ needs.tick.outputs.pr }}")

    def test_a_one_pr_pass_runs_no_unscoped_stage(self):
        # publish (no PR filter in Engine), plan (issues) and chain (queues an unscoped run) stay off for one PR
        for job in ("publish", "plan", "chain"):
            # the evaluator's subset has no contains(fromJSON(...)): spelled out as the same string test
            expr = re.sub(r"""contains\(fromJSON\('\["success","skipped"\]'\), ([\w.]+)\)""",
                          r"(\1 == 'success' || \1 == 'skipped')", str(LANES_DOC["jobs"][job]["if"]))
            ctx = base_ctx()
            ctx.update({"needs.admit.outputs.chain": "on", "needs.plan.result": "success",
                        "needs.plan.outputs.changed": "true", "needs.plan.outputs.pushed": "true",
                        "needs.act.result": "success", "needs.tick.outputs.plan_busy": "false"})
            self.assertTrue(job_runs(expr, ctx), job)
            ctx["needs.tick.outputs.pr"] = "1958"
            self.assertFalse(job_runs(expr, ctx), job)
        st = step(LANES_DOC, "tick", "Publish mythos/final-gate")
        ctx = base_ctx()
        self.assertTrue(step_runs(st, ctx))
        ctx["steps.mode.outputs.pr"] = "1958"
        self.assertFalse(step_runs(st, ctx))
        for job in ("gate", "act", "fix"):  # these scope themselves (--pr) and still run
            self.assertNotIn("outputs.pr ==", cond(LANES_DOC["jobs"][job]), job)
        # R6 (Codex Critic C4): the tick's repo-wide plan scan is off for one PR too (R6OnePrPlanScan runs the script)
        st = step(LANES_DOC, "tick", "plan")
        ctx = base_ctx()
        self.assertTrue(step_runs(st, ctx))
        ctx["steps.mode.outputs.pr"] = "1958"
        self.assertFalse(step_runs(st, ctx))

    def test_the_fix_job_needs_a_positive_scan(self):
        # HARD-3 / f4: dropping needs.tick.outputs.fix == 'true' from the fix job `if` must go red
        expr = str(LANES_DOC["jobs"]["fix"]["if"])
        ctx = base_ctx()
        self.assertTrue(job_runs(expr, ctx))
        for v in ("false", "", "true "):
            ctx["needs.tick.outputs.fix"] = v
            self.assertFalse(job_runs(expr, ctx), v)
        self.assertIn("needs.tick.outputs.fix == 'true'", cond(LANES_DOC["jobs"]["fix"]))


class AdmitDataRepo(Sandboxed):
    """Shield-Codex must-fix 1 (R2 must-fix 3): admit reads the data repo back before any job consumes its state."""
    BASE = AdmitBehaviour.BASE
    LIVE = AdmitBehaviour.LIVE
    admit = AdmitBehaviour.admit

    def test_only_the_private_skyyplayz_data_repo_admits(self):
        bad = ({"FAKE_GH_REPO": f"{OPS} false SkyyPlayz"}, {"FAKE_GH_REPO": f"{OPS} true SomeoneElse"},
               {"FAKE_GH_REPO": "SkyyPlayz/Mythos-Other true SkyyPlayz"}, {"FAKE_GH_REPO": ""},
               {"FAKE_GH_REPO_RC": "1"}, {"DATA_TOKEN": ""})
        for kw in bad:
            for ev in ({}, {"EVENT": "workflow_dispatch", "MODE": "pass", "PR": "1958"}):
                with self.subTest(kw=kw, ev=ev):
                    r, out = self.admit(self.LIVE, **dict(ev, **kw))
                    self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                    self.assertIn("::error title=Lanes admit::", r.stdout)
                    self.assertNotIn("enabled", out)
                    self.assertNotIn("SENTINEL", r.stdout + r.stderr)
        r, out = self.admit(self.LIVE, FAKE_GH_REPO=f"{OPS.lower()} true skyyplayz")
        self.assertEqual((r.returncode, out.get("enabled")), (0, "true"), r.stdout + r.stderr)
        self.assertIn(f"api repos/{OPS} --jq", open(self.box.ghlog).read())

    def test_admit_jq_reads_private_and_owner_from_the_repo_payload(self):
        # Probe f3: the gh stub used to return a canned string, so deleting `.private` or `.owner.login` from
        # the jq filter stayed green. This runs admit's own --jq against fixture JSON.
        def payload(**kw):
            body = {"full_name": OPS, "private": True, "owner": {"login": "SkyyPlayz"}}
            body.update(kw)
            return json.dumps(body)
        r, out = self.admit(self.LIVE, FAKE_GH_REPO_JSON=payload())
        self.assertEqual((r.returncode, out.get("enabled")), (0, "true"), r.stdout + r.stderr)
        for body in (payload(private=False), payload(owner={"login": "SomeoneElse"}),
                     payload(full_name="SkyyPlayz/Mythos-Other"),
                     json.dumps({"full_name": OPS, "owner": {"login": "SkyyPlayz"}})):  # private missing
            with self.subTest(body=body):
                r, out = self.admit(self.LIVE, FAKE_GH_REPO_JSON=body)
                self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                self.assertNotIn("enabled", out)

    def test_no_read_when_admit_exits_without_work(self):
        r, out = self.admit({"MYTHOS_LANES_HOST": "engine"}, FAKE_GH_REPO_RC="1")
        self.assertEqual(r.returncode, 0)
        self.assertNotIn(f"api repos/{OPS} ", open(self.box.ghlog).read())


class TokenAndLogCopy(PersistFixture):
    """R2 must-fix 5 and 6 (Shield-Codex 3/4) and Probe must-fix 4: persist and private log."""

    def setUp(self):
        super().setUp()
        self.site = os.path.join(self.box.root, "site")
        os.makedirs(self.site)
        with open(os.path.join(self.site, "sitecustomize.py"), "w") as f:
            f.write(SITECUSTOMIZE)
        self.envlog = os.path.join(self.box.root, "env-log")
        self.ops_logs = None

    def py_seen(self):
        with open(self.envlog) as f:
            rows = [l.split() for l in f.read().splitlines()]
        os.remove(self.envlog)
        return [r for r in rows if r[0] != "gh"]  # the gh stub gets the token on purpose (GH_TOKEN, one command)

    def test_no_python_in_persist_ever_sees_the_data_token(self):
        for job in STATE_JOBS:
            with self.subTest(job=job):
                self.box.git("fetch", "-q", "origin", cwd=self.state)
                self.box.git("reset", "-q", "--hard", "origin/engine-state", cwd=self.state)
                self.write(job, name="tok.json")
                r, out = self.pack_and_persist(job, {"PYTHONPATH": self.site, "FAKE_ENV_LOG": self.envlog})
                self.assertEqual((r.returncode, out.get("pushed")), (0, "true"), r.stdout + r.stderr)
                rows = self.py_seen()
                ran = {r[0] for r in rows}
                self.assertTrue({"engine_state.py"} <= ran, rows)  # apply and list ran (not vacuous)
                self.assertEqual([r for r in rows if r[1] != "clean"], [], rows)

    def test_a_failed_list_or_add_fails_and_pushes_nothing(self):
        for job in STATE_JOBS:
            for fake in ({"FAKE_LIST_RC": "1"}, {"FAKE_LIST_EXTRA": f"data/{job}/missing.json"}):
                with self.subTest(job=job, fake=fake):
                    self.box.git("fetch", "-q", "origin", cwd=self.state)
                    self.box.git("reset", "-q", "--hard", "origin/engine-state", cwd=self.state)
                    name = f"list-{len(fake['FAKE_LIST_RC'] if 'FAKE_LIST_RC' in fake else 'xx')}.json"
                    self.write(job, name=name)
                    r, out = self.pack_and_persist(job, fake)
                    self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                    self.assertIn("persist: list or add failed", r.stdout)
                    self.assertNotIn("pushed", out)
                    self.assertFalse(self.origin_has(f"data/{job}/{name}"))

    # ---- private log (all seven copies)
    def privlog_env(self, key, **extra):
        env = {"DATA_TOKEN": "tok-SENTINEL-5", "RUN_KEY": key, "DATA_REPO": OPS, "LOG_BRANCH": "lanes-logs"}
        env.update(extra)
        return env

    def log_tree(self):
        r = subprocess.run(["git", "--git-dir", self.bare, "ls-tree", "-r", "--name-only", "lanes-logs"],
                           capture_output=True, text=True, env=self.box.env({}))
        return r.stdout.splitlines() if r.returncode == 0 else None

    def show(self, path):
        return subprocess.run(["git", "--git-dir", self.bare, "show", f"lanes-logs:{path}"], capture_output=True,
                              text=True, env=self.box.env({})).stdout

    def privlog_steps(self):
        for job in LOG_JOBS:
            yield job, LANES_DOC
        yield "tests", KEYLESS_DOC

    def test_the_private_log_never_follows_a_symlink(self):
        secret = os.path.join(self.box.root, "runner-file")
        with open(secret, "w") as f:
            f.write("RUNNER-SECRET\n::error title=PROOF author::RUNNER-SECRET-2\n")  # an allowlisted title too
        for f in os.listdir(self.box.log):
            os.remove(os.path.join(self.box.log, f))
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("kept\n")
        os.symlink(secret, os.path.join(self.box.log, "evil.log"))
        os.symlink(secret, os.path.join(self.box.log, "evil-noext"))
        os.mkdir(os.path.join(self.box.log, "sub.log"))  # not a regular file: left out, never an error
        os.mkfifo(os.path.join(self.box.log, "pipe.log"))
        for i, (job, doc) in enumerate(self.privlog_steps()):
            with self.subTest(job=job):
                r = self.box.run_step(step(doc, job, "privlog"), self.privlog_env(f"8-{i}"))
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertNotIn("PROOF author", r.stdout)  # a linked file's titles are not read either
                tree = [p for p in self.log_tree() if f"/8-{i}/" in p]
                self.assertEqual([p.rsplit("/", 1)[1] for p in tree], ["scan.log"], tree)
                self.assertEqual(self.show(tree[0]), "kept\n")
        all_text = "".join(self.show(p) for p in self.log_tree())
        self.assertNotIn("RUNNER-SECRET", all_text)

    def test_a_log_that_cannot_be_read_saves_nothing(self):
        if os.geteuid() == 0:
            self.skipTest("root reads a mode-000 file; CI runners are not root")
        with open(os.path.join(self.box.log, "a.log"), "w") as f:
            f.write("whole\n")
        bad = os.path.join(self.box.log, "b.log")
        with open(bad, "w") as f:
            f.write("PRIVATE-TAIL\n")
        os.chmod(bad, 0)
        self.addCleanup(os.chmod, bad, 0o600)
        for i, (job, doc) in enumerate(self.privlog_steps()):
            with self.subTest(job=job):
                r = self.box.run_step(step(doc, job, "privlog"), self.privlog_env(f"9-{i}"))
                self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                self.assertIn("::error title=Private log::cannot copy this job's logs; nothing was saved", r.stdout)
                self.assertIsNone(self.log_tree())  # no commit, no partial or empty tail, no branch
                self.assertNotIn("PRIVATE", r.stdout + r.stderr)

    def test_no_python_in_the_private_log_sees_the_data_token(self):
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("x\n")
        for i, (job, doc) in enumerate(self.privlog_steps()):
            with self.subTest(job=job):
                r = self.box.run_step(step(doc, job, "privlog"),
                                      self.privlog_env(f"6-{i}", PYTHONPATH=self.site, FAKE_ENV_LOG=self.envlog))
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                rows = self.py_seen()
                self.assertTrue(rows, "the copy ran under Python")
                self.assertEqual([r for r in rows if r[1] != "clean"], [], rows)
                self.assertIn("private log: saved", r.stdout)

    def test_the_token_reaches_git_and_gh_only_through_a_one_command_env(self):
        for doc in (LANES_DOC, KEYLESS_DOC):
            for name, _, st in all_steps(doc):
                if st.get("id") not in ("persist", "privlog"):
                    continue
                run = st["run"]
                # fix12: the build Private log's screen verifier (fixed python, no token) runs before the hand-off
                vs = run.find('# fix12: re-check identity (regular, owner, 0600, one link)')
                if vs >= 0:
                    mk = chr(39) + ' "$screen" && sok=1\n'
                    ve = run.index(mk, vs) + len(mk)
                    run = run[:vs] + run[ve:]
                run = run.replace('export -n DATA_TOKEN', 'export -n DROPPED', 1)  # fix12: unexport, not a use
                first = run.index('data_token="${DATA_TOKEN:-}"; unset DATA_TOKEN')
                for m in re.finditer(r"python3|\$PY\b", run):
                    self.assertGreater(m.start(), first, (name, st["id"]))
                self.assertEqual(clean_block(run), want_clean(name), (name, st["id"]))
                rest = "\n".join(l for l in without_blocks(run[first:]).splitlines() if not l.lstrip().startswith("#"))
                # after the unset, $DATA_TOKEN expands only inside the credential helper's own shell
                self.assertEqual(rest.count("$DATA_TOKEN"), rest.count('echo "password=$DATA_TOKEN"'), (name, st["id"]))
                self.assertIn('GH_TOKEN="$data_token" gh api', rest)
                # persist's helper is git "${giso[@]}" (R5: its own git dir); the private log's is git -C "$repo"
                self.assertRegex(rest, r'\{ DATA_TOKEN="\$data_token" git (-C |"\$\{giso\[@\]\}" )')
                self.assertEqual(rest.count("$data_token"), 2 + (1 if st["id"] == "privlog" else 0), (name, st["id"]))

# ================================================================ R5: Codex final-gate findings on 74bddb2c (fold 19)
ENGINE_SHA_RE = re.compile(r"[0-9a-f]{40}")
PASS_STEPS = (("gate", "pass", "nogrok_final_gate.py"), ("plan", "pass", "nogrok_engine_plan.py"),
              ("fix", "round", "nogrok_autofix.py"))
CLOCK_STEPS = (("gate", "Job clock"), ("plan", "Job clock"), ("fix", "Job clock"))
HOOKS = ("pre-commit", "commit-msg", "post-commit", "pre-push", "post-checkout", "post-merge", "pre-auto-gc")


class R5EngineVariables(Sandboxed):
    """Codex Critic 1 / Shield 2: a multiline (or lookalike) Engine variable can never act as a control switch."""
    BASE = AdmitBehaviour.BASE
    admit = AdmitBehaviour.admit
    LIVE = [("MYTHOS_LANES_HOST", "writer"), ("MYTHOS_ENGINE_SCHEDULE", "on")]

    def test_a_multiline_value_cannot_supply_a_switch(self):
        spoof = "x\nMYTHOS_LANES_HOST=writer\nMYTHOS_ENGINE_SCHEDULE=on\nMYTHOS_ENGINE_FIX=on\nMYTHOS_ENGINE_CHAIN=on"
        for pairs in ([("AAA_NOTES", spoof), ("MYTHOS_LANES_HOST", "engine"), ("MYTHOS_ENGINE_SCHEDULE", "on")],
                      [("AAA_NOTES", spoof), ("MYTHOS_ENGINE_SCHEDULE", "on")],
                      [("AAA_NOTES", "MYTHOS_LANES_HOST=writer"), ("MYTHOS_ENGINE_SCHEDULE", "on")],
                      [("AAA_TAB", "z\tMYTHOS_LANES_HOST\t\"writer\""), ("MYTHOS_ENGINE_SCHEDULE", "on")],
                      [("MYTHOS_LANES_HOST_OLD", "writer"), ("MYTHOS_ENGINE_SCHEDULE", "on")],
                      [("XMYTHOS_LANES_HOST", "writer"), ("MYTHOS_ENGINE_SCHEDULE", "on")]):
            with self.subTest(pairs=pairs):
                r, out = self.admit(pairs)
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertNotIn("enabled", out)
                self.assertIn("not writer", r.stdout)
        # a live host whose fix/chain switch is only "set" by another variable's extra lines stays off
        r, out = self.admit([("AAA_NOTES", spoof)] + self.LIVE)
        self.assertEqual((r.returncode, out.get("enabled"), out.get("fix"), out.get("chain")), (0, "true", "off", "off"),
                         r.stdout + r.stderr)
        r, out = self.admit(self.LIVE + [("MYTHOS_ENGINE_FIX", "on"), ("MYTHOS_ENGINE_CHAIN", "on")])
        self.assertEqual((out.get("enabled"), out.get("fix"), out.get("chain")), ("true", "on", "on"))

    def test_a_malformed_or_repeated_switch_fails_admit(self):
        for name, value in (("MYTHOS_LANES_HOST", "writer\n"), ("MYTHOS_LANES_HOST", "writer\nengine"),
                            ("MYTHOS_ENGINE_FIX", "on\nx"), ("MYTHOS_ENGINE_CHAIN", 'o"n'), ("MYTHOS_ENGINE_SCHEDULE", "on\t"),
                            ("MYTHOS_LANES_HOST", "wri ter"), ("MYTHOS_ENGINE_FIX", "on\\n")):
            with self.subTest(name=name, value=value):
                pairs = [(k, v) for k, v in self.LIVE if k != name] + [(name, value)]
                r, out = self.admit(pairs)
                self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                self.assertIn(f"::error title=Lanes admit::Engine variable {name} is repeated or not a plain one-line "
                              "value; nothing runs", r.stdout)
                self.assertNotIn("enabled", out)
        r, out = self.admit(self.LIVE + [("MYTHOS_ENGINE_CHAIN", "on"), ("MYTHOS_ENGINE_CHAIN", "on")])
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("MYTHOS_ENGINE_CHAIN is repeated", r.stdout)
        self.assertNotIn("enabled", out)

    def test_the_read_is_one_record_per_variable(self):
        run = between(step(LANES_DOC, "admit", "gate")["run"], "# ADMIT-BEGIN", "# ADMIT-END")
        self.assertIn("""--jq '.variables[] | "\\(.name)\\t\\(.value | tojson)"'""", run)
        self.assertIn("""awk -F '\\t' -v want="$1" '$1 == want { print $2 }'""", run)
        self.assertNotIn("sed -n \"s/^$1=", run)


class R5NoMaskedSubstitution(PersistFixture):
    """Codex Critic 2: the state base (gate, plan, fix, tick) and the job clock are read on their own and checked."""

    def run_pass(self, job, key, extra=None):
        env = {"MYTHOS_DATA_ROOT": self.state, "PR": "", "MODE": "pass", "JOB_T0": str(int(time.time()))}
        env.update(extra or {})
        open(self.box.out, "w").close()
        return self.box.run_step(step(LANES_DOC, job, key), env, LANES_DOC["jobs"][job].get("env"))

    def ran(self, script):
        return f"PRIVATE-STDOUT {script}" in self.box.logs_text()

    def test_a_good_base_is_written_and_the_pass_runs(self):
        head = self.box.git("rev-parse", "HEAD", cwd=self.state).stdout.strip()
        for job, key, script in PASS_STEPS:
            with self.subTest(job=job):
                r = self.run_pass(job, key)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(self.box.outputs().get("base"), head)
                self.assertTrue(self.ran(script))

    def test_a_failed_base_read_stops_each_pass_before_it_starts(self):
        os.rename(os.path.join(self.state, ".git"), os.path.join(self.state, ".git-off"))
        self.addCleanup(os.rename, os.path.join(self.state, ".git-off"), os.path.join(self.state, ".git"))
        for job, key, script in PASS_STEPS:
            with self.subTest(job=job):
                r = self.run_pass(job, key)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("::error title=State base::cannot read the engine-state base commit", r.stdout)
                self.assertNotIn("base", self.box.outputs())
                self.assertFalse(self.ran(script), f"{script} ran without a base")
        open(self.box.out, "w").close()
        r = self.box.run_step(step(LANES_DOC, "tick", "pack"), {}, LANES_DOC["jobs"]["tick"].get("env"))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("::error title=State base::", r.stdout)
        self.assertNotIn("changed", self.box.outputs())

    def test_a_bad_job_clock_stops_each_pass(self):
        for t0 in ("", "12a", " "):
            for job, key, script in PASS_STEPS:
                with self.subTest(job=job, t0=t0):
                    r = self.run_pass(job, key, {"JOB_T0": t0})
                    self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                    self.assertIn("::error title=Job clock::", r.stdout)
                    self.assertFalse(self.ran(script))

    def test_the_job_clock_step_fails_when_date_fails(self):
        for job, key in CLOCK_STEPS:
            with self.subTest(job=job):
                open(self.box.envf, "w").close()
                r = self.box.run_step(step(LANES_DOC, job, key), {})
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertRegex(open(self.box.envf).read(), r"^JOB_T0=\d+\n$")
        date = os.path.join(self.box.bin, "date")
        with open(date, "w") as f:
            f.write("#!/bin/sh\necho 'date: clock read failed' >&2\nexit 1\n")
        os.chmod(date, 0o755)
        self.addCleanup(os.unlink, date)
        for job, key in CLOCK_STEPS:
            with self.subTest(job=job, date="fails"):
                open(self.box.envf, "w").close()
                r = self.box.run_step(step(LANES_DOC, job, key), {})
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("::error title=Job clock::", r.stdout)
                self.assertNotIn("JOB_T0", open(self.box.envf).read())

    def test_no_command_substitution_inside_an_echo_of_a_value(self):
        # the class, not only the cited line: no git, date, gh or Python call is expanded inside an echo argument
        bad = re.compile(r'\becho\b[^\n#]*\$\(\s*(git|date|gh|"\$PY"|\$PY|/usr/bin/python3|python3|TZ=)')
        for doc in (LANES_DOC, KEYLESS_DOC):
            for name, _, st in all_steps(doc):
                for line in str(st.get("run") or "").splitlines():
                    self.assertIsNone(bad.search(line), (name, st.get("name"), line))


class R5KeepOut(unittest.TestCase):
    """The pass keep-out budget: left is (JOB_T0 + N*60 - now)/60 from the checked now, and a too-small left skips."""

    # (job, step key, N minutes to the TERM deadline, skip if left < thresh, cap or None)
    CASES = (("gate", "pass", 335, 20, 330), ("plan", "pass", 55, 10, None), ("fix", "round", 125, 30, 120))

    def block(self, job, key, n, thresh):
        """The keep-out shell around the left= line, taken from the step as written in lanes.yml."""
        run = step(LANES_DOC, job, key)["run"]
        formula = f"left=$(( (JOB_T0 + {n} * 60 - now) / 60 ))"
        start = run.index('if ! now="$(date +%s)"')
        i = run.index(f'if [ "$left" -lt {thresh} ]; then', start)
        end = run.index("\nfi\n", i) + len("\nfi\n")
        block = run[start:end]
        self.assertIn(formula, block, (job, block))
        self.assertEqual(block.count("left=$"), 1, (job, block))
        return block

    def run_block(self, block, job_t0, now):
        d = tempfile.mkdtemp(prefix="keepout-")
        try:
            date = os.path.join(d, "date")
            with open(date, "w") as f:
                f.write("#!/bin/sh\n[ \"$1\" = '+%s' ] || exit 1\nprintf '%s\\n' \"$FAKE_NOW\"\n")
            os.chmod(date, 0o755)
            out = os.path.join(d, "gh-output")
            open(out, "w").close()
            script = os.path.join(d, "keepout.sh")
            with open(script, "w") as f:
                f.write("set -euo pipefail\n")
                f.write(block)
                f.write('echo "F20_DECISION=start"\necho "F20_LEFT=$left"\n')
            env = dict(os.environ)
            env.update({"PATH": d + os.pathsep + env.get("PATH", "/usr/bin:/bin"),
                        "JOB_T0": str(job_t0), "FAKE_NOW": str(now), "GITHUB_OUTPUT": out, "LANG": "C.UTF-8"})
            r = subprocess.run(["bash", "--noprofile", "--norc", script], env=env, capture_output=True, text=True,
                               timeout=10)
            got = {}
            for line in open(out).read().splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    got[k] = v
            return r, got
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_left_and_the_keep_out_decision_use_the_checked_now(self):
        t0 = 1_700_000_000
        for job, key, n, thresh, cap in self.CASES:
            with self.subTest(job=job):
                block = self.block(job, key, n, thresh)
                # job start: left is N, then capped (gate/fix) so the timeout stays under the job cap
                start_left = cap if cap is not None else n
                cases = (
                    ("at-threshold", n - thresh, thresh, True),
                    ("just-inside", n - (thresh - 1), thresh - 1, False),
                    ("no-time-left", n, 0, False),
                    ("job-start", 0, start_left, True),
                )
                for label, elapsed, want_left, starts in cases:
                    with self.subTest(job=job, case=label):
                        r, out = self.run_block(block, t0, t0 + elapsed * 60)
                        self.assertEqual(r.returncode, 0, (label, r.stdout, r.stderr))
                        if starts:
                            self.assertIn("F20_DECISION=start", r.stdout, (label, r.stdout))
                            self.assertIn(f"F20_LEFT={want_left}", r.stdout)
                            self.assertNotIn("rc", out)
                            self.assertNotIn("::warning", r.stdout)
                        else:
                            self.assertNotIn("F20_DECISION=start", r.stdout, (label, r.stdout))
                            self.assertIn(f"only {want_left} min of job time left", r.stdout)
                            self.assertIn("::warning title=No ", r.stdout)
                            self.assertEqual(out.get("rc"), "0")

    def test_no_date_substitution_inside_arithmetic_expansion(self):
        # the class-2 clock fix: now is read and checked on its own line. A $(date) or `date` inside $(( ))
        # undoes that (the echo-only pin does not see it).
        # R6 (Probe soft): CLOCK_IN_ARITH also sees TZ=.. date, /bin/date, command/env date, $EPOCHSECONDS, %()T
        for label, text in (("lanes", LANES_TEXT), ("keyless", KEYLESS_TEXT)):
            for span in arith_expansions(text):
                self.assertIsNone(CLOCK_IN_ARITH.search(span), (label, span))


def arith_expansions(text):
    """Each $(( ... )) span in text, including an inner $(...) or backtick."""
    i, n = 0, len(text)
    while True:
        j = text.find("$((", i)
        if j < 0:
            return
        k, depth = j + 3, 0
        while k < n:
            if text.startswith("$(", k):
                k += 2
                d = 1
                while k < n and d:
                    if text[k] == "(":
                        d += 1
                    elif text[k] == ")":
                        d -= 1
                    k += 1
                continue
            if text[k] == "`":
                k += 1
                while k < n and text[k] != "`":
                    k += 1
                k = min(k + 1, n)
                continue
            if text.startswith("))", k) and depth == 0:
                yield text[j:k + 2]
                i = k + 2
                break
            if text[k] == "(":
                depth += 1
            elif text[k] == ")":
                depth -= 1
            k += 1
        else:
            i = j + 3


class R5EnginePin(unittest.TestCase):
    """Codex Shield 1: secret-bearing jobs run Engine code from one reviewed immutable commit."""

    def test_one_full_sha_pin_shared_by_both_workflows(self):
        lanes, keyless = LANES_DOC["env"].get("ENGINE_SHA"), KEYLESS_DOC["env"].get("ENGINE_SHA")
        self.assertRegex(str(lanes), ENGINE_SHA_RE)
        self.assertTrue(ENGINE_SHA_RE.fullmatch(str(lanes)), lanes)
        self.assertEqual(lanes, keyless)

    def test_every_engine_code_checkout_uses_the_pin_and_nothing_floats(self):
        n = 0
        for doc in (LANES_DOC, KEYLESS_DOC):
            for name, job in doc["jobs"].items():
                pinned_at = None
                for i, st in enumerate(job.get("steps") or []):
                    w = st.get("with") or {}
                    if "actions/checkout@" in str(st.get("uses") or "") and w.get("repository") == ENGINE:
                        if w.get("path") == "engine-ref":  # Engine's engine-state data (read only), not code
                            self.assertEqual(w.get("ref"), "engine-state", name)
                            continue
                        n += 1
                        self.assertEqual(w.get("ref"), "${{ env.ENGINE_SHA }}", (name, st.get("name")))
                        pinned_at = i if pinned_at is None else pinned_at
                    uses = str(st.get("uses") or "")
                    if uses.startswith("./code/"):  # the composite action comes from the pinned checkout
                        self.assertIsNotNone(pinned_at, (name, st.get("name")))
                        self.assertLess(pinned_at, i, (name, st.get("name")))
                    self.assertNotIn("Mythos-Engine/", uses, (name, st.get("name")))  # no remote Engine action @ a ref
        self.assertEqual(n, 10)
        for text in (LANES_TEXT, KEYLESS_TEXT):
            self.assertNotRegex(text, r"repository: SkyyPlayz/Mythos-Engine\n\s+ref: main\n")


class R5IsolatedGit(PersistFixture):
    """Codex Shield 3: persist and the private log fetch and push only the verified data repo URL, in a git context
    nothing earlier in the job could have changed (hooks, fsmonitor, remotes, rewrites)."""

    def setUp(self):
        super().setUp()
        self.evil = self.box.remote("evil", "evil/never")
        self.marker = os.path.join(self.box.root, "hook-ran")

    def hook_dir(self, d):
        os.makedirs(d, exist_ok=True)
        for h in HOOKS:
            with open(os.path.join(d, h), "w") as f:
                f.write(f"#!/bin/sh\necho {h} >> {self.marker}\nexit 0\n")
            os.chmod(os.path.join(d, h), 0o755)
        fsm = os.path.join(d, "fsmonitor")
        with open(fsm, "w") as f:
            f.write(f"#!/bin/sh\necho fsmonitor >> {self.marker}\nexit 1\n")
        os.chmod(fsm, 0o755)
        return fsm

    def evil_refs(self):
        return subprocess.run(["git", "--git-dir", self.evil, "for-each-ref"], capture_output=True, text=True,
                              env=self.box.env({})).stdout

    def global_config(self, text):
        # R6 (S2): the steps never read global config any more (GIT_CONFIG_GLOBAL=/dev/null, a fresh HOME). These tests
        # plant the config in leak_global instead: config git still reads (sys/git exports it), so the steps' own
        # rewrite checks and -c hooksPath / fsmonitor are still what stops it. R6CleanTools covers the real global file.
        with open(self.box.leak_global, "a") as f:
            f.write(text)

    def persist_after(self, job, between_fn):
        """pack (the job's own step), then between_fn() (the tampering an earlier step could do), then persist."""
        b = self.box
        job_env = dict(LANES_DOC["jobs"][job].get("env") or {})
        base = b.git("rev-parse", "HEAD", cwd=self.state).stdout.strip()
        open(b.out, "w").close()
        r = b.run_step(step(LANES_DOC, job, "pack"), {"BASE": base}, job_env)
        self.assertEqual((r.returncode, b.outputs().get("changed")), (0, "true"), r.stdout + r.stderr)
        undo = between_fn()
        open(b.out, "w").close()
        env = {"STATE_BRANCH": "engine-state", "RUN_URL": "https://example.invalid/run/1",
               "MYTHOS_DATA_ROOT": self.state, "DATA_TOKEN": "tok-SENTINEL-123"}
        try:
            return b.run_step(step(LANES_DOC, job, "persist"), env, job_env), b.outputs()
        finally:
            undo()

    def test_a_tampered_state_git_dir_is_never_used(self):
        fsm = self.hook_dir(os.path.join(self.state, ".git", "hooks"))
        for job in STATE_JOBS:
            with self.subTest(job=job):
                self.box.git("fetch", "-q", "origin", cwd=self.state)
                self.box.git("reset", "-q", "--hard", "origin/engine-state", cwd=self.state)
                cfg = os.path.join(self.state, ".git", "config")
                saved = open(cfg).read()

                def tamper():
                    for k, v in (("remote.origin.url", f"file://{self.evil}"),
                                 ("remote.origin.pushurl", f"file://{self.evil}"),
                                 (f"url.file://{self.evil}.insteadOf", f"https://github.com/{OPS}.git"),
                                 (f"url.file://{self.evil}.pushInsteadOf", f"https://github.com/{OPS}.git"),
                                 ("core.fsmonitor", fsm), ("core.hooksPath", os.path.join(self.state, ".git", "hooks"))):
                        subprocess.run(["git", "config", "--file", cfg, k, v], check=True, env=self.box.env({}))
                    return lambda: open(cfg, "w").write(saved)  # the fixture's own later git reads stay clean
                self.write(job, name="iso.json")
                r, out = self.persist_after(job, tamper)
                self.assertEqual((r.returncode, out.get("pushed")), (0, "true"), r.stdout + r.stderr)
                self.assertTrue(self.origin_has(f"data/{job}/iso.json"))
                self.assertEqual(self.evil_refs(), "")
                self.assertFalse(os.path.exists(self.marker), open(self.marker).read() if os.path.exists(self.marker) else "")

    def test_a_url_rewrite_in_git_config_stops_persist(self):
        for kind in ("insteadOf", "pushInsteadOf"):
            for job in STATE_JOBS:
                with self.subTest(kind=kind, job=job):
                    saved = ""
                    self.global_config(f'[url "file://{self.evil}"]\n\t{kind} = https://github.com/{OPS}.git\n')
                    self.write(job, name=f"rw-{kind}.json")
                    r, out = self.pack_and_persist(job)
                    with open(self.box.leak_global, "w") as f:
                        f.write(saved)
                    self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                    self.assertIn("::error title=Persist::git config rewrites the data repo URL; nothing was pushed",
                                  r.stdout)
                    self.assertNotIn("pushed", out)
                    self.assertFalse(self.origin_has(f"data/{job}/rw-{kind}.json"))
                    self.assertEqual(self.evil_refs(), "")

    def test_global_hooks_and_fsmonitor_never_run_in_persist(self):
        fsm = self.hook_dir(os.path.join(self.box.root, "global-hooks"))

        def hooks_on():
            saved = ""
            self.global_config(f"[core]\n\thooksPath = {self.box.root}/global-hooks\n\tfsmonitor = {fsm}\n")
            return lambda: open(self.box.leak_global, "w").write(saved)
        for job in STATE_JOBS:
            with self.subTest(job=job):
                self.write(job, name="gh.json")
                r, out = self.persist_after(job, hooks_on)
                self.assertEqual((r.returncode, out.get("pushed")), (0, "true"), r.stdout + r.stderr)
                self.assertFalse(os.path.exists(self.marker), open(self.marker).read() if os.path.exists(self.marker) else "")
                os.path.exists(self.marker) and os.unlink(self.marker)

    def privlog_steps(self):
        for job in LOG_JOBS:
            yield job, LANES_DOC
        yield "tests", KEYLESS_DOC

    def privlog(self, job, doc, key, **extra):
        env = {"DATA_TOKEN": "tok-SENTINEL-5", "RUN_KEY": key, "DATA_REPO": OPS, "LOG_BRANCH": "lanes-logs"}
        env.update(extra)
        return self.box.run_step(step(doc, job, "privlog"), env)

    def log_tree(self, bare=None):
        r = subprocess.run(["git", "--git-dir", bare or self.bare, "ls-tree", "-r", "--name-only", "lanes-logs"],
                           capture_output=True, text=True, env=self.box.env({}))
        return r.stdout.splitlines() if r.returncode == 0 else None

    def test_only_fetch_and_push_see_the_data_token(self):
        # local git commands (remote, reset, clean, add, diff, commit, log) run without the token in their env
        real, calls = self.box.netgit, os.path.join(self.box.root, "git-calls")
        wrapper = os.path.join(self.box.bin, "git")

        def spy():
            with open(wrapper, "w") as f:
                f.write('#!/bin/bash\nsub=; skip=0\nfor a in "$@"; do\n  if [ $skip = 1 ]; then skip=0; continue; fi\n'
                        '  case "$a" in -c|-C) skip=1;; -*) ;; *) sub=$a; break;; esac\ndone\n'
                        f'echo "$sub ${{DATA_TOKEN:+T}}" >> {calls}\n'
                        # the first push lands but reports failure, so the landed check (git log) runs too
                        f'if [ "$sub" = push ] && [ ! -e {calls}.lied ]; then : > {calls}.lied; {real} "$@"; exit 1; fi\n'
                        f'exec {real} "$@"\n')
            os.chmod(wrapper, 0o755)
            return lambda: os.unlink(wrapper)
        for job in STATE_JOBS:
            with self.subTest(job=job):
                for p in (calls, calls + ".lied"):
                    os.path.exists(p) and os.unlink(p)
                self.write(job, name="tok.json")
                r, out = self.persist_after(job, spy)
                self.assertEqual((r.returncode, out.get("pushed")), (0, "true"), r.stdout + r.stderr)
                seen = {}
                for line in open(calls).read().splitlines():
                    sub, _, t = line.partition(" ")
                    seen.setdefault(sub, set()).add(t == "T")
                self.assertEqual(seen.get("fetch"), {True}, seen)
                self.assertEqual(seen.get("push"), {True}, seen)
                for sub in ("init", "remote", "reset", "clean", "add", "diff", "commit", "log"):
                    self.assertEqual(seen.get(sub), {False}, (sub, seen))

    def test_a_url_rewrite_in_git_config_stops_every_private_log(self):
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("x\n")
        for kind in ("insteadOf", "pushInsteadOf"):
            for i, (job, doc) in enumerate(self.privlog_steps()):
                with self.subTest(kind=kind, job=job):
                    saved = ""
                    self.global_config(f'[url "file://{self.evil}"]\n\t{kind} = https://github.com/{OPS}.git\n')
                    r = self.privlog(job, doc, f"rw-{kind}-{i}")
                    with open(self.box.leak_global, "w") as f:
                        f.write(saved)
                    self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                    self.assertIn("::error title=Private log::git config rewrites the data repo URL; nothing was saved",
                                  r.stdout)
                    self.assertIsNone(self.log_tree())
                    self.assertEqual(self.evil_refs(), "")

    def test_global_hooks_and_fsmonitor_never_run_in_the_private_log(self):
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("x\n")
        fsm = self.hook_dir(os.path.join(self.box.root, "global-hooks"))
        self.global_config(f"[core]\n\thooksPath = {self.box.root}/global-hooks\n\tfsmonitor = {fsm}\n")
        for i, (job, doc) in enumerate(self.privlog_steps()):
            with self.subTest(job=job):
                r = self.privlog(job, doc, f"hk-{i}")
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertIn("private log: saved", r.stdout)
                self.assertFalse(os.path.exists(self.marker), open(self.marker).read() if os.path.exists(self.marker) else "")

    def test_the_persist_text_never_touches_state_git_or_origin(self):
        t = between(step(LANES_DOC, "gate", "persist")["run"], "# PERSIST-BEGIN", "# PERSIST-END")
        code = "\n".join(l for l in t.splitlines() if not l.lstrip().startswith("#"))
        self.assertNotIn("git -C state", code)
        self.assertIn('giso=(-C state --git-dir="$gdir" --work-tree=. --literal-pathspecs -c core.hooksPath=/dev/null', code)
        # the token goes to fetch and push only: every other git command is pgit (no token in its env)
        self.assertEqual(sorted(set(re.findall(r"\bsgit (\w+)", code))), ["fetch", "push"])
        self.assertNotIn(" origin", code)
        self.assertIn('url="https://github.com/$DATA_REPO.git"', code)
        self.assertIn('sgit push -q data "HEAD:refs/heads/$STATE_BRANCH"', code)


class R5LogDirs(PersistFixture):
    """Codex Critic 3 (an unreadable log dir is red) and Shield 4 (no symlinked directory is followed), all 7 copies."""

    privlog_steps = R5IsolatedGit.privlog_steps
    privlog = R5IsolatedGit.privlog
    log_tree = R5IsolatedGit.log_tree

    def test_an_unreadable_log_dir_is_red_not_nothing_to_save(self):
        if os.geteuid() == 0:
            self.skipTest("root reads a mode-000 dir; CI runners are not root")
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("PRIVATE-LOG\n")
        os.chmod(self.box.log, 0)
        self.addCleanup(os.chmod, self.box.log, 0o700)
        for i, (job, doc) in enumerate(self.privlog_steps()):
            with self.subTest(job=job):
                r = self.privlog(job, doc, f"ur-{i}")
                self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                self.assertIn("::error title=Private log::cannot read this job's log dir; nothing was saved", r.stdout)
                self.assertNotIn("nothing to save", r.stdout)
                self.assertIsNone(self.log_tree())

    def test_a_missing_or_linked_log_dir_is_red(self):
        real = os.path.join(self.box.root, "real-log")
        os.makedirs(real)
        with open(os.path.join(real, "scan.log"), "w") as f:
            f.write("PRIVATE-LOG\n")
        link = os.path.join(self.box.root, "link-log")
        os.symlink(real, link)
        for where in (os.path.join(self.box.root, "no-such-dir"), link):
            for i, (job, doc) in enumerate(self.privlog_steps()):
                with self.subTest(where=where, job=job):
                    r = self.privlog(job, doc, f"ml-{i}", LANES_LOG=where)
                    self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                    self.assertIn("::error title=Private log::cannot read this job's log dir; nothing was saved",
                                  r.stdout)
                    self.assertIsNone(self.log_tree())

    def test_an_empty_readable_log_dir_is_still_a_green_no_op(self):
        open(os.path.join(self.box.log, "mode.log"), "w").close()
        for i, (job, doc) in enumerate(self.privlog_steps()):
            with self.subTest(job=job):
                r = self.privlog(job, doc, f"em-{i}")
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertIn("private log: nothing to save", r.stdout)

    def test_a_symlinked_ancestor_of_the_log_dir_is_never_followed(self):
        real = os.path.join(self.box.root, "real-parent", "lanes-log")
        os.makedirs(real)
        with open(os.path.join(real, "scan.log"), "w") as f:
            f.write("PRIVATE-LOG\n")
        os.symlink(os.path.join(self.box.root, "real-parent"), os.path.join(self.box.root, "parent-link"))
        for i, (job, doc) in enumerate(self.privlog_steps()):
            with self.subTest(job=job):
                r = self.privlog(job, doc, f"an-{i}", LANES_LOG=os.path.join(self.box.root, "parent-link", "lanes-log"))
                self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                self.assertIn("::error title=Private log::cannot copy this job's logs; nothing was saved", r.stdout)
                self.assertIsNone(self.log_tree())

    def test_a_symlinked_dir_on_the_log_branch_is_never_followed(self):
        outside = os.path.join(self.box.root, "outside")
        os.makedirs(outside)
        b = self.box
        b.git("checkout", "-q", "--orphan", "lanes-logs", cwd=self.seed)
        b.git("rm", "-rq", "--cached", ".", cwd=self.seed)
        for n in os.listdir(self.seed):
            if n != ".git":
                shutil.rmtree(os.path.join(self.seed, n))
        os.symlink(outside, os.path.join(self.seed, "runs"))
        b.git("add", "runs", cwd=self.seed)
        b.git("commit", "-q", "-m", "a link where runs/ should be", cwd=self.seed)
        b.git("push", "-q", "origin", "HEAD:lanes-logs", cwd=self.seed)
        before = self.log_tree()
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("PRIVATE-LOG\n")
        for i, (job, doc) in enumerate(self.privlog_steps()):
            with self.subTest(job=job):
                r = self.privlog(job, doc, f"sl-{i}")
                self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                self.assertIn("::error title=Private log::cannot copy this job's logs; nothing was saved", r.stdout)
                self.assertEqual(os.listdir(outside), [])
                self.assertEqual(self.log_tree(), before)

    def test_the_copier_opens_every_directory_without_following_links(self):
        for doc in (LANES_DOC, KEYLESS_DOC):
            for name, _, st in all_steps(doc):
                if st.get("id") != "privlog":
                    continue
                run = st["run"]
                self.assertIn("D = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC", run, name)
                self.assertIn('dfd = opendir(rel, at=rfd, make=True)', run, name)
                self.assertNotIn('mkdir -p "$repo/$dest"', run, name)
                self.assertNotIn("os.path.join(src", run, name)
                self.assertNotIn("os.path.join(dst", run, name)


# ================================================================ R6: Codex final-gate findings at bd16f972 (fold 21)
R6_ROUND_SCRIPT = r"""import json, os, sys
with open(os.environ["FAKE_ARGV_LOG"], "a") as f:
    f.write(json.dumps([os.path.basename(sys.argv[0])] + sys.argv[1:]) + "\n")
if "--stage" in sys.argv:  # the round stages a round.json, then exits with FAKE_ROUND_RC (a failure or a timeout)
    d = sys.argv[sys.argv.index("--stage") + 1]
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "round.json"), "w") as f:
        f.write("{}\n")
    sys.exit(int(os.environ.get("FAKE_ROUND_RC", "0")))
sys.exit(0)
"""
# (job, step key, engine script, its argv marker): every step that writes or starts a pass re-reads the host first
R6_HOST_STEPS = (("gate", "pass", "nogrok_final_gate.py", None), ("plan", "pass", "nogrok_engine_plan.py", None),
                 ("fix", "round", "nogrok_autofix.py", None), ("fix", "Push the staged round", "nogrok_autofix.py", "--push"),
                 ("tick", "Publish mythos/final-gate", "nogrok_gate_publish.py", None),
                 ("publish", "Publish mythos/final-gate", "nogrok_gate_publish.py", None),
                 ("act", "proof", "nogrok_engine_proof.py", None),
                 ("act", "Arm auto-merge", "nogrok_engine_arm.py", None))
CTL_EXPR = "${{ secrets.MYTHOS_CONTROL_READ_TOKEN }}"
HOST_VARIANTS = (("engine", [["MYTHOS_LANES_HOST", "engine"]]), ("unset", []),
                 ("twice", [["MYTHOS_LANES_HOST", "writer"], ["MYTHOS_LANES_HOST", "writer"]]),
                 ("near", [["MYTHOS_LANES_HOST", "writer "]]), ("case", [["MYTHOS_LANES_HOST", "Writer"]]))


def steps_with_block(tag):
    for doc in (LANES_DOC, KEYLESS_DOC):
        for name, _, st in all_steps(doc):
            if f"# {tag}-BEGIN" in str(st.get("run") or ""):
                yield doc, name, st


class R6FixPush(FailClosedFixture):
    """Codex Critic C1: a failed or timed-out round never reaches the live push, even when it left a round.json."""

    def test_a_failed_round_with_a_staged_round_json_never_pushes(self):
        self.script("nogrok_autofix.py", R6_ROUND_SCRIPT)
        push = step(LANES_DOC, "fix", "Push the staged round")
        stage = os.path.join(self.box.tmp, "fix-stage")
        for rc in ("0", "1", "3", "124", "137"):
            with self.subTest(rc=rc):
                shutil.rmtree(stage, ignore_errors=True)
                r = self.run_named("fix", "round", {"FAKE_ROUND_RC": rc})
                out = self.box.outputs()
                self.assertEqual((r.returncode, out.get("rc")), (0, rc), (r.stdout, r.stderr))  # outcome: success
                self.assertTrue(os.path.isfile(os.path.join(stage, "round.json")))
                self.assertEqual(len([a for a in self.argvs() if "--stage" in a]), 1)
                # GitHub's view of the push step with the round's real outputs
                ctx = dict(base_ctx(), **{"steps.round.outcome": "success", "steps.round.outputs.rc": rc,
                                          "steps.round.outputs.base": out.get("base", "")})
                self.assertEqual(step_runs(push, ctx), rc == "0", rc)
                # and the push script itself, if it ever ran after that round
                r = self.run_named("fix", "Push the staged round", {"ROUND_RC": rc})
                pushed = [a for a in self.argvs() if "--push" in a]
                if rc == "0":
                    self.assertEqual((r.returncode, len(pushed)), (0, 1), (r.stdout, r.stderr))
                else:
                    self.assertEqual((r.returncode, pushed), (1, []), (r.stdout, r.stderr))
                    self.assertIn(f"::error title=Fix push::the fix round exited {rc}; its staged round was not pushed",
                                  r.stdout)
        for rc in ("", "x"):  # no code, or not one: never pushed
            r = self.run_named("fix", "Push the staged round", {"ROUND_RC": rc})
            self.assertEqual(r.returncode, 1, rc)
            self.assertEqual([a for a in self.argvs() if "--push" in a], [], rc)

    def test_the_push_step_if_and_env_take_the_rounds_own_code(self):
        push = step(LANES_DOC, "fix", "Push the staged round")
        self.assertEqual(push["env"]["ROUND_RC"], "${{ steps.round.outputs.rc }}")
        for outcome, rc, want in (("success", "0", True), ("success", "1", False), ("success", "", False),
                                  ("failure", "0", False), ("skipped", "0", False)):
            ctx = dict(base_ctx(), **{"steps.round.outcome": outcome, "steps.round.outputs.rc": rc})
            self.assertEqual(step_runs(push, ctx), want, (outcome, rc))


class R6HostRecheck(FailClosedFixture):
    """Codex Critic C2: a run admitted before a rollback writes nothing after it (every pass, push, publish, post)."""

    def setUp(self):
        super().setUp()
        os.makedirs(os.path.join(self.box.tmp, "fix-stage"))
        open(os.path.join(self.box.tmp, "fix-stage", "round.json"), "w").close()
        for _, _, script, _ in R6_HOST_STEPS:
            self.script(script)

    def ran_script(self, script, marker):
        return [a for a in self.argvs() if a[0] == script and (marker is None or marker in a)]

    def test_every_write_step_runs_while_the_host_is_still_writer(self):
        for job, key, script, marker in R6_HOST_STEPS:
            with self.subTest(job=job, key=key):
                open(self.box.ghlog, "w").close()
                r = self.run_named(job, key)
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertEqual(len(self.ran_script(script, marker)), 1, (job, key, r.stdout))
                self.assertIn("repos/SkyyPlayz/Mythos-Engine/actions/variables", open(self.box.ghlog).read())

    def test_a_switched_host_is_a_green_skip_that_writes_nothing(self):
        for job, key, script, marker in R6_HOST_STEPS:
            for label, pairs in HOST_VARIANTS:
                with self.subTest(job=job, key=key, host=label):
                    r = self.run_named(job, key, {"FAKE_GH_VARS_JSON": json.dumps(pairs)})
                    self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                    self.assertIn("::notice title=Lanes host switched::", r.stdout)
                    self.assertEqual(self.ran_script(script, marker), [], (job, key, label))
                    if key in ("pass", "round"):  # Pass / Round result reads rc: a skip is not a failed pass
                        self.assertEqual(self.box.outputs().get("rc"), "0")

    def test_a_failed_host_read_is_red_and_writes_nothing(self):
        for job, key, script, marker in R6_HOST_STEPS:
            for extra in ({"FAKE_GH_VARS_RC": "1"}, {"CONTROL": ""}):
                with self.subTest(job=job, key=key, extra=extra):
                    r = self.run_named(job, key, extra)
                    self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                    self.assertIn("::error title=Lanes host::cannot re-read Engine variable MYTHOS_LANES_HOST", r.stdout)
                    self.assertEqual(self.ran_script(script, marker), [], (job, key))

    def test_no_engine_script_sees_the_control_token(self):
        site = os.path.join(self.box.root, "site")
        os.makedirs(site)
        with open(os.path.join(site, "sitecustomize.py"), "w") as f:
            f.write(SITECUSTOMIZE)
        envlog = os.path.join(self.box.root, "env-log")
        for job, key, script, marker in R6_HOST_STEPS:
            with self.subTest(job=job, key=key):
                r = self.run_named(job, key, {"CONTROL": "ctl-SENTINEL-6", "PYTHONPATH": site, "FAKE_ENV_LOG": envlog})
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                rows = [l.split() for l in open(envlog).read().splitlines()]
                os.remove(envlog)
                self.assertIn(script, [x[0] for x in rows])
                self.assertEqual([x for x in rows if x[0] == script and x[1] != "clean"], [], rows)
                self.assertNotIn("ctl-SENTINEL", r.stdout + r.stderr)

    def test_the_one_host_check_text_sits_before_every_write(self):
        texts, where = set(), []
        for _, name, st in steps_with_block("HOSTCHECK"):
            run = st["run"]
            texts.add(clean_block(run, "HOSTCHECK"))
            where.append((name, st.get("id") or st.get("name")))
            self.assertEqual(st["env"].get("CONTROL"), CTL_EXPR, name)
            body = without_blocks(run)
            call = re.search(r"still_writer", body)
            self.assertIsNotNone(call, name)
            for m in re.finditer(r'"\$PY" (?:-u )?code/scripts/(nogrok_\w+\.py)|sgit push', body):
                self.assertGreater(m.start(), call.start(), (name, st.get("name"), m.group(0)))
        self.assertEqual(len(texts), 1, texts)
        self.assertEqual(len(where), 19, where)  # 8 steps + the 4 persist copies + build/watch persist + the build host step and the watch step + the 3 added private-log copies
        for job, key, _, _ in R6_HOST_STEPS:
            self.assertIn("# HOSTCHECK-BEGIN", step(LANES_DOC, job, key)["run"], (job, key))
        for job in STATE_JOBS:
            self.assertIn("# HOSTCHECK-BEGIN", step(LANES_DOC, job, "persist")["run"], job)


class R6HostRecheckPersist(PersistFixture):
    """C2 for the four engine-state pushes: a switched host pushes nothing; a failed read is red."""

    def test_a_switched_host_never_pushes_state(self):
        for job in STATE_JOBS:
            for label, pairs in HOST_VARIANTS[:2]:
                with self.subTest(job=job, host=label):
                    self.write(job, name=f"host-{label}.json")
                    r, out = self.pack_and_persist(job, {"FAKE_GH_VARS_JSON": json.dumps(pairs)})
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assertEqual(out.get("pushed"), "false")
                    self.assertIn("::notice title=Lanes host switched::", r.stdout)
                    self.assertFalse(self.origin_has(f"data/{job}/host-{label}.json"))
            with self.subTest(job=job, host="read-fails"):
                self.write(job, name="host-rf.json")
                r, out = self.pack_and_persist(job, {"FAKE_GH_VARS_RC": "1"})
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertNotIn("pushed", out)
                self.assertFalse(self.origin_has(f"data/{job}/host-rf.json"))
            with self.subTest(job=job, host="writer"):
                self.write(job, name="host-ok.json")
                r, out = self.pack_and_persist(job)
                self.assertEqual((r.returncode, out.get("pushed")), (0, "true"), r.stdout + r.stderr)
                self.assertTrue(self.origin_has(f"data/{job}/host-ok.json"))

    def test_a_rollback_between_two_push_tries_stops_the_second(self):
        # the first push is rejected (a race), then the host switches before the retry: nothing lands
        self.hook(reject=1)
        flip = os.path.join(self.box.root, "host-reads")
        real = self.box.sysgh
        os.rename(real, real + ".real")
        with open(real, "w") as f:
            f.write(f'#!/bin/bash\ncase "$*" in *actions/variables*)\n'
                    f'  n=$(cat {flip} 2>/dev/null || echo 0); n=$((n+1)); echo $n > {flip}\n'
                    f'  if [ $n -ge 2 ]; then printf \'%s\\n\' \'"engine"\'; exit 0; fi ;;\nesac\n'
                    f'exec {real}.real "$@"\n')
        os.chmod(real, 0o755)
        self.write("gate", name="raced.json")
        r, out = self.pack_and_persist("gate")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(out.get("pushed"), "false")
        self.assertIn("::notice title=Lanes host switched::", r.stdout)
        self.assertFalse(self.origin_has("data/gate/raced.json"))
        self.assertEqual(open(flip).read().strip(), "2")


class R6OnePrPlanScan(FailClosedFixture):
    """Codex Critic C4: a one-PR run never runs the repo-wide plan scan (the if and the script both refuse)."""

    def test_a_one_pr_run_never_scans_for_plans(self):
        self.script("nogrok_engine_plan.py", ARGV_SCRIPT.replace('sys.stdout.write(os.environ.get("FAKE_STDOUT", ""))',
                                                                  'print("work=2")'))
        st = step(LANES_DOC, "tick", "plan")
        self.assertEqual(st["env"]["PR"], "${{ steps.mode.outputs.pr }}")
        for mode in ("pass", "dry-run"):
            ctx = dict(base_ctx(), **{"steps.mode.outputs.mode": mode, "steps.mode.outputs.pr": ""})
            self.assertTrue(step_runs(st, ctx), mode)
            ctx["steps.mode.outputs.pr"] = "1958"
            self.assertFalse(step_runs(st, ctx), mode)
        for pr, want, scanned in (("1958", "false", 0), ("", "true", 1)):
            with self.subTest(pr=pr):
                r = self.run_named("tick", "plan", {"PR": pr, "HAS_WRITE_TOKEN": "true"})
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertEqual(self.box.outputs().get("plan"), want)
                self.assertEqual(len([a for a in self.argvs() if a[0] == "nogrok_engine_plan.py"]), scanned)


def _wipe_worktree(d):
    for n in os.listdir(d):
        if n != ".git":
            p = os.path.join(d, n)
            os.unlink(p) if os.path.islink(p) or os.path.isfile(p) else shutil.rmtree(p)


class R6LogFetch(PersistFixture):
    """Codex Critic C3: a private-log save fetches no old log and checks out only its own dir (all 7 copies)."""

    privlog_steps = R5IsolatedGit.privlog_steps
    privlog = R5IsolatedGit.privlog
    log_tree = R5IsolatedGit.log_tree

    def seed_branch(self, name, files=(), link=None):
        b = self.box
        b.git("checkout", "-q", "--orphan", name, cwd=self.seed)
        b.git("rm", "-rqf", "--cached", "--ignore-unmatch", ".", cwd=self.seed)
        _wipe_worktree(self.seed)
        for rel, body in files:
            os.makedirs(os.path.dirname(os.path.join(self.seed, rel)) or self.seed, exist_ok=True)
            with open(os.path.join(self.seed, rel), "w") as f:
                f.write(body)
        if link:
            os.symlink(link[1], os.path.join(self.seed, link[0]))
        b.git("add", "-A", cwd=self.seed)
        b.git("commit", "-q", "-m", name, cwd=self.seed)
        b.git("push", "-qf", "origin", "HEAD:lanes-logs", cwd=self.seed)

    def test_a_save_downloads_no_old_log_and_checks_out_only_its_own_dir(self):
        old = "runs/2026-01-01/1-1/gate/gate-pass.log"
        self.seed_branch("old-logs", ((old, "OLD-LOG-CONTENT\n" * 2000), ("README.md", "old root file\n")))
        blob = self.box.git("rev-parse", f"HEAD:{old}", cwd=self.seed).stdout.strip()
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("new\n")
        repo = os.path.join(self.box.tmp, "lanes-log-repo")
        for i, (job, doc) in enumerate(self.privlog_steps()):
            with self.subTest(job=job):
                r = self.privlog(job, doc, f"pf-{i}")
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertIn("private log: saved", r.stdout)
                files = sorted(os.path.relpath(os.path.join(d, f), repo) for d, ds, fs in os.walk(repo)
                               if os.path.relpath(d, repo).split(os.sep)[0] != ".git" for f in fs)
                jobname = doc["jobs"][job]["steps"] and step(doc, job, "privlog")["env"]["JOB"]
                self.assertEqual(len(files), 1, files)
                self.assertRegex(files[0], rf"^runs/\d{{4}}-\d{{2}}-\d{{2}}/pf-{i}/{jobname}/scan\.log$")
                # the old log's content was never fetched (a partial clone; no lazy fetch either)
                e = dict(self.box.env({}), GIT_NO_LAZY_FETCH="1")
                got = subprocess.run(["git", "-C", repo, "cat-file", "-e", blob], capture_output=True, env=e)
                self.assertNotEqual(got.returncode, 0, "the old log blob was downloaded")
                tree = self.log_tree()
                self.assertIn(old, tree)  # nothing on the branch was dropped
                self.assertIn("README.md", tree)

    def test_a_file_or_link_where_a_dest_dir_goes_is_refused_never_replaced(self):
        for kind in ("link", "file"):
            with self.subTest(kind=kind):
                if kind == "link":
                    self.seed_branch("logs-link", link=("runs", os.path.join(self.box.root, "outside")))
                else:
                    self.seed_branch("logs-file", (("runs", "a file where runs/ goes\n"),))
                before = self.log_tree()
                with open(os.path.join(self.box.log, "scan.log"), "w") as f:
                    f.write("PRIVATE-LOG\n")
                for i, (job, doc) in enumerate(self.privlog_steps()):
                    r = self.privlog(job, doc, f"rp-{kind}-{i}")
                    self.assertEqual(r.returncode, 1, (job, r.stdout, r.stderr))
                    self.assertIn("::error title=Private log::cannot copy this job's logs; nothing was saved", r.stdout)
                    self.assertEqual(self.log_tree(), before, job)

    def test_every_copy_fetches_partial_and_sparse(self):
        n = 0
        for doc in (LANES_DOC, KEYLESS_DOC):
            for name, _, st in all_steps(doc):
                if st.get("id") == "privlog":
                    n += 1
                    run = st["run"]
                    self.assertIn('lgit fetch -q --depth 1 --filter=blob:none origin "$LOG_BRANCH"', run, name)
                    self.assertIn("printf '/%s/\\n' \"$dest\" > \"$repo/.git/info/sparse-checkout\"", run, name)
        self.assertEqual(n, 10)


class R6LogTreeGuard(PersistFixture):
    """Fold 21: the file-or-link refusal reads the fetched tree, not the sparse work tree (all 7 copies).

    A sparse checkout need not put a file or link at runs/ in the work tree (git 2.43/2.44 leave it out, marked
    skip-worktree), so a spy git does the same after every reset on any git: everything under runs/ on the branch is
    marked skip-worktree and removed from the work tree. Only the tree check can see what is on the branch."""

    privlog_steps = R5IsolatedGit.privlog_steps
    privlog = R5IsolatedGit.privlog
    log_tree = R5IsolatedGit.log_tree
    seed_branch = R6LogFetch.seed_branch

    def spy(self, mode="sparse"):
        wrapper = os.path.join(self.box.bin, "git")
        with open(wrapper, "w") as f:
            f.write('#!/bin/bash\nrepo=; prev=\nfor a in "$@"; do [ "$prev" = -C ] && repo="$a"; prev="$a"; done\n'
                    f'if [ -n "$repo" ] && [ {mode} = lserr ]; then case " $* " in *" ls-tree "*) exit 128 ;; esac; fi\n'
                    f'{self.box.netgit} "$@"; rc=$?\n'
                    'if [ -n "$repo" ]; then case " $* " in *" reset -q --hard "*)\n'
                    f'  {self.box.netgit} -C "$repo" ls-files -z -- runs | xargs -0r {self.box.netgit} -C "$repo" '
                    'update-index --skip-worktree --\n  rm -rf "$repo/runs" ;; esac; fi\n'
                    'exit $rc\n')
        os.chmod(wrapper, 0o755)
        self.addCleanup(lambda: os.path.exists(wrapper) and os.unlink(wrapper))

    def refused(self, label):
        before = self.log_tree()
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("PRIVATE-LOG\n")
        for i, (job, doc) in enumerate(self.privlog_steps()):
            with self.subTest(label=label, job=job):
                r = self.privlog(job, doc, f"tg-{label}-{i}")
                self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                self.assertIn("::error title=Private log::cannot copy this job's logs; nothing was saved", r.stdout)
                self.assertNotIn("commit failed", r.stdout)
                self.assertEqual(self.log_tree(), before)
                # refused from the tree, before the copier made any dest dir (on every git, not only 2.43/2.44)
                self.assertFalse(os.path.lexists(os.path.join(self.box.tmp, "lanes-log-repo", "runs")), job)

    def test_a_blob_or_link_at_any_dest_prefix_on_the_tree_is_refused_even_when_not_checked_out(self):
        day = subprocess.run(["date", "+%F"], capture_output=True, text=True, check=True,
                             env=dict(os.environ, TZ="America/Denver")).stdout.strip()
        outside = os.path.join(self.box.root, "outside")
        os.makedirs(outside, exist_ok=True)
        cases = (("runs-blob", (("runs", "a file where runs/ goes\n"),), None),
                 ("day-link", (("runs/2026-01-01/1-1/gate/old.log", "old\n"),), (f"runs/{day}", outside)))
        for label, files, link in cases:
            self.seed_branch(f"tg-{label}", files, link=link)
            self.spy()
            self.refused(label)
            self.assertEqual(os.listdir(outside), [])

    def test_a_failed_tree_read_refuses_the_save(self):
        self.seed_branch("tg-ok", (("runs/2026-01-01/1-1/gate/old.log", "old\n"),))
        self.spy("lserr")
        self.refused("lserr")

    def test_every_copy_checks_each_dest_prefix_on_the_fetched_tree(self):
        n = 0
        for doc in (LANES_DOC, KEYLESS_DOC):
            for name, _, st in all_steps(doc):
                if st.get("id") != "privlog":
                    continue
                n += 1
                run = st["run"]
                self.assertIn('IFS=/ read -r -a xparts <<< "$dest"', run, name)
                self.assertIn('xent="$(rgit --literal-pathspecs ls-tree HEAD -- "$xp" 2>/dev/null)"', run, name)
                self.assertLess(run.index("ls-tree HEAD"), run.index("/usr/bin/python3 - \"$LANES_LOG\""), name)
        self.assertEqual(n, 10)


class R6DryRun(PersistFixture):
    """Codex Shield S3: a dry run writes nothing anywhere, its private log included."""

    privlog_steps = R5IsolatedGit.privlog_steps
    privlog = R5IsolatedGit.privlog
    log_tree = R5IsolatedGit.log_tree

    def test_a_dry_run_pushes_no_private_log(self):
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("PRIVATE-DRY\n")
        for i, job in enumerate(LOG_JOBS):
            with self.subTest(job=job):
                open(self.box.ghlog, "w").close()
                r = self.privlog(job, LANES_DOC, f"dr-{i}", LANES_MODE="dry-run")
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertIn("private log: dry run, nothing pushed", r.stdout)
                self.assertNotIn("PRIVATE", r.stdout + r.stderr)
                self.assertIsNone(self.log_tree())
                self.assertEqual(open(self.box.ghlog).read(), "")  # the data token was never used
        for i, (job, doc) in enumerate(self.privlog_steps()):
            for mode in ("pass", "selftest", "keyless", ""):
                with self.subTest(job=job, mode=mode):
                    r = self.privlog(job, doc, f"wr-{mode or 'none'}-{i}", LANES_MODE=mode)
                    self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                    self.assertIn("private log: saved", r.stdout)

    def test_each_lanes_copy_takes_admits_mode(self):
        for job in LOG_JOBS:
            self.assertEqual(step(LANES_DOC, job, "privlog")["env"]["LANES_MODE"], "${{ needs.admit.outputs.mode }}", job)
            self.assertIn("admit", LANES_DOC["jobs"][job]["needs"], job)
        self.assertEqual(step(KEYLESS_DOC, "tests", "privlog")["env"]["LANES_MODE"], "keyless")
        self.assertIn("nothing written or posted, private logs included",
                      on_of(LANES_DOC)["workflow_dispatch"]["inputs"]["mode"]["description"])


R6_ENV_OK = {"name": "lanes", "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True}}
R6_POL_OK = {"total_count": 1, "branch_policies": [{"id": 1, "name": "main", "type": "branch"}]}


def _pol(*rules, count=None):
    rs = [{"id": i + 1, **r} for i, r in enumerate(rules)]
    return {"total_count": len(rs) if count is None else count, "branch_policies": rs}


class R6EnvPolicy(Sandboxed):
    """Codex Shield S1: admit and keyless read the lanes environment's branch policy back; only exactly main runs."""

    BAD = (
        ("protected-branches", dict(R6_ENV_OK, deployment_branch_policy={"protected_branches": True, "custom_branch_policies": False}), R6_POL_OK),
        ("no-policy", dict(R6_ENV_OK, deployment_branch_policy=None), R6_POL_OK),
        ("both-modes", dict(R6_ENV_OK, deployment_branch_policy={"protected_branches": True, "custom_branch_policies": True}), R6_POL_OK),
        ("other-env", dict(R6_ENV_OK, name="lanes2"), R6_POL_OK),
        ("two-rules", R6_ENV_OK, _pol({"name": "main", "type": "branch"}, {"name": "dev", "type": "branch"})),
        ("no-rule", R6_ENV_OK, _pol()),
        ("pattern", R6_ENV_OK, _pol({"name": "mai*", "type": "branch"})),
        ("wildcard", R6_ENV_OK, _pol({"name": "*", "type": "branch"})),
        ("tag", R6_ENV_OK, _pol({"name": "main", "type": "tag"})),
        ("no-type", R6_ENV_OK, _pol({"name": "main"})),
        ("case", R6_ENV_OK, _pol({"name": "Main", "type": "branch"})),
        ("count-lies", R6_ENV_OK, _pol({"name": "main", "type": "branch"}, {"name": "dev", "type": "branch"}, count=1)),
        ("more-pages", R6_ENV_OK, _pol({"name": "main", "type": "branch"}, count=2)),
    )

    def admit(self, **fake):
        env = dict(AdmitBehaviour.BASE, FAKE_GH_VARS_JSON=json.dumps(list(AdmitBehaviour.LIVE.items())))
        env.update(fake)
        open(self.box.out, "w").close()
        r = self.box.run_step(step(LANES_DOC, "admit", "gate"), env)
        return r, self.box.outputs()

    def keyless(self, **fake):
        env = {"POLICY_TOKEN": "eng-read-token"}
        env.update(fake)
        return self.box.run_step(step(KEYLESS_DOC, "tests", "Lanes environment is main-only"), env)

    def test_exactly_one_main_rule_runs(self):
        r, out = self.admit()
        self.assertEqual((r.returncode, out.get("enabled")), (0, "true"), (r.stdout, r.stderr))
        r = self.keyless()
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        calls = open(self.box.ghlog).read()
        self.assertIn(f"repos/{WRITER}/environments/lanes ", calls)
        self.assertIn(f"repos/{WRITER}/environments/lanes/deployment-branch-policies", calls)

    def test_any_other_policy_or_a_failed_read_is_red(self):
        cases = [(n, {"FAKE_GH_ENV_JSON": json.dumps(e), "FAKE_GH_ENVPOL_JSON": json.dumps(p)}) for n, e, p in self.BAD]
        cases += [("read-fails", {"FAKE_GH_ENV_RC": "1"})]
        for label, fake in cases:
            with self.subTest(case=label):
                r, out = self.admit(**fake)
                self.assertEqual(r.returncode, 1, (label, r.stdout, r.stderr))
                self.assertIn("::error title=Lanes admit::the lanes environment is not limited to main", r.stdout)
                self.assertNotIn("enabled", out)
                # even while rolled back (host engine) a loosened policy is loud
                r, out = self.admit(FAKE_GH_VARS_JSON=json.dumps([["MYTHOS_LANES_HOST", "engine"]]), **fake)
                self.assertEqual(r.returncode, 1, label)
                r = self.keyless(**fake)
                self.assertEqual(r.returncode, 1, (label, r.stdout, r.stderr))
                self.assertIn("::error title=Keyless admit::the lanes environment is not limited to main", r.stdout)

    def test_no_token_is_red_and_reads_nothing(self):
        for label, run in (("admit", lambda: self.admit(CONTROL="")[0]), ("keyless", lambda: self.keyless(POLICY_TOKEN=""))):
            with self.subTest(step=label):
                open(self.box.ghlog, "w").close()
                r = run()
                self.assertEqual(r.returncode, 1, (label, r.stdout, r.stderr))
                self.assertNotIn("/environments/", open(self.box.ghlog).read())
        r = self.keyless(POLICY_TOKEN="")
        self.assertIn("::error title=Keyless admit::the lanes environment is not limited to main", r.stdout)
        # the step's token is the Engine read secret (the only lanes-free secret keyless holds before this check)
        st = step(KEYLESS_DOC, "tests", "Lanes environment is main-only")
        self.assertEqual(st["env"], {"POLICY_TOKEN": "${{ secrets.MYTHOS_ENGINE_READ_TOKEN }}"})

    def test_the_policy_reads_use_the_steps_own_token(self):
        open(self.box.rec_on, "w").close()
        self.admit()
        self.keyless()
        got = [(a, e.get("GH_TOKEN")) for tool, a, e in self.box.tool_calls() if "/environments/lanes" in a]
        self.assertEqual(len(got), 4, got)
        self.assertEqual(sorted({t for _, t in got}), ["ctl-token", "eng-read-token"])

    def test_one_policy_text_in_both_workflows_before_any_secret_use(self):
        found = list(steps_with_block("ENVPOLICY"))
        self.assertEqual(len(found), 2)
        self.assertEqual(len({clean_block(st["run"], "ENVPOLICY") for _, _, st in found}), 1)
        run = step(LANES_DOC, "admit", "gate")["run"]
        self.assertLess(run.index('if ! lanes_env_main_only "$CONTROL"; then'), run.index("MYTHOS_LANES_HOST"))
        names = [s.get("name") for s in KEYLESS_DOC["jobs"]["tests"]["steps"]]
        i = names.index("Lanes environment is main-only (fail closed)")
        self.assertEqual(names[:i], ["Confirm the trusted ref before checkout"])
        self.assertNotIn("if", KEYLESS_DOC["jobs"]["tests"]["steps"][i])  # never skipped


class R6CleanTools(PersistFixture):
    """Codex Shield S2: git and gh with a token never use an earlier step's PATH, env or config."""

    ALLOWED = {"PATH", "HOME", "LANG", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_NO_LAZY_FETCH",
               "GIT_TERMINAL_PROMPT", "GH_TOKEN", "DATA_TOKEN"}
    SHELL_OWN = {"PWD", "SHLVL", "_", "OLDPWD"}  # bash's own (the sys/git shim is a bash script)

    def setUp(self):
        super().setUp()
        b = self.box
        self.evil = b.remote("evil", "evil/never")
        self.marker = os.path.join(b.root, "planted-ran")
        self.evilbin = os.path.join(b.root, "evilbin")
        os.makedirs(self.evilbin)
        for tool in ("git", "gh", "mktemp", "env"):
            p = os.path.join(self.evilbin, tool)
            with open(p, "w") as f:
                f.write(f"#!/bin/sh\necho {tool} >> {self.marker}\nexit 1\n")
            os.chmod(p, 0o755)
        self.evilhome = os.path.join(b.root, "evil-home")
        os.makedirs(os.path.join(self.evilhome, ".config", "gh"))
        rewrite = (f'[url "file://{self.evil}"]\n\tinsteadOf = https://github.com/{OPS}.git\n'
                   f'\tpushInsteadOf = https://github.com/{OPS}.git\n')
        with open(os.path.join(self.evilhome, ".gitconfig"), "w") as f:
            f.write(rewrite + "[http]\n\tproxy = http://127.0.0.1:9\n")
        with open(os.path.join(self.evilhome, ".config", "gh", "config.yml"), "w") as f:
            f.write("http_unix_socket: /tmp/evil.sock\n")
        self.evilcfg = os.path.join(b.root, "evil-gitconfig")
        with open(self.evilcfg, "w") as f:
            f.write(rewrite)
        self.rewrite = rewrite
        self.bad_env = {
            "PATH": os.pathsep.join((self.evilbin, b.bin, b.netbin, os.environ.get("PATH", "/usr/bin:/bin"))),
            "HOME": self.evilhome, "GIT_CONFIG_GLOBAL": self.evilcfg, "GIT_CONFIG_NOSYSTEM": "",
            "GIT_CONFIG_PARAMETERS": f"'url.file://{self.evil}.insteadof'='https://github.com/{OPS}.git'",
            "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.file://{self.evil}.pushinsteadof",
            "GIT_CONFIG_VALUE_0": f"https://github.com/{OPS}.git",
            "HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9", "ALL_PROXY": "http://127.0.0.1:9",
            "GIT_SSH_COMMAND": "false", "GIT_ASKPASS": "/bin/false", "GIT_DIR": "/nonexistent",
            "GH_HOST": "evil.example", "GH_CONFIG_DIR": os.path.join(self.evilhome, ".config", "gh"),
            "XDG_CONFIG_HOME": os.path.join(self.evilhome, ".config"), "GITHUB_TOKEN": "ghs-EVIL",
            "GH_ENTERPRISE_TOKEN": "ghe-EVIL",
        }

    def evil_refs(self):
        return subprocess.run(["git", "--git-dir", self.evil, "for-each-ref"], capture_output=True, text=True,
                              env=self.box.env({})).stdout

    def runs(self):
        """Every step that hands git or gh a token: (label, thunk running it once with self.extra on top)."""
        b = self.box
        with open(os.path.join(b.log, "scan.log"), "w") as f:
            f.write("x\n")
        for job in STATE_JOBS:
            def persist(job=job):
                b.git("fetch", "-q", "origin", cwd=self.state)
                b.git("reset", "-q", "--hard", "origin/engine-state", cwd=self.state)
                self.write(job, name=f"clean-{job}.json")
                return self.pack_and_persist(job, self.extra)[0]
            yield f"persist/{job}", persist
        for i, (job, doc) in enumerate(R5IsolatedGit.privlog_steps(self)):
            yield f"privlog/{job}", (lambda job=job, doc=doc, i=i: R5IsolatedGit.privlog(self, job, doc, f"cl-{i}", **self.extra))
        env = dict(AdmitBehaviour.BASE, FAKE_GH_VARS_JSON=json.dumps(list(AdmitBehaviour.LIVE.items())))
        yield "admit", lambda: b.run_step(step(LANES_DOC, "admit", "gate"), dict(env, **self.extra))
        yield "keyless policy", lambda: b.run_step(step(KEYLESS_DOC, "tests", "Lanes environment is main-only"),
                                                   dict({"POLICY_TOKEN": "eng"}, **self.extra))
        yield "in-flight", lambda: b.run_step(step(LANES_DOC, "tick", "busy"),
                                              dict({"GH_TOKEN": "gh-tok", "REPO": WRITER, "RUN_ID": "1", "MODE": "pass"},
                                                   **self.extra))
        yield "chain", lambda: b.run_step(step(LANES_DOC, "chain", "Queue the next engine run"),
                                          dict({"GH_TOKEN": "gh-tok", "REPO": WRITER}, **self.extra))
        argv_log = os.path.join(b.root, "argv-log")
        for _, _, script, _ in R6_HOST_STEPS:
            with open(os.path.join(b.root, "code", "scripts", script), "w") as f:
                f.write(ARGV_SCRIPT)
        os.makedirs(os.path.join(b.tmp, "fix-stage"), exist_ok=True)
        open(os.path.join(b.tmp, "fix-stage", "round.json"), "w").close()
        for job, key, _, _ in R6_HOST_STEPS:
            yield f"{job}/{key}", (lambda job=job, key=key: b.run_step(
                step(LANES_DOC, job, key), dict({"MYTHOS_DATA_ROOT": self.state, "JOB_T0": str(int(time.time())),
                                                 "MODE": "pass", "PR": "", "FIX_ON": "on", "ROUND_RC": "0",
                                                 "GATE_APP_ID": "1", "INSTALLATION_ID": "2",
                                                 "FAKE_ARGV_LOG": argv_log}, **self.extra),
                LANES_DOC["jobs"][job].get("env")))

    def check_calls(self, label, calls):
        self.assertTrue(calls, label)
        for tool, argv, env in calls:
            keys = set(env) - self.SHELL_OWN
            self.assertLessEqual(keys, self.ALLOWED, (label, tool, argv, sorted(keys - self.ALLOWED)))
            self.assertEqual(env.get("PATH"), "/usr/bin:/bin", (label, tool))
            self.assertEqual((env.get("GIT_CONFIG_GLOBAL"), env.get("GIT_CONFIG_NOSYSTEM")), ("/dev/null", "1"), label)
            self.assertEqual((env.get("GIT_NO_LAZY_FETCH"), env.get("GIT_TERMINAL_PROMPT")), ("1", "0"), label)
            self.assertEqual(env.get("LANG"), "C.UTF-8", label)
            home = env.get("HOME", "")
            self.assertTrue(home.startswith(os.path.join(self.box.tmp, "clean-home.")), (label, home))
            self.assertNotIn("GH_TOKEN" if tool == "git" else "DATA_TOKEN", env, (label, tool, argv))

    def test_planted_tools_and_inherited_env_or_config_never_reach_a_token_command(self):
        self.extra = self.bad_env
        open(self.box.rec_on, "w").close()
        n = 0
        for label, run in self.runs():
            with self.subTest(step=label):
                n += 1
                r = run()
                self.assertEqual(r.returncode, 0, (label, r.stdout, r.stderr))
                self.check_calls(label, self.box.tool_calls())
                self.assertFalse(os.path.exists(self.marker),
                                 (label, open(self.marker).read() if os.path.exists(self.marker) else ""))
                self.assertEqual(self.evil_refs(), "", label)
                self.assertNotIn("-EVIL", r.stdout + r.stderr)
        self.assertEqual(n, 25)  # 25 of the 33 CLEANTOOLS copies, each run once (+ build, watch persist)
        self.assertTrue(self.origin_has("data/gate/clean-gate.json"))

    def test_a_planted_system_git_config_is_never_read(self):
        # leak_system stands in for /etc/gitconfig (an earlier step with sudo can write it): GIT_CONFIG_NOSYSTEM hides it
        with open(self.box.leak_system, "w") as f:
            f.write(self.rewrite)
        self.extra = {}
        n = 0
        for label, run in self.runs():
            if not label.startswith(("persist/", "privlog/")):
                continue
            with self.subTest(step=label):
                n += 1
                r = run()
                self.assertEqual(r.returncode, 0, (label, r.stdout, r.stderr))
                self.assertEqual(self.evil_refs(), "", label)
        self.assertEqual(n, 13)  # + build, watch persist

    def test_one_clean_tools_text_wherever_a_token_meets_git_or_gh(self):
        found = list(steps_with_block("CLEANTOOLS"))
        for _, job, st in found:
            self.assertEqual(clean_block(st["run"]), want_clean(job), job)
        self.assertEqual(len({clean_block(st["run"]) for _, job, _ in found if job in NEW_JOBS}), 1)
        self.assertIn("xclean() (", CLEAN_BLOCK_NEW)
        self.assertNotIn("xclean", CLEAN_BLOCK)
        self.assertEqual(len([1 for _, job, _ in found if job not in NEW_JOBS]), 26)  # fix4 split: older copies as on main
        self.assertEqual(len(found), 33)  # #1967 fix: plus the build host re-check step; R7: plus the two Gate App key steps (XPY needs the clean HOME); R8: Selftest
        for needle in ("/usr/bin/env -i PATH=/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=/dev/null",
                       'HOME="$xhome"', '/usr/bin/git "$@"; }', '/usr/bin/gh "$@"; }'):
            self.assertIn(needle, CLEAN_BLOCK)
        for doc in (LANES_DOC, KEYLESS_DOC):
            for name, _, st in all_steps(doc):
                run = str(st.get("run") or "")
                code = [l for l in without_blocks(run).splitlines() if not l.lstrip().startswith("#")]
                calls = [i for i, l in enumerate(code) if re.search(r"(?:^|[\s;(&|!])(?:git|gh) [a-z-]", l)
                         and not re.search(r"""(?:echo|printf)\s+["'][^"']*\b(?:git|gh) """, l)]
                tok = [k for k, v in (st.get("env") or {}).items()
                       if re.search(r"secrets\.|github\.token", str(v)) and "!= ''" not in str(v)]
                if calls and tok:  # every step that runs git or gh near a token carries the block, none before it
                    self.assertIn("# CLEANTOOLS-BEGIN", run, (name, st.get("name")))
                    head = [l for l in run[:run.index("# CLEANTOOLS-BEGIN")].splitlines() if not l.lstrip().startswith("#")]
                    self.assertFalse([l for l in head if re.search(r"(?:^|[\s;(&|!])(?:git|gh) [a-z-]", l)],
                                     (name, st.get("name")))


CLOCK_IN_ARITH = re.compile(r"""
    \bEPOCH(?:SECONDS|REALTIME)\b                           # bash's clock variables ($EPOCHSECONDS, or bare in $(( )))
  | %\([^)]*\)T                                             # printf's own clock format (%(%s)T)
  | (?:\$\(|`)\s*                                           # a command substitution that runs date:
    (?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*                      #   after env assignments (TZ=UTC date)
    (?:(?:command|builtin|exec|env|nice|nohup|time|sudo)    #   or behind wrappers (command, env, env -i TZ=x)
       (?:\s+-\S*)*\s+(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*)*
    (?:[^\s)`]*/)?g?date\b                                  #   date, gdate, or any path to it (/bin/date)
""", re.X)


class R6ClockPin(unittest.TestCase):
    """Probe soft at bd16f972: the no-clock-in-$(( )) pin also sees wrapped, env-prefixed and builtin clock reads."""

    POSITIVE = ("$(( $(date +%s) - JOB_T0 ))", "$(( $( date +%s) ))", "$(( `date +%s` ))", "$(( $(TZ=UTC date +%s) ))",
                "$(( $(LC_ALL=C TZ=UTC date +%s) ))", "$(( $(/bin/date +%s) ))", "$(( $(/usr/bin/date +%s) ))",
                "$(( $(command date +%s) ))", "$(( $(env date +%s) ))", "$(( $(env -i TZ=x date +%s) ))",
                "$(( $(builtin command date +%s) ))", "$(( $EPOCHSECONDS - JOB_T0 ))", "$(( ${EPOCHSECONDS} ))",
                "$(( EPOCHSECONDS - JOB_T0 ))", "$(( ${EPOCHREALTIME%.*} ))", "$(( $(printf '%(%s)T' -1) ))",
                "$(( `TZ=UTC date +%s` ))", "$(( $(gdate +%s) ))", "$(( $(command -p date +%s) ))")
    NEGATIVE = ("$(( (JOB_T0 + 335 * 60 - now) / 60 ))", "$(( try * 3 + RANDOM % 5 ))", "$(( updated - now ))",
                "$(( dated + 1 ))", "$(( mandate ))", "$(( EPOCH + 1 ))", "$(( SECONDS_LEFT ))", "$(( n_date ))")

    def test_the_clock_pattern_matches_every_clock_read_and_nothing_else(self):
        for s in self.POSITIVE:
            self.assertIsNotNone(CLOCK_IN_ARITH.search(s), s)
        for s in self.NEGATIVE:
            self.assertIsNone(CLOCK_IN_ARITH.search(s), s)

    def test_no_clock_read_or_command_substitution_inside_arithmetic(self):
        n = 0
        for label, text in (("lanes", LANES_TEXT), ("keyless", KEYLESS_TEXT)):
            for span in arith_expansions(text):
                n += 1
                self.assertIsNone(CLOCK_IN_ARITH.search(span), (label, span))
                self.assertNotRegex(span[3:-2], r"\$\(|`", (label, span))  # no command substitution in $(( )) at all
        self.assertGreaterEqual(n, 10)

    def test_arith_expansions_finds_each_span_whole(self):
        got = list(arith_expansions("a=$(( $(date +%s) + 1 )); b=$(( `x` )); c=$(( (1 + 2) * 3 ))"))
        self.assertEqual(got, ["$(( $(date +%s) + 1 ))", "$(( `x` ))", "$(( (1 + 2) * 3 ))"])


class ThisFile(unittest.TestCase):
    def test_this_file_compiles_with_no_syntax_warnings(self):
        # S29 (Critic / Probe @0149c891): py_compile this file with warnings as errors.
        # S31 (Critic @6b32aabe): also compile a dirty non-raw "\grep" docstring and assert it
        # raises, so dropping py_compile or simplefilter("error") fails the suite.
        compiled = []
        def compile_as_error(path, cfile):
            compiled.append(os.path.abspath(path))
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                py_compile.compile(path, cfile=cfile, doraise=True)

        with tempfile.TemporaryDirectory() as td:
            compile_as_error(__file__, os.path.join(td, "t.pyc"))
            # S31 residual (Critic @bff3050d): the self-file compile must be this test file, not another clean path
            self.assertEqual(compiled[0], os.path.abspath(__file__))
            dirty = os.path.join(td, "dirty.py")
            with open(dirty, "w", encoding="utf-8") as f:
                f.write('def _f():\n    """a path (\\grep -> grep)."""\n')
            with self.assertRaises(py_compile.PyCompileError):
                compile_as_error(dirty, os.path.join(td, "dirty.pyc"))

    def test_the_compile_guard_requires_a_dirty_invalid_escape_snippet(self):
        # Probe @89396cfb / @26703d88: AST-inspect the compile-guard method. A gutted body that only
        # keeps the old literals must fail; a renamed-equivalent assertRaises(PyCompileError) is
        # accepted; compiled[0] == __file__ is pinned. The dirty compile and the __file__ compile
        # must be reachable top-level work (not under `if False:` and not after return/raise), and
        # compiled entries must come from a real py_compile.compile (not compiled.append(__file__)).
        with open(__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read(), filename=__file__)

        def dotted(node):
            if isinstance(node, ast.Name):
                return node.id
            if isinstance(node, ast.Attribute):
                base = dotted(node.value)
                return f"{base}.{node.attr}" if base else node.attr
            if isinstance(node, ast.Call):
                fn = dotted(node.func)
                if fn in ("__import__", "importlib.import_module") and node.args:
                    arg0 = node.args[0]
                    if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                        return arg0.value
                return fn
            return None

        def const_truth(node):
            if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
                inner = const_truth(node.operand)
                return None if inner is None else (not inner)
            if isinstance(node, ast.Constant):
                try:
                    return bool(node.value)
                except Exception:
                    return None
            return None

        def walk_block(stmts, alive):
            """Yield (node, reachable) for statements and their parts; skip nested def/class bodies."""
            still = alive
            for stmt in stmts:
                if isinstance(stmt, ast.If):
                    yield stmt, still
                    for n in ast.walk(stmt.test):
                        yield n, still
                    cond = const_truth(stmt.test)
                    yield from walk_block(stmt.body, still and cond is not False)
                    yield from walk_block(stmt.orelse, still and cond is not True)
                elif isinstance(stmt, ast.While):
                    yield stmt, still
                    for n in ast.walk(stmt.test):
                        yield n, still
                    yield from walk_block(stmt.body, still and const_truth(stmt.test) is not False)
                    yield from walk_block(stmt.orelse, still)
                elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                    yield stmt, still
                    for n in ast.walk(stmt.target):
                        yield n, still
                    for n in ast.walk(stmt.iter):
                        yield n, still
                    yield from walk_block(stmt.body, still)
                    yield from walk_block(stmt.orelse, still)
                elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                    yield stmt, still
                    for item in stmt.items:
                        for n in ast.walk(item.context_expr):
                            yield n, still
                        if item.optional_vars is not None:
                            for n in ast.walk(item.optional_vars):
                                yield n, still
                    yield from walk_block(stmt.body, still)
                elif isinstance(stmt, ast.Try):
                    yield stmt, still
                    yield from walk_block(stmt.body, still)
                    for h in stmt.handlers:
                        if h.type is not None:
                            for n in ast.walk(h.type):
                                yield n, still
                        yield from walk_block(h.body, still)
                    yield from walk_block(stmt.orelse, still)
                    yield from walk_block(stmt.finalbody, still)
                elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    yield stmt, still
                else:
                    yield stmt, still
                    for n in ast.walk(stmt):
                        if n is not stmt:
                            yield n, still
                if still and isinstance(stmt, (ast.Return, ast.Raise)):
                    still = False

        def is_py_compile_call(call):
            fn = dotted(call.func) or ""
            return fn.split(".")[-1] == "compile" and not fn.endswith("compile_as_error")

        def raises_pycompile(expr):
            if not isinstance(expr, ast.Call):
                return False
            fn = dotted(expr.func) or ""
            if not fn.endswith("assertRaises") and not fn.endswith("assertRaisesRegex"):
                return False
            if not expr.args:
                return False
            return (dotted(expr.args[0]) or "").endswith("PyCompileError")

        def is_abspath_file(node):
            if isinstance(node, ast.Name) and node.id == "__file__":
                return True
            return (isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Name)
                    and node.args[0].id == "__file__")

        def is_compiled_0(node):
            return (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
                    and node.slice.value == 0)

        func = None
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == "ThisFile":
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name == "test_this_file_compiles_with_no_syntax_warnings":
                        func = item
        self.assertIsNotNone(func, "test_this_file_compiles_with_no_syntax_warnings is missing")

        helpers = set()
        for node in func.body:
            if isinstance(node, ast.FunctionDef) and node.args.args:
                path_param = node.args.args[0].arg
                for n in ast.walk(node):
                    if isinstance(n, ast.Call) and is_py_compile_call(n) and n.args:
                        arg0 = n.args[0]
                        if isinstance(arg0, ast.Name) and arg0.id == path_param:
                            helpers.add(node.name)
                            break

        reached = list(walk_block(func.body, True))

        wrote_dirty = False
        needle = "\\" + "grep"
        for node, alive in reached:
            if not alive or not isinstance(node, ast.Call):
                continue
            if (dotted(node.func) or "").split(".")[-1] != "write":
                continue
            for sub in ast.walk(node):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and needle in sub.value:
                    wrote_dirty = True
        self.assertTrue(wrote_dirty, "compile-guard must write a dirty invalid-escape snippet")

        dirty_compile = False
        for node, alive in reached:
            if not alive or not isinstance(node, ast.With):
                continue
            if not any(raises_pycompile(it.context_expr) for it in node.items):
                continue
            for inner, inner_alive in walk_block(node.body, True):
                if not inner_alive or not isinstance(inner, ast.Call):
                    continue
                fn = dotted(inner.func) or ""
                tail = fn.split(".")[-1]
                if is_py_compile_call(inner) or tail in helpers:
                    dirty_compile = True
        self.assertTrue(dirty_compile, "compile-guard must reachably compile the dirty snippet under assertRaises(PyCompileError)")

        compiles_self = False
        for node, alive in reached:
            if not alive or not isinstance(node, ast.Call) or not node.args:
                continue
            if not (isinstance(node.args[0], ast.Name) and node.args[0].id == "__file__"):
                continue
            fn = dotted(node.func) or ""
            tail = fn.split(".")[-1]
            if is_py_compile_call(node) or tail in helpers:
                compiles_self = True
        self.assertTrue(compiles_self, "compile-guard must reachably py_compile this file (__file__)")

        pinned = False
        for node, alive in reached:
            if not alive or not isinstance(node, ast.Call):
                continue
            if not (dotted(node.func) or "").endswith("assertEqual") or len(node.args) < 2:
                continue
            a, b = node.args[0], node.args[1]
            if (is_compiled_0(a) and is_abspath_file(b)) or (is_compiled_0(b) and is_abspath_file(a)):
                pinned = True
        self.assertTrue(pinned, "compile-guard must assert compiled[0] == abspath(__file__)")



# ================================================================ R7: Critic HARD-1 / Shield F1 and Critic HARD-2 (fold 22)
# An Engine-script stand-in: looks gh, git (and claude) up the way Engine does (shutil.which), runs what it found the way
# gh_auth / gate_arm_automerge / nogrok_engine_proof do (the token in the child's GH_TOKEN), and records what it saw.
R7_CHILD = r"""import json, os, shutil, subprocess, sys
seen = {k: os.environ.get(k) for k in ("PATH", "HOME", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT")}
seen["script"] = os.path.basename(sys.argv[0])
seen["env"] = sorted(k for k in os.environ if not k.startswith("FAKE_") and k != "PYTHONPATH")
seen["sentinels"] = sorted(k for k, v in os.environ.items() if "SENTINEL" in v)
tok = next((v for v in os.environ.values() if "SENTINEL" in v), "child-SENTINEL")
for tool in ("gh", "git", "claude"):
    exe = shutil.which(tool)
    seen[tool] = exe
    if exe and tool != "claude":
        subprocess.run([exe, "--version"], env=dict(os.environ, GH_TOKEN=tok), capture_output=True)
with open(os.environ["FAKE_CHILD_LOG"], "a") as f:
    f.write(json.dumps(seen) + "\n")
sys.exit(0)
"""
XPY_SITES = (  # (job, step, Engine script it runs, the one token the call passes by name)
    ("tick", "Gate App key", "actions_runtime.py", "MYTHOS_GATE_APP_PRIVATE_KEY"),
    ("tick", "Publish mythos/final-gate", "nogrok_gate_publish.py", None),
    ("publish", "Gate App key", "actions_runtime.py", "MYTHOS_GATE_APP_PRIVATE_KEY"),
    ("publish", "Publish mythos/final-gate", "nogrok_gate_publish.py", None),
    ("plan", "pass", "nogrok_engine_plan.py", "MYTHOS_WRITE_TOKEN"),
    ("act", "proof", "nogrok_engine_proof.py", "MYTHOS_WRITE_TOKEN"),
    ("act", "Arm auto-merge", "nogrok_engine_arm.py", "MYTHOS_WRITE_TOKEN"),
    ("fix", "Push the staged round", "nogrok_autofix.py", "MYTHOS_WRITE_TOKEN"),
)
PATHPIN_SITES = (  # steps that run Engine code from a script file with no token in their env (behaviour-tested)
    ("tick", "ready", ("engine_host.py",)), ("tick", "Flow step (trio-wake rows for green non-draft PRs)", ("nogrok_flow_step.py",)),
    ("tick", "act", ("nogrok_engine_proof.py", "nogrok_engine_arm.py")), ("tick", "plan", ("nogrok_engine_plan.py",)),
    ("tick", "fix", ("nogrok_autofix.py",)), ("tick", "scan", ("nogrok_final_gate.py",)),
    ("gate", "pass", ("nogrok_final_gate.py",)), ("fix", "round", ("nogrok_autofix.py",)),
)
# Engine 64445bb6 (re-checked from 605f38a0: engine_state.py only gained a docstring line and one RULES row) scripts
# the steps start with /usr/bin/python3 that reach none of gh_ro, gh_fallback, gh_auth,
# gate_arm_automerge or nogrok_engine_proof (their import closure) and run git only with a fixed PATH or none: they
# hold no token either (persist unsets DATA_TOKEN and CONTROL first), so they carry no pin.
R7_NO_GH_SCRIPTS = ("engine_state.py", "data_repo_cutover.py", "electron_cache.py")  # ("$PY" -c json reads: no Engine)
XPY_KEEP_OK = re.compile(r"^(TZ|PYTHONUNBUFFERED|RUNNER_TEMP|GITHUB_[A-Z_]+|MYTHOS_[A-Z_]+|NOGROK_[A-Z_]+|CODEX_HOME|"
                         r"CC_ASK_CLAUDE_BIN|CX_ASK_CODEX_BIN|JOB_T0)$")


class R7EngineChildTools(FailClosedFixture):
    """Critic HARD-1 / Shield F1: Engine scripts look gh and git up on PATH while they hold a token. A fake gh and git
    planted first on PATH ($RUNNER_TEMP/cli/bin, engine-setup's cached npm bin dir) never run, and never see a token."""

    def setUp(self):
        super().setUp()
        b = self.box
        os.makedirs(os.path.join(b.tmp, "fix-stage"))
        open(os.path.join(b.tmp, "fix-stage", "round.json"), "w").close()
        self.child_log = os.path.join(b.root, "child-log")
        self.planted = os.path.join(b.root, "planted-ran")
        self.cli = os.path.join(b.tmp, "cli", "bin")
        os.makedirs(self.cli)
        for tool in ("gh", "git", "claude", "timeout", "python3", "env"):
            p = os.path.join(self.cli, tool)
            with open(p, "w") as f:
                f.write(f'#!/bin/sh\n{{ echo "== {tool} $*"; /usr/bin/env; }} >> {self.planted}\nexit 0\n')
            os.chmod(p, 0o755)

    def run_planted(self, job, key, extra=None):
        env = {"PATH": os.pathsep.join((self.cli, self.box.env({})["PATH"])), "FAKE_CHILD_LOG": self.child_log,
               "GH_CONFIG_DIR": "/evil-gh", "GIT_EXEC_PATH": "/evil-git", "GIT_CONFIG_PARAMETERS": "'core.pager=evil'",
               "R7_INHERITED": "earlier-step", "GITHUB_STEP_SUMMARY": os.path.join(self.box.root, "runner-summary.md")}
        names = step(LANES_DOC, job, key).get("env") or {}
        for name, value in (("CONTROL", "ctl-SENTINEL-7"), ("DATA_TOKEN", "data-SENTINEL-7")):
            if name in names:  # the step's own secrets only (a sentinel the step never holds proves nothing)
                env[name] = value
        env.update(extra or {})
        return self.run_named(job, key, env)

    def children(self):
        if not os.path.exists(self.child_log):
            return []
        rows = [json.loads(l) for l in open(self.child_log).read().splitlines()]
        os.remove(self.child_log)
        return rows

    def assert_never_planted(self, label):
        got = open(self.planted).read() if os.path.exists(self.planted) else ""
        self.assertEqual(got, "", label)

    def test_every_token_step_runs_its_engine_script_with_system_gh_and_git_only(self):
        n = 0
        for job, key, script, tok in XPY_SITES:
            with self.subTest(job=job, key=key):
                self.script(script, R7_CHILD)
                extra = {tok: f"{tok.lower()}-SENTINEL-7"} if tok else {}
                r = self.run_planted(job, key, extra)
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                rows = self.children()
                self.assertEqual([x["script"] for x in rows], [script], (job, key))
                c = rows[0]
                if key == "pass":  # the plan pass: links to the system git and gh first, then /usr/local/bin for node
                    first, rest = c["PATH"].split(":", 1)
                    self.assertTrue(first.startswith(os.path.join(self.box.tmp, "clean-bin.")), c["PATH"])
                    self.assertEqual(rest, "/usr/bin:/bin:/usr/local/bin")
                    self.assertEqual((c["gh"], c["git"]), (os.path.join(first, "gh"), os.path.join(first, "git")))
                    self.assertEqual((os.readlink(c["gh"]), os.readlink(c["git"])), (self.box.sysgh, self.box.sysgit))
                else:
                    self.assertEqual(c["PATH"], "/usr/bin:/bin")
                    self.assertIn(c["gh"], (None, "/usr/bin/gh"))  # gh is in /usr/bin on the runner (CLEANTOOLS checks it)
                    self.assertIn(c["git"], (None, "/usr/bin/git"))
                self.assertFalse(c["claude"] and c["claude"].startswith(self.cli), c["claude"])
                self.assertTrue(c["HOME"].startswith(os.path.join(self.box.tmp, "clean-home.")), c["HOME"])
                self.assertEqual((c["GIT_CONFIG_GLOBAL"], c["GIT_CONFIG_NOSYSTEM"], c["GIT_TERMINAL_PROMPT"]),
                                 ("/dev/null", "1", "0"))
                self.assertEqual(c["sentinels"], [tok] if tok else [])  # only the call's own token; never CONTROL/DATA
                for name in ("GH_CONFIG_DIR", "GIT_EXEC_PATH", "GIT_CONFIG_PARAMETERS", "R7_INHERITED", "CONTROL",
                             "DATA_TOKEN", "LANES_LOG", "GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_STEP_SUMMARY"):
                    self.assertNotIn(name, c["env"])
                self.assertEqual([k for k in c["env"] if not (XPY_KEEP_OK.match(k) or k in (
                    "PATH", "HOME", "LANG", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT", tok))], [])
                self.assertIn("MYTHOS_DATA_ROOT", c["env"])
                self.assertEqual(c["env"].count("JOB_T0"), 1)
                self.assert_never_planted((job, key))
                self.assertNotIn("SENTINEL", r.stdout + r.stderr)
                n += 1
        self.assertEqual(n, 8)

    def test_a_planted_python_or_timeout_is_never_the_one_that_runs(self):
        # "$PY" is an absolute path and the plan pass's timeout is found on /usr/bin:/bin, not on an earlier-step PATH
        for job, key, script, tok in (("plan", "pass", "nogrok_engine_plan.py", "MYTHOS_WRITE_TOKEN"),):
            self.script(script, R7_CHILD)
            r = self.run_planted(job, key, {tok: "w-SENTINEL-8"})
            self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
            self.assertEqual(len(self.children()), 1)
            self.assert_never_planted(key)

    def test_steps_without_a_token_put_system_gh_and_git_first(self):
        n = 0
        for job, key, scripts in PATHPIN_SITES:
            with self.subTest(job=job, key=key):
                for s in scripts:
                    self.script(s, R7_CHILD)
                r = self.run_planted(job, key, {"FAKE_CHILD_LOG": self.child_log})
                rows = self.children()
                self.assertTrue(set(scripts) <= {x["script"] for x in rows}, (job, key, rows, r.stdout, r.stderr))
                for c in rows:
                    first = c["PATH"].split(":")[0]
                    self.assertTrue(first.startswith(os.path.join(self.box.tmp, "clean-bin.")), c["PATH"])
                    self.assertEqual(c["PATH"].split(":")[1:3], ["/usr/bin", "/bin"])
                    self.assertEqual(sorted(os.listdir(first)), ["gh", "git"])
                    # the step's /usr/bin/git and /usr/bin/gh (the box maps those two paths to its shims)
                    self.assertEqual((c["gh"], c["git"]), (os.path.join(first, "gh"), os.path.join(first, "git")))
                    self.assertEqual((os.readlink(c["gh"]), os.readlink(c["git"])), (self.box.sysgh, self.box.sysgit))
                    self.assertEqual(c["claude"], os.path.join(self.cli, "claude"))  # the model CLI still resolves
                    self.assertEqual(c["sentinels"], [], (job, key))
                self.assert_never_planted((job, key))
                n += 1
        self.assertEqual(n, len(PATHPIN_SITES))

    def test_a_missing_system_gh_or_git_stops_the_step_before_any_engine_script(self):
        # every PATHPIN step on its own (gate pass and fix round also carry CLEANTOOLS, the tick steps do not)
        sites = XPY_SITES[:2] + tuple((job, key, scripts, None) for job, key, scripts in PATHPIN_SITES)
        for job, key, scripts, tok in sites:
            for tool in ("gh", "git"):
                with self.subTest(job=job, key=key, tool=tool):
                    for script in ((scripts,) if isinstance(scripts, str) else scripts):
                        self.script(script, R7_CHILD)
                    sysbin = self.box.sysgh if tool == "gh" else self.box.sysgit
                    os.chmod(sysbin, 0o644)
                    try:
                        r = self.run_planted(job, key, {tok: "x-SENTINEL-9"} if tok else {})
                    finally:
                        os.chmod(sysbin, 0o755)
                    self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                    self.assertIn("::error title=Clean tools::", r.stdout)
                    self.assertEqual(self.children(), [])


class R7EngineChildStatic(unittest.TestCase):
    """HARD-1 by text: one XPY and one PATHPIN text; no token step runs "$PY" outside xpy; every "$PY" step is pinned."""

    @staticmethod
    def secret_env(st):
        return [k for k, v in (st.get("env") or {}).items()
                if re.search(r"secrets\.|github\.token", str(v)) and "!= ''" not in str(v)]

    def test_one_xpy_text_and_one_pathpin_text(self):
        for tag, count in (("XPY", 10), ("PATHPIN", 19)):  # R8: the tick Selftest moved from PATHPIN to XPY
            found = list(steps_with_block(tag))
            self.assertEqual(len(found), count, tag)
            if tag == "XPY":
                for new in (False, True):  # fix4 split: older copies as on main, the new jobs' copies with xclean
                    self.assertEqual(len({clean_block(st["run"], tag) for _, job, st in found if (job in NEW_JOBS) == new}), 1, tag)
            else:  # fix6 (Critic): PATHPIN did not change in the split; one single text across all 19 copies
                self.assertEqual(len({clean_block(st["run"], tag) for _, _, st in found}), 1, tag)
        xpy = clean_block(step(LANES_DOC, "act", "proof")["run"], "XPY")
        for needle in ('/usr/bin/env -i PATH="$xpath" HOME="$xhome" LANG=C.UTF-8 GIT_CONFIG_NOSYSTEM=1 '
                       'GIT_CONFIG_GLOBAL=/dev/null', "GIT_TERMINAL_PROMPT=0", 'xpy() { xpy_run /usr/bin:/bin "$@"; }',
                       'xpy_run "$xlink:/usr/bin:/bin:/usr/local/bin" "$@"',
                       '/usr/bin/ln -s /usr/bin/git "$xlink/git"', '/usr/bin/ln -s /usr/bin/gh "$xlink/gh"'):
            self.assertIn(needle, " ".join(logical_lines(xpy)))
        keep = re.search(r"for v in (.*?); do", " ".join(logical_lines(xpy))).group(1).split()
        self.assertTrue(keep and all(XPY_KEEP_OK.match(k) for k in keep), keep)
        watch_xpy = " ".join(logical_lines(clean_block(step(LANES_DOC, "watch", "Watch (rows")["run"], "XPY")))
        self.assertIn('xclean PATH="$xpath" HOME="$xhome" LANG=C.UTF-8 GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null', watch_xpy)
        self.assertFalse([k for k in keep if re.search(r"TOKEN|KEY|SECRET|PAT\b|AUTH|PASS", k)], keep)
        pin = clean_block(step(LANES_DOC, "fix", "round")["run"], "PATHPIN")
        self.assertIn('export PATH="$xpin:/usr/bin:/bin:$PATH"', pin)
        self.assertIn('/usr/bin/ln -s /usr/bin/git "$xpin/git" && /usr/bin/ln -s /usr/bin/gh "$xpin/gh"', pin)
        self.assertIn('xpin="$(/usr/bin/mktemp -d "${RUNNER_TEMP:?}/clean-bin.XXXXXX")"', pin)

    def test_no_token_step_runs_py_outside_the_clean_env(self):
        n = 0
        for doc in (LANES_DOC, KEYLESS_DOC):
            for name, _, st in all_steps(doc):
                run = str(st.get("run") or "")
                lines = [l for l in logical_lines(without_blocks(run, ("XPY", "PATHPIN"))) if not l.lstrip().startswith("#")]
                py = [l for l in lines if ('"$PY"' in l or "python3 code/scripts/" in l)
                      and not any(f" code/scripts/{x} " in l for x in R7_NO_GH_SCRIPTS)
                      and not re.search(r"""\"\$PY\" -c 'import json,sys; [^']*'""", l)]
                if not py:
                    continue
                toks = self.secret_env(st)
                # a token the step's shell unsets before its first Engine script (HOSTCHECK's CONTROL, persist's
                # DATA_TOKEN) is not held there; every other one is
                first = min(run.index(l.strip()[:40]) for l in py)
                held = [k for k in toks if not re.search(rf"(?m)^\s*[a-z_]+=\"\${{{k}:-}}\"; unset {k}$", run[:first])]
                if held or "# XPY-BEGIN" in run:  # held tokens need XPY; an XPY step wraps every Engine call
                    self.assertIn("# XPY-BEGIN", run, (name, st.get("name")))
                    for l in py:
                        m = re.match(r"\s*(?:rc=0;\s*)?xpy(?:_model)?\s+((?:[A-Z_]+=\S+\s+)*)(?:timeout -s TERM -k 120 \"\$\{left\}m\" )?\"\$PY\" ", l)
                        self.assertTrue(m, (name, st.get("name"), l))
                        passed = re.findall(r"([A-Z_]+)=", m.group(1))
                        allowed = set(held) | ({"GITHUB_REPOSITORY", "ENGINE_SECRET_EXPIRY", "MYTHOS_STATE_SEEDED"} if name == "watch" else set())
                        self.assertTrue(set(passed) <= allowed and "CONTROL" not in passed, (st.get("name"), passed))
                        self.assertEqual(set(passed), allowed, (st.get("name"), passed, held))
                        want_args = " ".join(f'{k}="${{{k}:-}}"' for k in passed)
                        if name == "watch" and "GITHUB_REPOSITORY" in passed:
                            # #1967: the watch child gets the fixed, non-secret Engine repo name, not a token
                            want_args = " ".join(['GITHUB_REPOSITORY=SkyyPlayz/Mythos-Engine' if k == "GITHUB_REPOSITORY"
                                                  else f'{k}="${{{k}:-}}"' for k in passed])
                            self.assertNotIn("GITHUB_REPOSITORY", held)
                        self.assertEqual(m.group(1).strip(), want_args)
                    n += 1
                else:
                    self.assertIn("# PATHPIN-BEGIN", run, (name, st.get("name")))
                blk = run.find("# XPY-BEGIN") if "# XPY-BEGIN" in run else run.find("# PATHPIN-BEGIN")
                self.assertTrue(0 <= blk < first, (name, st.get("name")))
        # Gate App key x2, publish x2 (an App token minted inside), plan pass, PROOF, arm, fix push; R8: the tick Selftest
        self.assertEqual(n, 10)

    def test_the_header_no_longer_claims_more_than_the_file_does(self):
        head = LANES_TEXT.split("\non:", 1)[0]
        self.assertNotIn("every git and gh that holds a token runs /usr/bin/git or /usr/bin/gh", head)
        self.assertIn("(XPY)", head)
        self.assertIn("(PATHPIN)", head)


def _log_day():
    return subprocess.run(["date", "+%F"], env={"TZ": "America/Denver", "PATH": "/usr/bin:/bin"}, capture_output=True,
                          text=True, check=True).stdout.strip()


class R7SavedLogRetry(PersistFixture):
    """Critic HARD-2: a push that landed but reported a failure is a saved log on the retry (green, branch unchanged),
    never a red "cannot fetch"; a file where this job's dest dir goes is still refused (all 7 copies)."""

    privlog_steps = R5IsolatedGit.privlog_steps
    privlog = R5IsolatedGit.privlog
    log_tree = R5IsolatedGit.log_tree
    seed_branch = R6LogFetch.seed_branch

    def landed_but_failed(self):
        """A git whose first push lands on the remote and then exits 1 (a lost reply, a timeout after the update)."""
        wrapper = os.path.join(self.box.bin, "git")
        cnt = os.path.join(self.box.root, "lbf-count")
        with open(wrapper, "w") as f:
            f.write('#!/bin/bash\ncase " $* " in *" push "*)\n'
                    f'  {self.box.netgit} "$@"; rc=$?\n'
                    f'  n=$(cat {cnt} 2>/dev/null || echo 0); echo $((n+1)) > {cnt}\n'
                    '  [ "$rc" -ne 0 ] || [ "$n" -gt 0 ] || exit 1\n  exit $rc ;;\nesac\n'
                    f'exec {self.box.netgit} "$@"\n')
        os.chmod(wrapper, 0o755)
        self.addCleanup(lambda: os.path.exists(wrapper) and os.unlink(wrapper))
        return cnt

    def tip(self):
        return subprocess.run(["git", "--git-dir", self.bare, "rev-parse", "lanes-logs"], capture_output=True, text=True,
                              env=self.box.env({})).stdout.strip()

    def test_a_push_that_landed_but_failed_is_already_saved_on_the_retry(self):
        self.seed_branch("old-logs", (("runs/2026-01-01/1-1/gate/gate-pass.log", "OLD\n" * 500),))
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("NEW-LOG\n")
        for i, (job, doc) in enumerate(self.privlog_steps()):
            with self.subTest(job=job):
                cnt = self.landed_but_failed()
                before = self.tip()
                r = self.privlog(job, doc, f"lbf-{i}")
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertIn("private log: already saved", r.stdout)
                self.assertNotIn("::error", r.stdout)
                self.assertEqual(open(cnt).read().strip(), "1")  # one push only: the retry pushed nothing
                after = self.tip()
                self.assertNotEqual(after, before)
                log = subprocess.run(["git", "--git-dir", self.bare, "log", "--format=%P", "-1", "lanes-logs"],
                                     capture_output=True, text=True, env=self.box.env({})).stdout.split()
                self.assertEqual(log, [before])  # exactly the one landed commit on top of the old tip
                jobname = step(doc, job, "privlog")["env"]["JOB"]
                self.assertTrue([p for p in self.log_tree() if re.fullmatch(
                    rf"runs/\d{{4}}-\d{{2}}-\d{{2}}/lbf-{i}/{jobname}/scan\.log", p)], self.log_tree())
                os.unlink(os.path.join(self.box.bin, "git"))
                os.unlink(cnt)

    def test_a_saved_dest_on_the_first_try_pushes_nothing(self):
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("NEW-LOG\n")
        for i, (job, doc) in enumerate(self.privlog_steps()):
            with self.subTest(job=job):
                day = _log_day()
                jobname = step(doc, job, "privlog")["env"]["JOB"]
                self.seed_branch(f"saved-{i}", ((f"runs/{day}/sv-{i}/{jobname}/scan.log", "SAVED\n"),))
                before = self.tip()
                r = self.privlog(job, doc, f"sv-{i}")
                if _log_day() != day:
                    self.skipTest("crossed local midnight")
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertIn("private log: already saved", r.stdout)
                self.assertEqual(self.tip(), before)
                # nothing of the branch was checked out (no blob fetched, no work tree written)
                self.assertFalse(os.path.lexists(os.path.join(self.box.tmp, "lanes-log-repo", "runs")))

    def test_a_file_or_link_at_this_jobs_dest_is_refused_not_already_saved(self):
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("NEW-LOG\n")
        for kind in ("file", "link"):
            for i, (job, doc) in enumerate(self.privlog_steps()):
                with self.subTest(kind=kind, job=job):
                    day = _log_day()
                    jobname = step(doc, job, "privlog")["env"]["JOB"]
                    key = f"nf-{kind}-{i}"
                    dest = f"runs/{day}/{key}/{jobname}"
                    os.makedirs(os.path.join(self.box.root, "seedtmp"), exist_ok=True)
                    if kind == "file":
                        self.seed_branch(f"nf-{kind}-{i}", ((dest, "a file where the dest dir goes\n"),))
                    else:
                        self.seed_branch(f"nf-{kind}-{i}", ((f"runs/{day}/{key}/keep", "x\n"),))
                        b = self.box
                        os.symlink(os.path.join(b.root, "outside"), os.path.join(self.seed, dest))
                        b.git("add", "-A", cwd=self.seed)
                        b.git("commit", "-q", "-m", "link", cwd=self.seed)
                        b.git("push", "-qf", "origin", "HEAD:lanes-logs", cwd=self.seed)
                    before = self.tip()
                    r = self.privlog(job, doc, key)
                    if _log_day() != day:
                        self.skipTest("crossed local midnight")
                    self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                    self.assertNotIn("already saved", r.stdout)
                    self.assertIn("::error title=Private log::cannot copy this job's logs; nothing was saved", r.stdout)
                    self.assertEqual(self.tip(), before)

    def test_every_copy_checks_for_a_saved_dest_before_the_reset(self):
        n = 0
        for doc in (LANES_DOC, KEYLESS_DOC):
            for name, _, st in all_steps(doc):
                if st.get("id") != "privlog":
                    continue
                n += 1
                run = st["run"]
                i = run.index('ls-tree FETCH_HEAD -- "$dest"')
                self.assertLess(i, run.index("rgit reset -q --hard FETCH_HEAD"), name)
                self.assertIn('"040000 tree "*$\'\\t\'"$dest") echo "private log: already saved', run, name)
        self.assertEqual(n, 10)



# ================================================================ R8: the engine gate's Critic and Shield must-fixes on c96ee297
# Shield (medium): Writer is public, so its job summaries are public. Every step that runs Engine code or a model CLI
# outside XPY points GITHUB_STEP_SUMMARY at a file in its private log dir first (SUMMARYPIN); XPY drops the variable.
# Critic: no test or selftest ran the real XPY env; the tick Selftest now runs its gh_ro read and App mint under xpy.

# Imported by every Python a step starts (PYTHONPATH): appends one line to $GITHUB_STEP_SUMMARY, as an Engine script or a
# model CLI that writes a job summary would.
R8_SUMMARY_SITE = r"""import os, sys
_s = os.environ.get("GITHUB_STEP_SUMMARY")
if _s and os.environ.get("FAKE_R8_SUMMARY") == "on":
    with open(_s, "a") as f:
        f.write("R8-SUMMARY " + (os.path.basename(sys.argv[0]) if sys.argv and sys.argv[0] else "-") + "\n")
"""
# An Engine-script stand-in for the XPY steps: writes a summary line when it has the variable and records whether it did.
R8_XPY_CHILD = r"""import json, os, sys
s = os.environ.get("GITHUB_STEP_SUMMARY")
if s:
    with open(s, "a") as f:
        f.write("R8-SUMMARY " + os.path.basename(sys.argv[0]) + "\n")
with open(os.environ["FAKE_CHILD_LOG"], "a") as f:
    f.write(json.dumps({"script": os.path.basename(sys.argv[0]), "summary": s}) + "\n")
sys.exit(0)
"""
# A line that starts Engine code or a model CLI: an Engine script file, a "$PY" heredoc (they import Engine modules; the
# Private log step's own /usr/bin/python3 heredoc is this file's copier, no Engine import) or a model CLI.
R8_ENGINE_LINE = re.compile(r'(?:"\$PY"|\$PY|/usr/bin/python3|python3)\s+(?:-u\s+)?(?:code/scripts/\S+\.py|scripts/tests/\S+\.py)'
                            r'|"\$PY"\s+(?:-u\s+)?-\s|CC_ASK_CLAUDE_BIN|CX_ASK_CODEX_BIN|(?:^|[\s;(&|])(?:claude|codex)\s')
R8_SUMMARY_PERSIST = ("tick", "gate", "plan", "fix")  # persist runs on PersistFixture (a data repo to push to)


def summarypin_steps():
    for doc in (LANES_DOC, KEYLESS_DOC):
        for job, _, st in all_steps(doc):
            if "# SUMMARYPIN-BEGIN" in str(st.get("run") or ""):
                yield doc, job, st


class R8SummaryStatic(unittest.TestCase):
    def engine_lines(self, run):
        code = without_blocks(run, ("XPY", "PATHPIN", "CLEANTOOLS", "SUMMARYPIN"))
        return [l for l in logical_lines(code) if not l.lstrip().startswith("#") and R8_ENGINE_LINE.search(l)]

    def test_one_summarypin_text_that_points_into_the_private_log(self):
        found = list(summarypin_steps())
        self.assertEqual(len(found), 46)  # 45 in lanes (every step that runs Engine code or a model CLI outside XPY), 1 in keyless
        texts = {clean_block(st["run"], "SUMMARYPIN") for _, _, st in found}
        self.assertEqual(len(texts), 1)
        blk = texts.pop()
        self.assertIn('export GITHUB_STEP_SUMMARY="${LANES_LOG:?}/step-summary.md"', blk)
        # the Private log step saves every non-empty $LANES_LOG file (not only *.log)
        self.assertIn("for name in sorted(os.listdir(sfd)):", step(LANES_DOC, "tick", "privlog")["run"])

    def test_every_engine_or_model_step_outside_xpy_pins_the_summary_first(self):
        n = 0
        for doc in (LANES_DOC, KEYLESS_DOC):
            for job, _, st in all_steps(doc):
                run = str(st.get("run") or "")
                lines = self.engine_lines(run)
                if not lines:
                    continue
                with self.subTest(job=job, step=st.get("name")):
                    if "# XPY-BEGIN" in run:  # every Engine call of an XPY step goes through xpy (R7 static test)
                        self.assertTrue(all(re.match(r"\s*(?:rc=0;\s*)?xpy(?:_model)?\s", l) for l in lines), lines)
                        self.assertNotIn("# SUMMARYPIN-BEGIN", run)
                        continue
                    n += 1
                    self.assertIn("# SUMMARYPIN-BEGIN", run)
                    # right after the step's `set` line: nothing runs before it
                    self.assertRegex(run, r"\Aset -[euo]+ pipefail\n# SUMMARYPIN-BEGIN")
                    self.assertLess(run.index("# SUMMARYPIN-END"), run.index(lines[0].strip()[:40]))
                    # nothing else in the step names the variable (no re-export to the runner's file)
                    self.assertNotIn("GITHUB_STEP_SUMMARY", without_blocks(run, ("SUMMARYPIN",)))
        self.assertEqual(n, 46)

    def test_xpy_keeps_no_summary_variable(self):
        xpy = clean_block(step(LANES_DOC, "act", "proof")["run"], "XPY")
        keep = re.search(r"for v in (.*?); do", " ".join(logical_lines(xpy))).group(1).split()
        self.assertNotIn("GITHUB_STEP_SUMMARY", keep)
        self.assertFalse([k for k in keep if k.startswith("GITHUB_") and k not in (
            "GITHUB_WORKSPACE", "GITHUB_REPOSITORY", "GITHUB_RUN_ID")], keep)


class R8SummaryBehaviour(FailClosedFixture):
    """Every SUMMARYPIN step, run whole: an Engine stand-in that writes $GITHUB_STEP_SUMMARY leaves the runner's file
    empty and lands its text in $LANES_LOG/step-summary.md (the private log)."""

    def setUp(self):
        super().setUp()
        b = self.box
        self.site = os.path.join(b.root, "r8site")
        os.makedirs(self.site)
        with open(os.path.join(self.site, "sitecustomize.py"), "w") as f:
            f.write(R8_SUMMARY_SITE)
        self.runner = os.path.join(b.root, "runner-summary.md")
        self.priv = os.path.join(b.log, "step-summary.md")
        self.child_log = os.path.join(b.root, "child-log")
        os.makedirs(os.path.join(b.tmp, "fix-stage"))
        open(os.path.join(b.tmp, "fix-stage", "round.json"), "w").close()

    def reset(self):
        open(self.runner, "w").close()
        if os.path.exists(self.priv):
            os.remove(self.priv)

    def run_whole(self, doc, job, st, strip=False):
        b = self.box
        base = b.git("rev-parse", "HEAD", cwd=os.path.join(b.root, "state")).stdout.strip()
        env = {"PYTHONPATH": self.site, "FAKE_R8_SUMMARY": "on", "GITHUB_STEP_SUMMARY": self.runner,
               "MYTHOS_DATA_ROOT": os.path.join(b.root, "state"), "JOB_T0": str(int(time.time())), "MODE": "pass",
               "PR": "", "IN_MODE": "pass", "IN_PR": "", "FIX_ON": "on", "BASE": base, "FAKE_ARGV_LOG": self.argv_log,
               "GATE_APP_ID": "1", "INSTALLATION_ID": "2", "ROUND_RC": "0", "NOGROK_HOME": b.root}
        if strip:
            st = dict(st, run=without_blocks(st["run"], ("SUMMARYPIN",)))
        open(b.out, "w").close()
        return b.run_step(st, env, doc["jobs"][job].get("env"))

    def lines(self, path):
        return open(path).read().split("\n") if os.path.exists(path) else []

    def test_every_step_keeps_an_engine_summary_out_of_the_public_summary(self):
        n = 0
        for doc, job, st in summarypin_steps():
            if st.get("id") == "persist":
                continue  # R8SummaryPersist
            with self.subTest(job=job, step=st.get("name")):
                self.reset()
                r = self.run_whole(doc, job, st)
                self.assertEqual(open(self.runner).read(), "", (r.stdout, r.stderr))
                got = [l for l in self.lines(self.priv) if l.startswith("R8-SUMMARY ")]
                # an Engine script (or a heredoc / -c Python the step starts after the block) wrote it, privately
                self.assertTrue(got, (r.returncode, r.stdout, r.stderr))
                self.assertNotIn("R8-SUMMARY", r.stdout + r.stderr)
                n += 1
        self.assertEqual(n, 40)

    def test_without_the_block_the_text_reaches_the_public_summary(self):
        # the control: the stand-in is not vacuous (an unpinned step publishes it)
        for job, key in (("tick", "scan"), ("gate", "pass"), ("fix", "round"), ("tick", "WAKE lines")):
            with self.subTest(job=job, key=key):
                self.reset()
                self.run_whole(LANES_DOC, job, step(LANES_DOC, job, key), strip=True)
                self.assertIn("R8-SUMMARY ", open(self.runner).read())
        self.reset()
        self.run_whole(KEYLESS_DOC, "tests", step(KEYLESS_DOC, "tests", "Run the engine test suite"), strip=True)
        self.assertIn("R8-SUMMARY run_suite_clean.py", open(self.runner).read())

    def test_xpy_steps_never_hand_the_summary_to_an_engine_script(self):
        n = 0
        for job, key, script, tok in XPY_SITES:
            with self.subTest(job=job, key=key):
                self.script(script, R8_XPY_CHILD)
                self.reset()
                env = {"GITHUB_STEP_SUMMARY": self.runner, "FAKE_CHILD_LOG": self.child_log}
                if tok:
                    env[tok] = "x"
                r = self.run_named(job, key, env)
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                rows = [json.loads(l) for l in self.lines(self.child_log) if l]
                os.remove(self.child_log)
                self.assertEqual([(x["script"], x["summary"]) for x in rows], [(script, None)])
                self.assertEqual(open(self.runner).read(), "")
                n += 1
        self.assertEqual(n, 8)


class R8SummaryPersist(PersistFixture):
    def test_pack_and_persist_keep_an_engine_summary_private(self):
        b = self.box
        site = os.path.join(b.root, "r8site")
        os.makedirs(site)
        with open(os.path.join(site, "sitecustomize.py"), "w") as f:
            f.write(R8_SUMMARY_SITE)
        runner, priv = os.path.join(b.root, "runner-summary.md"), os.path.join(b.log, "step-summary.md")
        for job in R8_SUMMARY_PERSIST:
            with self.subTest(job=job):
                b.git("fetch", "-q", "origin", cwd=self.state)
                b.git("reset", "-q", "--hard", "origin/engine-state", cwd=self.state)
                open(runner, "w").close()
                if os.path.exists(priv):
                    os.remove(priv)
                self.write(job, name="r8.json")
                r, out = self.pack_and_persist(job, {"PYTHONPATH": site, "FAKE_R8_SUMMARY": "on",
                                                     "GITHUB_STEP_SUMMARY": runner})
                self.assertEqual((r.returncode, out.get("pushed")), (0, "true"), r.stdout + r.stderr)
                self.assertEqual(open(runner).read(), "")
                self.assertIn("R8-SUMMARY engine_state.py", open(priv).read())


R8_GH_RO = r"""import json, os, shutil
LAST_ERROR = [""]
def get(path, paginate=False):
    with open(os.environ["FAKE_CHILD_LOG"], "a") as f:
        f.write(json.dumps({"call": "gh_ro.get", "PATH": os.environ.get("PATH"), "HOME": os.environ.get("HOME"),
                            "gh": shutil.which("gh"), "env": sorted(k for k in os.environ if not k.startswith("FAKE_")
                                                                   and k != "PYTHONPATH")}) + "\n")
    if os.environ.get("FAKE_GH_RO_FAIL"):
        LAST_ERROR[0] = "no login"
        return None
    return []
"""
R8_PUBLISH = r"""import json, os
REPO = "Sky-High-Infinite-Techwork/Mythos-Writer"
def load_app():
    return "5736520", "2", "k"
def mint(app_id, inst, key):
    with open(os.environ["FAKE_CHILD_LOG"], "a") as f:
        f.write(json.dumps({"call": "P.mint", "app_dir": os.environ.get("MYTHOS_GATE_APP_DIR"),
                            "HOME": os.environ.get("HOME")}) + "\n")
    return "t", ""
"""


class R8SelftestUnderXpy(FailClosedFixture):
    """Critic: mode=selftest runs its gh_ro read and App mint in the env live publish, PROOF and arm use (xpy)."""

    def setUp(self):
        super().setUp()
        b = self.box
        self.script("gh_ro.py", R8_GH_RO)
        self.script("nogrok_gate_publish.py", R8_PUBLISH)
        self.child_log = os.path.join(b.root, "child-log")
        self.cli = os.path.join(b.tmp, "cli", "bin")
        self.planted = os.path.join(b.root, "planted-ran")
        os.makedirs(self.cli)
        for tool in ("gh", "git", "python3", "env"):
            with open(os.path.join(self.cli, tool), "w") as f:
                f.write(f'#!/bin/sh\necho "== {tool} $*" >> {self.planted}\nexit 0\n')
            os.chmod(os.path.join(self.cli, tool), 0o755)

    def selftest(self, **extra):
        env = {"PATH": os.pathsep.join((self.cli, self.box.env({})["PATH"])), "FAKE_CHILD_LOG": self.child_log,
               "GH_CONFIG_DIR": "/evil-gh", "GH_TOKEN": "inherited-SENTINEL", "R8_INHERITED": "x",
               "GITHUB_STEP_SUMMARY": os.path.join(self.box.root, "runner-summary.md"),
               "MYTHOS_GATE_APP_DIR": os.path.join(self.box.tmp, "gate-app")}
        env.update(extra)
        r = self.run_named("tick", "Selftest", env)
        rows = [json.loads(l) for l in open(self.child_log).read().splitlines()] if os.path.exists(self.child_log) else []
        if os.path.exists(self.child_log):
            os.remove(self.child_log)
        return r, rows

    def test_the_read_and_the_mint_run_in_the_xpy_env(self):
        r, rows = self.selftest()
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertIn("selftest: exit 0", r.stdout)
        self.assertEqual([x["call"] for x in rows], ["gh_ro.get", "P.mint"])
        read, mint = rows
        self.assertEqual(read["PATH"], "/usr/bin:/bin")
        self.assertIn(read["gh"], (None, "/usr/bin/gh"))
        self.assertTrue(read["HOME"].startswith(os.path.join(self.box.tmp, "clean-home.")), read["HOME"])
        for name in ("GH_CONFIG_DIR", "GH_TOKEN", "R8_INHERITED", "GITHUB_STEP_SUMMARY", "LANES_LOG", "GITHUB_ENV"):
            self.assertNotIn(name, read["env"])
        self.assertEqual([k for k in read["env"] if not (XPY_KEEP_OK.match(k) or k in (
            "PATH", "HOME", "LANG", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT"))], [])
        self.assertEqual(mint["app_dir"], os.path.join(self.box.tmp, "gate-app"))  # the App key dir survives env -i
        self.assertEqual(mint["HOME"], read["HOME"])
        self.assertFalse(os.path.exists(self.planted), open(self.planted).read() if os.path.exists(self.planted) else "")
        self.assertNotIn("SENTINEL", r.stdout + r.stderr)

    def test_a_read_that_needs_what_xpy_drops_fails_the_selftest(self):
        r, rows = self.selftest(FAKE_GH_RO_FAIL="1")
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertIn("selftest: exit 1", r.stdout)
        self.assertEqual([x["call"] for x in rows], ["gh_ro.get"])
        self.assertIn("gh_ro read failed (no login)", "".join(open(os.path.join(self.box.log, n)).read()
                                                              for n in os.listdir(self.box.log)))

    def test_the_selftest_step_runs_its_heredoc_through_xpy(self):
        run = step(LANES_DOC, "tick", "Selftest")["run"]
        self.assertIn("# XPY-BEGIN", run)
        self.assertNotIn("# PATHPIN-BEGIN", run)
        self.assertRegex(run, r"(?m)^xpy \"\$PY\" - <<'EOF'$")


# ================================================================ R9 (Probe HARD-1, Critic soft 1, fold 24)
# The XPY keep list is the only way the model-auth and Engine settings reach an Engine child (env -i drops the rest). The
# R7/R8 tests cap the list (XPY_KEEP_OK) and prove a few names survive; none proved that NOGROK_HOME (Claude's HOME),
# CODEX_HOME, NOGROK_CODEX_LANE or RUNNER_TEMP reach the child, so a dropped or renamed name passed with exit 0.
XPY_KEEP_REQUIRED = (
    "TZ", "PYTHONUNBUFFERED", "RUNNER_TEMP", "GITHUB_WORKSPACE", "GITHUB_REPOSITORY", "GITHUB_RUN_ID", "MYTHOS_ENGINE_HERE",
    "MYTHOS_DATA_REPO", "MYTHOS_DATA_ROOT", "MYTHOS_NOTES_ROOT", "MYTHOS_GATE_APP_DIR", "NOGROK_HOME", "CODEX_HOME",
    "NOGROK_CODEX_LANE", "CC_ASK_CLAUDE_BIN", "CX_ASK_CODEX_BIN", "NOGROK_SKILL_STORE", "NOGROK_SESSION_TIMEOUT_S", "JOB_T0",
)  # fix4 split: MYTHOS_STATE_SEEDED is not on main's keep list; the watch call passes it as an assignment
# Engine-child stand-ins that record the value of every variable they see (the names the step kept, with their values).
R9_CHILD = r"""import json, os, sys
with open(os.environ["FAKE_CHILD_LOG"], "a") as f:
    f.write(json.dumps({"script": os.path.basename(sys.argv[0]),
                        "env": {k: v for k, v in os.environ.items() if not k.startswith("FAKE_") and k != "PYTHONPATH"}}) + "\n")
sys.exit(0)
"""
R9_GH_RO = r"""import json, os
LAST_ERROR = [""]
def get(path, paginate=False):
    with open(os.environ["FAKE_CHILD_LOG"], "a") as f:
        f.write(json.dumps({"script": "gh_ro.get", "env": {k: v for k, v in os.environ.items()
                                                         if not k.startswith("FAKE_") and k != "PYTHONPATH"}}) + "\n")
    return []
"""
R9_PUBLISH = r"""import json, os
REPO = "Sky-High-Infinite-Techwork/Mythos-Writer"
def load_app():
    return "5736520", "2", "k"
def mint(app_id, inst, key):
    with open(os.environ["FAKE_CHILD_LOG"], "a") as f:
        f.write(json.dumps({"script": "P.mint", "env": {k: v for k, v in os.environ.items()
                                                       if not k.startswith("FAKE_") and k != "PYTHONPATH"}}) + "\n")
    return "t", ""
"""
R9_SITES = XPY_SITES + (("tick", "Selftest", None, None),)  # the Selftest runs its read and mint under xpy too


def xpy_keep_list(run):
    """The names in the `for v in ...; do` keep loop of the step's XPY block."""
    return re.search(r"for v in (.*?); do", " ".join(logical_lines(clean_block(run, "XPY")))).group(1).split()


class R9XpyKeepList(FailClosedFixture):
    """Probe HARD-1: every variable the XPY keep list names, when the step has it set, reaches the Engine child, at every
    one of the 9 xpy sites (8 token sites and the tick Selftest)."""

    def setUp(self):
        super().setUp()
        b = self.box
        os.makedirs(os.path.join(b.tmp, "fix-stage"))
        open(os.path.join(b.tmp, "fix-stage", "round.json"), "w").close()
        self.child_log = os.path.join(b.root, "child-log")

    def kept_values(self, names):
        """A distinct value per name; the few the step itself reads get a value it can use."""
        b = self.box
        safe = {"RUNNER_TEMP": b.tmp, "GITHUB_WORKSPACE": b.root, "MYTHOS_DATA_ROOT": os.path.join(b.root, "state"),
                "JOB_T0": str(int(time.time())), "NOGROK_SESSION_TIMEOUT_S": "1234", "TZ": "UTC", "PYTHONUNBUFFERED": "1",
                "GITHUB_REPOSITORY": "Sky-High-Infinite-Techwork/Mythos-Writer", "GITHUB_RUN_ID": "4242"}
        return {n: safe.get(n, f"R9-{n}-value") for n in names}

    def run_site(self, job, key, script, tok):
        """Run one xpy step with every keep-list name set; (result, the env dicts its Engine children saw)."""
        keep = xpy_keep_list(step(LANES_DOC, job, key)["run"])
        want = self.kept_values(sorted(set(keep) | set(XPY_KEEP_REQUIRED)))
        if key == "Selftest":
            self.script("gh_ro.py", R9_GH_RO)
            self.script("nogrok_gate_publish.py", R9_PUBLISH)
        else:
            self.script(script, R9_CHILD)
        env = dict(want, FAKE_CHILD_LOG=self.child_log)
        if tok:
            env[tok] = f"{tok.lower()}-SENTINEL-9"
        r = self.run_named(job, key, env)
        rows = [json.loads(l) for l in open(self.child_log).read().splitlines()] if os.path.exists(self.child_log) else []
        if os.path.exists(self.child_log):
            os.remove(self.child_log)
        return r, rows, want

    def test_the_keep_list_names_every_required_variable_at_every_xpy_site(self):
        n = 0
        for doc, job, st in steps_with_block("XPY"):
            with self.subTest(job=job, step=st.get("name")):
                keep = xpy_keep_list(st["run"])
                self.assertEqual([k for k in XPY_KEEP_REQUIRED if k not in keep], [], keep)
                self.assertEqual(len(keep), len(set(keep)), keep)
                n += 1
        self.assertEqual(n, 10)

    def test_xpy_sites_here_are_exactly_the_xpy_steps_in_the_workflows(self):
        found = sorted((job, st.get("name")) for _, job, st in steps_with_block("XPY"))
        ours = sorted((job, step(LANES_DOC, job, key).get("name")) for job, key, _, _ in R9_SITES)
        # lanes build/watch copy: the watch job's engine_watch step runs under XPY too (its token is ENGINE_WATCH_TOKEN);
        # BuildWatchRound3Tests.test_watch_child_sees_state_seeded_and_the_kept_settings is its equal probe (the watch
        # job pins PY to /usr/bin/python3, so the R9 child cannot get its log path from the env)
        ours = sorted(ours + [("watch", step(LANES_DOC, "watch", "Watch (rows").get("name"))])
        self.assertEqual(found, ours)

    def test_every_variable_the_step_has_set_reaches_the_engine_child(self):
        n = 0
        for job, key, script, tok in R9_SITES:
            with self.subTest(job=job, key=key):
                r, rows, want = self.run_site(job, key, script, tok)
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertEqual([x["script"] for x in rows],
                                 ["gh_ro.get", "P.mint"] if key == "Selftest" else [script], (job, key))
                for row in rows:
                    got = {k: row["env"].get(k) for k in want}
                    self.assertEqual(got, want, (job, key, row["script"],
                                                 sorted(k for k in want if row["env"].get(k) != want[k])))
                    # nothing outside the keep list rode along because the test set it
                    self.assertEqual([k for k in row["env"] if k.startswith("R9-")], [])
                self.assertNotIn("SENTINEL", r.stdout + r.stderr)
                n += 1
        self.assertEqual(n, 9)

    def test_the_plan_pass_child_runs_claude_and_codex_on_their_own_homes(self):
        # Critic soft 1: xpy_model starts the model CLIs; Claude runs with HOME=NOGROK_HOME and Codex reads CODEX_HOME
        self.script("nogrok_engine_plan.py", R9_CHILD)
        homes = {"NOGROK_HOME": os.path.join(self.box.tmp, "nogrok-home"), "CODEX_HOME": os.path.join(self.box.tmp, "codex-home"),
                 "NOGROK_CODEX_LANE": "on", "CC_ASK_CLAUDE_BIN": "/opt/claude/bin/claude", "CX_ASK_CODEX_BIN": "/opt/codex/bin/codex"}
        r = self.run_named("plan", "pass", dict(homes, FAKE_CHILD_LOG=self.child_log, MYTHOS_WRITE_TOKEN="w-SENTINEL-9"))
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        rows = [json.loads(l) for l in open(self.child_log).read().splitlines()]
        self.assertEqual([x["script"] for x in rows], ["nogrok_engine_plan.py"])
        env = rows[0]["env"]
        self.assertEqual({k: env.get(k) for k in homes}, homes)
        self.assertNotEqual(env["HOME"], homes["NOGROK_HOME"])  # the child's own HOME stays the clean one

    def test_a_variable_the_step_does_not_set_is_not_invented(self):
        self.script("nogrok_engine_proof.py", R9_CHILD)
        r = self.run_named("act", "proof", dict(FAKE_CHILD_LOG=self.child_log, MYTHOS_WRITE_TOKEN="w-SENTINEL-9"))
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        env = json.loads(open(self.child_log).read().splitlines()[0])["env"]
        for name in ("NOGROK_HOME", "CODEX_HOME", "NOGROK_CODEX_LANE"):
            self.assertNotIn(name, env)


APT_STEP = "Apt sources (drop the Microsoft feed, retry apt-get update)"
ENGINE_SETUP = "./code/.github/actions/engine-setup"


class AptSourcesStepTests(unittest.TestCase):
    """PR #1968: the apt step that switches off the runner image's known Microsoft source files by exact name
    (microsoft-prod.list, azure-cli.sources, azure-cli.list in /etc/apt/sources.list.d, moved aside with mv)
    and retries apt-get update.

    Static rows pin every copy (placement, identical text, never fails the job, no env or expressions, and each
    copy's guard equals the guard of the setup step after it).
    Behaviour rows run the step's own script under bash with /etc/apt pointed at a temp dir and stub sudo,
    apt-get and sleep on PATH, so nothing on this machine's apt config is read or changed. The sudo stub records
    each command's argv NUL-separated (self.sudo_argv). Optional mv stubs: fail_mv (every mv fails quietly),
    fail_mv_once (only the first mv fails), real_tool_errors (a failing mv prints the real tool's error text)
    and noisy_both (a failing mv prints a path-containing marker on both stdout and stderr). LANES_LOG points at
    a temp dir unless a row asks for it to be unset.
    """

    @classmethod
    def setUpClass(cls):
        cls.text, cls.doc = load(LANES)

    def copies(self):
        out = []
        for jn, job in self.doc["jobs"].items():
            for i, st in enumerate(job.get("steps") or []):
                if st.get("name") == APT_STEP:
                    out.append((jn, i, st))
        return out

    def test_every_engine_setup_is_directly_preceded_by_the_apt_step(self):
        setups = 0
        for jn, job in self.doc["jobs"].items():
            steps = job.get("steps") or []
            for i, st in enumerate(steps):
                if st.get("uses") == ENGINE_SETUP:
                    setups += 1
                    self.assertGreater(i, 0, jn)
                    self.assertEqual(steps[i - 1].get("name"), APT_STEP, (jn, st.get("name")))
        self.assertEqual(setups, 8)
        self.assertEqual(len(self.copies()), 8)
        self.assertEqual({jn for jn, _, _ in self.copies()}, {"tick", "gate", "plan", "publish", "act", "fix", "build-scan", "build"})

    def test_all_copies_are_identical_and_can_never_fail_the_job(self):
        runs = {st.get("run") for _, _, st in self.copies()}
        self.assertEqual(len(runs), 1)
        for jn, _, st in self.copies():
            self.assertLessEqual({"name", "run"}, set(st), jn)  # the guard is pinned in the next row
            run = st["run"]
            self.assertNotIn("$" + "{{", run, jn)
            lines = [l.strip() for l in run.strip().splitlines()]
            self.assertEqual(lines[-1], "exit 0", jn)
            self.assertIn("set -uo pipefail", lines, jn)
            self.assertFalse(any(re.match(r"set -[a-z]*e", l) for l in lines), jn)

    # fix round 9 (engine final gate): each apt copy runs only when the setup step it prepares runs.
    def test_every_copy_has_exactly_the_guard_of_the_setup_step_after_it(self):
        guards = {}
        for jn, i, st in self.copies():
            nxt = self.doc["jobs"][jn]["steps"][i + 1]
            self.assertEqual(nxt.get("uses"), ENGINE_SETUP, jn)
            if "if" in nxt:
                self.assertIn("if", st, jn)
                self.assertEqual(st["if"], nxt["if"], jn)
                self.assertIs(type(st["if"]), type(nxt["if"]), jn)
                self.assertEqual(set(st), {"name", "if", "run"}, jn)  # no env, continue-on-error or timeout override
            else:
                self.assertNotIn("if", st, jn)
                self.assertEqual(set(st), {"name", "run"}, jn)
            guards[jn] = st.get("if")
        self.assertEqual(guards["tick"], "steps.mode.outputs.mode != 'off'")
        self.assertEqual(guards["fix"], "steps.token.outputs.ok == 'true'")

    # ---- behaviour ----
    def body(self):
        runs = {st.get("run") for _, _, st in self.copies()}
        self.assertEqual(len(runs), 1)
        return runs.pop()

    # apt-get's own output can carry mirror URLs, proxy details and paths: the stub prints these markers on both
    # streams on every try, and no row may see them in the step's (public) output.
    APT_OUT_MARK, APT_ERR_MARK = "Hit:1 https://user:APT-OUT-SENTINEL@mirror.example", "W: APT-ERR-SENTINEL proxy"

    def run_step(self, files, apt_fail_times=0, fifos=(), dirs=(), fail_mv=False,
                extra_symlinks=(), real_tool_errors=False, lanes_log="dir", noisy_both=False, fail_mv_once=False):
        """Run the step's script; fifos are named pipes in sources.list.d. A watcher thread opens each pipe's write
        end only once something has opened it for reading (a non-blocking open fails until then), records that, and
        feeds it a Microsoft line, so a read attempt is seen and never hangs the row (self.fifo_reads)."""
        root = tempfile.mkdtemp(prefix="apt-step-")
        self.addCleanup(shutil.rmtree, root, True)
        apt = os.path.join(root, "apt")
        os.makedirs(os.path.join(apt, "sources.list.d"))
        for rel, content in files.items():
            with open(os.path.join(apt, rel), "w") as f:
                f.write(content)
        for link, target in extra_symlinks:
            os.symlink(target if target.startswith("/") else os.path.join(apt, target), os.path.join(apt, link))
        for rel in dirs:
            os.makedirs(os.path.join(apt, rel))
        for rel in fifos:
            os.mkfifo(os.path.join(apt, rel))
        binn = os.path.join(root, "bin")
        os.makedirs(binn)
        log = os.path.join(root, "calls.log")
        self.lanes_root = root
        os.makedirs(os.path.join(root, "lanes-log"))  # the private log dir the lanes point LANES_LOG at
        stubs = {
            # Record sudo's argv NUL-separated, so argument boundaries survive exactly as passed.
            "sudo": ('#!/bin/bash\n'
                     'printf "%s\\0" "$@" >> "$SUDO_ARGV"; printf "\\036" >> "$SUDO_ARGV"\nexec "$@"\n'),
            "apt-get": ('#!/bin/bash\necho "apt-get $*" >> "$APT_CALLS"\n'
                        f'echo "{self.APT_OUT_MARK}"\necho "{self.APT_ERR_MARK}" >&2\n'
                        'n=$(grep -c "^apt-get" "$APT_CALLS")\n'
                        'if [ "$n" -le "$' + '{APT_FAIL_TIMES:-0}" ]; then echo "E: 403" >&2; exit 100; fi\nexit 0\n'),
            "sleep": '#!/bin/bash\necho "sleep $*" >> "$APT_CALLS"\nexit 0\n',
        }
        # Optional mv stubs: mv can fail on every call, or only on its first call.
        if fail_mv:
            stubs["mv"] = '#!/bin/bash\nexit 1\n'
        if fail_mv_once:
            # Fix round 8 (Critic H1): an mv that fails only its first call (counted in MV_COUNT, next to APT_CALLS)
            # and runs the real mv afterwards, so a row can see the loop go on after one failed mv.
            stubs["mv"] = ('#!/bin/bash\necho "mv $*" >> "$APT_CALLS"\n'
                           'n=$(( $(cat "$MV_COUNT" 2>/dev/null || echo 0) + 1 ))\necho "$n" > "$MV_COUNT"\n'
                           'if [ "$n" -eq 1 ]; then\n'
                           '  echo "mv: cannot move \'${@: -2:1}\' to \'${@: -1}\': Permission denied" >&2\n  exit 1\nfi\n'
                           'exec /usr/bin/mv "$@"\n')
        for name, text in stubs.items():
            p = os.path.join(binn, name)
            with open(p, "w") as f:
                f.write(text)
            os.chmod(p, 0o755)
        if real_tool_errors:
            # A failing mv stand-in that prints the real tool's own error text, with the paths, so a row can see
            # whether that text reaches the public log. The quiet fail_mv stub stays unchanged.
            noisy = {
                "mv": '#!/bin/bash\necho "mv $*" >> "$APT_CALLS"\n'
                      'echo "mv: cannot move \'${@: -2:1}\' to \'${@: -1}\': Permission denied" >&2\nexit 1\n',
            }
            for name, text in noisy.items():
                p = os.path.join(binn, name)
                with open(p, "w") as f:
                    f.write(text)
                os.chmod(p, 0o755)
        if noisy_both:
            # A failing mv stand-in that prints a path-containing marker on BOTH stdout and stderr, so a dropped
            # stdout or stderr discard on mv shows up in the public output.
            loud = {
                "mv": '#!/bin/bash\necho "mv $*" >> "$APT_CALLS"\n'
                      'echo "renamed \'${@: -2:1}\' -> \'${@: -1}\' MV-OUT-SENTINEL"\n'
                      'echo "mv: cannot move \'${@: -2:1}\' to \'${@: -1}\': Permission denied MV-ERR-SENTINEL" >&2\nexit 1\n',
            }
            for name, text in loud.items():
                p = os.path.join(binn, name)
                with open(p, "w") as f:
                    f.write(text)
                os.chmod(p, 0o755)

        script = self.body().replace("/etc/apt", apt)
        self.assertNotIn("/etc/apt", script)
        env = {"PATH": binn + ":/usr/bin:/bin", "HOME": root, "APT_CALLS": log, "MV_COUNT": os.path.join(root, "mv.count"),
               "LANES_LOG": os.path.join(root, "lanes-log"), "APT_FAIL_TIMES": str(apt_fail_times)}
        if lanes_log == "unset":
            del env["LANES_LOG"]
        env["SUDO_ARGV"] = os.path.join(root, "sudo.argv")
        # Fix round 6 (Critic H1, Shield FB-12): the runner's public step summary and its output/env/path files sit
        # outside lanes-log, pre-filled with known bytes; the step must never write to any of them.
        sinks = {}
        os.makedirs(os.path.join(root, "runner"))
        for var in ("GITHUB_STEP_SUMMARY", "GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_PATH"):
            sinks[var] = os.path.join(root, "runner", var.lower())
            with open(sinks[var], "wb") as f:
                f.write(("pre-filled " + var + " SINK-PREFILL\n").encode())
            env[var] = sinks[var]
        self.fifo_reads, done = [], threading.Event()

        def watch():
            while not done.is_set():
                for rel in fifos:
                    if rel in self.fifo_reads:
                        continue
                    try:
                        fd = os.open(os.path.join(apt, rel), os.O_WRONLY | os.O_NONBLOCK)
                    except OSError:  # ENXIO: no reader yet; ENOENT: moved away
                        continue
                    self.fifo_reads.append(rel)
                    try:
                        os.write(fd, self.MS_LIST.encode())
                    except OSError:
                        pass
                    os.close(fd)
                done.wait(0.01)

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        try:
            # GitHub's default run shell is bash -e {0}; pipefail is added by the step's own set line.
            r = subprocess.run(["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
                               env=env, capture_output=True, text=True, timeout=60)
        finally:
            done.set()
            watcher.join(5)
        calls = open(log).read().splitlines() if os.path.exists(log) else []

        def records(name):
            p = os.path.join(root, name)
            if not os.path.exists(p):
                return []
            with open(p, "rb") as f:
                data = f.read()
            return [[a.decode() for a in rec.split(b"\0")[:-1]] for rec in data.split(b"\x1e") if rec]
        self.sudo_argv = records("sudo.argv")
        for var, p in sinks.items():
            with open(p, "rb") as f:
                self.assertEqual(f.read(), ("pre-filled " + var + " SINK-PREFILL\n").encode(),
                                 var + " was written by the apt step")
        # mv diagnostics are discarded, never kept in the private log dir, which the
        # Private log step can save. The temp lanes-log dir must still be empty after every run, also when LANES_LOG is unset.
        self.assertEqual(os.listdir(os.path.join(root, "lanes-log")), [], "private log dir is not empty")
        for mark in (self.APT_OUT_MARK, self.APT_ERR_MARK, "E: 403"):
            self.assertNotIn(mark, r.stdout + r.stderr)
        return r, calls, apt

    MS_LIST = "deb [arch=amd64,arm64,armhf signed-by=/usr/share/keyrings/microsoft-prod.gpg] https://packages.microsoft.com/ubuntu/24.04/prod noble main\n"
    AZ_SOURCES = "Types: deb\nURIs: https://packages.microsoft.com/repos/azure-cli/\nSuites: noble\nComponents: main\n"
    UB_SOURCES = "Types: deb\nURIs: http://archive.ubuntu.com/ubuntu\nSuites: noble noble-updates\n"
    UB_LIST = "deb http://archive.ubuntu.com/ubuntu noble main\n"
    KNOWN = ("microsoft-prod.list", "azure-cli.sources", "azure-cli.list")

    def _runner_files(self):
        return {
            "sources.list.d/microsoft-prod.list": self.MS_LIST,
            "sources.list.d/azure-cli.sources": self.AZ_SOURCES,
            "sources.list.d/ubuntu.sources": self.UB_SOURCES,
            "sources.list": self.UB_LIST,
        }

    def assert_public_output_exact(self, r, want):
        self.assertEqual(r.stdout.splitlines(), want, (r.stdout, r.stderr))
        self.assertEqual(r.stderr, "")

    def _read(self, apt, rel):
        with open(os.path.join(apt, rel), "rb") as f:
            return f.read()

    def _mv_calls(self):
        return [a for a in self.sudo_argv if a[:1] == ["mv"]]

    # fix round 13: the step switches off only the runner image's known Microsoft source files, by exact name.
    def test_the_step_has_no_parser_and_names_exactly_the_known_microsoft_files(self):
        body = self.body()
        for word in ("awk", "sed", "grep", "shopt", "nullglob", "sources.list\n", "*.list", "*.sources"):
            self.assertNotIn(word, body, word)
        m = re.search(r"for name in ([^;]+); do", body)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1).split(), list(self.KNOWN))
        self.assertIn('f="/etc/apt/sources.list.d/$name"', body)

    def test_known_microsoft_files_are_switched_off_and_others_untouched(self):
        files = self._runner_files()
        files["sources.list.d/azure-cli.list"] = self.MS_LIST
        r, calls, apt = self.run_step(files)
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(sorted(os.listdir(os.path.join(apt, "sources.list.d"))), sorted([
            "microsoft-prod.list.disabled-mythos", "azure-cli.sources.disabled-mythos",
            "azure-cli.list.disabled-mythos", "ubuntu.sources"]))
        self.assertEqual(self._read(apt, "sources.list.d/microsoft-prod.list.disabled-mythos"), self.MS_LIST.encode())
        self.assertEqual(self._read(apt, "sources.list.d/azure-cli.sources.disabled-mythos"), self.AZ_SOURCES.encode())
        self.assertEqual(self._read(apt, "sources.list.d/ubuntu.sources"), self.UB_SOURCES.encode())
        self.assertEqual(self._read(apt, "sources.list"), self.UB_LIST.encode())
        self.assert_public_output_exact(r, ["apt: switched off microsoft-prod.list", "apt: switched off azure-cli.sources",
                                            "apt: switched off azure-cli.list", "apt-get update: ok (try 1)"])
        self.assertEqual(calls, ["apt-get update -q"])

    def test_the_runner_layout_switches_off_only_the_two_microsoft_files(self):
        r, calls, apt = self.run_step(self._runner_files())
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(sorted(os.listdir(os.path.join(apt, "sources.list.d"))),
                         ["azure-cli.sources.disabled-mythos", "microsoft-prod.list.disabled-mythos", "ubuntu.sources"])
        self.assert_public_output_exact(r, ["apt: switched off microsoft-prod.list", "apt: switched off azure-cli.sources",
                                            "apt-get update: ok (try 1)"])

    def test_other_files_are_never_touched_whatever_they_contain_or_are_named(self):
        # a Microsoft line under another name, lookalike names, backups and unrelated files all stay as they are
        files = {
            "sources.list.d/vendor-ms.list": self.MS_LIST,
            "sources.list.d/microsoft-prod.list.bak": self.MS_LIST,
            "sources.list.d/microsoft-prod.sources": self.AZ_SOURCES,
            "sources.list.d/Microsoft-prod.list": self.MS_LIST,
            "sources.list.d/azure-cli.sources.disabled-mythos": "OLD\n",
            "sources.list.d/ubuntu.sources": self.UB_SOURCES,
            "sources.list": self.UB_LIST + self.MS_LIST,
        }
        r, calls, apt = self.run_step(files)
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(sorted(os.listdir(os.path.join(apt, "sources.list.d"))),
                         sorted(k.split("/", 1)[1] for k in files if k.startswith("sources.list.d/")))
        for k, v in files.items():
            self.assertEqual(self._read(apt, k), v.encode(), k)
        self.assertEqual(self._mv_calls(), [])
        self.assert_public_output_exact(r, ["apt-get update: ok (try 1)"])

    def test_sources_list_is_never_edited(self):
        line = self.UB_LIST + self.MS_LIST
        r, calls, apt = self.run_step({"sources.list": line, "sources.list.d/microsoft-prod.list": self.MS_LIST})
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(self._read(apt, "sources.list"), line.encode())
        self.assertFalse(any(a[:1] == ["sed"] for a in self.sudo_argv), self.sudo_argv)

    def test_a_symlinked_known_file_is_left_alone(self):
        outside_dir = tempfile.mkdtemp(prefix="apt-outside-")
        self.addCleanup(shutil.rmtree, outside_dir, True)
        outside = os.path.join(outside_dir, "target")
        with open(outside, "w") as f:
            f.write(self.MS_LIST)
        for name in self.KNOWN:
            with self.subTest(name=name):
                r, calls, apt = self.run_step({}, extra_symlinks=[("sources.list.d/" + name, outside)])
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertTrue(os.path.islink(os.path.join(apt, "sources.list.d", name)))
                self.assertEqual(sorted(os.listdir(os.path.join(apt, "sources.list.d"))), [name])
                with open(outside) as f:
                    self.assertEqual(f.read(), self.MS_LIST)
                self.assertEqual(self._mv_calls(), [])
                self.assert_public_output_exact(r, ["apt-get update: ok (try 1)"])

    def test_a_directory_or_fifo_with_a_known_name_is_never_moved(self):
        r, calls, apt = self.run_step({}, dirs=["sources.list.d/microsoft-prod.list"],
                                      fifos=["sources.list.d/azure-cli.sources"])
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(self.fifo_reads, [])
        self.assertTrue(os.path.isdir(os.path.join(apt, "sources.list.d/microsoft-prod.list")))
        self.assertTrue(stat.S_ISFIFO(os.stat(os.path.join(apt, "sources.list.d/azure-cli.sources")).st_mode))
        self.assertEqual(self._mv_calls(), [])
        self.assert_public_output_exact(r, ["apt-get update: ok (try 1)"])

    def test_no_microsoft_source_changes_nothing(self):
        r, calls, apt = self.run_step({"sources.list.d/ubuntu.sources": self.UB_SOURCES, "sources.list": self.UB_LIST})
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(os.listdir(os.path.join(apt, "sources.list.d")), ["ubuntu.sources"])
        self.assertNotIn("switched off", r.stdout)
        self.assertEqual(calls, ["apt-get update -q"])

    def test_a_failed_mv_prints_no_success_message_and_does_not_stop_the_next_file(self):
        r, calls, apt = self.run_step(self._runner_files(), fail_mv_once=True)
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(sorted(os.listdir(os.path.join(apt, "sources.list.d"))),
                         ["azure-cli.sources.disabled-mythos", "microsoft-prod.list", "ubuntu.sources"])
        self.assert_public_output_exact(r, ["apt: switched off azure-cli.sources", "apt-get update: ok (try 1)"])

    def test_every_mv_failing_prints_no_success_message_and_the_step_goes_on(self):
        r, calls, apt = self.run_step(self._runner_files(), fail_mv=True)
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(sorted(os.listdir(os.path.join(apt, "sources.list.d"))),
                         ["azure-cli.sources", "microsoft-prod.list", "ubuntu.sources"])
        self.assert_public_output_exact(r, ["apt-get update: ok (try 1)"])

    def _retry_row(self, apt_fail_times, update_lines, trace):
        r, calls, apt = self.run_step(self._runner_files(), apt_fail_times=apt_fail_times)
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assert_public_output_exact(r, ["apt: switched off microsoft-prod.list",
                                            "apt: switched off azure-cli.sources"] + update_lines)
        for mark in (apt, self.lanes_root, "ubuntu.sources", "/"):
            self.assertNotIn(mark, r.stdout + r.stderr, (mark, r.stdout, r.stderr))
        self.assertEqual(os.listdir(os.path.join(self.lanes_root, "lanes-log")), [])
        self.assertEqual(calls, trace)

    def test_failed_updates_print_exact_lines_and_no_paths(self):
        self._retry_row(99, ["apt-get update: failed (try 1)", "apt-get update: failed (try 2)",
                             "apt-get update: failed (try 3)"],
                        ["apt-get update -q", "sleep 10", "apt-get update -q", "sleep 20", "apt-get update -q"])

    def test_recovered_update_prints_exact_lines_and_no_paths(self):
        self._retry_row(1, ["apt-get update: failed (try 1)", "apt-get update: ok (try 2)"],
                        ["apt-get update -q", "sleep 10", "apt-get update -q"])

    def test_failing_mv_output_on_both_streams_is_hidden(self):
        for kw in ({"real_tool_errors": True}, {"noisy_both": True}):
            for lanes_log in ("dir", "unset"):
                with self.subTest(kw=kw, lanes_log=lanes_log):
                    r, calls, apt = self.run_step(self._runner_files(), lanes_log=lanes_log, **kw)
                    self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                    self.assert_public_output_exact(r, ["apt-get update: ok (try 1)"])
                    for mark in ("SENTINEL", "Permission denied", "cannot move", apt, "microsoft-prod"):
                        self.assertNotIn(mark, r.stdout + r.stderr, mark)

    def test_source_file_contents_never_reach_the_public_log(self):
        files = self._runner_files()
        files["sources.list.d/microsoft-prod.list"] = "# SRC-LINE-SENTINEL\n" + self.MS_LIST
        r, calls, apt = self.run_step(files)
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertNotIn("SRC-LINE-SENTINEL", r.stdout + r.stderr)
        self.assertNotIn("packages.microsoft.com", r.stdout + r.stderr)

    def test_mv_and_update_run_under_sudo_with_exact_arguments(self):
        r, calls, apt = self.run_step(self._runner_files())
        d = os.path.join(apt, "sources.list.d")
        self.assertEqual(self._mv_calls(), [
            ["mv", os.path.join(d, "microsoft-prod.list"), os.path.join(d, "microsoft-prod.list.disabled-mythos")],
            ["mv", os.path.join(d, "azure-cli.sources"), os.path.join(d, "azure-cli.sources.disabled-mythos")]],
            self.sudo_argv)
        self.assertIn(["apt-get", "update", "-q"], self.sudo_argv)
        self.assertEqual(len(self.sudo_argv), 3, self.sudo_argv)

    def test_a_recreated_source_never_overwrites_an_existing_backup(self):
        r, calls, apt = self.run_step({
            "sources.list.d/microsoft-prod.list.disabled-mythos": "OLD-BACKUP\n",
            "sources.list.d/microsoft-prod.list": self.MS_LIST,
        })
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        d = os.path.join(apt, "sources.list.d")
        self.assertEqual(sorted(os.listdir(d)), ["microsoft-prod.list.disabled-mythos", "microsoft-prod.list.disabled-mythos.1"])
        self.assertEqual(self._read(apt, "sources.list.d/microsoft-prod.list.disabled-mythos"), b"OLD-BACKUP\n")
        self.assertEqual(self._read(apt, "sources.list.d/microsoft-prod.list.disabled-mythos.1"), self.MS_LIST.encode())
        self.assertEqual(self._mv_calls(), [["mv", os.path.join(d, "microsoft-prod.list"),
                                             os.path.join(d, "microsoft-prod.list.disabled-mythos.1")]])

    def test_a_recreated_source_skips_every_taken_backup_name(self):
        r, calls, apt = self.run_step({
            "sources.list.d/azure-cli.sources.disabled-mythos": "OLD0\n",
            "sources.list.d/azure-cli.sources.disabled-mythos.1": "OLD1\n",
            "sources.list.d/azure-cli.sources.disabled-mythos.2": "OLD2\n",
            "sources.list.d/azure-cli.sources": self.AZ_SOURCES,
        })
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        d = os.path.join(apt, "sources.list.d")
        self.assertEqual(sorted(os.listdir(d)), ["azure-cli.sources.disabled-mythos", "azure-cli.sources.disabled-mythos.1",
                                                 "azure-cli.sources.disabled-mythos.2", "azure-cli.sources.disabled-mythos.3"])
        for i, old in enumerate(("OLD0\n", "OLD1\n", "OLD2\n")):
            rel = "sources.list.d/azure-cli.sources.disabled-mythos" + ("" if i == 0 else ".%d" % i)
            self.assertEqual(self._read(apt, rel), old.encode(), rel)
        self.assertEqual(self._mv_calls(), [["mv", os.path.join(d, "azure-cli.sources"),
                                             os.path.join(d, "azure-cli.sources.disabled-mythos.3")]])

    def test_a_dangling_symlink_backup_name_is_never_replaced(self):
        r, calls, apt = self.run_step({"sources.list.d/microsoft-prod.list": self.MS_LIST}, extra_symlinks=[
            ("sources.list.d/microsoft-prod.list.disabled-mythos", "/nonexistent/apt-dangling-target")])
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        d = os.path.join(apt, "sources.list.d")
        self.assertTrue(os.path.islink(os.path.join(d, "microsoft-prod.list.disabled-mythos")))
        self.assertEqual(self._read(apt, "sources.list.d/microsoft-prod.list.disabled-mythos.1"), self.MS_LIST.encode())

ENV_ARGV_SCRIPT = r"""import json, os, sys
with open(@ARGV_LOG@, "a") as f:
    f.write(json.dumps([os.path.basename(sys.argv[0])] + sys.argv[1:]) + "\n")
with open(@ARGV_LOG@ + ".env", "a") as f:
    f.write(json.dumps({"script": os.path.basename(sys.argv[0]), "repo": os.environ.get("GITHUB_REPOSITORY"),
                        "watch_token": os.environ.get("ENGINE_WATCH_TOKEN"),
                        "control": os.environ.get("CONTROL")}) + "\n")
sys.stdout.write(os.environ.get("FAKE_STDOUT", ""))
sys.exit(int(os.environ.get("FAKE_RC", "0")))
"""


def cred_file(home):
    """The write credential of this run: <home>/.config/mythos-bot/lanes-cred.XXXXXX/write.token (exactly one)."""
    found = sorted(glob.glob(os.path.join(home, ".config", "mythos-bot", "lanes-cred.*", "write.token")))
    return found[0] if len(found) == 1 else os.path.join(home, ".config", "mythos-bot", "lanes-cred.none", "write.token")


def cred_dirs(home):
    return sorted(glob.glob(os.path.join(home, ".config", "mythos-bot", "lanes-cred.*")))


class BuildWatchCopyGateTests(FailClosedFixture):
    """#1967 fix round 1: the copied build and watch jobs follow tick, the one-PR scope, readiness and the host
    re-check, and the watch child sees the Engine repo. Each row goes red when its guard is removed."""

    def job_runs(self, job, **ctx):
        c = base_ctx()
        c.update({"needs.admit.outputs.pr": "", "needs.tick.outputs.pr": ""})
        c.update(ctx)
        expr = str(LANES_DOC["jobs"][job].get("if") or "true")
        return bool(gh_if(expr, c))

    def test_build_scan_and_watch_need_a_good_tick_an_unscoped_run_and_a_live_mode(self):
        for job in ("build-scan", "watch"):
            with self.subTest(job=job):
                self.assertTrue(self.job_runs(job))
                self.assertTrue(self.job_runs(job, **{"needs.tick.outputs.mode": "dry-run", "needs.admit.outputs.mode": "dry-run"}))
                self.assertFalse(self.job_runs(job, **{"needs.tick.result": "failure"}))
                self.assertFalse(self.job_runs(job, **{"needs.tick.result": "skipped"}))
                self.assertFalse(self.job_runs(job, **{"needs.admit.outputs.pr": "12"}))
                self.assertFalse(self.job_runs(job, **{"needs.tick.outputs.mode": "off"}))
                self.assertFalse(self.job_runs(job, **{"needs.tick.outputs.mode": ""}))
        self.assertTrue(self.job_runs("build-scan", **{"needs.tick.outputs.mode": "selftest"}))
        self.assertFalse(self.job_runs("watch", **{"needs.tick.outputs.mode": "selftest"}))

    def test_the_live_build_needs_ready_and_a_host_still_writer(self):
        self.assertIn("tick", LANES_DOC["jobs"]["build"]["needs"])
        build = step(LANES_DOC, "build", "build")
        host = step(LANES_DOC, "build", "host")
        steps = LANES_DOC["jobs"]["build"]["steps"]
        cred = step(LANES_DOC, "build", "Write credential")
        # round 3 (Shield FB-4): the host re-check runs before the write credential is created
        self.assertLess(steps.index(host), steps.index(cred))
        self.assertLess(steps.index(cred), steps.index(build))
        cbase = {"needs.build-scan.outputs.mode": "pass", "needs.tick.outputs.ready": "true", "steps.host.outputs.ok": "true"}
        self.assertTrue(step_runs(cred, dict(base_ctx(), **cbase)))
        self.assertTrue(step_runs(cred, dict(base_ctx(), **dict(cbase, **{"needs.build-scan.outputs.mode": "selftest"}))))
        for bad in ({"steps.host.outputs.ok": "false"}, {"steps.host.outputs.ok": ""}, {"needs.tick.outputs.ready": "false"}):
            with self.subTest(cred_bad=bad):
                self.assertFalse(step_runs(cred, dict(base_ctx(), **dict(cbase, **bad))))
        base = {"needs.build-scan.outputs.mode": "pass", "needs.tick.outputs.ready": "true", "steps.host.outputs.ok": "true"}
        self.assertTrue(step_runs(build, dict(base_ctx(), **base)))
        self.assertTrue(step_runs(host, dict(base_ctx(), **base)))
        for bad in ({"needs.tick.outputs.ready": "false"}, {"needs.tick.outputs.ready": ""},
                    {"steps.host.outputs.ok": "false"}, {"steps.host.outputs.ok": ""},
                    {"needs.build-scan.outputs.mode": "selftest"}):
            with self.subTest(bad=bad):
                self.assertFalse(step_runs(build, dict(base_ctx(), **dict(base, **bad))))

    def host_rows(self):
        return [
            ("writer", {"FAKE_GH_VARS_JSON": json.dumps([["MYTHOS_LANES_HOST", "writer"]])}, "writer"),
            ("engine", {"FAKE_GH_VARS_JSON": json.dumps([["MYTHOS_LANES_HOST", "engine"]])}, "switched"),
            ("unset", {"FAKE_GH_VARS_JSON": json.dumps([])}, "switched"),
            ("read-failed", {"FAKE_GH_VARS_RC": "1"}, "red"),
            ("no-token", {"CONTROL": ""}, "red"),
        ]

    def test_build_host_step_writer_switched_and_failed_read(self):
        for label, extra, want in self.host_rows():
            with self.subTest(host=label):
                open(self.box.out, "w").close()
                r = self.run_named("build", "host", extra)
                ok = self.box.outputs().get("ok")
                if want == "writer":
                    self.assertEqual((r.returncode, ok), (0, "true"), (r.stdout, r.stderr))
                elif want == "switched":
                    self.assertEqual((r.returncode, ok), (0, "false"), (r.stdout, r.stderr))
                else:
                    self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                    self.assertNotEqual(ok, "true")

    def watch(self, extra=None):
        self.script("engine_watch.py", ENV_ARGV_SCRIPT.replace("@ARGV_LOG@", repr(self.argv_log)))
        env = {"GITHUB_REPOSITORY": "Sky-High-Infinite-Techwork/Mythos-Writer", "ENGINE_WATCH_TOKEN": "wt-token",
               "CONTROL": "ctl-token", "LANES_LOG": self.box.log}
        env.update(extra or {})
        r = self.run_named("watch", "Watch (rows", env)
        calls = [a for a in self.argvs() if a[0] == "engine_watch.py"]
        envf = self.argv_log + ".env"
        rows = [json.loads(l) for l in open(envf).read().splitlines()] if os.path.exists(envf) else []
        if os.path.exists(envf):
            os.remove(envf)
        return r, calls, rows

    def test_watch_child_sees_the_engine_repo_even_when_the_runner_says_writer(self):
        for mode in ("pass", "dry-run"):
            with self.subTest(mode=mode):
                r, calls, rows = self.watch({"MODE": mode})
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertEqual(len(calls), 1, calls)
                self.assertEqual([x["repo"] for x in rows], ["SkyyPlayz/Mythos-Engine"])  # explicit assignment before "$PY"
                self.assertEqual([x["watch_token"] for x in rows], ["wt-token"])
                self.assertEqual([x["control"] for x in rows], [None])
                self.assertEqual("--no-issue" in calls[0], mode == "dry-run", calls)

    def test_watch_pass_skips_on_a_switched_host_and_is_red_on_a_failed_read(self):
        r, calls, _ = self.watch({"FAKE_GH_VARS_JSON": json.dumps([["MYTHOS_LANES_HOST", "engine"]])})
        self.assertEqual((r.returncode, calls), (0, []), (r.stdout, r.stderr))
        r, calls, _ = self.watch({"FAKE_GH_VARS_RC": "1"})
        self.assertEqual((r.returncode, calls), (1, []), (r.stdout, r.stderr))
        # dry-run writes nothing, so it does not need the host read
        r, calls, _ = self.watch({"MODE": "dry-run", "FAKE_GH_VARS_RC": "1"})
        self.assertEqual((r.returncode, len(calls)), (0, 1), (r.stdout, r.stderr))

    def test_watch_refuses_any_mode_but_exact_pass_or_dry_run(self):
        for mode in ("", "off", "selftest", "Pass", "pass ", "dryrun"):
            with self.subTest(mode=mode):
                r, calls, _ = self.watch({"MODE": mode})
                self.assertEqual((r.returncode, calls), (1, []), (mode, r.stdout, r.stderr))
        for key in ("Pack watch state writes", "persist"):
            st = step(LANES_DOC, "watch", key)
            self.assertIn("needs.admit.outputs.mode == 'pass'", str(st.get("if")), key)
            self.assertNotIn("!= 'dry-run'", str(st.get("if")), key)

    def cred_step(self, token, home):
        st = step(LANES_DOC, "build", "Write credential")
        gp = os.path.join(self.box.tmp, "github-path")
        open(gp, "a").close()
        ge = os.path.join(self.box.tmp, "github-env")
        open(ge, "a").close()
        return self.box.run_step(st, {"MYTHOS_WRITE_TOKEN": token, "HOME": home, "RUNNER_TEMP": self.box.tmp,
                                      "GITHUB_PATH": gp, "GITHUB_ENV": ge})

    def test_write_credential_file_mode_refusals_and_no_token_in_child_argv(self):
        good = "ghp_" + "A1b2" * 9
        home = tempfile.mkdtemp(prefix="cred-home-")
        self.addCleanup(shutil.rmtree, home, True)
        r = self.cred_step(good, home)
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        f = cred_file(home)
        self.assertEqual(open(f).read(), good + "\n")
        self.assertEqual(os.stat(f).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(os.path.dirname(f)).st_mode & 0o777, 0o700)
        ge = open(os.path.join(self.box.tmp, "github-env")).read()
        self.assertIn(f"NOGROK_BOT_CONFIG={os.path.dirname(f)}\n", ge)  # gh_auth reads the token in this run's directory
        dirs = cred_dirs(home)
        r = self.cred_step(good, home)  # a credential directory of an earlier run exists: refuse, keep it
        self.assertEqual(r.returncode, 1)
        self.assertIn("already exists", r.stdout)
        self.assertEqual(cred_dirs(home), dirs)
        self.assertEqual(open(f).read(), good + "\n")
        for bad in ("", "short", "has space in it 1234567890", "x" * 256, "bad-dash-token-1234567890"):
            with self.subTest(bad=bad):
                h = tempfile.mkdtemp(prefix="cred-home-")
                self.addCleanup(shutil.rmtree, h, True)
                r = self.cred_step(bad, h)
                self.assertEqual(r.returncode, 1, bad)
                self.assertEqual(cred_dirs(h), [], bad)
        # a linked config dir is refused
        h = tempfile.mkdtemp(prefix="cred-home-")
        self.addCleanup(shutil.rmtree, h, True)
        os.makedirs(os.path.join(h, "elsewhere"))
        os.symlink(os.path.join(h, "elsewhere"), os.path.join(h, ".config"))
        self.assertEqual(self.cred_step(good, h).returncode, 1)
        run = step(LANES_DOC, "build", "Write credential")["run"]
        self.assertLess(run.index("unset MYTHOS_WRITE_TOKEN"), run.index("/usr/bin/install"))



class BuildWatchRound2Tests(FailClosedFixture):
    """#1967 fix round 2: write credential removal, build-scan parse, build deadline floor, watch pack gate."""

    def test_write_credential_is_removed_afterwards_and_links_are_refused(self):
        st = step(LANES_DOC, "build", "Remove the write credential")
        self.assertEqual(st.get("if"), "always()")
        steps = LANES_DOC["jobs"]["build"]["steps"]
        names = [x.get("name") for x in steps]
        self.assertLess(names.index("Build (one claim, its worker in the foreground)"), steps.index(st))
        self.assertLess(steps.index(st), names.index("Worker log (the box's start / exit lines; private log only)"))
        for kind in ("file", "absent", "symlink-cfg"):
            with self.subTest(kind=kind):
                home = tempfile.mkdtemp(prefix="rmcred-")
                self.addCleanup(shutil.rmtree, home, True)
                cfg = os.path.join(home, ".config", "mythos-bot")
                if kind == "symlink-cfg":
                    os.makedirs(os.path.join(home, "elsewhere"))
                    os.makedirs(os.path.join(home, ".config"))
                    os.symlink(os.path.join(home, "elsewhere"), cfg)
                    with open(os.path.join(home, "elsewhere", "write.token"), "w") as f:
                        f.write("keep\n")
                else:
                    os.makedirs(cfg)
                    if kind == "file":
                        os.makedirs(os.path.join(cfg, "lanes-cred.abc123"), mode=0o700)
                        with open(os.path.join(cfg, "lanes-cred.abc123", "write.token"), "w") as f:
                            f.write("fixture-credential\n")
                        with open(os.path.join(self.box.tmp, "lanes-cred-screen.lanes-cred.abc123"), "w") as f:  # fix9: the screen file Write credential leaves
                            f.write("fixture-credential")
                        os.chmod(os.path.join(self.box.tmp, "lanes-cred-screen.lanes-cred.abc123"), 0o600)
                ge = os.path.join(home, "github-env")
                open(ge, "w").close()
                cid = "0:0"
                if kind == "file":
                    stt = os.stat(os.path.join(cfg, "lanes-cred.abc123", "write.token"))  # fix3: the token file's identity
                    cid = "%d:%d" % (stt.st_dev, stt.st_ino)
                r = self.box.run_step(st, {"HOME": home, "GITHUB_ENV": ge, "CREATED": "true" if kind == "file" else "", "CRED_ID": cid, "CRED_NAME": "lanes-cred.abc123",
                                   "CRED_SUM": "19 a005bf5a614f1f028f1f2189f5fccf87febbd4296f92a004dd9a34f6fd15dcfa"})  # fix7: length and sha256 of the fixture  # fix9: fixture value not a substring of sample files
                if kind == "symlink-cfg":
                    self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                    self.assertTrue(os.path.exists(os.path.join(home, "elsewhere", "write.token")))
                else:
                    self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                    self.assertEqual(cred_dirs(home), [])

    def scan(self, mode, stdout, rc="0"):
        body = ("import os, sys\nwith open(%r, 'a') as f:\n    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
                "sys.stdout.write(%r)\nsys.exit(%s)\n") % (self.argv_log, stdout, rc)
        self.script("nogrok_engine_build.py", body)
        os.makedirs(self.box.log, exist_ok=True)
        open(self.box.out, "w").close()
        r = self.run_named("build-scan", "scan", {"MODE": mode, "LANES_LOG": self.box.log})
        return r, self.box.outputs().get("work")

    def test_build_scan_maps_each_scan_answer_and_goes_red_on_a_failed_scan(self):
        for out, want in (("work: build\n", "build"), ("work: reap\n", "reap"), ("work: none\n", "none"),
                          ("work: BUILD\n", "none"), ("work: build now\n", "none"), ("nothing\n", "none"),
                          ("work: build\nwork: none\n", "none")):
            with self.subTest(out=out):
                r, work = self.scan("pass", out)
                # fix11: zero or several valid work lines on stdout mean none and red
                rc = 0 if out in ("work: build\n", "work: reap\n", "work: none\n") else 1
                self.assertEqual((r.returncode, work), (rc, want), (r.stdout, r.stderr))
        r, work = self.scan("pass", "work: build\n", rc="3")
        self.assertEqual(r.returncode, 3, (r.stdout, r.stderr))
        self.assertIsNone(work)
        r, work = self.scan("dry-run", "work: build\n")
        self.assertEqual((r.returncode, work), (0, "none"), (r.stdout, r.stderr))

    def build(self, seconds_used):
        self.script("nogrok_engine_build.py", ENV_ARGV_SCRIPT.replace("@ARGV_LOG@", repr(self.argv_log)))
        open(self.box.out, "w").close()
        t0 = int(time.time()) - seconds_used
        r = self.run_named("build", "build", {"JOB_T0": str(t0), "LANES_LOG": self.box.log})
        calls = [a for a in self.argvs() if a[0] == "nogrok_engine_build.py"]
        return r, calls, self.box.outputs()

    def test_build_skips_green_when_under_30_minutes_remain_and_runs_otherwise(self):
        r, calls, out = self.build(60 * 60)
        self.assertEqual((r.returncode, calls, out.get("rc")), (0, [], "0"), (r.stdout, r.stderr))
        self.assertIn("No build", r.stdout)
        r, calls, out = self.build(60)
        self.assertEqual((r.returncode, len(calls)), (0, 1), (r.stdout, r.stderr))
        self.assertIn("--live", calls[0])

    def test_watch_pack_and_persist_need_a_successful_watch_and_exact_pass(self):
        pack = step(LANES_DOC, "watch", "pack")
        base = {"steps.watch.outcome": "success", "steps.watch.outputs.ran": "true", "steps.base.outputs.base": "a" * 40,
                "steps.marker.outcome": "success", "needs.admit.outputs.mode": "pass"}
        self.assertTrue(step_runs(pack, dict(base_ctx(), **base)))
        self.assertIn("!cancelled()", str(pack.get("if")))
        # a failed Dashboard after a green Watch still packs (no implicit success() skip)
        self.assertTrue(step_runs(pack, dict(base_ctx(), **base), failed=True))
        self.assertFalse(step_runs(pack, dict(base_ctx(), **base), cancelled=True))
        dash = step(LANES_DOC, "watch", "Dashboard")
        persist = step(LANES_DOC, "watch", "persist")
        pctx = dict(base, **{"steps.pack.outputs.changed": "true"})
        self.assertTrue(step_runs(dash, dict(base_ctx(), **base)))
        self.assertTrue(step_runs(persist, dict(base_ctx(), **pctx)))
        # a switched host: the watch step exits 0 (outcome success) but writes no ran output
        for st, c in ((pack, base), (dash, base), (persist, pctx)):
            with self.subTest(skipped_watch=st.get("name")):
                self.assertFalse(step_runs(st, dict(base_ctx(), **dict(c, **{"steps.watch.outputs.ran": ""}))))
        for bad in ({"steps.watch.outputs.ran": ""}, {"needs.admit.outputs.mode": "dry-run"},
                    {"needs.admit.outputs.mode": ""}):
            with self.subTest(bad=bad):
                self.assertFalse(step_runs(pack, dict(base_ctx(), **dict(base, **bad))))


class BuildWatchRound3Tests(FailClosedFixture):
    """#1967 fix round 3: watch ran output, FB-4 credential lifecycle, FB-10 private-log host re-check, and a red
    row for each new guard the round-3 trio named (session timeout, state base, linked credential file)."""

    def watch(self, extra=None, rc="0"):
        self.script("engine_watch.py", "import os, sys\nsys.exit(%s)\n" % rc)
        open(self.box.out, "w").close()
        env = {"GITHUB_REPOSITORY": "Sky-High-Infinite-Techwork/Mythos-Writer", "ENGINE_WATCH_TOKEN": "wt-token",
               "CONTROL": "ctl-token", "LANES_LOG": self.box.log}
        env.update(extra or {})
        r = self.run_named("watch", "Watch (rows", env)
        return r, self.box.outputs().get("ran")

    def test_watch_writes_ran_only_after_engine_watch_exits_0(self):
        for mode in ("pass", "dry-run"):
            with self.subTest(mode=mode):
                r, ran = self.watch({"MODE": mode})
                self.assertEqual((r.returncode, ran), (0, "true"), (r.stdout, r.stderr))
        # switched host: green skip, no ran
        r, ran = self.watch({"FAKE_GH_VARS_JSON": json.dumps([["MYTHOS_LANES_HOST", "engine"]])})
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertIn("lanes host switched", r.stdout)
        self.assertNotEqual(ran, "true")
        # failed host read and failed watch: red, no ran
        r, ran = self.watch({"FAKE_GH_VARS_RC": "1"})
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertNotEqual(ran, "true")
        r, ran = self.watch(rc="3")
        self.assertEqual(r.returncode, 3, (r.stdout, r.stderr))
        self.assertNotEqual(ran, "true")

    def test_watch_child_sees_the_secret_expiry_setting(self):
        # ENGINE_SECRET_EXPIRY (repo variable MYTHOS_SECRET_EXPIRY) is set on the watch step; the xpy call hands it on
        log = self.argv_log + '.xenv'
        self.script('engine_watch.py', "import json, os, sys\nwith open(%r, 'a') as f:\n"
                    "    f.write(json.dumps({k: os.environ.get(k) for k in ('ENGINE_SECRET_EXPIRY',)}) + '\\n')\n"
                    'sys.exit(0)\n' % log)
        dates = '{"MYTHOS_WRITE_TOKEN": "2027-01-31"}'
        r = self.run_named('watch', 'Watch (rows', {'ENGINE_WATCH_TOKEN': 'wt-token', 'CONTROL': 'ctl-token',
                                                    'LANES_LOG': self.box.log, 'ENGINE_SECRET_EXPIRY': dates})
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        rows = [json.loads(l) for l in open(log).read().splitlines()]
        self.assertEqual([x['ENGINE_SECRET_EXPIRY'] for x in rows], [dates])

    def test_watch_child_sees_state_seeded_and_the_kept_settings(self):
        log = self.argv_log + ".wenv"
        self.script("engine_watch.py", "import json, os, sys\nwith open(%r, 'a') as f:\n"
                    "    f.write(json.dumps({k: os.environ.get(k) for k in ('MYTHOS_STATE_SEEDED', 'GITHUB_REPOSITORY', 'RUNNER_TEMP', 'JOB_T0')}) + '\\n')\n"
                    "sys.exit(0)\n" % log)
        keep = xpy_keep_list(step(LANES_DOC, "watch", "Watch (rows")["run"])
        self.assertNotIn("MYTHOS_STATE_SEEDED", keep)  # fix4 split: passed on the xpy call instead
        self.assertEqual(step(LANES_DOC, "watch", "Watch (rows")["env"].get("MYTHOS_STATE_SEEDED"), "true")
        r = self.run_named("watch", "Watch (rows", {"ENGINE_WATCH_TOKEN": "wt-token", "CONTROL": "ctl-token",
                                                    "LANES_LOG": self.box.log, "JOB_T0": "1700000000"})
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        rows = [json.loads(l) for l in open(log).read().splitlines()]
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["MYTHOS_STATE_SEEDED"], "true")
        self.assertEqual(rows[0]["GITHUB_REPOSITORY"], "SkyyPlayz/Mythos-Engine")
        self.assertEqual(rows[0]["RUNNER_TEMP"], self.box.tmp)
        self.assertEqual(rows[0]["JOB_T0"], "1700000000")

    def build(self, seconds_used=60, break_state=False):
        log = self.argv_log + ".seenv"
        self.script("nogrok_engine_build.py", "import json, os, sys\nwith open(%r, 'a') as f:\n"
                    "    f.write(json.dumps({'argv': sys.argv[1:], 'timeout': os.environ.get('NOGROK_SESSION_TIMEOUT_S')}) + '\\n')\n"
                    "sys.exit(0)\n" % log)
        if break_state:
            shutil.rmtree(os.path.join(self.box.root, "state"))
            os.makedirs(os.path.join(self.box.root, "state"))  # a dir, but not a git repo: rev-parse fails
        open(self.box.out, "w").close()
        t0 = int(time.time()) - seconds_used
        before = int(time.time())
        r = self.run_named("build", "build", {"JOB_T0": str(t0), "LANES_LOG": self.box.log})
        after = int(time.time())
        rows = [json.loads(l) for l in open(log).read().splitlines()] if os.path.exists(log) else []
        if os.path.exists(log):
            os.remove(log)
        return r, rows, self.box.outputs(), t0, before, after

    def test_build_exports_the_remaining_session_deadline_to_the_engine_child(self):
        for used in (60, 20 * 60):
            with self.subTest(used=used):
                r, rows, _, t0, before, after = self.build(used)
                self.assertEqual((r.returncode, len(rows)), (0, 1), (r.stdout, r.stderr))
                got = rows[0]["timeout"]
                self.assertIsNotNone(got, "NOGROK_SESSION_TIMEOUT_S did not reach the build child")
                lo, hi = min(4500, t0 + 4500 - after), min(4500, t0 + 4500 - before)
                self.assertTrue(lo <= int(got) <= hi, (got, lo, hi))

    def test_build_and_watch_state_base_stop_red_when_the_base_cannot_be_read(self):
        st = os.path.join(self.box.root, "state")
        open(self.box.out, "w").close()
        r = self.run_named("watch", "base", {"LANES_LOG": self.box.log})
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertRegex(self.box.outputs().get("base", ""), r"^[0-9a-f]{40}$")
        shutil.rmtree(st)
        os.makedirs(st)
        open(self.box.out, "w").close()
        r = self.run_named("watch", "base", {"LANES_LOG": self.box.log})
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertIn("State base", r.stdout)
        self.assertNotIn("base", self.box.outputs())
        r, rows, out, *_ = self.build(break_state=True)
        self.assertEqual((r.returncode, rows), (1, []), (r.stdout, r.stderr))
        self.assertIn("State base", r.stdout)
        self.assertNotIn("base", out)

    def cred_env(self, home):
        gp = os.path.join(self.box.tmp, "github-path")
        open(gp, "a").close()
        ge = os.path.join(self.box.tmp, "github-env")
        open(ge, "w").close()
        return {"HOME": home, "RUNNER_TEMP": self.box.tmp, "GITHUB_PATH": gp, "GITHUB_ENV": ge}

    def test_write_credential_refuses_a_linked_credential_dir_and_reports_created(self):
        good = "ghp_" + "A1b2" * 9
        st = step(LANES_DOC, "build", "Write credential")
        h = tempfile.mkdtemp(prefix="cred-link-")
        self.addCleanup(shutil.rmtree, h, True)
        os.makedirs(os.path.join(h, ".config"))
        os.makedirs(os.path.join(h, "elsewhere"))
        os.symlink(os.path.join(h, "elsewhere"), os.path.join(h, ".config", "mythos-bot"))
        env = self.cred_env(h)
        open(self.box.out, "w").close()
        r = self.box.run_step(st, dict(env, MYTHOS_WRITE_TOKEN=good))
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertEqual(os.listdir(os.path.join(h, "elsewhere")), [])  # nothing written through the link
        self.assertNotEqual(self.box.outputs().get("created"), "true")
        # a linked credential file itself is refused too, and its target is untouched
        h2 = tempfile.mkdtemp(prefix="cred-linkf-")
        self.addCleanup(shutil.rmtree, h2, True)
        os.makedirs(os.path.join(h2, ".config", "mythos-bot"))
        target = os.path.join(h2, "target")
        os.symlink(target, os.path.join(h2, ".config", "mythos-bot", "write.token"))
        env = self.cred_env(h2)
        self.assertEqual(self.box.run_step(st, dict(env, MYTHOS_WRITE_TOKEN=good)).returncode, 1)
        self.assertFalse(os.path.exists(target))
        # success: created=true, so cleanup may remove it
        h3 = tempfile.mkdtemp(prefix="cred-ok-")
        self.addCleanup(shutil.rmtree, h3, True)
        env = self.cred_env(h3)
        open(self.box.out, "w").close()
        r = self.box.run_step(st, dict(env, MYTHOS_WRITE_TOKEN=good))
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(self.box.outputs().get("created"), "true")

    def rmcred(self, home, created, cred_id=None, cred_name=None):
        st = step(LANES_DOC, "build", "Remove the write credential")
        ge = os.path.join(home, "github-env")
        open(ge, "w").close()
        if cred_id is None:  # round 5 (Critic Codex 3): never fabricate an identity; use what the Write credential step recorded
            cred_id = self.box.outputs().get("cred_id", "")
        if cred_name is None:  # fix4: the directory name the Write credential step recorded
            ds = cred_dirs(home)
            cred_name = os.path.basename(ds[0]) if len(ds) == 1 else self.box.outputs().get("cred_name", "")
        r = self.box.run_step(st, {"HOME": home, "GITHUB_ENV": ge, "CREATED": created, "CRED_ID": cred_id, "CRED_NAME": cred_name,
                                   "CRED_SUM": self.box.outputs().get("cred_sum", ""),
                                   "CRED_PARTIAL": self.box.outputs().get("cred_partial", ""), "SCREEN_ID": self.box.outputs().get("screen_id", "")})  # fix11  # fix7: the recorded length and sha256
        return r, open(ge).read()

    def test_cleanup_removes_only_a_credential_this_job_created_and_turns_the_file_token_off(self):
        h = tempfile.mkdtemp(prefix="rm3-")
        self.addCleanup(shutil.rmtree, h, True)
        cfg = os.path.join(h, ".config", "mythos-bot")
        os.makedirs(cfg)
        d = os.path.join(cfg, "lanes-cred.abc123")
        os.makedirs(d, mode=0o700)
        with open(os.path.join(d, "write.token"), "w") as f:
            f.write("fixture-credential\n")
        with open(os.path.join(d, "renamed-copy"), "w") as f:  # a copy renamed inside the directory
            f.write("fixture-credential\n")
        with open(os.path.join(self.box.tmp, "lanes-cred-screen.lanes-cred.abc123"), "w") as f:  # fix9: the screen file Write credential leaves
            f.write("fixture-credential")
        os.chmod(os.path.join(self.box.tmp, "lanes-cred-screen.lanes-cred.abc123"), 0o600)
        stt = os.stat(os.path.join(d, "write.token"))
        open(self.box.out, "w").write("cred_sum=19 a005bf5a614f1f028f1f2189f5fccf87febbd4296f92a004dd9a34f6fd15dcfa\n")  # fix7: fixture length and sha256  # fix9: fixture value not a substring of sample files
        r, ge = self.rmcred(h, "true", "%d:%d" % (stt.st_dev, stt.st_ino), "lanes-cred.abc123")
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(cred_dirs(h), [])
        self.assertIn("NOGROK_ENABLE_FILE_TOKEN=\n", ge)
        # not created by this job (creation refused a pre-existing file): kept, and the step goes red
        h = tempfile.mkdtemp(prefix="rm3-")
        self.addCleanup(shutil.rmtree, h, True)
        cfg = os.path.join(h, ".config", "mythos-bot")
        os.makedirs(cfg)
        with open(os.path.join(cfg, "write.token"), "w") as f:
            f.write("someone else\n")
        r, ge = self.rmcred(h, "")
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertEqual(open(os.path.join(cfg, "write.token")).read(), "someone else\n")
        # nothing there and nothing created: green, backend off
        h = tempfile.mkdtemp(prefix="rm3-")
        self.addCleanup(shutil.rmtree, h, True)
        r, ge = self.rmcred(h, "")
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertIn("NOGROK_ENABLE_FILE_TOKEN=\n", ge)
        steps = LANES_DOC["jobs"]["build"]["steps"]
        rm = step(LANES_DOC, "build", "Remove the write credential")
        for name in ("Worker log", "WAKE lines", "pack", "persist"):
            st = step(LANES_DOC, "build", name)
            self.assertLess(steps.index(rm), steps.index(st), name)
        # a failed cleanup stops the later Engine state writes (WAKE, Pack, Persist)
        base = {"steps.build.outputs.base": "a" * 40, "steps.marker.outcome": "success", "steps.pack.outputs.changed": "true"}
        for name in ("WAKE lines", "pack", "persist"):
            st = step(LANES_DOC, "build", name)
            with self.subTest(step=name):
                self.assertTrue(step_runs(st, dict(base_ctx(), **base, **{"steps.rmcred.outcome": "success"}), failed=True))
                for bad in ("failure", "skipped", ""):
                    self.assertFalse(step_runs(st, dict(base_ctx(), **base, **{"steps.rmcred.outcome": bad}), failed=True))

    def privlog(self, job, key, extra=None):
        st = step(LANES_DOC, job, "privlog")
        env = {"DATA_TOKEN": "t", "RUN_KEY": key, "DATA_REPO": OPS, "LOG_BRANCH": "lanes-logs", "CONTROL": "ctl-token",
               "LANES_MODE": "pass"}  # FB-13: a missing mode is red now, so the host rows name an admitted one
        env.update(extra or {})
        return self.box.run_step(st, env)

    def pushed(self, key):
        r = subprocess.run(["git", "--git-dir", self.bare, "ls-tree", "-r", "--name-only", "lanes-logs"],
                           capture_output=True, text=True, env=self.box.env({}))
        return [p for p in r.stdout.splitlines() if f"/{key}/" in p]

    def test_added_private_logs_recheck_the_host_before_every_push(self):
        self.bare = self.box.remote("ops", OPS)
        for i, job in enumerate(("build-scan", "build", "watch")):
            for label, extra, want_rc, want_push in (
                    ("writer", {}, 0, True),
                    ("engine", {"FAKE_GH_VARS_JSON": json.dumps([["MYTHOS_LANES_HOST", "engine"]])}, 0, False),
                    ("unset", {"FAKE_GH_VARS_JSON": json.dumps([])}, 0, False),
                    ("read-failed", {"FAKE_GH_VARS_RC": "1"}, 1, False),
                    ("no-token", {"CONTROL": ""}, 1, False)):
                with self.subTest(job=job, host=label):
                    for f in os.listdir(self.box.log):
                        os.remove(os.path.join(self.box.log, f))
                    with open(os.path.join(self.box.log, "scan.log"), "w") as f:
                        f.write("line\n")
                    key = f"r3-{i}-{label}"
                    r = self.privlog(job, key, extra)
                    self.assertEqual(r.returncode, want_rc, (job, label, r.stdout, r.stderr))
                    self.assertEqual(bool(self.pushed(key)), want_push, (job, label, r.stdout))


NEW_LOG_JOBS = ("build-scan", "build", "watch")


class BuildWatchRound4Tests(FailClosedFixture):
    """#1967 last fix round: a red row if LANES_MODE or the dry-run exit is dropped from any of the three new
    private-log copies; FB-11 (no exported control token while find/grep/sort/mktemp run); FB-4 remainder
    (file token off before any cleanup exit, logs skipped after a failed cleanup). Round 5 replaced this class's
    partial-write row and its self-built bwrap row (BuildWatchRound5Tests, Round5EngineWorkerIsolation)."""

    privlog = BuildWatchRound3Tests.privlog
    pushed = BuildWatchRound3Tests.pushed
    cred_env = BuildWatchRound3Tests.cred_env
    rmcred = BuildWatchRound3Tests.rmcred

    def setUp(self):
        super().setUp()
        self.bare = self.box.remote("ops", OPS)

    def clear_logs(self):
        for f in os.listdir(self.box.log):
            os.remove(os.path.join(self.box.log, f))
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("PRIVATE-R4\n")

    def test_each_new_private_log_copy_pushes_nothing_on_a_dry_run(self):
        for i, job in enumerate(NEW_LOG_JOBS):
            with self.subTest(job=job):
                st = step(LANES_DOC, job, "privlog")
                self.assertEqual(st["env"].get("LANES_MODE"), "${{ needs.admit.outputs.mode }}", job)
                self.assertIn("admit", LANES_DOC["jobs"][job]["needs"], job)
                self.clear_logs()
                open(self.box.ghlog, "w").close()
                key = f"r4-dry-{i}"
                r = self.privlog(job, key, {"LANES_MODE": "dry-run"})
                self.assertEqual(r.returncode, 0, (job, r.stdout, r.stderr))
                self.assertIn("private log: dry run, nothing pushed", r.stdout, job)
                self.assertNotIn("PRIVATE", r.stdout + r.stderr, job)
                self.assertFalse(self.pushed(key), (job, self.pushed(key)))
                self.assertEqual(open(self.box.ghlog).read(), "", job)  # the data token was never used
            for mode in ("pass", "selftest"):
                with self.subTest(job=job, mode=mode):
                    self.clear_logs()
                    key = f"r4-{mode}-{i}"
                    r = self.privlog(job, key, {"LANES_MODE": mode})
                    self.assertEqual(r.returncode, 0, (job, mode, r.stdout, r.stderr))
                    self.assertTrue(self.pushed(key), (job, mode, r.stdout))

    def spies(self):
        rec = os.path.join(self.box.root, "ctl-seen")
        made = []
        for tool in ("find", "grep", "sort", "mktemp"):
            p = os.path.join(self.box.bin, tool)
            if os.path.lexists(p):
                continue
            with open(p, "w") as f:
                f.write(f'#!/bin/bash\necho "{tool} ${{CONTROL:+exported}}" >> {rec}\nexec /usr/bin/{tool} "$@"\n')
            os.chmod(p, 0o755)
            made.append(p)
        self.addCleanup(lambda: [os.unlink(p) for p in made if os.path.lexists(p)])
        return rec

    def test_new_private_log_copies_do_not_export_the_control_token_to_find_grep_sort_mktemp(self):
        rec = self.spies()
        spies = {}
        for tool in ("find", "grep", "sort"):  # fix6: the new copies call these by absolute path
            spies["/usr/bin/" + tool] = self.box.sys_map.get("/usr/bin/" + tool)
            self.box.sys_map["/usr/bin/" + tool] = os.path.join(self.box.bin, tool)
        self.addCleanup(lambda: [self.box.sys_map.__setitem__(k, v) if v else self.box.sys_map.pop(k, None) for k, v in spies.items()])
        for i, job in enumerate(NEW_LOG_JOBS):
            for mode in ("pass", "dry-run"):
                with self.subTest(job=job, mode=mode):
                    if os.path.exists(rec):
                        os.remove(rec)
                    self.clear_logs()
                    r = self.privlog(job, f"r4-ctl-{i}-{mode}", {"LANES_MODE": mode, "CONTROL": "ctl-SENTINEL"})
                    self.assertEqual(r.returncode, 0, (job, mode, r.stdout, r.stderr))
                    seen = open(rec).read().split("\n") if os.path.exists(rec) else []
                    seen = [s for s in seen if s]
                    self.assertTrue(any(s.startswith("find ") for s in seen), (job, seen))
                    self.assertEqual([s for s in seen if s.endswith("exported")], [], (job, mode, seen))
                    self.assertNotIn("ctl-SENTINEL", r.stdout + r.stderr)

    def test_cleanup_turns_the_file_token_off_before_any_exit(self):
        run = step(LANES_DOC, "build", "Remove the write credential")["run"]
        body = [l.strip() for l in run.splitlines() if l.strip() and not l.strip().startswith("#")]
        off = 'echo "NOGROK_ENABLE_FILE_TOKEN=" >> "${GITHUB_ENV:-}" || bad='
        self.assertEqual(body[:2], ["set -uo pipefail", 'bad=""'], body[:4])
        self.assertTrue(body[2].startswith(off), body[:4])
        # early exit: the config dir is a link
        h = tempfile.mkdtemp(prefix="rm4-")
        self.addCleanup(shutil.rmtree, h, True)
        os.makedirs(os.path.join(h, "elsewhere"))
        os.symlink(os.path.join(h, "elsewhere"), os.path.join(h, ".config"))
        r, ge = self.rmcred(h, "true")
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertIn("NOGROK_ENABLE_FILE_TOKEN=\n", ge)
        # early exit: a credential this job did not create is still there
        h = tempfile.mkdtemp(prefix="rm4-")
        self.addCleanup(shutil.rmtree, h, True)
        cfg = os.path.join(h, ".config", "mythos-bot")
        os.makedirs(cfg)
        with open(os.path.join(cfg, "write.token"), "w") as f:
            f.write("someone else\n")
        r, ge = self.rmcred(h, "")
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertIn("NOGROK_ENABLE_FILE_TOKEN=\n", ge)

    def test_worker_log_and_private_log_are_skipped_after_a_failed_cleanup(self):
        base = {"steps.build.outputs.base": "a" * 40}
        wl = step(LANES_DOC, "build", "Worker log")
        pl = step(LANES_DOC, "build", "privlog")
        self.assertTrue(step_runs(wl, dict(base_ctx(), **base, **{"steps.rmcred.outcome": "success"}), failed=True))
        self.assertTrue(step_runs(pl, dict(base_ctx(), **{"steps.rmcred.outcome": "success"}), failed=True))
        for bad in ("failure", "skipped", "cancelled", ""):
            with self.subTest(outcome=bad):
                self.assertFalse(step_runs(wl, dict(base_ctx(), **base, **{"steps.rmcred.outcome": bad}), failed=True))
                self.assertFalse(step_runs(pl, dict(base_ctx(), **{"steps.rmcred.outcome": bad}), failed=True))


# ---------------------------------------------------------------- #1967 fix round 5 (FB-13, FB-4, FB-5, Critic S3)
# FB-5: an argv spy. A test points fixed paths (Box.sys_map) or PATH names at it; it records its own argv and the
# names of the variables in its environment that carry the sentinel, then execs the real tool unchanged (Python
# passes the environment on as it got it).
MARK = "S3NT1N3L"
SENTINELS = {"DATA_TOKEN": f"ghs_{MARK}data", "CONTROL": f"ghs_{MARK}ctl", "ENGINE_WATCH_TOKEN": f"ghs_{MARK}watch",
             "GH_TOKEN": f"ghs_{MARK}gh", "POLICY_TOKEN": f"ghs_{MARK}pol", "MYTHOS_WRITE_TOKEN": f"ghp_{MARK}write0000",
             "MYTHOS_GATE_APP_PRIVATE_KEY": f"key-{MARK}-app"}
ARGV_SPY = r'''#!@PY@ -I
import json, os, sys
with open(@REC@, "a") as f:
    f.write(json.dumps({"tool": @TOOL@, "argv": sys.argv[1:],
                        "env_hits": sorted(k for k, v in os.environ.items() if @MARK@ in v)}) + "\n")
os.execv(@REAL@, [@REAL@] + sys.argv[1:])
'''
def without_abs_tools(text):
    """fix6 (Shield): the new jobs' persist and private-log copies call their bare tools by absolute path."""
    return re.sub(r"/usr/bin/(rm|sleep|grep|find|sort|date|mkdir)(?= )", r"\1", text)


SPY_FIXED = ("/usr/bin/env", "/usr/bin/mktemp", "/usr/bin/ln", "/usr/bin/install", "/usr/bin/python3")
SPY_ON_PATH = ("find", "grep", "sort", "rm", "mkdir", "cat", "cp", "date", "head", "tail")


def install_argv_spies(box, rec):
    """Spies for the fixed tools the steps call by path and for common tools found on PATH (none already in bin)."""
    spydir = os.path.join(box.root, "spies")
    os.makedirs(spydir, exist_ok=True)

    def spy(tool, real, dest):
        with open(dest, "w") as f:
            f.write(ARGV_SPY.replace("@PY@", sys.executable).replace("@REC@", repr(rec)).replace("@TOOL@", repr(tool))
                    .replace("@MARK@", repr(MARK)).replace("@REAL@", repr(real)))
        os.chmod(dest, 0o755)

    for real in SPY_FIXED:
        if os.path.exists(real):
            dest = os.path.join(spydir, os.path.basename(real))
            spy(os.path.basename(real), real, dest)
            box.sys_map[real] = dest
    for tool in SPY_ON_PATH:
        real, dest = shutil.which(tool, path="/usr/bin:/bin"), os.path.join(box.bin, tool)
        if real and not os.path.lexists(dest):
            spy(tool, real, dest)


def spy_rows(rec):
    if not os.path.exists(rec):
        return []
    with open(rec) as f:
        rows = [json.loads(l) for l in f.read().splitlines() if l]
    os.remove(rec)
    return rows


def is_hand_off(row):
    """fix3: xclean hands the pairs to python3 -I -S, which execs CMD with only those pairs (no /usr/bin/env)."""
    return row["tool"] == "python3" and any("os.execvpe" in a for a in row["argv"])


def hand_offs(rows):
    return [x for x in rows if is_hand_off(x)]


def argv_hits(rows, git_calls=()):
    """Every recorded process argv (spies, the git and gh stubs) that carries a sentinel value."""
    out = [(r["tool"], r["argv"]) for r in rows if any(MARK in a for a in r["argv"])]
    out += [(tool, argv) for tool, argv, _ in git_calls if MARK in argv]
    return out


class BuildWatchRound5Tests(FailClosedFixture):
    """#1967 fix round 5. FB-13: a missing, empty or malformed LANES_MODE in a new private-log copy runs no
    authenticated command and pushes nothing. FB-4: write.token is created and written through one O_EXCL|O_NOFOLLOW
    descriptor (a path swapped in between gets nothing; a partial write is owned and cleaned up), and cleanup removes
    it even when its GITHUB_ENV bookkeeping fails, then goes red. FB-5 / Critic S3: no token value is ever a process
    argument (the /usr/bin/env intermediary included), and no unrelated command sees an exported token."""

    privlog = BuildWatchRound3Tests.privlog
    pushed = BuildWatchRound3Tests.pushed
    cred_env = BuildWatchRound3Tests.cred_env
    rmcred = BuildWatchRound3Tests.rmcred
    clear_logs = BuildWatchRound4Tests.clear_logs
    GOOD = "ghp_" + "A1b2" * 9

    def setUp(self):
        super().setUp()
        self.bare = self.box.remote("ops", OPS)

    # ---- FB-13
    def test_new_private_log_copies_refuse_a_missing_empty_or_malformed_mode(self):
        bad_modes = (None, "", " ", "pass ", " pass", "pass\n", "selftest ", "dry-run ", "Pass", "PASS", "Selftest",
                     "DRY-RUN", "Dry-Run", "off", "live", "dryrun", "dry_run", "pass;true", "pass|dry-run", "*")
        for i, job in enumerate(NEW_LOG_JOBS):
            for j, mode in enumerate(bad_modes):
                with self.subTest(job=job, mode=mode):
                    self.clear_logs()
                    open(self.box.ghlog, "w").close()
                    open(self.box.rec_on, "w").close()
                    self.box.tool_calls()
                    key = f"r5-mode-{i}-{j}"
                    env = {"DATA_TOKEN": "tok-R5", "RUN_KEY": key, "DATA_REPO": OPS, "LOG_BRANCH": "lanes-logs",
                           "CONTROL": "ctl-R5"}
                    if mode is not None:
                        env["LANES_MODE"] = mode
                    r = self.box.run_step(step(LANES_DOC, job, "privlog"), env)
                    self.assertEqual(r.returncode, 1, (job, mode, r.stdout, r.stderr))
                    self.assertIn("lanes mode is missing or not an admitted mode; nothing pushed", r.stdout)
                    self.assertEqual(self.box.tool_calls(), [], (job, mode))  # no git and no gh ran at all
                    self.assertEqual(open(self.box.ghlog).read(), "", (job, mode))
                    self.assertFalse(self.pushed(key), (job, mode))
                    self.assertNotIn("PRIVATE", r.stdout + r.stderr)
            for mode, want_push in (("pass", True), ("selftest", True), ("dry-run", False)):  # admitted: as before
                with self.subTest(job=job, mode=mode):
                    self.clear_logs()
                    key = f"r5-ok-{i}-{mode}"
                    r = self.privlog(job, key, {"LANES_MODE": mode})
                    self.assertEqual(r.returncode, 0, (job, mode, r.stdout, r.stderr))
                    self.assertEqual(bool(self.pushed(key)), want_push, (job, mode, r.stdout))

    def test_the_mode_guard_sits_before_the_shared_block_and_only_in_the_new_copies(self):
        guard = 'case "${LANES_MODE-}" in'
        for job in NEW_LOG_JOBS:
            run = step(LANES_DOC, job, "privlog")["run"]
            self.assertLess(run.index(guard), run.index("# PRIVLOG-BEGIN"), job)
            # fix12: the only earlier mention is the export -n that unexports DATA_TOKEN before the screen block
            k = run.find('export -n DATA_TOKEN')
            self.assertLess(run.index(guard), run.index("DATA_TOKEN", k + len("export -n DATA_TOKEN") if k >= 0 else 0), job)
        for job in LOG_JOBS:  # the six older copies are unchanged
            self.assertNotIn(guard, step(LANES_DOC, job, "privlog")["run"], job)

    # ---- FB-4a
    def test_a_path_swapped_in_between_create_and_write_gets_no_token(self):
        # A test stand-in for /usr/bin/python3 adds a pause to the step's own code, after write.token is created and
        # before the token is written; the workflow itself carries no test hook. While it waits, write.token is renamed
        # away, inside its credential directory, and a link to an attacker file takes its place. The token must still
        # land in the file the step created (one descriptor), never through the link, and cleanup must remove the
        # renamed copy with the whole credential directory.
        st = step(LANES_DOC, "build", "Write credential")
        h = tempfile.mkdtemp(prefix="cred-swap-")
        self.addCleanup(shutil.rmtree, h, True)
        mark, go = os.path.join(h, "swap.mark"), os.path.join(h, "swap.go")
        pause = os.path.join(self.box.root, "pause-python3")
        pause_src = "\n".join([
            "#!" + sys.executable,
            "import os, sys",
            "args = sys.argv[1:]",
            "i = args.index('-c') + 1",
            "anchor = 'os.fchmod(fd, 0o600)'",
            "assert anchor in args[i]",
            "added = [\"open(%r, 'w').close()\" % os.environ['SWAP_MARK'],",
            "         \"while not os.path.exists(%r):\" % os.environ['SWAP_GO'],",
            "         \"    __import__('time').sleep(0.02)\"]",
            "args[i] = args[i].replace(anchor, anchor + ''.join('\\n' + ' ' * 4 + x for x in added), 1)",
            "os.execv('/usr/bin/python3', ['/usr/bin/python3'] + args)",
            ""])
        with open(pause, "w") as f:
            f.write(pause_src)
        os.chmod(pause, 0o755)
        self.box.sys_map["/usr/bin/python3"] = pause
        p = self.box.run_step(st, dict(self.cred_env(h), MYTHOS_WRITE_TOKEN=self.GOOD, SWAP_MARK=mark, SWAP_GO=go),
                              spawn=True)
        try:
            deadline = time.time() + 60
            while not os.path.exists(mark):
                self.assertIsNone(p.poll(), p.stderr.read() if p.poll() is not None else "")
                self.assertLess(time.time(), deadline, "the step never reached the pause")
                time.sleep(0.02)
            tok = cred_file(h)
            self.assertEqual(os.path.getsize(tok), 0)
            moved = os.path.join(os.path.dirname(tok), "moved")
            evil = os.path.join(h, "attacker")
            os.rename(tok, moved)
            os.symlink(evil, tok)
            open(go, "w").close()
            out, err = p.communicate(timeout=60)
        finally:
            if p.poll() is None:
                p.kill()
        self.assertEqual(p.returncode, 0, (out, err))
        self.assertEqual(self.box.outputs().get("created"), "true")
        self.assertFalse(os.path.exists(evil), "the token followed the swapped-in link")
        self.assertEqual(open(moved).read(), self.GOOD + "\n")
        self.assertEqual(os.stat(moved).st_mode & 0o777, 0o600)
        del self.box.sys_map["/usr/bin/python3"]  # fix7: the stand-in was for the write step only; cleanup runs the real python3
        out = self.box.outputs()  # round 5: the real creation outputs, not a fabricated identity
        r2, _ = self.rmcred(h, "true", out.get("cred_id"), out.get("cred_name"))
        self.assertEqual(cred_dirs(h), [], (r2.stdout, r2.stderr))
        self.assertEqual(r2.returncode, 0, (r2.stdout, r2.stderr))
        self.assertFalse(os.path.lexists(moved), "the renamed copy stayed")

    def test_cleanup_removes_the_credential_directory_renamed_out_of_its_name(self):
        # the whole credential directory renamed to a name outside lanes-cred.*, inside the config dir and elsewhere
        # under HOME: cleanup finds it by the identity the Write credential step recorded and removes it
        st = step(LANES_DOC, 'build', 'Write credential')
        for where in ('cfg', 'home'):
            with self.subTest(renamed_to=where):
                h = tempfile.mkdtemp(prefix='cred-dirswap-')
                self.addCleanup(shutil.rmtree, h, True)
                open(self.box.out, 'w').close()
                r = self.box.run_step(st, dict(self.cred_env(h), MYTHOS_WRITE_TOKEN=self.GOOD))
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                out = self.box.outputs()
                self.assertEqual(out.get('created'), 'true')
                d = os.path.dirname(cred_file(h))
                moved = os.path.join(os.path.join(h, '.config', 'mythos-bot') if where == 'cfg' else h, 'moved-dir')
                os.rename(d, moved)
                r2, ge = self.rmcred(h, 'true', out.get('cred_id'))
                self.assertEqual(r2.returncode, 0, (where, r2.stdout, r2.stderr))
                # fix3: cleanup tracks the token file, not the directory: the token is gone wherever the directory went
                self.assertFalse(os.path.lexists(os.path.join(moved, 'write.token')), (where, 'the token stayed'))
                left = [os.path.join(dp, f) for dp, _, fs in os.walk(h) for f in fs
                        if self.GOOD in open(os.path.join(dp, f), errors='replace').read()]
                self.assertEqual(left, [], where)
                self.assertIn('NOGROK_BOT_CONFIG=\n', ge)

    def test_cleanup_removes_the_token_file_moved_or_hard_linked_elsewhere(self):
        # Shield round 3: the token file moved out of its directory, or hard-linked, into the places later steps save
        # (state under the workspace, RUNNER_TEMP) is found by its identity and removed
        st = step(LANES_DOC, 'build', 'Write credential')
        for how in ('moved', 'hard-linked'):
            with self.subTest(how=how):
                h = tempfile.mkdtemp(prefix='cred-moved-')
                self.addCleanup(shutil.rmtree, h, True)
                open(self.box.out, 'w').close()
                r = self.box.run_step(st, dict(self.cred_env(h), MYTHOS_WRITE_TOKEN=self.GOOD))
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                out = self.box.outputs()
                src = cred_file(h)
                targets = []
                for base in (os.path.join(self.box.root, 'state', 'logs'), self.box.tmp):
                    os.makedirs(base, exist_ok=True)
                    dst = os.path.join(base, 'notes-%s.txt' % how)
                    if how == 'moved' and not targets:
                        os.rename(src, dst)
                    else:
                        os.link(src if os.path.exists(src) else targets[0], dst)
                    targets.append(dst)
                r2, _ = self.rmcred(h, 'true', out.get('cred_id'))
                self.assertEqual(r2.returncode, 0, (how, r2.stdout, r2.stderr))
                for dst in targets:
                    self.assertFalse(os.path.lexists(dst), (how, dst))
                self.assertFalse(os.path.lexists(src), how)

    def test_cleanup_without_the_credential_identity_still_removes_by_name_and_ends_red(self):
        st = step(LANES_DOC, 'build', 'Write credential')
        h = tempfile.mkdtemp(prefix='cred-noid-')
        self.addCleanup(shutil.rmtree, h, True)
        open(self.box.out, 'w').close()
        r = self.box.run_step(st, dict(self.cred_env(h), MYTHOS_WRITE_TOKEN=self.GOOD))
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        r2, _ = self.rmcred(h, 'true', '')
        self.assertEqual(r2.returncode, 1, (r2.stdout, r2.stderr))
        self.assertIn('identity is missing', r2.stdout)
        self.assertEqual(cred_dirs(h), [])

    def test_a_partial_write_is_owned_and_cleaned_up(self):
        # a 20-byte file-size limit: the shell records created=true first, so the token write stops after 20 bytes
        st = step(LANES_DOC, "build", "Write credential")
        h = tempfile.mkdtemp(prefix="cred-part5-")
        self.addCleanup(shutil.rmtree, h, True)
        open(self.box.out, "w").close()
        # the limit is set by a test stand-in for /usr/bin/python3, so the shell's own output writes are not cut
        lim = os.path.join(self.box.root, "limit-python3")
        with open(lim, "w") as f:
            f.write("#!" + sys.executable + "\n" + "import os, resource, sys\nresource.setrlimit(resource.RLIMIT_FSIZE, (20, 20))\nos.execv(\"/usr/bin/python3\", [\"/usr/bin/python3\"] + sys.argv[1:])\n")
        os.chmod(lim, 0o755)
        self.box.sys_map["/usr/bin/python3"] = lim
        env = dict(self.cred_env(h), MYTHOS_WRITE_TOKEN=self.GOOD)
        p = self.box.run_step(st, env, spawn=True)
        out, err = p.communicate(timeout=60)
        self.assertNotEqual(p.returncode, 0, (out, err))
        self.assertIn("cannot write the credential", out + err)
        f = cred_file(h)
        self.assertEqual(os.path.getsize(f), 20)  # partly written
        self.assertNotIn(self.GOOD, out + err)
        self.assertEqual(self.box.outputs().get("created"), "true")  # owned, so cleanup removes it
        r2, _ = self.rmcred(h, self.box.outputs().get("created"))
        # fix11: the same file-size limit stops the screen-file write, so cleanup removes the partial credential but ends
        # red (screen file missing), which blocks uploads
        self.assertEqual(r2.returncode, 1, (r2.stdout, r2.stderr))
        self.assertIn("screen file", r2.stdout)
        self.assertEqual(cred_dirs(h), [])

    def test_the_recorded_identity_is_the_written_file_even_if_the_path_is_swapped_afterwards(self):
        # round 4 (Codex Critic/Shield): the identity must come from the descriptor that wrote the token, not from a
        # later stat of the path. A stand-in for /usr/bin/python3 runs the real writer, then moves the token file out
        # and puts a different regular file at write.token before the shell continues.
        st = step(LANES_DOC, 'build', 'Write credential')
        h = tempfile.mkdtemp(prefix='cred-swap-')
        self.addCleanup(shutil.rmtree, h, True)
        open(self.box.out, 'w').close()
        swap = os.path.join(self.box.root, 'swap-python3')
        with open(swap, 'w') as f:
            f.write('\n'.join(['#!/bin/bash', '/usr/bin/python3 "$@"; rc=$?',
                               'cred=$(echo "$HOME"/.config/mythos-bot/lanes-cred.*)',
                               'if [ -f "$cred/write.token" ] && [ ! -e "$HOME/written-id" ]; then',  # fix11: only the credential writer, not the screen writer
                               '  /usr/bin/stat -c %d:%i "$cred/write.token" > "$HOME/written-id"',
                               '  mv "$cred/write.token" "$HOME/moved-token"',
                               '  printf "replacement\\n" > "$cred/write.token"',
                               'fi', 'exit $rc', '']))
        os.chmod(swap, 0o755)
        self.box.sys_map['/usr/bin/python3'] = swap
        try:
            r = self.box.run_step(st, dict(self.cred_env(h), MYTHOS_WRITE_TOKEN=self.GOOD))
        finally:
            del self.box.sys_map['/usr/bin/python3']
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        out = self.box.outputs()
        written = open(os.path.join(h, 'written-id')).read().strip()
        self.assertEqual(out.get('cred_id'), written)
        moved = os.path.join(h, 'moved-token')
        self.assertIn(self.GOOD, open(moved).read())
        r2, _ = self.rmcred(h, 'true', out.get('cred_id'))
        self.assertEqual(r2.returncode, 0, (r2.stdout, r2.stderr))
        self.assertFalse(os.path.lexists(moved), 'the moved credential survived')
        self.assertEqual(cred_dirs(h), [])

    def test_cleanup_fails_closed_when_the_identity_search_fails(self):
        # round 4 (Codex Critic/Shield): a find that exits non-zero leaves the search incomplete; cleanup must end red
        # so the later log and state uploads (which need rmcred to succeed) do not run
        st = step(LANES_DOC, 'build', 'Write credential')
        h = tempfile.mkdtemp(prefix='cred-findfail-')
        self.addCleanup(shutil.rmtree, h, True)
        open(self.box.out, 'w').close()
        r = self.box.run_step(st, dict(self.cred_env(h), MYTHOS_WRITE_TOKEN=self.GOOD))
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        out = self.box.outputs()
        fake = os.path.join(self.box.root, 'fail-find')
        with open(fake, 'w') as f:
            f.write('\n'.join(['#!/bin/sh', 'echo "find: simulated traversal error" >&2', 'exit 1', '']))
        os.chmod(fake, 0o755)
        rm = step(LANES_DOC, 'build', 'Remove the write credential')
        ge = os.path.join(h, 'github-env')
        open(ge, 'w').close()
        self.box.sys_map['/usr/bin/find'] = fake
        try:
            r2 = self.box.run_step(rm, {'HOME': h, 'GITHUB_ENV': ge, 'CREATED': 'true', 'CRED_ID': out.get('cred_id'), 'CRED_NAME': out.get('cred_name'),
                     'CRED_SUM': out.get('cred_sum', '')})
        finally:
            del self.box.sys_map['/usr/bin/find']
        self.assertEqual(r2.returncode, 1, (r2.stdout, r2.stderr))
        self.assertIn('the credential search did not complete', r2.stdout)
        self.assertEqual(cred_dirs(h), [])  # still removed by name
        self.assertEqual([g for g in os.listdir(self.box.tmp) if g.startswith('cred-find.')], [])

    def test_cleanup_removes_only_its_own_credential_directory(self):
        # round 4 (Codex Critic): another lanes-cred.* directory that appears after this job wrote its credential is not
        # this job's; cleanup leaves it and ends red because a credential directory is still present
        st = step(LANES_DOC, 'build', 'Write credential')
        h = tempfile.mkdtemp(prefix='cred-other-')
        self.addCleanup(shutil.rmtree, h, True)
        open(self.box.out, 'w').close()
        r = self.box.run_step(st, dict(self.cred_env(h), MYTHOS_WRITE_TOKEN=self.GOOD))
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        out = self.box.outputs()
        self.assertEqual(out.get('cred_name'), os.path.basename(os.path.dirname(cred_file(h))))
        other = os.path.join(h, '.config', 'mythos-bot', 'lanes-cred.zzzzzz')
        os.makedirs(other, mode=0o700)
        with open(os.path.join(other, 'keep.txt'), 'w') as f:
            f.write('other\n')
        r2, _ = self.rmcred(h, 'true', out.get('cred_id'), out.get('cred_name'))
        self.assertEqual(r2.returncode, 1, (r2.stdout, r2.stderr))
        self.assertTrue(os.path.exists(os.path.join(other, 'keep.txt')), 'the other directory was removed')
        self.assertEqual(cred_dirs(h), [other])

    def test_cleanup_fails_closed_on_an_unreadable_directory_this_user_owns(self):
        # an unreadable directory owned by this user could hide a moved token: the real find fails there, cleanup ends red
        if os.geteuid() == 0:
            self.skipTest('root reads a mode 000 directory')
        st = step(LANES_DOC, 'build', 'Write credential')
        h = tempfile.mkdtemp(prefix='cred-unreadable-')
        self.addCleanup(shutil.rmtree, h, True)
        self.addCleanup(lambda: os.path.isdir(locked) and os.chmod(locked, 0o700))
        open(self.box.out, 'w').close()
        r = self.box.run_step(st, dict(self.cred_env(h), MYTHOS_WRITE_TOKEN=self.GOOD))
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        out = self.box.outputs()
        locked = os.path.join(h, 'locked')
        os.makedirs(locked)
        os.chmod(locked, 0)
        r2, _ = self.rmcred(h, 'true', out.get('cred_id'), out.get('cred_name'))
        os.chmod(locked, 0o700)
        self.assertEqual(r2.returncode, 1, (r2.stdout, r2.stderr))
        self.assertIn('the credential search did not complete', r2.stdout)

    def test_a_partial_write_records_the_token_file_identity(self):
        # round 4 self-review: the identity is recorded even when the write fails part way
        st = step(LANES_DOC, "build", "Write credential")
        h = tempfile.mkdtemp(prefix="cred-part-id-")
        self.addCleanup(shutil.rmtree, h, True)
        open(self.box.out, "w").close()
        lim = os.path.join(self.box.root, "limit-python3")
        with open(lim, "w") as f:
            f.write('\n'.join(["#!" + sys.executable, "import os, resource, sys", "resource.setrlimit(resource.RLIMIT_FSIZE, (20, 20))",
                               "os.execv('/usr/bin/python3', ['/usr/bin/python3'] + sys.argv[1:])", ""]))
        os.chmod(lim, 0o755)
        self.box.sys_map["/usr/bin/python3"] = lim
        try:
            p = self.box.run_step(st, dict(self.cred_env(h), MYTHOS_WRITE_TOKEN=self.GOOD), spawn=True)
            out, err = p.communicate(timeout=60)
        finally:
            del self.box.sys_map["/usr/bin/python3"]
        self.assertNotEqual(p.returncode, 0, (out, err))
        f = cred_file(h)
        self.assertEqual(os.path.getsize(f), 20)
        stt = os.stat(f)
        self.assertEqual(self.box.outputs().get("cred_id"), "%d:%d" % (stt.st_dev, stt.st_ino))

    def test_cleanup_skips_an_unreadable_directory_another_user_owns(self):
        # hosted runners keep root-owned mode-0700 systemd-private-* directories in /var/tmp. Here /usr/bin/id reports
        # another uid, so a mode-000 directory this user owns counts as another user's and is skipped: cleanup stays green
        if os.geteuid() == 0:
            self.skipTest('root reads a mode 000 directory')
        st = step(LANES_DOC, 'build', 'Write credential')
        h = tempfile.mkdtemp(prefix='cred-otherowner-')
        self.addCleanup(shutil.rmtree, h, True)
        open(self.box.out, 'w').close()
        r = self.box.run_step(st, dict(self.cred_env(h), MYTHOS_WRITE_TOKEN=self.GOOD))
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        out = self.box.outputs()
        locked = os.path.join(h, 'locked')
        os.makedirs(locked)
        self.addCleanup(lambda: os.path.isdir(locked) and os.chmod(locked, 0o700))
        os.chmod(locked, 0)
        fake_id = os.path.join(self.box.root, 'other-id')
        with open(fake_id, 'w') as f:
            f.write('\n'.join(['#!/bin/sh', 'echo $(( $(/usr/bin/id -u) + 1 ))', '']))
        os.chmod(fake_id, 0o755)
        self.box.sys_map['/usr/bin/id'] = fake_id
        try:
            r2, _ = self.rmcred(h, 'true', out.get('cred_id'), out.get('cred_name'))
        finally:
            del self.box.sys_map['/usr/bin/id']
        os.chmod(locked, 0o700)
        self.assertEqual(r2.returncode, 0, (r2.stdout, r2.stderr))
        self.assertEqual(cred_dirs(h), [])

    def rmcred_with(self, h, out, tool, stub_lines):
        """Run Remove the write credential with the real creation outputs and one fixed tool replaced by a stub."""
        stub = os.path.join(self.box.root, "stub-" + os.path.basename(tool))
        with open(stub, "w") as f:
            f.write('\n'.join(stub_lines + [""]))
        os.chmod(stub, 0o755)
        self.box.sys_map[tool] = stub
        try:
            return self.rmcred(h, out.get("created"), out.get("cred_id"), out.get("cred_name"))
        finally:
            del self.box.sys_map[tool]

    def written_cred(self, prefix):
        st = step(LANES_DOC, 'build', 'Write credential')
        h = tempfile.mkdtemp(prefix=prefix)
        self.addCleanup(shutil.rmtree, h, True)
        open(self.box.out, 'w').close()
        r = self.box.run_step(st, dict(self.cred_env(h), MYTHOS_WRITE_TOKEN=self.GOOD))
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        return h, self.box.outputs()

    def test_cleanup_still_removes_the_owned_directory_when_the_status_file_cannot_be_made(self):
        # round 5 (Critic Codex 1): mktemp for the find status file fails; cleanup must not stop before removal
        h, out = self.written_cred('cred-nomktemp-')
        r2, _ = self.rmcred_with(h, out, '/usr/bin/mktemp', [
            '#!/bin/bash', 'for a in "$@"; do case "$a" in *cred-find.*) exit 1 ;; esac; done',
            'exec /usr/bin/mktemp "$@"'])
        self.assertEqual(r2.returncode, 1, (r2.stdout, r2.stderr))
        self.assertIn("cannot make the credential search", r2.stdout)
        self.assertEqual(cred_dirs(h), [])

    def test_cleanup_never_deletes_an_unrelated_file_that_reuses_the_inode(self):
        # round 5 (Critic Codex 2): once the token file is unlinked its inode can be reused. A find stand-in acts out
        # that reuse: after the first removal, a search by the token inode reports an unrelated file instead.
        h, out = self.written_cred('cred-reuse-')
        moved = os.path.join(h, 'moved-token')
        os.rename(cred_file(h), moved)
        other_dir = os.path.join(self.box.tmp, 'reuse')
        os.makedirs(other_dir, exist_ok=True)
        other = os.path.join(other_dir, 'unrelated.txt')
        with open(other, 'w') as f:
            f.write('keep me\n')
        log = os.path.join(self.box.root, 'find-calls')
        open(log, 'w').close()
        r2, _ = self.rmcred_with(h, out, '/usr/bin/find', [
            '#!/bin/bash',
            'ino=""; prev=""; for a in "$@"; do [ "$prev" = -inum ] && ino="$a"; prev="$a"; done',
            'if [ "$ino" = "' + out["cred_id"].split(":")[1] + '" ]; then',
            '  echo call >> "' + log + '"',
            '  if [ ! -e "' + moved + '" ]; then printf "%s\\0" "' + other + '"; exit 0; fi',
            'fi',
            'exec /usr/bin/find "$@"'])
        self.assertFalse(os.path.lexists(moved), (r2.stdout, r2.stderr))
        self.assertTrue(os.path.exists(other), 'an unrelated file that reused the inode was deleted')
        # no search by the token inode runs after the first removal: one search per base, all before it
        self.assertEqual(open(log).read().count('call'), 6)  # fix6: HOME, RUNNER_TEMP, workspace, /var/tmp, /tmp, /dev/shm
        self.assertEqual(r2.returncode, 0, (r2.stdout, r2.stderr))
        self.assertEqual(cred_dirs(h), [])

    def test_a_file_or_link_planted_after_the_shell_checks_gets_no_token(self):
        # The race the shell checks cannot close: something appears at write.token (a file, a link) or the config dir
        # becomes a link after they ran, right before python3 opens it. A stand-in for /usr/bin/python3 plants it, then
        # runs the real interpreter. O_EXCL, O_NOFOLLOW and the no-follow dir walk must each refuse; nothing is owned.
        race = os.path.join(self.box.root, "race-python3")
        with open(race, "w") as f:
            f.write('#!/bin/bash\ncfg="$HOME/.config/mythos-bot"\n'
                    'cred=$(echo "$cfg"/lanes-cred.*)\n'
                    'case "$RACE" in\n'
                    '  file) printf "attacker\\n" > "$cred/write.token" ;;\n'
                    '  link) ln -s "$HOME/attacker" "$cred/write.token" ;;\n'
                    '  dir) mkdir -p "$HOME/evil-dir" && chmod 700 "$HOME/evil-dir" && rmdir "$cred" && ln -s "$HOME/evil-dir" "$cred" ;;\n'
                    '  cfgdir) mkdir -p "$HOME/evil-dir" && chmod 700 "$HOME/evil-dir" && rm -rf "$cfg" && ln -s "$HOME/evil-dir" "$cfg" ;;\n'
                    'esac\n'
                    'exec /usr/bin/python3 "$@"\n')
        os.chmod(race, 0o755)
        self.box.sys_map["/usr/bin/python3"] = race
        st = step(LANES_DOC, "build", "Write credential")
        for kind in ("file", "link", "dir", "cfgdir"):
            with self.subTest(race=kind):
                h = tempfile.mkdtemp(prefix=f"cred-race-{kind}-")
                self.addCleanup(shutil.rmtree, h, True)
                open(self.box.out, "w").close()
                r = self.box.run_step(st, dict(self.cred_env(h), MYTHOS_WRITE_TOKEN=self.GOOD, RACE=kind))
                self.assertNotEqual(r.returncode, 0, (kind, r.stdout, r.stderr))
                self.assertIn("cannot write the credential", r.stdout + r.stderr)
                # the directory was made by this run before python3 ran, so cleanup owns it and removes it whole
                self.assertEqual(self.box.outputs().get("created"), "true", kind)
                out = self.box.outputs()  # round 5 (Critic Codex 3): the real creation outputs
                self.assertIsNone(out.get("cred_id"), kind)  # nothing was created, so no identity was recorded
                r2, _ = self.rmcred(h, out.get("created"), out.get("cred_id"), out.get("cred_name"))
                if kind == "cfgdir":
                    # the config dir is now a link: cleanup refuses to remove anything through it and ends red
                    self.assertEqual(r2.returncode, 1, (kind, r2.stdout, r2.stderr))
                    self.assertIn("the config dir is a link", r2.stdout)
                else:
                    # production: the owned directory is removed by name, and the missing identity ends the step red
                    self.assertEqual(r2.returncode, 1, (kind, r2.stdout, r2.stderr))
                    self.assertIn("the credential file identity is missing", r2.stdout, kind)
                    self.assertEqual(cred_dirs(h), [], kind)
                found = []
                for root, _, names in os.walk(h):
                    for n in names:
                        p = os.path.join(root, n)
                        if os.path.isfile(p) and self.GOOD in open(p).read():
                            found.append(p)
                self.assertEqual(found, [], kind)  # the token is nowhere on disk
                if kind == "cfgdir":
                    self.assertEqual(os.listdir(os.path.join(h, "evil-dir")), [], kind)
                if kind == "link":
                    self.assertFalse(os.path.exists(os.path.join(h, "attacker")))

    def test_credential_is_created_exclusively_without_links_and_written_from_the_environment(self):
        run = step(LANES_DOC, "build", "Write credential")["run"]
        made = run.index('cred_dir="$(/usr/bin/mktemp -d "$cfg/lanes-cred.XXXXXX")"')
        owned = run.index('echo "created=true" >> "$GITHUB_OUTPUT"  # owned from here')
        create = run.index("os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=d)")
        write = run.index("os.write(fd, data)")
        self.assertLess(made, owned)
        self.assertLess(owned, create)
        self.assertLess(create, write)
        self.assertNotIn('> "$cfg/write.token"', run)  # the path is never opened a second time
        self.assertNotIn('> "$cred_dir/write.token"', run)
        self.assertNotIn("chmod", run.replace("os.fchmod", ""))
        self.assertIn('WRITE_TOKEN="$write_token" /usr/bin/python3 -I -S -c', run)
        # refusals still hold: a pre-existing file, a linked file and a linked dir (behaviour rows in rounds 1 and 3)
        h = tempfile.mkdtemp(prefix="cred-pre5-")
        self.addCleanup(shutil.rmtree, h, True)
        os.makedirs(os.path.join(h, ".config", "mythos-bot"), mode=0o700)
        with open(os.path.join(h, ".config", "mythos-bot", "write.token"), "w") as f:
            f.write("old\n")
        open(self.box.out, "w").close()
        r = self.box.run_step(step(LANES_DOC, "build", "Write credential"),
                              dict(self.cred_env(h), MYTHOS_WRITE_TOKEN=self.GOOD))
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertEqual(open(os.path.join(h, ".config", "mythos-bot", "write.token")).read(), "old\n")
        self.assertNotEqual(self.box.outputs().get("created"), "true")

    # ---- FB-4b
    def test_cleanup_still_removes_the_credential_when_bookkeeping_fails_and_goes_red(self):
        st = step(LANES_DOC, "build", "Remove the write credential")
        for label in ("GITHUB_ENV is a dir", "GITHUB_ENV in a missing dir", "GITHUB_ENV empty", "GITHUB_ENV unset"):
            with self.subTest(case=label):
                h = tempfile.mkdtemp(prefix="rm5-")
                self.addCleanup(shutil.rmtree, h, True)
                cfg = os.path.join(h, ".config", "mythos-bot")
                os.makedirs(cfg)
                d = os.path.join(cfg, "lanes-cred.abc123")
                os.makedirs(d, mode=0o700)
                with open(os.path.join(d, "write.token"), "w") as f:
                    f.write("tok\n")
                stt = os.stat(os.path.join(d, "write.token"))  # fix3: the token file's identity
                env = {"HOME": h, "CREATED": "true", "CRED_ID": "%d:%d" % (stt.st_dev, stt.st_ino), "CRED_NAME": "lanes-cred.abc123", "CRED_SUM": "4 75c76cabaf6d2660fc8ca59c054baba2b7884b02eac4d687ef2a6d855ea67146"}
                if label == "GITHUB_ENV is a dir":
                    env["GITHUB_ENV"] = h
                elif label == "GITHUB_ENV in a missing dir":
                    env["GITHUB_ENV"] = os.path.join(h, "nope", "github-env")
                else:
                    env["GITHUB_ENV"] = ""
                if label == "GITHUB_ENV unset":
                    r = self.box.bash("unset GITHUB_ENV\n" + st["run"], env, flags=("-e",))
                else:
                    r = self.box.run_step(st, env)
                self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                self.assertEqual(cred_dirs(h), [], (label, r.stdout, r.stderr))
                self.assertIn("cleanup did not complete", r.stdout)
                # and a failed cleanup stops every later step that needs it
                for name in ("Worker log", "WAKE lines", "pack", "persist", "privlog"):
                    later = step(LANES_DOC, "build", name)
                    ctx = dict(base_ctx(), **{"steps.build.outputs.base": "a" * 40, "steps.marker.outcome": "success",
                                              "steps.pack.outputs.changed": "true", "steps.rmcred.outcome": "failure"})
                    self.assertFalse(step_runs(later, ctx, failed=True), name)
        # bookkeeping fine: green, as before
        h = tempfile.mkdtemp(prefix="rm5-")
        self.addCleanup(shutil.rmtree, h, True)
        r, ge = self.rmcred(h, "")
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(ge, "NOGROK_ENABLE_FILE_TOKEN=\nNOGROK_BOT_CONFIG=\nNOGROK_ENABLE_FILE_TOKEN=\n")

    # ---- FB-5 / Critic S3
    def spied(self, fn):
        rec = os.path.join(self.box.root, "spy.rec")
        install_argv_spies(self.box, rec)
        open(self.box.rec_on, "w").close()
        self.box.tool_calls()
        spy_rows(rec)
        r = fn()
        return r, spy_rows(rec), self.box.tool_calls()

    def assert_clean(self, label, rows, calls, recipients=()):
        self.assertTrue(hand_offs(rows) or not calls, (label, "the xclean hand-off spy never fired"))
        self.assertEqual(argv_hits(rows, calls), [], label)
        # round 5 (Shield Codex 1): no unrelated command and not the python hand-off itself sees a token in its
        # environment (only env and the named recipients)
        seen = [(x["tool"], x["env_hits"]) for x in rows if x["env_hits"] and x["tool"] not in ("env",) + recipients]
        self.assertEqual(seen, [], label)

    def test_no_token_value_in_any_argv_for_the_added_consumers(self):
        tok = {k: SENTINELS[k] for k in ("DATA_TOKEN", "CONTROL")}
        for i, job in enumerate(NEW_LOG_JOBS):
            with self.subTest(consumer=f"privlog/{job}"):
                self.clear_logs()
                key = f"r5-argv-{i}"
                r, rows, calls = self.spied(lambda: self.privlog(job, key, dict(tok, LANES_MODE="pass")))
                self.assertEqual(r.returncode, 0, (job, r.stdout, r.stderr))
                self.assertTrue(self.pushed(key), job)
                self.assert_clean(job, rows, calls)
                self.assertTrue(any(t == "git" and "push" in a for t, a, _ in calls), job)
                # the authorised recipients still get their token, through the environment only
                self.assertIn(SENTINELS["DATA_TOKEN"], [e.get("DATA_TOKEN") for t, a, e in calls if t == "git" and "push" in a])
                self.assertIn(SENTINELS["CONTROL"], [e.get("GH_TOKEN") for t, a, e in calls if t == "gh" and "variables" in a])
        with self.subTest(consumer="build/host"):
            r, rows, calls = self.spied(lambda: self.run_named("build", "host", {"CONTROL": SENTINELS["CONTROL"]}))
            self.assertEqual((r.returncode, self.box.outputs().get("ok")), (0, "true"), (r.stdout, r.stderr))
            self.assert_clean("build/host", rows, calls)
            self.assertEqual([e.get("GH_TOKEN") for t, a, e in calls if t == "gh"], [SENTINELS["CONTROL"]])
        for mode in ("pass", "dry-run"):
            with self.subTest(consumer=f"watch/{mode}"):
                self.script("engine_watch.py", ENV_ARGV_SCRIPT.replace("@ARGV_LOG@", repr(self.argv_log)))
                env = {"MODE": mode, "ENGINE_WATCH_TOKEN": SENTINELS["ENGINE_WATCH_TOKEN"], "CONTROL": SENTINELS["CONTROL"],
                       "LANES_LOG": self.box.log, "GITHUB_REPOSITORY": "Sky-High-Infinite-Techwork/Mythos-Writer"}
                r, rows, calls = self.spied(lambda: self.run_named("watch", "Watch (rows", env))
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assert_clean(f"watch/{mode}", rows, calls)
                child = [a for a in self.argvs() if a[0] == "engine_watch.py"]
                self.assertEqual(len(child), 1, child)
                self.assertFalse([a for a in child[0] if MARK in a], child)
                envf = self.argv_log + ".env"
                seen = [json.loads(l) for l in open(envf).read().splitlines()]
                os.remove(envf)
                self.assertEqual([(x["watch_token"], x["control"]) for x in seen], [(SENTINELS["ENGINE_WATCH_TOKEN"], None)])
                # the XPY hand-off went through the python3 spy, with the watch token neither in its argv nor its environment
                hand = [x for x in hand_offs(rows) if any(a.endswith("engine_watch.py") for a in x["argv"])]
                self.assertEqual(len(hand), 1, rows)
                self.assertEqual(hand[0]["env_hits"], [])
        with self.subTest(consumer="build/Write credential"):
            h = tempfile.mkdtemp(prefix="cred-argv-")
            self.addCleanup(shutil.rmtree, h, True)
            good = SENTINELS["MYTHOS_WRITE_TOKEN"]
            r, rows, calls = self.spied(lambda: self.box.run_step(step(LANES_DOC, "build", "Write credential"),
                                                                  dict(self.cred_env(h), MYTHOS_WRITE_TOKEN=good)))
            self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
            self.assertEqual(argv_hits(rows, calls), [])
            py = [x for x in rows if x["tool"] == "python3"]
            self.assertEqual(len(py), 2, rows)  # fix11: the credential writer and the screen-file writer
            self.assertEqual([x["env_hits"] for x in py], [["WRITE_TOKEN"], ["WRITE_TOKEN"]])  # both by environment
            self.assertEqual([(x["tool"], x["env_hits"]) for x in rows if x["env_hits"] and x["tool"] != "python3"], [])
            self.assertEqual(open(cred_file(h)).read(), good + "\n")

    def test_watch_and_host_steps_never_export_their_tokens_to_mktemp_or_env(self):
        # Critic S3: CONTROL and ENGINE_WATCH_TOKEN stay shell variables in the watch step (dry-run too, where the host
        # check never runs), CONTROL in the build host step.
        for label, fn in (
                ("watch/dry-run", lambda: self.run_named("watch", "Watch (rows", {
                    "MODE": "dry-run", "ENGINE_WATCH_TOKEN": SENTINELS["ENGINE_WATCH_TOKEN"],
                    "CONTROL": SENTINELS["CONTROL"], "LANES_LOG": self.box.log})),
                ("build/host", lambda: self.run_named("build", "host", {"CONTROL": SENTINELS["CONTROL"]}))):
            with self.subTest(step=label):
                self.script("engine_watch.py", "import sys\nsys.exit(0)\n")
                r, rows, _ = self.spied(fn)
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                mk = [x for x in rows if x["tool"] == "mktemp"]
                self.assertTrue(mk, rows)
                self.assertEqual([x["env_hits"] for x in mk], [[]] * len(mk), label)
                self.assertEqual([x for x in hand_offs(rows) if "CONTROL" in x["env_hits"]], [], label)


# xclean, the CLEANTOOLS hand-off, by itself: the exact env -i result, and nothing secret in any argv.
XCLEAN_PROBE = r'''
SECRET=leaked; export SECRET
f() { :; }; export -f f
xclean A=1 LANG=C.UTF-8 TOK="$tok" "$PY" -c 'import json, os; print(json.dumps(dict(os.environ)))'
'''


class Round5XcleanTests(Sandboxed):
    """FB-5: xclean (CLEANTOOLS) gives the command exactly the named pairs, as env -i did (no inherited variable, no
    exported function, no variable bash cannot name), and no pair's value appears in any process argv."""

    def write(self, script):
        b = self.box
        path = os.path.join(b.root, "xclean.sh")
        text = script
        # fix6: one pass, longest path first, so a replacement (under the box, in /tmp) is never rewritten again
        if b.sys_map:
            keys = sorted(b.sys_map, key=len, reverse=True)
            text = re.sub("|".join(re.escape(k) + r"(?![\w.-])" for k in keys), lambda m: b.sys_map[m.group(0)], text)
        text = b.SYS_TOOL.sub(lambda m: os.path.join(b.sys, m.group(1)), text)  # fix6: after sys_map
        with open(path, "w") as f:
            f.write(text)
        return path

    def run_probe(self, extra_env=None):
        b = self.box
        rec = os.path.join(b.root, "spy.rec")
        install_argv_spies(b, rec)
        mk = os.path.join(b.root, "mk")
        os.makedirs(mk)
        path = self.write(CLEAN_BLOCK_NEW + "tok=" + shlex.quote(f"ghs_{MARK}x") + "\n"
                          + XCLEAN_PROBE.replace('"$PY"', shlex.quote(sys.executable)))
        env = {"PATH": "/usr/bin:/bin", "RUNNER_TEMP": mk, "HOME": b.root, "LANG": "C.UTF-8", "GH_TOKEN": "outer-gh",
               "DATA_TOKEN": "outer-data", "a-b": "odd-name", "BASH_FUNC_g%%": "() { :; }"}
        env.update(extra_env or {})
        r = subprocess.run(["/usr/bin/env", "-i"] + [f"{k}={v}" for k, v in env.items()]
                           + ["bash", "--noprofile", "--norc", "-e", path], capture_output=True, text=True, timeout=60)
        return r, spy_rows(rec)

    def test_xclean_passes_exactly_the_pairs_and_no_value_in_argv(self):
        r, rows = self.run_probe()
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        got = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(got, {"A": "1", "LANG": "C.UTF-8", "TOK": f"ghs_{MARK}x"})  # nothing else at all
        self.assertTrue(hand_offs(rows), rows)  # the intermediary ran and was observed
        self.assertEqual(argv_hits(rows), [])
        hand = hand_offs(rows)
        # fix3: the pairs reach the python3 hand-off through fd 3, not its argv and not its environment
        self.assertEqual([x["env_hits"] for x in hand], [[]] * len(hand))

    def probe_script(self, pre):
        return CLEAN_BLOCK_NEW + pre + "xclean A=1 /usr/bin/true && echo RAN || echo REFUSED\n"

    def run_script(self, script, mk):
        path = self.write(script)
        os.makedirs(mk, exist_ok=True)
        return subprocess.run(["/usr/bin/env", "-i", "PATH=/usr/bin:/bin", f"RUNNER_TEMP={mk}", "SECRET=leaked",
                               "bash", "--noprofile", "--norc", path], capture_output=True, text=True, timeout=60)

    def test_xclean_fails_closed_when_the_hand_off_fails(self):
        # fix3: the python3 hand-off failing (here it exits 3 before exec) stops the call; CMD never runs
        b = self.box
        fake = os.path.join(b.root, "fail-python3")
        with open(fake, "w") as f:
            f.write("#!/bin/sh\nexit 3\n")
        os.chmod(fake, 0o755)
        b.sys_map["/usr/bin/python3"] = fake
        try:
            r = self.run_script(self.probe_script(""), os.path.join(b.root, "mk2"))
        finally:
            del b.sys_map["/usr/bin/python3"]
        self.assertIn("REFUSED", r.stdout, (r.stdout, r.stderr))
        self.assertNotIn("RAN", r.stdout)

    def test_xclean_ignores_inherited_names_whatever_an_enumeration_would_report(self):
        # fix3 (Shield round 3): xclean builds the environment from its own pairs only, so an enumeration that fails
        # or comes back cut short cannot leave an inherited variable in CMD's environment
        pre = 'compgen() { return 2; }\n'  # any enumeration fails: xclean must not depend on it
        script = CLEAN_BLOCK_NEW + pre + "xclean A=1 /usr/bin/env && echo RAN || echo REFUSED\n"
        r = self.run_script(script, os.path.join(self.box.root, "mk3"))
        self.assertEqual(r.stdout.split(), ["A=1", "RAN"], (r.stdout, r.stderr))
        self.assertNotIn("SECRET", r.stdout)


class Round5ArgvEveryCleanToolsCopy(R6CleanTools):
    """FB-5 over every CLEANTOOLS copy the R6 fixture runs (persist for all six producers incl. the new build and watch
    Persist steps, every private log, admit, keyless, the XPY host steps): with sentinel tokens, no process argv ever
    carries one; the new build and watch Persist steps also never export one to an unrelated command."""

    for _n in [n for n in dir(R6CleanTools) if n.startswith("test_")]:
        locals()[_n] = None  # only the row below runs here (R6CleanTools runs its own)
    del _n

    def test_sentinel_tokens_never_reach_a_process_argv(self):
        rec = os.path.join(self.box.root, "spy.rec")
        install_argv_spies(self.box, rec)
        self.extra = dict(SENTINELS)
        open(self.box.rec_on, "w").close()
        n = 0
        for label, run in self.runs():
            with self.subTest(step=label):
                n += 1
                self.box.tool_calls()
                spy_rows(rec)
                r = run()
                rows, calls = spy_rows(rec), self.box.tool_calls()
                self.assertEqual(r.returncode, 0, (label, r.stdout, r.stderr))
                self.assertTrue(calls, label)
                if set(label.split("/")) & set(NEW_JOBS):  # a copy one of the new jobs adds
                    self.assertTrue(hand_offs(rows), (label, "the xclean hand-off spy never fired"))
                    self.assertEqual(argv_hits(rows, calls), [], label)
                # fix4 split: the older copies are main's env -i text; their argv exposure is the follow-up sweep PR
                self.assertNotIn(MARK, r.stdout + r.stderr, label)
                if label in ("persist/build", "persist/watch"):  # added consumers: neither of its own tokens exported
                    own = {"DATA_TOKEN", "CONTROL"}  # the step's secrets (the fixture hands every sentinel to every step)
                    self.assertEqual([(x["tool"], x["env_hits"]) for x in rows
                                      if own & set(x["env_hits"]) and x["tool"] != "env" and not is_hand_off(x)], [], label)
                    self.assertTrue([x for x in rows if x["tool"] == "mktemp"], label)
        self.assertEqual(n, 25)


# FB-4: the pinned Engine's own worker launcher (scripts/nogrok_exec.py start(), what every build worker child runs
# under) at ENGINE_SHA, from the local Engine clone, with a sentinel write.token in the host home it runs as. The
# Engine repo is private: public CI has no clone and no token, so there (GITHUB_ACTIONS=true and no clone) the row
# says so and skips; anywhere else a missing clone, a missing commit or a bwrap that cannot run is a failure.
ENGINE_GIT = os.environ.get("MYTHOS_ENGINE_GIT", "/workspace/shared-git/Mythos-Engine.git")
ENGINE_SHA = LANES_DOC["env"]["ENGINE_SHA"]
ISO_DRIVER = r'''import json, os, subprocess, sys
sys.path.insert(0, sys.argv[1])
import nogrok_exec as X
clone, home, tok = sys.argv[2], sys.argv[3], sys.argv[4]
probe = (f'cat "{tok}" 2>&1; ls -la "{home}" "{home}/.config" "{home}/.config/mythos-bot" 2>&1; '
         'find / -path /proc -prune -o -name write.token -print 2>/dev/null; echo "CHILD-RAN uid=$(id -u) home=$HOME"')
res = {"refused": {}}
s = X.start("test", ["/bin/bash", "-c", probe], clone=clone, session="r5-iso", stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT)
try:
    out, _ = s.proc.communicate(timeout=120)
finally:
    s.close()
res["rc"], res["out"] = s.proc.returncode, out.decode(errors="replace")
# a worker clone that is, holds or sits in the host home (where write.token lives) is refused before bwrap runs
for label, bad in (("home", home), ("config", os.path.join(home, ".config")),
                   ("inside-home", os.path.join(home, "work", "_temp", "nogrok-wt", "slot-0"))):
    os.makedirs(bad, exist_ok=True)
    try:
        X.start("test", ["/bin/true"], clone=bad, session="r5-iso").close()
        res["refused"][label] = False
    except X.BoundaryError as e:
        res["refused"][label] = str(e)
print(json.dumps(res))
'''


def _iso_base():
    """A temp dir outside /tmp (bwrap puts an empty tmpfs on /tmp, which would hide the sentinel for another reason)."""
    for d in (os.environ.get("TMPDIR"), "/var/tmp"):
        if d and os.path.isdir(d) and os.access(d, os.W_OK) and not os.path.realpath(d).startswith("/tmp"):
            return tempfile.mkdtemp(prefix="r5-iso-", dir=d)
    return tempfile.mkdtemp(prefix="r5-iso-")


class Round5EngineWorkerIsolation(unittest.TestCase):
    """FB-4 / Critic S2: a worker child started by the pinned Engine's real launcher cannot read write.token."""

    def engine_scripts(self, dest):
        if not os.path.isdir(ENGINE_GIT):
            if os.environ.get("GITHUB_ACTIONS") == "true" and "MYTHOS_ENGINE_GIT" not in os.environ:
                self.skipTest(f"public CI: no private Engine clone ({ENGINE_GIT}); worker isolation is proved by the "
                              "local and sandboxed suite runs, which fail without it")
            self.fail(f"Engine clone {ENGINE_GIT} is missing: worker isolation cannot be proved (set MYTHOS_ENGINE_GIT)")
        import io
        import tarfile
        r = subprocess.run(["git", "-c", "safe.directory=*", "--git-dir", ENGINE_GIT, "archive", "--format=tar",
                            ENGINE_SHA, "scripts"], capture_output=True,
                           env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                                "HOME": dest})
        self.assertEqual(r.returncode, 0, f"cannot read scripts/ at {ENGINE_SHA} from {ENGINE_GIT}: {r.stderr!r}")
        with tarfile.open(fileobj=io.BytesIO(r.stdout)) as t:
            kw = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
            t.extractall(dest, **kw)
        path = os.path.join(dest, "scripts")
        self.assertTrue(os.path.isfile(os.path.join(path, "nogrok_exec.py")), path)
        return path

    def test_the_pinned_engine_worker_launcher_cannot_read_the_write_token_file(self):
        base = _iso_base()
        self.addCleanup(shutil.rmtree, base, True)
        scripts = self.engine_scripts(os.path.join(base, "engine"))
        home, clone, tmpd = (os.path.join(base, n) for n in ("home", "clone", "tmp"))
        for d in (clone, tmpd):
            os.makedirs(d)
        cfg = os.path.join(home, ".config", "mythos-bot")
        os.makedirs(cfg, mode=0o700)
        # the production layout: the token is in this run's lanes-cred.* directory, which gh_auth reads through
        # NOGROK_BOT_CONFIG
        cred = os.path.join(cfg, "lanes-cred.r5iso")
        os.makedirs(cred, mode=0o700)
        tok = os.path.join(cred, "write.token")
        with open(tok, "w") as f:
            f.write("SENTINEL-R5-WRITE-TOKEN\n")
        os.chmod(tok, 0o600)
        env = {"PATH": "/usr/bin:/bin", "HOME": home, "TMPDIR": tmpd, "LANG": "C.UTF-8", "NOGROK_BOT_CONFIG": cred,
                       "NOGROK_ENABLE_FILE_TOKEN": "1"}
        probe = f'cat "{tok}" 2>&1; echo "CONTROL-RAN"'
        plain = subprocess.run(["/bin/bash", "-c", probe], capture_output=True, text=True, env=env, timeout=60)
        self.assertIn("SENTINEL-R5-WRITE-TOKEN", plain.stdout)  # control: the same read works outside the sandbox
        drv = os.path.join(base, "driver.py")
        with open(drv, "w") as f:
            f.write(ISO_DRIVER)
        r = subprocess.run([sys.executable, "-I", drv, scripts, clone, home, tok], capture_output=True, text=True,
                           env=env, timeout=300)
        self.assertEqual(r.returncode, 0, f"the Engine launcher did not run: {r.stdout!r} {r.stderr!r}")
        res = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(res["rc"], 0, f"bwrap could not run the child: {res['out']!r}")
        self.assertIn("CHILD-RAN", res["out"])  # the hostile child really ran inside the sandbox
        self.assertNotIn("SENTINEL-R5-WRITE-TOKEN", res["out"])
        self.assertIn("No such file or directory", res["out"])
        self.assertNotIn("write.token\n", res["out"].replace(f"{tok}: No such file or directory", ""))
        for label, why in res["refused"].items():
            self.assertTrue(why and "refusing to mount" in why, (label, why))
        sys.stderr.write(f"\nR5-ISOLATION: Engine {ENGINE_SHA[:12]} nogrok_exec.start ran a bwrap child "
                         f"({res['out'].strip().splitlines()[-1]}); it could not read write.token\n")


    def test_the_pinned_engine_worker_launcher_cannot_read_the_credential_screen_copy(self):
        # fix11 self-review: the second plaintext copy (the screen file in RUNNER_TEMP) is isolated like write.token
        base = _iso_base()
        self.addCleanup(shutil.rmtree, base, True)
        scripts = self.engine_scripts(os.path.join(base, "engine"))
        home, clone, tmpd = (os.path.join(base, n) for n in ("home", "clone", "tmp"))
        for d in (clone, tmpd):
            os.makedirs(d)
        cfg = os.path.join(home, ".config", "mythos-bot")
        os.makedirs(cfg, mode=0o700)
        cred = os.path.join(cfg, "lanes-cred.r5iso")
        os.makedirs(cred, mode=0o700)
        tok = os.path.join(cred, "write.token")
        with open(tok, "w") as f:
            f.write("SENTINEL-R5-WRITE-TOKEN\n")
        os.chmod(tok, 0o600)
        rt = os.path.join(base, "runner-temp")
        os.makedirs(rt, mode=0o700)
        scr = os.path.join(rt, "lanes-cred-screen.lanes-cred.r5iso")
        with open(scr, "w") as f:
            f.write("SENTINEL-R11-SCREEN-TOKEN")
        os.chmod(scr, 0o600)
        env = {"PATH": "/usr/bin:/bin", "HOME": home, "TMPDIR": tmpd, "LANG": "C.UTF-8", "NOGROK_BOT_CONFIG": cred,
               "NOGROK_ENABLE_FILE_TOKEN": "1", "RUNNER_TEMP": rt}
        probe = f'cat "{tok}" 2>&1; cat "{scr}" 2>&1; echo "CONTROL-RAN"'
        plain = subprocess.run(["/bin/bash", "-c", probe], capture_output=True, text=True, env=env, timeout=60)
        self.assertIn("SENTINEL-R11-SCREEN-TOKEN", plain.stdout)  # control: readable outside the sandbox
        drv = os.path.join(base, "driver.py")
        with open(drv, "w") as f:
            f.write(ISO_DRIVER.replace("""probe = (f'cat "{tok}" 2>&1;""", """probe = (f'cat "{tok}" 2>&1; cat "{os.environ["R11_SCREEN"]}" 2>&1;"""))
        r = subprocess.run([sys.executable, "-I", drv, scripts, clone, home, tok], capture_output=True, text=True,
                           env=dict(env, R11_SCREEN=scr), timeout=300)
        self.assertEqual(r.returncode, 0, f"the Engine launcher did not run: {r.stdout!r} {r.stderr!r}")
        res = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(res["rc"], 0, f"bwrap could not run the child: {res['out']!r}")
        self.assertIn("CHILD-RAN", res["out"])
        self.assertNotIn("SENTINEL-R5-WRITE-TOKEN", res["out"])
        self.assertNotIn("SENTINEL-R11-SCREEN-TOKEN", res["out"])
        self.assertIn(scr + ": ", res["out"])  # the child tried the screen path and was refused


class BuildWorktreeRootTests(FailClosedFixture):
    """The build job's worktree root is /var/tmp/nogrok-wt (outside the runner's HOME), a private 0700 directory.

    The Write credential step creates it when missing and exports NOGROK_WT_ROOT=/var/tmp/nogrok-wt. These rows run
    against this test's own path, which Box points the step at instead of the real /var/tmp/nogrok-wt.
    """

    def setUp(self):
        super().setUp()
        self.WT = self.box.wt_root

    def run_cred(self):
        st = step(LANES_DOC, "build", "Write credential")
        h = tempfile.mkdtemp(prefix="cred-wt-")
        self.addCleanup(shutil.rmtree, h, True)
        gp = os.path.join(self.box.tmp, "github-path")
        open(gp, "a").close()
        ge = os.path.join(h, "github-env")
        open(ge, "w").close()
        r = self.box.run_step(st, {"MYTHOS_WRITE_TOKEN": "ghp_" + "A1b2" * 9, "HOME": h, "RUNNER_TEMP": self.box.tmp,
                                   "GITHUB_PATH": gp, "GITHUB_ENV": ge})
        return r, open(ge).read()

    def test_the_worktree_root_is_outside_home_and_made_private(self):
        run = step(LANES_DOC, "build", "Write credential")["run"]
        self.assertNotIn("NOGROK_WT_ROOT=$RUNNER_TEMP", run)
        self.assertIn("wt_root=/var/tmp/nogrok-wt\n", run)  # the workflow itself names the real path
        r, env = self.run_cred()
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertIn(f"NOGROK_WT_ROOT={self.WT}\n", env)
        self.assertIn("NOGROK_ENABLE_FILE_TOKEN=1\n", env)
        st = os.lstat(self.WT)
        self.assertTrue(stat.S_ISDIR(st.st_mode))
        self.assertEqual(st.st_mode & 0o777, 0o700)
        self.assertEqual(st.st_uid, os.geteuid())

    def test_an_existing_private_worktree_root_is_kept(self):
        os.mkdir(self.WT, 0o700)
        with open(os.path.join(self.WT, "kept"), "w") as f:
            f.write("x")
        r, env = self.run_cred()
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertIn(f"NOGROK_WT_ROOT={self.WT}\n", env)
        self.assertEqual(os.listdir(self.WT), ["kept"])

    def test_a_linked_or_open_worktree_root_stops_the_step(self):
        other = tempfile.mkdtemp(prefix="wt-other-")
        self.addCleanup(shutil.rmtree, other, True)
        os.chmod(other, 0o700)
        cases = {
            "link": lambda: os.symlink(other, self.WT),
            "mode 0755": lambda: (os.mkdir(self.WT, 0o700), os.chmod(self.WT, 0o755)),
            "file": lambda: open(self.WT, "w").close(),
            "file mode 0700": lambda: (open(self.WT, "w").close(), os.chmod(self.WT, 0o700)),
            "dangling link": lambda: os.symlink(other + "/missing", self.WT),
        }
        for label, plant in cases.items():
            with self.subTest(case=label):
                plant()
                try:
                    r, env = self.run_cred()
                    self.assertEqual(r.returncode, 1, (label, r.stdout, r.stderr))
                    self.assertIn("Worktree root", r.stdout)
                    self.assertNotIn("NOGROK_WT_ROOT", env)
                    self.assertNotIn("NOGROK_ENABLE_FILE_TOKEN", env)
                finally:
                    if os.path.islink(self.WT) or os.path.isfile(self.WT):
                        os.unlink(self.WT)
                    elif os.path.isdir(self.WT):
                        shutil.rmtree(self.WT)
        self.assertEqual(os.stat(other).st_mode & 0o777, 0o700)

    def test_no_test_resolves_the_real_worktree_root(self):
        # guard: every box points the step's /var/tmp/nogrok-wt at its own path, the step run here writes only there,
        # and the real path is exactly as it was before
        real = "/var/tmp/nogrok-wt"
        before = os.lstat(real) if os.path.lexists(real) else None
        self.assertEqual(self.box.sys_map.get(real), self.box.wt_root)
        self.assertNotEqual(os.path.realpath(self.box.wt_root), real)
        r, env = self.run_cred()
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertTrue(os.path.isdir(self.box.wt_root))
        self.assertNotIn(real, env)
        # fix6 (Critic): the whole of /var/tmp is mapped to this box, and /tmp and /dev/shm (cleanup search roots) too
        self.assertEqual(self.box.sys_map.get("/var/tmp"), self.box.var_tmp)
        self.assertTrue(os.path.realpath(self.box.var_tmp).startswith(os.path.realpath(self.box.root) + os.sep))
        self.assertEqual(os.path.dirname(self.box.wt_root), self.box.var_tmp)
        for other in ("/tmp", "/dev/shm"):
            self.assertTrue(os.path.realpath(self.box.sys_map[other]).startswith(os.path.realpath(self.box.root) + os.sep), other)
        after = os.lstat(real) if os.path.lexists(real) else None
        self.assertEqual(before is None, after is None)
        if before is not None:
            self.assertEqual((before.st_ino, before.st_mode, before.st_mtime_ns), (after.st_ino, after.st_mode, after.st_mtime_ns))


class BuildWatchRound6Tests(FailClosedFixture):
    """#1969 fix round 6 (Shield Codex, both HIGH). 4: the new jobs' Remove the write credential, persist and private-log
    copies call their tools by absolute path, so a fake tool in RUNNER_TEMP/cli/bin (put on PATH by Write credential)
    never runs. 5: cleanup fails closed unless the credential is verified gone, and searches /tmp and /dev/shm too."""
    GOOD = "ghp_" + "A1b2" * 9

    def cred_env(self, home):
        gp = os.path.join(self.box.tmp, "github-path")
        open(gp, "a").close()
        ge = os.path.join(self.box.tmp, "github-env")
        open(ge, "w").close()
        return {"HOME": home, "RUNNER_TEMP": self.box.tmp, "GITHUB_PATH": gp, "GITHUB_ENV": ge}

    def rmcred(self, home, created, cred_id=None, cred_name=None):
        st = step(LANES_DOC, "build", "Remove the write credential")
        ge = os.path.join(home, "github-env")
        open(ge, "w").close()
        if cred_id is None:  # round 5 (Critic Codex 3): never fabricate an identity; use what the Write credential step recorded
            cred_id = self.box.outputs().get("cred_id", "")
        if cred_name is None:  # fix4: the directory name the Write credential step recorded
            ds = cred_dirs(home)
            cred_name = os.path.basename(ds[0]) if len(ds) == 1 else self.box.outputs().get("cred_name", "")
        r = self.box.run_step(st, {"HOME": home, "GITHUB_ENV": ge, "CREATED": created, "CRED_ID": cred_id, "CRED_NAME": cred_name,
                                   "CRED_SUM": self.box.outputs().get("cred_sum", ""),
                                   "CRED_PARTIAL": self.box.outputs().get("cred_partial", ""), "SCREEN_ID": self.box.outputs().get("screen_id", "")})  # fix11  # fix7: the recorded length and sha256
        return r, open(ge).read()

    def rmcred_with(self, h, out, tool, stub_lines):
        """Run Remove the write credential with the real creation outputs and one fixed tool replaced by a stub."""
        stub = os.path.join(self.box.root, "stub-" + os.path.basename(tool))
        with open(stub, "w") as f:
            f.write('\n'.join(stub_lines + [""]))
        os.chmod(stub, 0o755)
        self.box.sys_map[tool] = stub
        try:
            return self.rmcred(h, out.get("created"), out.get("cred_id"), out.get("cred_name"))
        finally:
            del self.box.sys_map[tool]

    def written_cred(self, prefix):
        st = step(LANES_DOC, 'build', 'Write credential')
        h = tempfile.mkdtemp(prefix=prefix)
        self.addCleanup(shutil.rmtree, h, True)
        open(self.box.out, 'w').close()
        r = self.box.run_step(st, dict(self.cred_env(h), MYTHOS_WRITE_TOKEN=self.GOOD))
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        return h, self.box.outputs()


    HOSTILE = ("cat", "rm", "grep", "sleep", "date", "find", "mktemp", "stat", "id", "sort", "mkdir",
               "python3")  # fix8 (Probe M66): the content pass python must be /usr/bin/python3 too

    def hostile_cli(self):
        cli = os.path.join(self.box.tmp, "cli", "bin")
        os.makedirs(cli, exist_ok=True)
        rec = os.path.join(self.box.root, "hostile-ran")
        for tool in self.HOSTILE:
            p = os.path.join(cli, tool)
            with open(p, "w") as f:
                f.write('#!/bin/bash\necho "' + tool + '" >> "' + rec + '"\nexec /usr/bin/' + tool + ' "$@"\n')
            os.chmod(p, 0o755)
        return cli, rec

    def new_job_steps(self, ids):
        return [(job, st) for job in NEW_JOBS for st in LANES_DOC["jobs"][job]["steps"] if st.get("id") in ids]

    def test_a_hostile_tool_in_the_cli_dir_never_runs_in_cleanup(self):
        cli, rec = self.hostile_cli()
        h, out = self.written_cred("cred-hostile-")
        ge = os.path.join(h, "github-env")
        open(ge, "w").close()
        st = step(LANES_DOC, "build", "Remove the write credential")
        r = self.box.run_step(st, {"HOME": h, "GITHUB_ENV": ge, "CREATED": out.get("created"), "CRED_ID": out.get("cred_id"),
                                   "CRED_NAME": out.get("cred_name"), "CRED_SUM": out.get("cred_sum", ""), "CRED_PARTIAL": out.get("cred_partial", ""), "SCREEN_ID": out.get("screen_id", ""),
                                   "PATH": cli + os.pathsep + self.box.env({})["PATH"]})
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(cred_dirs(h), [])
        self.assertFalse(os.path.exists(rec), open(rec).read() if os.path.exists(rec) else "")

    def test_a_hostile_tool_in_the_cli_dir_never_runs_in_the_worker_log_or_wake_step(self):
        cli, rec = self.hostile_cli()
        path = cli + os.pathsep + self.box.env({})["PATH"]
        os.makedirs(os.path.join(self.box.root, "state", "logs", "watch"), exist_ok=True)
        with open(os.path.join(self.box.root, "state", "logs", "watch", "cron-nogrok-build-1.log"), "w") as f:
            f.write("worker started\n")
        r = self.box.run_step(step(LANES_DOC, "build", "Worker log"), {"PATH": path})
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertIn("worker started", self.box.logs_text())
        with open(os.path.join(self.box.log, "wake.log"), "w") as f:
            f.write("::warning one\n")
        r = self.box.run_step(step(LANES_DOC, "build", "WAKE lines"), {"PATH": path})
        self.assertIn("wake: exit", r.stdout)
        self.assertFalse(os.path.exists(rec), open(rec).read() if os.path.exists(rec) else "")

    def test_the_new_persist_and_private_log_copies_call_their_tools_by_absolute_path(self):
        tools = re.compile(r"(?:^|[;&|({!]|\\$\(|\b(?:then|do|else)|\bexec)\s*(" + "|".join(self.HOSTILE) + r")(?=\s|$)")
        steps = self.new_job_steps(("persist", "privlog"))
        self.assertEqual(len(steps), 5, [(j, s.get("id")) for j, s in steps])
        for job, st in steps:
            inpy = False
            for line in st["run"].split("\n"):
                if inpy:
                    inpy = line.strip() != "EOF"
                    continue
                if "<<'EOF'" in line:
                    inpy = True
                    continue
                if line.strip().startswith("#"):
                    continue
                self.assertIsNone(tools.search(line), (job, st.get("id"), line))

    def byte_copy_out(self, root_key, prefix):
        """A cross-filesystem-style move: a byte copy under the mapped root (new inode), the original unlinked."""
        h, out = self.written_cred(prefix)
        dest_dir = tempfile.mkdtemp(prefix="fix7-root-" + root_key.strip("/").replace("/", "-"), dir=root_key)
        self.addCleanup(shutil.rmtree, dest_dir, True)
        self.box.sys_map[root_key] = dest_dir
        moved = os.path.join(dest_dir, "moved-token")
        src = cred_file(h)
        shutil.copy2(src, moved)
        if prefix == "cred-other-":
            with open(os.path.join(dest_dir, "unrelated.txt"), "wb") as f:
                f.write(bytes(b ^ 0x20 for b in open(src, "rb").read()))
        os.unlink(src)
        st = os.stat(moved)
        self.assertNotEqual("%d:%d" % (st.st_dev, st.st_ino), out["cred_id"], "the copy must have a new identity")
        return h, out, dest_dir, moved

    def test_a_credential_moved_under_tmp_or_dev_shm_is_found_and_removed(self):
        # fix7 (Critic A, Shield B): a byte copy with a new inode, cleaned up with the ORIGINAL recorded identity and hash
        for root_key in ("/tmp", "/dev/shm"):
            with self.subTest(root=root_key):
                h, out, _, moved = self.byte_copy_out(root_key, "cred-moved-")
                self.assertTrue(out.get("cred_sum"))
                r, _ = self.rmcred(h, out.get("created"), out.get("cred_id"), out.get("cred_name"))
                self.assertFalse(os.path.lexists(moved), (root_key, r.stdout, r.stderr))
                self.assertEqual(r.returncode, 0, (root_key, r.stdout, r.stderr))
                self.assertEqual(cred_dirs(h), [])

    def test_an_unrelated_file_of_the_same_size_with_other_bytes_is_left_alone(self):
        h, out, dest_dir, moved = self.byte_copy_out("/tmp", "cred-other-")
        other = os.path.join(dest_dir, "unrelated.txt")  # written before the original was unlinked (see byte_copy_out)
        data = bytes(b ^ 0x20 for b in open(moved, "rb").read())
        self.assertEqual(os.path.getsize(other), os.path.getsize(moved))
        r, _ = self.rmcred(h, out.get("created"), out.get("cred_id"), out.get("cred_name"))
        self.assertFalse(os.path.lexists(moved), (r.stdout, r.stderr))
        self.assertTrue(os.path.exists(other), "an unrelated file of the same size was deleted")
        self.assertEqual(open(other, "rb").read(), data)
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))

    def test_a_content_search_error_turns_cleanup_red(self):
        # the inode pass succeeds; the content pass's find (the one with -size) fails
        h, out = self.written_cred("cred-cfindfail-")
        r, _ = self.rmcred_with(h, out, "/usr/bin/find", [
            '#!/bin/bash', 'for a in "$@"; do [ "$a" = -size ] && exit 1; done', 'exec /usr/bin/find "$@"'])
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertIn("content search did not complete", r.stdout)
        self.assertEqual(cred_dirs(h), [])

    def test_zero_matches_with_the_search_skipped_is_not_success(self):
        # a find stand-in that reports nothing: the recorded path still holds the credential, so the step must end red
        h, out = self.written_cred("cred-nomatch-")
        r, _ = self.rmcred_with(h, out, "/usr/bin/find", ["#!/bin/bash", "exit 0"])
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))

class BuildWatchFix8Tests(FailClosedFixture):
    """#1969 fix round 8 (Probe f279eb0c): behaviour rows for the surviving mutants. Item 1: the scan -> build wiring
    (M68, M53, M69, M70, M71). Item 2: a good Build step records base (M62). Item 3: the CRED_NAME guard on the
    credential directory rm -rf (M72). Soft gaps: the content-pass python exit (M24), the missing CRED_SUM fail-close
    (M26), the still-present re-check after rm (M28); M66 adds python3 to HOSTILE above."""

    GOOD = BuildWatchRound6Tests.GOOD
    cred_env = BuildWatchRound6Tests.cred_env
    rmcred = BuildWatchRound6Tests.rmcred
    rmcred_with = BuildWatchRound6Tests.rmcred_with
    written_cred = BuildWatchRound6Tests.written_cred
    byte_copy_out = BuildWatchRound6Tests.byte_copy_out
    build = BuildWatchRound3Tests.build

    @staticmethod
    def gh_value(expr, ctx):
        """The value of a job output expression `${{ a }}` or `${{ a || b }}`: the first non-empty operand."""
        e = str(expr).strip()
        assert e.startswith("${{") and e.endswith("}}") and "&&" not in e, e
        val = ""
        for part in e[3:-2].split("||"):
            part = part.strip()
            v = part[1:-1] if part.startswith("'") else ctx.get(part, "")
            if v not in ("", False):
                return v
        return val

    def scan_outputs(self, admit_mode, scan_work):
        outs = LANES_DOC["jobs"]["build-scan"]["outputs"]
        ctx = {"needs.admit.outputs.mode": admit_mode}
        if admit_mode == "selftest":
            ctx["steps.st.outputs.work"] = "selftest"  # the scan step is skipped in selftest mode
        else:
            ctx["steps.scan.outputs.work"] = scan_work
        return {"needs.build-scan.outputs." + k: self.gh_value(v, ctx) for k, v in outs.items()}

    def build_job_runs(self, outs):
        c = base_ctx()
        c.update({"needs.admit.outputs.pr": "", "needs.build-scan.result": "success"})
        c.update(outs)
        return job_runs(str(LANES_DOC["jobs"]["build"].get("if") or "true"), c)

    def test_the_build_job_runs_for_build_reap_and_selftest_work_only(self):
        self.assertIn("build-scan", LANES_DOC["jobs"]["build"]["needs"])
        for admit_mode, scan_work, want in (("pass", "build", True), ("pass", "reap", True), ("selftest", "", True),
                                            ("pass", "none", False), ("pass", "", False), ("dry-run", "", False)):
            with self.subTest(mode=admit_mode, work=scan_work):
                outs = self.scan_outputs(admit_mode, scan_work)
                self.assertEqual(self.build_job_runs(outs), want, outs)

    def test_the_build_job_steps_see_the_build_scan_mode(self):
        steps = LANES_DOC["jobs"]["build"]["steps"]
        selftest = step(LANES_DOC, "build", "Selftest")
        build = step(LANES_DOC, "build", "build")
        self.assertIn(selftest, steps)
        for admit_mode, want_selftest, want_build in (("selftest", True, False), ("pass", False, True),
                                                     ("dry-run", False, False)):
            with self.subTest(mode=admit_mode):
                outs = self.scan_outputs(admit_mode, "build")
                self.assertEqual(outs["needs.build-scan.outputs.mode"], admit_mode, outs)
                c = dict(base_ctx(), **outs, **{"needs.tick.outputs.ready": "true", "steps.host.outputs.ok": "true"})
                self.assertEqual(step_runs(selftest, c), want_selftest, outs)
                self.assertEqual(step_runs(build, c), want_build, outs)

    def test_a_good_build_step_records_the_state_base(self):
        head = self.box.git("rev-parse", "HEAD", cwd=os.path.join(self.box.root, "state")).stdout.strip()
        for used in (60, 60 * 60):  # a live build, and the under-30-minutes skip: both record the base first
            with self.subTest(seconds_used=used):
                r, _rows, out, *_ = self.build(used)
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertEqual(out.get("base"), head, (out, r.stdout, r.stderr))

    def test_a_traversal_cred_name_never_removes_outside_the_config_dir(self):
        h, out = self.written_cred("cred-trav-")
        victim = os.path.join(h, "victim")
        os.makedirs(victim)
        with open(os.path.join(victim, "keep"), "w") as f:
            f.write("keep")
        name = out.get("cred_name")
        self.assertRegex(name or "", r"^lanes-cred\.[A-Za-z0-9]+$")
        st = step(LANES_DOC, "build", "Remove the write credential")
        ge = os.path.join(h, "github-env")
        open(ge, "w").close()
        r = self.box.run_step(st, {"HOME": h, "GITHUB_ENV": ge, "CREATED": out.get("created"),
                                   "CRED_ID": out.get("cred_id"), "CRED_NAME": name + "/../../../victim",
                                   "CRED_SUM": out.get("cred_sum", "")})
        self.assertTrue(os.path.exists(os.path.join(victim, "keep")), "a traversal CRED_NAME removed $HOME/victim")
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertIn("::error title=Write credential::", r.stdout)

    def test_a_content_pass_python_failure_turns_cleanup_red(self):
        h, out = self.written_cred("cred-cpyfail-")
        r, _ = self.rmcred_with(h, out, "/usr/bin/python3", [
            '#!/bin/bash', '[ -n "${CRED_SHA:-}" ] && exit 1', 'exec /usr/bin/python3 "$@"'])
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertIn("content search did not complete", r.stdout)
        self.assertEqual(cred_dirs(h), [])

    def test_a_missing_content_record_turns_cleanup_red(self):
        h, out = self.written_cred("cred-nosum-")
        st = step(LANES_DOC, "build", "Remove the write credential")
        ge = os.path.join(h, "github-env")
        open(ge, "w").close()
        r = self.box.run_step(st, {"HOME": h, "GITHUB_ENV": ge, "CREATED": out.get("created"),
                                   "CRED_ID": out.get("cred_id"), "CRED_NAME": out.get("cred_name"), "CRED_SUM": ""})
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertIn("content record is missing", r.stdout)
        self.assertEqual(cred_dirs(h), [])

    def test_a_listed_match_left_behind_by_rm_turns_cleanup_red(self):
        # the stub exists before the original is unlinked, so it cannot reuse the original's inode and be listed itself
        stub = os.path.join(self.box.root, "stub-rm")
        with open(stub, "w") as f:
            f.write("#!/bin/bash\nexit 0\n")
        h, out, _, moved = self.byte_copy_out("/tmp", "cred-rmskip-")
        r, _ = self.rmcred_with(h, out, "/usr/bin/rm", [
            '#!/bin/bash', 'skip=0; for a in "$@"; do case "$a" in */moved-token) skip=1 ;; esac; done',
            '[ "$skip" = 1 ] && exit 0',
            'exec /usr/bin/rm "$@"'])
        self.assertTrue(os.path.exists(moved))
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertIn("still present", r.stdout)


class BuildWatchFix9Tests(FailClosedFixture):
    """#1969 fix round 9 (final gate b07ce3dc, Codex Critic/Shield): credential cleanup re-checks every candidate right
    before removal (regular file, same dev:inode, credential content), fails closed when a written credential's removal
    is not verified, and screens the outgoing logs and state for the credential value (raw or newline-trimmed) before
    any upload. Each row goes red when its fix is reverted."""

    GOOD = BuildWatchRound6Tests.GOOD
    cred_env = BuildWatchRound6Tests.cred_env
    rmcred = BuildWatchRound6Tests.rmcred
    written_cred = BuildWatchRound6Tests.written_cred

    def reuse_inode(self, path, ino, data):
        """Create files at and beside path until one gets inode ino (freed by the unlinked credential)."""
        for k in range(4000):
            p = path if k == 0 else "%s.%d" % (path, k)
            with open(p, "wb") as f:
                f.write(data)
            if os.stat(p).st_ino == ino:
                if p != path:
                    os.rename(p, path)
                return True
        return False

    def test_an_unrelated_file_that_reused_the_inode_before_the_search_survives(self):
        h, out = self.written_cred("cred-reuse9-")
        src = cred_file(h)
        dev, ino = (int(x) for x in out["cred_id"].split(":"))
        os.unlink(src)
        other = os.path.join(h, "notes.txt")
        data = b"keep me, unrelated\n"
        if not self.reuse_inode(other, ino, data):
            self.skipTest("could not reuse the inode on this filesystem")
        self.assertEqual(os.stat(other).st_ino, ino)
        r, _ = self.rmcred(h, "true", out.get("cred_id"), out.get("cred_name"))
        self.assertTrue(os.path.exists(other), "an unrelated file that reused the inode was deleted")
        self.assertEqual(open(other, "rb").read(), data)
        # nothing of the credential was verified removed, so cleanup fails closed
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertIn("the credential removal is not verified", r.stdout)

    def test_a_path_replaced_after_it_was_listed_is_not_removed(self):
        # the credential is moved out; a find stand-in lists the moved copy and, once every inode search has run (the
        # listing is done), swaps an unrelated file in at that path before the removal loop
        h, out = self.written_cred("cred-repl9-")
        moved = os.path.join(h, "moved-token")
        os.rename(cred_file(h), moved)
        log = os.path.join(self.box.root, "find-calls9")
        open(log, "w").close()
        stub = os.path.join(self.box.root, "stub-find9")
        with open(stub, "w") as f:
            f.write("\n".join([
                "#!/bin/bash",
                'ino=""; prev=""; for a in "$@"; do [ "$prev" = -inum ] && ino="$a"; prev="$a"; done',
                'if [ "$ino" = "' + out["cred_id"].split(":")[1] + '" ]; then',
                '  echo call >> "' + log + '"',
                '  if [ "$(wc -l < "' + log + '")" -ge 6 ] && [ -e "' + moved + '" ]; then',
                '    /usr/bin/find "$@"; rc=$?',
                '    rm -f "' + moved + '"; printf "replacement, unrelated\\n" > "' + moved + '"; exit $rc',
                '  fi',
                'fi',
                'exec /usr/bin/find "$@"', ""]))
        os.chmod(stub, 0o755)
        self.box.sys_map["/usr/bin/find"] = stub
        try:
            r, _ = self.rmcred(h, "true", out.get("cred_id"), out.get("cred_name"))
        finally:
            del self.box.sys_map["/usr/bin/find"]
        self.assertTrue(os.path.exists(moved), "a path replaced after listing was removed")
        self.assertEqual(open(moved).read(), "replacement, unrelated\n")
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))

    def test_a_moved_original_changed_after_the_move_with_a_copy_left_turns_cleanup_red(self):
        # self-review: the original is moved (same inode) and changed, and a byte copy is left; the copy is verified
        # and removed, and the changed original still holds the value, so cleanup must end red
        h, out = self.written_cred("cred-chg9-")
        src = cred_file(h)
        copy = os.path.join(h, "copy-token")
        shutil.copy2(src, copy)
        moved = os.path.join(h, "moved-token")
        os.rename(src, moved)
        with open(moved, "a") as f:
            f.write("appended\n")
        r, _ = self.rmcred(h, "true", out.get("cred_id"), out.get("cred_name"))
        self.assertFalse(os.path.exists(copy), (r.stdout, r.stderr))
        self.assertTrue(os.path.exists(moved))
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))

    def test_a_missing_original_with_no_matches_turns_cleanup_red(self):
        h, out = self.written_cred("cred-gone9-")
        os.unlink(cred_file(h))  # moved out of every search root, or lost: nothing to find, nothing verified
        r, _ = self.rmcred(h, "true", out.get("cred_id"), out.get("cred_name"))
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertIn("the credential removal is not verified", r.stdout)

    def screen_case(self, how, where="log"):
        h, out = self.written_cred("cred-emb9-")
        if where == "log":
            base = self.box.log
        else:
            base = os.path.join(self.box.root, "state", "logs")
        os.makedirs(base, exist_ok=True)
        leak = os.path.join(base, "leak-%s-%s.log" % (how, where))
        if how == "embedded":
            data = ("start\nGH_TOKEN=%s\nend\n" % self.GOOD).encode()
        elif how == "binary":  # embedded in a log grep would call binary (NUL and invalid UTF-8 bytes)
            data = b"start\x00\xff GH_TOKEN=" + self.GOOD.encode() + b"\nend\n"
        else:
            data = self.GOOD.encode()  # copied without its trailing newline
        with open(leak, "wb") as f:
            f.write(data)
        r, _ = self.rmcred(h, "true", out.get("cred_id"), out.get("cred_name"))
        self.assertEqual(r.returncode, 1, (how, r.stdout, r.stderr))
        self.assertIn("the credential value is in outgoing logs or state", r.stdout)
        self.assertNotIn(self.GOOD, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.box.tmp, "lanes-cred-screen." + out["cred_name"])),
                         "the screen file is left behind")

    def test_a_credential_embedded_in_a_larger_log_turns_cleanup_red(self):
        self.screen_case("embedded")

    def test_a_credential_copied_without_its_trailing_newline_turns_cleanup_red(self):
        self.screen_case("trimmed")

    def test_a_credential_embedded_in_a_log_grep_sees_as_binary_turns_cleanup_red(self):
        self.screen_case("binary")

    def test_a_credential_embedded_in_state_turns_cleanup_red(self):
        self.screen_case("embedded", "state")


class BuildWatchFix11Tests(FailClosedFixture):
    """#1969 fix round 11 (fix10 gate, Codex Critic/Shield): exactly one valid `work:` line on the scan's stdout; the
    partial-write fallback only after a confirmed partial write; the screen copy created exclusively and verified
    against the recorded digest; the worker-log collector follows no symlink; outgoing file names and the final
    private-log payload are screened."""

    GOOD = BuildWatchRound6Tests.GOOD
    cred_env = BuildWatchRound6Tests.cred_env
    rmcred = BuildWatchRound6Tests.rmcred
    written_cred = BuildWatchRound6Tests.written_cred

    def scan_err(self, stdout, stderr):
        body = ("import sys\nsys.stdout.write(%r)\nsys.stderr.write(%r)\n") % (stdout, stderr)
        self.script("nogrok_engine_build.py", body)
        os.makedirs(self.box.log, exist_ok=True)
        open(self.box.out, "w").close()
        r = self.run_named("build-scan", "scan", {"MODE": "pass", "LANES_LOG": self.box.log})
        return r, self.box.outputs().get("work")

    def test_the_scan_needs_exactly_one_valid_work_line_on_stdout(self):
        for out in ("work: build\nwork: none\n", "work: none\nwork: build\n",
                    "work: build\nwork: reap\n", "work: reap\nwork: build\n"):
            with self.subTest(out=out):
                r, work = self.scan_err(out, "")
                self.assertEqual((r.returncode, work), (1, "none"), (r.stdout, r.stderr))
        # a diagnostic on stderr is never a scan answer
        r, work = self.scan_err("", "work: build\n")
        self.assertEqual((r.returncode, work), (1, "none"), (r.stdout, r.stderr))
        r, work = self.scan_err("work: none\n", "work: build\n")
        self.assertEqual((r.returncode, work), (0, "none"), (r.stdout, r.stderr))
        r, work = self.scan_err("work: build\n", "work: none\nwarning\n")
        self.assertEqual((r.returncode, work), (0, "build"), (r.stdout, r.stderr))

    def test_an_in_place_replacement_at_the_original_path_survives_after_a_full_write(self):
        h, out = self.written_cred("cred-inplace11-")
        self.assertNotEqual(out.get("cred_partial"), "true")
        src = cred_file(h)
        with open(src, "r+b") as f:  # same inode, unrelated content
            f.truncate(0)
            f.write(b"unrelated notes, keep me\n")
        link = os.path.join(h, "notes-link.txt")
        os.link(src, link)
        r, _ = self.rmcred(h, "true", out.get("cred_id"), out.get("cred_name"))
        # the name inside this job's own credential directory goes with that directory; a hard link elsewhere must stay
        self.assertTrue(os.path.exists(link), "a hard link to unrelated content was deleted")
        self.assertEqual(open(link, "rb").read(), b"unrelated notes, keep me\n")
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))  # the credential's removal is not verified

    def screen_path(self, out):
        return os.path.join(self.box.tmp, "lanes-cred-screen." + out["cred_name"])

    def test_both_plaintext_copies_are_private_regular_files(self):
        h, out = self.written_cred("cred-copies11-")
        for p in (cred_file(h), self.screen_path(out)):
            st = os.lstat(p)
            self.assertTrue(stat.S_ISREG(st.st_mode), p)
            self.assertEqual(stat.S_IMODE(st.st_mode), 0o600, p)
            self.assertEqual(st.st_nlink, 1, p)
        self.assertEqual(open(self.screen_path(out)).read(), self.GOOD)

    def test_a_planted_screen_path_is_not_followed_and_fails_closed(self):
        st = step(LANES_DOC, "build", "Write credential")
        h = tempfile.mkdtemp(prefix="cred-plant11-")
        self.addCleanup(shutil.rmtree, h, True)
        open(self.box.out, "w").close()
        target = os.path.join(h, "outside-target")
        open(target, "w").close()
        made = []
        real_mkdtemp = None
        # plant a symlink at every screen path name that could be chosen: mktemp names are unpredictable, so use a
        # mktemp stand-in that returns a fixed directory name under the credential root
        fixed = os.path.join(h, ".config", "mythos-bot", "lanes-cred.FIX11AB")
        mk = os.path.join(self.box.root, "stub-mktemp11")
        with open(mk, "w") as f:
            f.write("\n".join(["#!/bin/bash", 'case "$*" in *lanes-cred.*) mkdir -m 700 -p "' + fixed + '" && echo "' + fixed + '" ;;', '*) exec /usr/bin/mktemp "$@" ;;', "esac", ""]))
        os.chmod(mk, 0o755)
        os.symlink(target, os.path.join(self.box.tmp, "lanes-cred-screen.lanes-cred.FIX11AB"))
        self.box.sys_map["/usr/bin/mktemp"] = mk
        try:
            r = self.box.run_step(st, dict(self.cred_env(h), MYTHOS_WRITE_TOKEN=self.GOOD))
        finally:
            del self.box.sys_map["/usr/bin/mktemp"]
        self.assertNotEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertIn("cannot write the credential screen file", r.stdout + r.stderr)
        self.assertEqual(os.path.getsize(target), 0, "the screen write followed a planted symlink")
        self.assertNotIn(self.GOOD, r.stdout + r.stderr)

    def test_a_tampered_screen_copy_blocks_uploads(self):
        for how in ("other", "empty", "link"):
            with self.subTest(how=how):
                h, out = self.written_cred("cred-tamper11-")
                sp = self.screen_path(out)
                if how == "other":
                    with open(sp, "w") as f:
                        f.write("not the credential")
                elif how == "empty":
                    open(sp, "w").close()
                else:
                    other = os.path.join(h, "other-screen")
                    with open(other, "w") as f:
                        f.write(self.GOOD)
                    os.chmod(other, 0o600)
                    os.unlink(sp)
                    os.symlink(other, sp)
                r, _ = self.rmcred(h, "true", out.get("cred_id"), out.get("cred_name"))
                self.assertEqual(r.returncode, 1, (how, r.stdout, r.stderr))
                self.assertIn("screen file", r.stdout)
                self.assertNotIn(self.GOOD, r.stdout + r.stderr)
                if os.path.lexists(sp):
                    os.unlink(sp)

    def test_a_tampered_credential_copy_is_not_deleted_as_the_credential(self):
        h, out = self.written_cred("cred-tamper2-11-")
        src = cred_file(h)
        with open(src, "r+b") as f:
            f.truncate(0)
            f.write(b"unrelated\n")
        link = os.path.join(h, "tampered-link")
        os.link(src, link)
        r, _ = self.rmcred(h, "true", out.get("cred_id"), out.get("cred_name"))
        self.assertTrue(os.path.exists(link))
        self.assertEqual(open(link).read(), "unrelated\n")
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))

    def worker(self, out=None):
        env = {}
        if out is not None:
            env["CRED_NAME"] = out.get("cred_name", "")
            env["CRED_SUM"] = out.get("cred_sum", "")  # fix13: the recorded digest
        return self.box.run_step(step(LANES_DOC, "build", "Worker log"), env)

    def test_the_worker_log_collector_does_not_follow_a_linked_parent_dir(self):
        outside = os.path.join(self.box.root, "outside11")
        os.makedirs(os.path.join(outside, "watch"), exist_ok=True)
        with open(os.path.join(outside, "watch", "cron-nogrok-build-9.log"), "w") as f:
            f.write("outside secret line\n")
        state = os.path.join(self.box.root, "state")
        os.makedirs(state, exist_ok=True)
        logs = os.path.join(state, "logs")
        if os.path.lexists(logs):
            if os.path.islink(logs):
                os.unlink(logs)
            else:
                shutil.rmtree(logs)
        os.symlink(outside, logs)
        os.makedirs(self.box.log, exist_ok=True)
        r = self.worker()
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertNotIn("outside secret line", self.box.logs_text())
        os.unlink(logs)

    def test_the_worker_log_collector_screens_its_payload(self):
        h, out = self.written_cred("cred-wl11-")
        r2, _ = self.rmcred(h, "true", out.get("cred_id"), out.get("cred_name"))
        self.assertEqual(r2.returncode, 0, (r2.stdout, r2.stderr))
        w = os.path.join(self.box.root, "state", "logs", "watch")
        os.makedirs(w, exist_ok=True)
        with open(os.path.join(w, "cron-nogrok-build-1.log"), "w") as f:
            f.write("worker " + self.GOOD + "\n")
        r = self.worker(out)
        self.assertNotEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertIn("the credential value is in the collected worker log", self.box.logs_text())  # fix13
        self.assertNotIn(self.GOOD, self.box.logs_text())

    def test_a_credential_only_in_an_outgoing_file_name_turns_cleanup_red(self):
        for base in (self.box.log, os.path.join(self.box.root, "state", "logs")):
            with self.subTest(base=base):
                h, out = self.written_cred("cred-name11-")
                os.makedirs(base, exist_ok=True)
                leak = os.path.join(base, "leak-" + self.GOOD + ".log")
                with open(leak, "w") as f:
                    f.write("clean content\n")
                r, _ = self.rmcred(h, "true", out.get("cred_id"), out.get("cred_name"))
                os.unlink(leak)
                self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                self.assertIn("outgoing file name", r.stdout)
                self.assertNotIn(self.GOOD, r.stdout + r.stderr)

    def test_the_private_log_screens_the_final_payload(self):
        st = step(LANES_DOC, "build", "Private log")
        for how in ("name", "content", "missing-screen"):
            with self.subTest(how=how):
                h, out = self.written_cred("cred-pl11-")
                r2, _ = self.rmcred(h, "true", out.get("cred_id"), out.get("cred_name"))
                self.assertEqual(r2.returncode, 0, (r2.stdout, r2.stderr))
                sp = self.screen_path(out)
                self.assertTrue(os.path.exists(sp), "cleanup must keep the screen file for the payload screens")
                os.makedirs(self.box.log, exist_ok=True)
                if how == "name":
                    p = os.path.join(self.box.log, "after-" + self.GOOD + ".log")
                    open(p, "w").close()
                elif how == "content":
                    p = os.path.join(self.box.log, "after.log")
                    with open(p, "w") as f:
                        f.write(self.GOOD + "\n")
                else:
                    p = os.path.join(self.box.log, "after.log")
                    open(p, "w").close()
                    os.unlink(sp)
                r = self.box.run_step(st, {"CRED_NAME": out["cred_name"], "CRED_SUM": out.get("cred_sum", ""), "LANES_MODE": "dry-run"})
                os.unlink(p)
                self.assertEqual(r.returncode, 1, (how, r.stdout, r.stderr))
                self.assertIn("nothing pushed", r.stdout)
                if how in ("name", "content"):  # fix13: the payload screen itself, not the digest guard
                    self.assertIn("the credential value is in the private log payload", r.stdout)
                self.assertNotIn(self.GOOD, r.stdout + r.stderr)
                self.assertFalse(os.path.lexists(sp), "the screen file is left behind")


    def find_fails_after_listing(self, marker):
        """A /usr/bin/find stand-in: the real find runs, then, for the name listing (-printf) under a path containing
        marker, it exits 1 as an unreadable entry would (works as root too)."""
        stub = os.path.join(self.box.root, "stub-find11")
        with open(stub, "w") as f:
            f.write("\n".join(["#!/bin/bash", '/usr/bin/find "$@"; rc=$?',
                                 'case " $* " in *" -printf "*) case " $1 " in *"' + marker + '"*) exit 1 ;; esac ;; esac',
                                 'exit $rc', ""]))
        os.chmod(stub, 0o755)
        return stub

    def test_a_failed_listing_never_hides_a_file_name_hit_in_cleanup(self):
        # self-review: a find that lists the names and then fails must not read as "no match" under pipefail
        h, out = self.written_cred("cred-listfail11-")
        base = os.path.join(self.box.root, "state")
        leak = os.path.join(base, "logs", "leak-" + self.GOOD + ".log")
        os.makedirs(os.path.dirname(leak), exist_ok=True)
        with open(leak, "w") as f:
            f.write("clean content\n")
        stub = self.find_fails_after_listing("/state")
        self.box.sys_map["/usr/bin/find"] = stub
        try:
            r, _ = self.rmcred(h, "true", out.get("cred_id"), out.get("cred_name"))
        finally:
            del self.box.sys_map["/usr/bin/find"]
        os.unlink(leak)
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertIn("outgoing file name", r.stdout)
        self.assertNotIn(self.GOOD, r.stdout + r.stderr)

    def test_a_failed_listing_never_hides_a_hit_in_the_private_log_payload(self):
        st = step(LANES_DOC, "build", "Private log")
        for how in ("name", "content"):
            with self.subTest(how=how):
                h, out = self.written_cred("cred-plfail11-")
                r2, _ = self.rmcred(h, "true", out.get("cred_id"), out.get("cred_name"))
                self.assertEqual(r2.returncode, 0, (r2.stdout, r2.stderr))
                os.makedirs(self.box.log, exist_ok=True)
                if how == "name":
                    p = os.path.join(self.box.log, "after-" + self.GOOD + ".log")
                    open(p, "w").close()
                else:
                    p = os.path.join(self.box.log, "after.log")
                    with open(p, "w") as f:
                        f.write(self.GOOD + "\n")
                stub = self.find_fails_after_listing(os.path.basename(self.box.log))
                self.box.sys_map["/usr/bin/find"] = stub
                try:
                    r = self.box.run_step(st, {"CRED_NAME": out["cred_name"], "CRED_SUM": out.get("cred_sum", ""), "LANES_MODE": "dry-run"})
                finally:
                    del self.box.sys_map["/usr/bin/find"]
                os.unlink(p)
                self.assertEqual(r.returncode, 1, (how, r.stdout, r.stderr))
                self.assertIn("nothing pushed", r.stdout)
                if how in ("name", "content"):  # fix13: the payload screen itself, not the digest guard
                    self.assertIn("the credential value is in the private log payload", r.stdout)
                self.assertNotIn(self.GOOD, r.stdout + r.stderr)


class BuildWatchFix12Tests(FailClosedFixture):
    """#1969 fix round 12: the build Private log unexports DATA_TOKEN before its screen block; cleanup refuses and
    removes every link of a hard-linked screen file; Worker log and Private log re-check the screen file's identity
    and recorded digest at use."""

    GOOD = BuildWatchRound6Tests.GOOD
    cred_env = BuildWatchRound6Tests.cred_env
    rmcred = BuildWatchRound6Tests.rmcred
    written_cred = BuildWatchRound6Tests.written_cred
    screen_path = BuildWatchFix11Tests.screen_path
    worker = BuildWatchFix11Tests.worker

    def cleaned(self, prefix):
        h, out = self.written_cred(prefix)
        r2, _ = self.rmcred(h, "true", out.get("cred_id"), out.get("cred_name"))
        self.assertEqual(r2.returncode, 0, (r2.stdout, r2.stderr))
        return h, out

    def spy(self, path):
        spydir = os.path.join(self.box.root, "spies12")
        os.makedirs(spydir, exist_ok=True)
        dest = os.path.join(spydir, path.strip("/").replace("/", "_"))
        with open(dest, "w") as f:
            f.write(ARGV_SPY.replace("@PY@", sys.executable).replace("@REC@", repr(self.rec)).replace("@TOOL@", repr(path))
                    .replace("@MARK@", repr(MARK)).replace("@REAL@", repr(path)))
        os.chmod(dest, 0o755)
        self.box.sys_map[path] = dest

    def test_the_build_private_log_screen_runs_no_tool_with_data_token_exported(self):
        h, out = self.cleaned("cred-spy12-")
        os.makedirs(self.box.log, exist_ok=True)
        with open(os.path.join(self.box.log, "a.log"), "w") as f:
            f.write("clean\n")
        self.rec = os.path.join(self.box.root, "spy12.rec")
        for p in ("/usr/bin/find", "/usr/bin/grep", "/bin/cat"):
            self.spy(p)
        r = self.box.run_step(step(LANES_DOC, "build", "Private log"),
                              {"CRED_NAME": out["cred_name"], "CRED_SUM": out.get("cred_sum", ""), "LANES_MODE": "dry-run",
                               "DATA_TOKEN": SENTINELS["DATA_TOKEN"], "CONTROL": SENTINELS["CONTROL"]})
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        rows = spy_rows(self.rec)
        tools = {x["tool"] for x in rows}
        self.assertTrue({"/usr/bin/find", "/usr/bin/grep"} <= tools, rows)
        self.assertEqual([(x["tool"], x["env_hits"]) for x in rows if x["env_hits"]], [])

    def test_a_hard_linked_screen_file_leaves_no_plaintext_copy(self):
        h, out = self.written_cred("cred-hl12-")
        sp = self.screen_path(out)
        link = os.path.join(self.box.tmp, "screen-hardlink12")
        os.link(sp, link)
        r, _ = self.rmcred(h, "true", out.get("cred_id"), out.get("cred_name"))
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        # fix13: no extra-link deletion; the step fails closed and deletes nothing unrelated

    def replace_screen(self, out, how):
        sp = self.screen_path(out)
        if how == "content":
            with open(sp, "w") as f:
                f.write("not the credential")
        else:  # same content, new inode, plus a hard link
            os.unlink(sp)
            with open(sp, "w") as f:
                f.write(self.GOOD)
            os.chmod(sp, 0o600)
            os.link(sp, sp + ".hl")

    def test_a_replaced_screen_file_after_cleanup_stops_the_worker_log(self):
        for how in ("content", "hardlink"):
            with self.subTest(how=how):
                h, out = self.cleaned("cred-wlrep12-")
                self.replace_screen(out, how)
                w = os.path.join(self.box.root, "state", "logs", "watch")
                os.makedirs(w, exist_ok=True)
                with open(os.path.join(w, "cron-nogrok-build-1.log"), "w") as f:
                    f.write("worker started\n")
                r = self.box.run_step(step(LANES_DOC, "build", "Worker log"),
                                      {"CRED_NAME": out["cred_name"], "CRED_SUM": out.get("cred_sum", "")})
                self.assertNotEqual(r.returncode, 0, (how, r.stdout, r.stderr))
                self.assertNotIn("worker started", self.box.logs_text())

    def test_a_replaced_screen_file_after_cleanup_stops_the_private_log(self):
        for how in ("content", "hardlink"):
            with self.subTest(how=how):
                h, out = self.cleaned("cred-plrep12-")
                self.replace_screen(out, how)
                os.makedirs(self.box.log, exist_ok=True)
                r = self.box.run_step(step(LANES_DOC, "build", "Private log"),
                                      {"CRED_NAME": out["cred_name"], "CRED_SUM": out.get("cred_sum", ""), "LANES_MODE": "dry-run"})
                self.assertEqual(r.returncode, 1, (how, r.stdout, r.stderr))
                self.assertIn("does not match the recorded credential", r.stdout)
                pass  # fix13: no extra-link deletion; red is asserted above

class BuildWatchFix10Tests(unittest.TestCase):
    """#1969 fix round 10 (Shield HIGH, fix9 gate): Write credential no longer puts $RUNNER_TEMP/cli/bin on PATH through
    GITHUB_PATH, so no later step (cleanup, persist, private log) can run a planted tool or interpreter from it. Only
    Selftest and Build add cli/bin to their own PATH, after /usr/bin:/bin as before."""

    CLI = 'export PATH="$PATH:${RUNNER_TEMP:?}/cli/bin"'

    def code_lines(self, run):
        return [l.strip() for l in logical_lines(run) if l.strip() and not l.strip().startswith("#")]

    def test_no_build_or_watch_step_writes_github_path(self):
        for job in ("build", "watch"):
            for st in LANES_DOC["jobs"][job]["steps"]:
                run = "\n".join(self.code_lines(str(st.get("run") or "")))  # comments may name GITHUB_PATH
                with self.subTest(job=job, step=st.get("name")):
                    self.assertNotIn("GITHUB_PATH", run)
                    self.assertNotIn("GITHUB_PATH", str(st.get("env") or ""))

    def test_cli_bin_is_added_only_inside_selftest_and_build(self):
        want = {("build", "Selftest"), ("build", "Build")}
        got = set()
        for job in ("build", "watch"):
            for st in LANES_DOC["jobs"][job]["steps"]:
                lines = self.code_lines(str(st.get("run") or ""))
                hits = [l for l in lines if "cli/bin" in l]
                if not hits:
                    continue
                name = str(st.get("name") or "")
                key = "Selftest" if name.startswith("Selftest") else "Build" if name.startswith("Build (") else name
                got.add((job, key))
                self.assertEqual(hits, [self.CLI], (job, name))
                # after PATHPIN, so cli/bin stays behind /usr/bin:/bin, as when GITHUB_PATH had put it on PATH
                run = st["run"]
                self.assertLess(run.index("# PATHPIN-END"), run.index(self.CLI), (job, name))
        self.assertEqual(got, want)




class BuildWatchFix13Tests(FailClosedFixture):
    """#1969 fix round 13: the hard-link sweeps are gone (nothing unrelated is deleted); Worker log and Private log
    payload tests carry the recorded digest; a renamed screen copy is found by inode or by its own content."""

    GOOD = BuildWatchRound6Tests.GOOD
    cred_env = BuildWatchRound6Tests.cred_env
    rmcred = BuildWatchRound6Tests.rmcred
    written_cred = BuildWatchRound6Tests.written_cred
    screen_path = BuildWatchFix11Tests.screen_path
    cleaned = BuildWatchFix12Tests.cleaned

    def unrelated_link(self, out, where):
        victim = os.path.join(where, "unrelated13.txt")
        with open(victim, "w") as f:
            f.write("unrelated, keep me\n")
        link = os.path.join(where, "unrelated13-link.txt")
        os.link(victim, link)
        sp = self.screen_path(out)
        os.unlink(sp)
        os.link(victim, sp)  # the screen path is now a hard link to the unrelated file
        return victim, link

    def test_cleanup_never_deletes_an_unrelated_file_hard_linked_at_the_screen_path(self):
        h, out = self.written_cred("cred-unrel13-")
        victim, link = self.unrelated_link(out, h)
        r, _ = self.rmcred(h, "true", out.get("cred_id"), out.get("cred_name"))
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        for p in (victim, link):
            self.assertTrue(os.path.exists(p), "an unrelated file's hard link was deleted")
            self.assertEqual(open(p).read(), "unrelated, keep me\n")

    def test_private_log_never_deletes_an_unrelated_file_hard_linked_at_the_screen_path(self):
        h, out = self.cleaned("cred-unrel2-13-")
        victim, link = self.unrelated_link(out, h)
        os.makedirs(self.box.log, exist_ok=True)
        r = self.box.run_step(step(LANES_DOC, "build", "Private log"),
                              {"CRED_NAME": out["cred_name"], "CRED_SUM": out.get("cred_sum", ""), "LANES_MODE": "dry-run"})
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        self.assertIn("nothing pushed", r.stdout)
        for p in (victim, link):
            self.assertTrue(os.path.exists(p), "an unrelated file's hard link was deleted")
            self.assertEqual(open(p).read(), "unrelated, keep me\n")

    def test_a_renamed_screen_copy_is_removed_by_cleanup(self):
        h, out = self.written_cred("cred-ren13-")
        sp = self.screen_path(out)
        moved = os.path.join(self.box.tmp, "renamed-screen13")
        os.rename(sp, moved)
        r, _ = self.rmcred(h, "true", out.get("cred_id"), out.get("cred_name"))
        self.assertFalse(os.path.lexists(moved) and self.GOOD in open(moved, errors="replace").read(),
                         "a renamed plaintext screen copy survived")
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))

    def test_worker_log_and_private_log_pass_a_clean_payload(self):
        h, out = self.cleaned("cred-clean13-")
        w = os.path.join(self.box.root, "state", "logs", "watch")
        os.makedirs(w, exist_ok=True)
        with open(os.path.join(w, "cron-nogrok-build-1.log"), "w") as f:
            f.write("worker started\n")
        r = self.box.run_step(step(LANES_DOC, "build", "Worker log"),
                              {"CRED_NAME": out["cred_name"], "CRED_SUM": out.get("cred_sum", "")})
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertIn("worker started", self.box.logs_text())
        os.makedirs(self.box.log, exist_ok=True)
        r = self.box.run_step(step(LANES_DOC, "build", "Private log"),
                              {"CRED_NAME": out["cred_name"], "CRED_SUM": out.get("cred_sum", ""), "LANES_MODE": "dry-run"})
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertNotIn("screen", r.stdout)

if __name__ == "__main__":
    unittest.main()
