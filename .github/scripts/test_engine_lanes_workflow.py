"""Guards for mythos-engine-lanes.yml and mythos-engine-keyless.yml (static checks + behaviour tests).

Run: python3 .github/scripts/test_engine_lanes_workflow.py   (CI: ci.yml lint job)
PyYAML is required: without it this file fails (exit 2), it never skips.
Behaviour tests run the workflows' own step scripts under bash with a stub `gh`, fake engine scripts and local git
remotes (a `git` on PATH that adds url.insteadOf on the command line for every git call except a get-url query, so
the workflows' own rewrite checks still see clean config), so nothing here reaches the network or needs a token.
R6: the workflows run git and gh as /usr/bin/git and /usr/bin/gh in a scrubbed env (CLEANTOOLS; #1966 audit A9: names
only, never a value in argv). Box.bash points those two fixed paths at the box's own shims (sys/git: the local-remote
map; sys/gh: the stub, which reads its fixture from a file because the scrub drops every FAKE_* variable). Nothing
else in a step's text is rewritten (the A9 argv rows also map /usr/bin/env, to a recorder that execs the real one).
"""
from __future__ import annotations

import ast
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
STATE_JOBS = ("tick", "gate", "plan", "fix")  # jobs that pack and persist engine-state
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
    st = url.split("status=")[1].split("&")[0] if "status=" in url else ""
    if f"FAKE_GH_RUNS_{st}" in os.environ:  # a run listed under this one status only
        out(f"FAKE_GH_RUNS_{st}")
    elif "status=in_progress" in url:
        out("FAKE_GH_RUNS")
    else:
        out("FAKE_GH_NONE")
elif "/jobs" in url:
    if "FAKE_GH_JOBS_JSON" in os.environ:  # Shield FB-33: the step's own --jq on a raw jobs page, as gh --jq would
        jq_on(os.environ["FAKE_GH_JOBS_JSON"])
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
    PROC_ENVIRON = None  # Shield FB-31: a path standing in for the launchers' /proc/$$/environ (unreadable on demand)
    PROC_ENVIRON_LEAD = ""

    def bash(self, script, extra=None, cwd=None, flags=("-e",)):
        self.assert_no_expr(script)
        path = os.path.join(self.root, "step.sh")
        text = self.SYS_TOOL.sub(lambda m: os.path.join(self.sys, m.group(1)), script)
        if self.PROC_ENVIRON is not None:  # PROC_ENVIRON_LEAD: only the reads right after this text (one launcher)
            lead = self.PROC_ENVIRON_LEAD
            text = text.replace(lead + '"/proc/$$/environ"', lead + '"%s"' % self.PROC_ENVIRON)
        with open(path, "w") as f:
            f.write(text)
        env = self.env(extra or {})
        with open(self.fake_env, "w") as f:
            fix = {k: v for k, v in env.items() if k.startswith("FAKE_")}
            if "PYTHONPATH" in env:
                fix["FAKE_PYTHONPATH"] = env["PYTHONPATH"]
            json.dump(fix, f)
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

    # An admitted run: admit's mode output and the tick's (the gate takes it), wherever a step takes them, are pass
    # unless a row sets them. A row passes None to leave a variable unset (a lost output).
    EXPR_STANDINS = {"${{ needs.admit.outputs.mode }}": "pass", "${{ needs.tick.outputs.mode }}": "pass"}
    # Shield FB-14: a step's scope, unless a row sets it (None = a lost output), is the one admit writes for the PR the
    # row gives that step: pr for a PR, repo for none. HandOffChain's scope rows set it themselves.
    SCOPE_REFS = ("${{ needs.admit.outputs.scope }}", "${{ steps.mode.outputs.scope }}", "${{ needs.tick.outputs.scope }}")

    def run_step(self, st, extra=None, job_env=None):
        env = dict(job_env or {})
        env.update({k: str(v) for k, v in (st.get("env") or {}).items() if "${{" not in str(v)})
        env.update({k: self.EXPR_STANDINS[v] for k, v in (st.get("env") or {}).items() if v in self.EXPR_STANDINS})
        for k, v in (st.get("env") or {}).items():
            if v in self.SCOPE_REFS and k not in (extra or {}):
                env[k] = "pr" if (extra or {}).get("IN_PR" if k == "IN_SCOPE" else "PR") else "repo"
        env.update(extra or {})
        # #1966 audit A6: SCOPEPIN compares the step's PR and scope with admit's own (ADMIT_PR, ADMIT_SCOPE). Unless a row
        # sets them, admit's are the row's own: the row models a hand-off that kept both. AuditChain's rows set them.
        for k, src in (("ADMIT_PR", "PR"), ("ADMIT_SCOPE", "SCOPE")):
            if k in (st.get("env") or {}) and k not in (extra or {}):
                env[k] = env.get(src)
        env = {k: v for k, v in env.items() if v is not None}
        cwd = os.path.join(self.root, st["working-directory"]) if st.get("working-directory") else self.root
        flags = ("-eo", "pipefail") if st.get("shell") == "bash" else ("-e",)
        return self.bash(st["run"], env, cwd=cwd, flags=flags)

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
        self.assertNotIn("=~", st["run"])  # admit's exact mode allowlist is re-checked here, nothing else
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
        self.assertEqual(seen, {"tick", "gate", "plan", "publish", "act", "fix"})

    def test_data_repo_defaults_to_ops_and_never_falls_back_to_engine(self):
        for doc in (LANES_DOC, KEYLESS_DOC):
            self.assertEqual(doc["env"]["DATA_REPO"], DATA_EXPR)
        self.assertEqual(LANES_DOC["env"]["MYTHOS_DATA_REPO"], DATA_EXPR)
        notes_jobs = {n for n, st, w in self.checkouts(LANES_DOC) if w.get("path") == "notes"}
        self.assertEqual(notes_jobs, {"gate", "plan", "fix"})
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
        self.assertEqual(seen, {"tick", "gate", "plan", "publish", "act", "fix"})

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
            st = step(LANES_DOC, job, key)
            script = st["run"].replace("/usr/bin/python3", sys.executable)
            env = {k: box.EXPR_STANDINS[v] for k, v in (st.get("env") or {}).items() if v in box.EXPR_STANDINS}
            r = box.bash(script, env, flags=("-eo", "pipefail"))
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
            self.assertIn('grep -x "$stage" >/dev/null', run)  # #1966 audit A10: one loop, each rc checked
        self.assertIn("for stage in gate plan fix; do", run)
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
        self.assertEqual(len(names), 4)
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
        texts = {between(step(LANES_DOC, j, "persist")["run"], "# PERSIST-BEGIN", "# PERSIST-END") for j in STATE_JOBS}
        self.assertEqual(len(texts), 1)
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

    def test_mode_must_be_exactly_an_admitted_mode(self):
        # Critic H2 / Shield FB-10 (W_admit_mode_prefix): everything else here is valid, so a prefix, suffix, case or
        # whitespace match would admit. Refused before the data token is used; an empty input is the documented
        # dry-run default (the dispatch form's default too).
        bad = ("pass-x", "passx", "pass*", "dry-run2", "dry-runx", "selftest.", "selftest-old", "PASS", "Pass",
               "DRY-RUN", "pass ", " pass", "pass\n", "selftest\n", "off", "keyless", "pass|dry-run", "*")
        for mode in bad:
            with self.subTest(mode=mode):
                open(self.box.ghlog, "w").close()
                r, out = self.admit({"MYTHOS_LANES_HOST": "writer"}, EVENT="workflow_dispatch", MODE=mode)
                self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                self.assertEqual(r.stderr, "reject: mode\n")
                self.assertEqual(out, {})
                self.assertNotIn(f"repos/{OPS}", open(self.box.ghlog).read())
        for mode, want in (("pass", "pass"), ("dry-run", "dry-run"), ("selftest", "selftest"), ("", "dry-run")):
            with self.subTest(mode=mode):
                r, out = self.admit({"MYTHOS_LANES_HOST": "writer"}, EVENT="workflow_dispatch", MODE=mode)
                self.assertEqual((r.returncode, out.get("enabled"), out.get("mode")), (0, "true", want), r.stderr)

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

    def test_repo_and_ref_must_match_exactly_not_by_prefix(self):
        # Shield FB-2 (W_repo_prefix / W_ref_prefix): a name that only starts with the Writer repo or main is refused
        # before any token is used; everything else here is valid, so a prefix match would admit.
        for kw, why in (({"REPO": WRITER + "-extra"}, "reject: repository"), ({"REPO": WRITER + "2"}, "reject: repository"),
                        ({"REF": "refs/heads/main-extra"}, "reject: ref is not main"),
                        ({"REF": "refs/heads/main/x"}, "reject: ref is not main")):
            with self.subTest(**kw):
                open(self.box.ghlog, "w").close()
                r, out = self.admit(self.LIVE, **kw)
                self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                self.assertIn(why, r.stderr)
                self.assertNotIn("enabled", out)
                self.assertEqual(open(self.box.ghlog).read(), "")  # no gh call (and no token) before the refusal
        r, out = self.admit(self.LIVE)  # the exact values admit
        self.assertEqual((r.returncode, out.get("enabled")), (0, "true"))

    def test_lanes_host_must_be_exactly_writer(self):
        # Shield FB-3 (W_host_prefix): plain values that only start with writer (or differ in case) are a green no-op
        # that never reaches the data-repo check; exactly writer admits and reads the data repo.
        for host in ("writer-old", "writer2", "writer.", "Writer", "WRITER"):
            with self.subTest(host=host):
                open(self.box.ghlog, "w").close()
                r, out = self.admit(dict(self.LIVE, MYTHOS_LANES_HOST=host))
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertNotIn("enabled", out)
                self.assertIn(f"MYTHOS_LANES_HOST is {host}, not writer", r.stdout)
                self.assertNotIn(f"repos/{OPS}", open(self.box.ghlog).read())
        open(self.box.ghlog, "w").close()
        r, out = self.admit(self.LIVE)
        self.assertEqual((r.returncode, out.get("enabled")), (0, "true"))
        self.assertIn(f"api repos/{OPS} --jq", open(self.box.ghlog).read())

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
        sctx = {"steps.mode.outputs.mode": mode, "steps.mode.outputs.scope": "repo"}  # a repo-wide tick (FB-14)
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
               "github.ref": "refs/heads/main", "needs.tick.result": "success" if tick_ok else "failure",
               # admit's mode: the tick's, except off (only a pass is turned off, on a host that is not actions)
               "needs.admit.outputs.mode": outs.get("mode") if outs.get("mode") in ("dry-run", "selftest") else "pass",
               "needs.admit.outputs.scope": "repo", "needs.admit.outputs.pr": ""}  # A6: a repo-wide tick, as admitted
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
        # HARD-I: the header's claim. fix's own `if:` needs a green tick (Shield FB-21); on top of that, the busy step is
        # skipped after an earlier failure (fix_busy stays empty), so fix stays closed even without that term. A status
        # function on the busy step would run it anyway and write all false: this row keeps that second guard honest.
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

    def test_a_tick_that_fails_after_the_busy_step_keeps_fix_closed_too(self):
        # Shield FB-21 (this was Probe S20's intended opposite until #1966's final round): fix's `if:` needs a green tick,
        # like gate and plan. A tick that wrote fix=true and fix_busy=false and then failed (WAKE, pack or its own
        # persist) starts no fix round: a write-token job never runs on outputs a failed tick left behind. A long gate
        # still never blocks a fix (the gate is its own job).
        self.assertIn("needs.tick.result == 'success'", cond(LANES_DOC["jobs"]["fix"]))
        outs, ok = self.tick_outputs("pass", FAKE_GH_RUNS="", FAKE_GH_JOBS="")
        self.assertTrue(ok)
        self.assertTrue(self.runs("fix", outs, tick_ok=True))  # not vacuous: the same outputs open fix on a green tick
        self.assertFalse(self.runs("fix", outs, tick_ok=False))  # the tick went red after the check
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
           "needs.admit.outputs.fix": "on", "needs.admit.outputs.mode": "pass", "needs.tick.result": "success", "needs.gate.result": "success",
           "needs.publish.result": "success", "needs.gate.outputs.changed": "true", "needs.gate.outputs.pushed": "true",
           "steps.mode.outputs.mode": "pass", "steps.ready.outputs.ok": "true",
           "needs.tick.outputs.scope": "repo", "steps.mode.outputs.scope": "repo",  # FB-14: a repo-wide run
           "needs.admit.outputs.scope": "repo", "needs.admit.outputs.pr": ""}  # A6: admit's own, re-checked downstream
    for k in ("mode", "ready", "act", "plan", "fix", "work"):
        ctx[f"needs.tick.outputs.{k}"] = "pass" if k == "mode" else "true"
    for k in ("gate_busy", "plan_busy", "fix_busy"):
        ctx[f"needs.tick.outputs.{k}"] = "false"
    return ctx


def simulate(job, fail_at=None, cancel_after=None, fail_key=None):
    """Walk one job's steps with GitHub's rules. Every step that runs succeeds and (worst case) sets each of its
    outputs to 'true'. fail_at: a substring of the step's script; that step fails and later steps see failed.
    fail_key: the same for the step whose id (or name) is fail_key (a `uses:` step has no script).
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
        bad = (fail_at is not None and fail_at in run) or (fail_key is not None and key == fail_key)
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
                "needs.admit.outputs.scope": "repo", "needs.admit.outputs.pr": "",  # #1966 audit A6
                "needs.admit.outputs.mode": "pass", "needs.tick.result": "success", "needs.tick.outputs.mode": "pass", "needs.tick.outputs.ready": "true",
                "needs.tick.outputs.work": "true", "needs.tick.outputs.plan": "true", "needs.tick.outputs.fix": "true",
                "needs.tick.outputs.act": "true", "needs.tick.outputs.pr": "", "needs.tick.outputs.scope": "repo",
                "needs.tick.outputs.gate_busy": "false",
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
                "fix": {"contents": "read"}, "chain": {"actions": "write"}}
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
                    self.assertIn('if ! day="$(TZ=America/Denver date +%F)" || [[ ! "$day" =~ ', st["run"], name)
        self.assertEqual(n, 7)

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

    def test_every_allowlisted_title_is_fixed_text_and_the_same_in_all_seven_steps(self):
        texts = {between(st["run"], "# PRIVLOG-BEGIN", "# PRIVLOG-END")
                 for doc in (LANES_DOC, KEYLESS_DOC) for _, _, st in all_steps(doc) if st.get("id") == "privlog"}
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
        r, out = self.check("tick", "scan", {"FAKE_LINES": f"{REC_TIME} nogrok_final_gate: PR #12 @ abcdef12: candidate|"
                                                           f"{REC_TIME} nogrok_final_gate: PR #13 @ def01234: waiting (ci)"})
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
        r, out = self.check("tick", "act", {"FAKE_LINES": f"3|{REC_TIME} engine_arm: PR #5 @ abcdef12: ready to arm"})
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
        # #1966 audit A11 (Shield FB-28): the gate and fix preflight checks are plain ifs now (python -O strips asserts);
        # AuditChain.test_a11_* runs those heredocs for real, under PYTHONOPTIMIZE. No assert is left in either step.
        for run in (gate, fix):
            self.assertNotRegex(run, r"(?m)^[ \t]*assert ")
        pins = (
            (tick, r'isinstance\(pulls, list\), f"gh_ro read failed \(\{gh_ro\.LAST_ERROR\[0\]\}\)"$'),
            (tick, r"tok, why$"),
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
                first = run.index('data_token="${DATA_TOKEN:-}"; unset DATA_TOKEN')
                for m in re.finditer(r"python3|\$PY\b", run):
                    self.assertGreater(m.start(), first, (name, st["id"]))
                self.assertEqual(clean_block(run), CLEAN_BLOCK, (name, st["id"]))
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
        start = run.index('if ! now="$(/usr/bin/date +%s)"')  # Shield FB-29: the system date, never a PATH look-alike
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
                f.write(block.replace("/usr/bin/date ", date + " "))  # the fake clock stands at the fixed path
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
        self.assertEqual(n, 7)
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
        self.assertEqual(len(where), 12, where)  # 8 steps + the 4 persist copies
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
        self.assertEqual(n, 7)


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
        self.assertEqual(n, 7)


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
            for mode in (("keyless",) if doc is KEYLESS_DOC else ("pass", "selftest")):
                with self.subTest(job=job, mode=mode):
                    r = self.privlog(job, doc, f"wr-{mode}-{i}", LANES_MODE=mode)
                    self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                    self.assertIn("private log: saved", r.stdout)

    # Shield FB-12 / #1967 FB-13: a missing, empty or malformed mode (prefix, suffix, case, whitespace, off, the other
    # workflow's mode) pushes nothing and makes no authenticated call, with non-empty logs and a valid data token.
    BAD_MODES = (None, "", "pass-x", "passx", "PASS", "Pass", "pass ", " pass", "pass\n", "dry-run2", "dry-run ",
                 "DRY-RUN", "selftest.", "selftest\n", "off", "pass|dry-run", "*")

    def test_a_bad_or_missing_mode_pushes_nothing_from_any_copy(self):
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("PRIVATE-BADMODE\n")
        n = 0
        for i, (job, doc) in enumerate(self.privlog_steps()):
            other = ("pass", "selftest", "dry-run") if doc is KEYLESS_DOC else ("keyless",)
            for j, mode in enumerate(self.BAD_MODES + other):
                with self.subTest(job=job, mode=mode):
                    n += 1
                    open(self.box.ghlog, "w").close()
                    r = self.privlog(job, doc, f"bad-{i}-{j}", LANES_MODE=mode)
                    self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                    self.assertEqual(r.stdout, "::error title=Private log::lanes mode is missing or not an admitted "
                                               "mode; nothing pushed\n")
                    self.assertEqual(r.stderr, "")
                    self.assertNotIn("tok-SENTINEL", r.stdout + r.stderr)
                    self.assertIsNone(self.log_tree())
                    self.assertEqual(open(self.box.ghlog).read(), "")  # the data token was never used
        self.assertEqual(n, len(LOG_JOBS) * (len(self.BAD_MODES) + 1) + len(self.BAD_MODES) + 3)

    def test_the_mode_guard_is_one_text_before_the_shared_block(self):
        # The same lines as #1967's new private-log copies (MODE_GUARD); keyless admits only its own fixed mode.
        for job in LOG_JOBS:
            run = step(LANES_DOC, job, "privlog")["run"]
            # Shield FB-32: SHELLPIN (nocasematch off) comes first, so the guard's case and its dry-run test agree
            self.assertTrue(run.startswith("set -uo pipefail\n" + SHELLPIN_LANES + MODE_GUARD + "# PRIVLOG-BEGIN"), job)
        run = step(KEYLESS_DOC, "tests", "privlog")["run"]
        self.assertTrue(run.startswith("set -uo pipefail\n" + SHELLPIN_KEYLESS
                                       + MODE_GUARD.replace("pass|selftest|dry-run)", "keyless)") + "# PRIVLOG-BEGIN"))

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
        self.assertEqual(n, 23)  # every CLEANTOOLS copy, each run once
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
        self.assertEqual(n, 11)

    def test_fb26_no_token_value_is_ever_an_argument(self):
        # #1966 audit A9 (Shield FB-26): every step that hands git or gh a token, run with a distinct sentinel per secret.
        # Each /usr/bin/env call is names only (no value in argv); each child gets its own token under its own name only
        # (gh GH_TOKEN, git DATA_TOKEN), and no sentinel reaches the step's output or its private logs.
        b = self.box
        read = map_env_recorder(b, os.path.join(b.root, "env-argv.log"))
        sent = {"GH_TOKEN": "gh-A9SENT", "DATA_TOKEN": "data-A9SENT", "CONTROL": "ctl-A9SENT", "POLICY_TOKEN": "pol-A9SENT"}
        # an inherited entry whose name bash cannot hold passes through bash untouched: env -u must drop it by name
        self.extra = dict(sent, **{"A9.ODD-NAME": "odd-A9SENT"})
        open(b.rec_on, "w").close()
        n = 0
        for label, run in self.runs():
            with self.subTest(step=label):
                n += 1
                r = run()
                self.assertEqual(r.returncode, 0, (label, r.stdout, r.stderr))
                calls = b.tool_calls()
                assert_names_only(self, read(), label, ("A9SENT",))
                carried = set()
                for tool, argv, env in calls:
                    self.assertNotIn("A9SENT", argv, (label, tool))
                    names = sorted(k for k, v in env.items() if "A9SENT" in v)
                    self.assertLessEqual(set(names), {"GH_TOKEN" if tool == "gh" else "DATA_TOKEN"}, (label, tool, names))
                    carried |= set(names)
                    self.assertNotIn("A9.ODD-NAME", env, (label, tool))
                self.assertTrue(carried, label)  # not vacuous: a token reached a child, under its own name
                self.assertNotIn("A9SENT", r.stdout + r.stderr, label)
                self.assertNotIn("A9SENT", b.logs_text(), label)
        self.assertEqual(n, 23)

    def test_one_clean_tools_text_wherever_a_token_meets_git_or_gh(self):
        found = list(steps_with_block("CLEANTOOLS"))
        self.assertEqual({clean_block(st["run"]) for _, _, st in found}, {CLEAN_BLOCK})
        self.assertEqual(len(found), 26)  # R7: plus the two Gate App key steps (XPY needs the clean HOME); R8: Selftest
        for needle in ('exec /usr/bin/env -u _ "${xu[@]}" PATH=/usr/bin:/bin HOME="$xhome" LANG=C.UTF-8 GIT_CONFIG_NOSYSTEM=1',
                       "GIT_CONFIG_GLOBAL=/dev/null GIT_NO_LAZY_FETCH=1 GIT_TERMINAL_PROMPT=0", 'git() { xenv DATA_TOKEN /usr/bin/git "$@"; }',
                       'gh() { xenv GH_TOKEN /usr/bin/gh "$@"; }', 'export -n "${xv?}"'):
            self.assertIn(needle, CLEAN_BLOCK)
        self.assertNotIn("env -i", CLEAN_BLOCK)  # #1966 audit A9: env -i needs every value in argv
        self.assertNotRegex(CLEAN_BLOCK, r'xenv [^\n]*=\$')  # no NAME=$value argument to the launcher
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


def map_env_recorder(box, log):
    """#1966 audit A9: the step's /usr/bin/env becomes a recorder (Python: it adds no variable of its own) that logs
    its argv as one JSON line and execs the real /usr/bin/env. Returns a reader of the recorded argvs (each read
    empties the log)."""
    wrap = os.path.join(box.sys, "env")
    with open(wrap, "w") as f:
        f.write(f"#!{sys.executable}\nimport json, os, sys\nwith open({log!r}, 'a') as f:\n"
                "    f.write(json.dumps(sys.argv[1:]) + '\\n')\nos.execv('/usr/bin/env', ['/usr/bin/env'] + sys.argv[1:])\n")
    os.chmod(wrap, 0o755)
    box.SYS_TOOL = re.compile(r"/usr/bin/(git|gh|env)\b")

    def read():
        if not os.path.exists(log):
            return []
        got = [json.loads(l) for l in open(log).read().splitlines()]
        os.remove(log)
        return got
    return read


# the fixed non-secret settings CLEANTOOLS and XPY pass to /usr/bin/env as arguments (#1966 audit A9); nothing else
FIXED_SETTINGS = re.compile(r"\A(PATH|HOME|LANG|GIT_CONFIG_NOSYSTEM|GIT_CONFIG_GLOBAL|GIT_NO_LAZY_FETCH|GIT_TERMINAL_PROMPT)=")


def assert_names_only(case, argvs, label, secrets):
    """Every recorded /usr/bin/env call is `-u _`, the fixed settings, then the command: no secret value, no other
    NAME=value argument."""
    case.assertTrue(argvs, label)  # not vacuous: the launcher ran
    for a in argvs:
        case.assertEqual(a[:2], ["-u", "_"], (label, a))
        i = 2
        while i + 1 < len(a) and a[i] == "-u":  # names only: inherited entries bash cannot hold, dropped by name
            case.assertNotIn("=", a[i + 1], (label, a))
            i += 2
        while i < len(a) and re.match(r"[A-Za-z_][A-Za-z0-9_]*=", a[i]):
            case.assertRegex(a[i], FIXED_SETTINGS, (label, a))
            i += 1
        case.assertTrue(i < len(a), (label, a))  # then the command
        case.assertEqual([x for x in a if any(s in x for s in secrets)], [], (label, a))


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
# Engine 605f38a0 scripts the steps start with /usr/bin/python3 that reach none of gh_ro, gh_fallback, gh_auth,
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
               "R7_INHERITED": "earlier-step", "GITHUB_STEP_SUMMARY": os.path.join(self.box.root, "runner-summary.md"),
               "R7.ODD-NAME": "earlier-step"}  # #1966 audit A9: a name bash cannot hold still never reaches the child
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
        for tag, count in (("XPY", 9), ("PATHPIN", 15)):  # R8: the tick Selftest moved from PATHPIN to XPY
            found = list(steps_with_block(tag))
            self.assertEqual(len(found), count, tag)
            self.assertEqual(len({clean_block(st["run"], tag) for _, _, st in found}), 1, tag)
        xpy = clean_block(step(LANES_DOC, "act", "proof")["run"], "XPY")
        for needle in ('exec /usr/bin/env -u _ "${xu[@]}" PATH="$xpath" HOME="$xhome" LANG=C.UTF-8 GIT_CONFIG_NOSYSTEM=1',
                       'GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0 "$@" )', 'xpy() { xpy_run /usr/bin:/bin "$@"; }',
                       '[ -z "${!v+x}" ] || keep+=("$v")', '[ -z "$xtok" ] || export "$xtok=${!xtok-}"',
                       'xpy_run "$xlink:/usr/bin:/bin:/usr/local/bin" "$@"',
                       '/usr/bin/ln -s /usr/bin/git "$xlink/git"', '/usr/bin/ln -s /usr/bin/gh "$xlink/gh"'):
            self.assertIn(needle, " ".join(logical_lines(xpy)))
        keep = re.search(r"for v in (.*?); do", " ".join(logical_lines(xpy))).group(1).split()
        self.assertTrue(keep and all(XPY_KEEP_OK.match(k) for k in keep), keep)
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
                first = min(run.index(l.strip()[:40].split("  ")[0]) for l in py)  # the first physical line's text
                held = [k for k in toks if not re.search(rf"(?m)^\s*[a-z_]+=\"\${{{k}:-}}\"; unset {k}$", run[:first])]
                if held or "# XPY-BEGIN" in run:  # held tokens need XPY; an XPY step wraps every Engine call
                    self.assertIn("# XPY-BEGIN", run, (name, st.get("name")))
                    for l in py:
                        # #1966 audit A9: the first argument names the call's one token (- for none), never NAME=value
                        m = re.match(r"\s*(?:rc=0;\s*)?xpy(?:_model)?\s+(-|[A-Z_]+)\s+(?:timeout -s TERM -k 120 \"\$\{left\}m\" )?\"\$PY\" ", l)
                        self.assertTrue(m, (name, st.get("name"), l))
                        passed = [] if m.group(1) == "-" else [m.group(1)]
                        self.assertTrue(set(passed) <= set(held) and "CONTROL" not in passed, (st.get("name"), passed))
                        self.assertEqual(set(passed), set(held), (st.get("name"), passed, held))
                        self.assertNotRegex(l, r"[A-Z_]+=\"?\$")
                    n += 1
                else:
                    self.assertIn("# PATHPIN-BEGIN", run, (name, st.get("name")))
                blk = run.find("# XPY-BEGIN") if "# XPY-BEGIN" in run else run.find("# PATHPIN-BEGIN")
                self.assertTrue(0 <= blk < first, (name, st.get("name")))
        # Gate App key x2, publish x2 (an App token minted inside), plan pass, PROOF, arm, fix push; R8: the tick Selftest
        self.assertEqual(n, 9)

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
        self.assertEqual(n, 7)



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
        self.assertEqual(len(found), 34)  # 33 in lanes (15 PATHPIN steps + 18 plain), 1 in keyless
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
                    # right after the step's `set` line and SHELLPIN (Shield FB-32: builtins only): nothing runs before it
                    self.assertRegex(run, r"\Aset -[euo]+ pipefail\n" + re.escape(shellpin_of(doc)) + "# SUMMARYPIN-BEGIN")
                    self.assertLess(run.index("# SUMMARYPIN-END"), run.index(lines[0].strip()[:40]))
                    # nothing else in the step names the variable (no re-export to the runner's file)
                    self.assertNotIn("GITHUB_STEP_SUMMARY", without_blocks(run, ("SUMMARYPIN",)))
        self.assertEqual(n, 34)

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
        self.assertEqual(n, 30)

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
        self.assertRegex(run, r"(?m)^xpy - \"\$PY\" - <<'EOF'$")  # #1966 audit A9: - = no token


# ================================================================ R9 (Probe HARD-1, Critic soft 1, fold 24)
# The XPY keep list is the only way the model-auth and Engine settings reach an Engine child (env -i drops the rest). The
# R7/R8 tests cap the list (XPY_KEEP_OK) and prove a few names survive; none proved that NOGROK_HOME (Claude's HOME),
# CODEX_HOME, NOGROK_CODEX_LANE or RUNNER_TEMP reach the child, so a dropped or renamed name passed with exit 0.
XPY_KEEP_REQUIRED = (
    "TZ", "PYTHONUNBUFFERED", "RUNNER_TEMP", "GITHUB_WORKSPACE", "GITHUB_REPOSITORY", "GITHUB_RUN_ID", "MYTHOS_ENGINE_HERE",
    "MYTHOS_DATA_REPO", "MYTHOS_DATA_ROOT", "MYTHOS_NOTES_ROOT", "MYTHOS_GATE_APP_DIR", "NOGROK_HOME", "CODEX_HOME",
    "NOGROK_CODEX_LANE", "CC_ASK_CLAUDE_BIN", "CX_ASK_CODEX_BIN", "NOGROK_SKILL_STORE", "NOGROK_SESSION_TIMEOUT_S", "JOB_T0",
)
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
        self.assertEqual(n, 9)

    def test_xpy_sites_here_are_exactly_the_xpy_steps_in_the_workflows(self):
        found = sorted((job, st.get("name")) for _, job, st in steps_with_block("XPY"))
        ours = sorted((job, step(LANES_DOC, job, key).get("name")) for job, key, _, _ in R9_SITES)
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

    def test_fb26_no_token_or_setting_value_is_an_argument_at_any_xpy_site(self):
        # #1966 audit A9 (Shield FB-26): XPY passes the kept settings and the call's token by name. Every /usr/bin/env
        # call is `-u _`, the fixed settings, then the command; neither the token nor any kept value is an argument, and
        # the child holds the token under its own name only.
        n = 0
        read = map_env_recorder(self.box, os.path.join(self.box.root, "env-argv.log"))
        for job, key, script, tok in R9_SITES:
            with self.subTest(job=job, key=key):
                read()
                r, rows, want = self.run_site(job, key, script, tok)
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                # no NAME=value argument but the fixed settings, so no kept value either; the token nowhere in argv
                assert_names_only(self, read(), (job, key), ("SENTINEL",))
                self.assertTrue(rows, (job, key))
                for row in rows:
                    self.assertEqual(sorted(k for k, v in row["env"].items() if "SENTINEL" in v), [tok] if tok else [])
                self.assertNotIn("SENTINEL", r.stdout + r.stderr + self.box.logs_text())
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


# The one strict mode check (Shield FB-4, FB-10, FB-12; #1967 FB-13): an exact case match on the admitted modes,
# anything else (missing, empty, prefix, suffix, case, whitespace) refused. These lines open every lanes private-log
# step; the tick mode step runs the same allowlist on IN_MODE and admit its own exact case on MODE.
MODE_GUARD = ('case "${LANES_MODE-}" in\n'
              '  pass|selftest|dry-run) ;;\n'
              '  *) echo "::error title=Private log::lanes mode is missing or not an admitted mode; nothing pushed"; exit 1 ;;\n'
              'esac\n')
APT_STEP = "Apt sources (drop the Microsoft feed, retry apt-get update)"
ENGINE_SETUP = "./code/.github/actions/engine-setup"


class AptSourcesStepTests(unittest.TestCase):
    """PR #1966: the apt step that switches off the packages.microsoft.com feed and retries apt-get update.

    Static rows pin every copy (placement, identical text, never fails the job, no env or expressions).
    Behaviour rows run the step's own script under bash with /etc/apt pointed at a temp dir and stub
    sudo, apt-get and sleep on PATH, so nothing on this machine's apt config is read or changed.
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
        self.assertEqual(setups, 6)
        self.assertEqual(len(self.copies()), 6)
        self.assertEqual({jn for jn, _, _ in self.copies()}, {"tick", "gate", "plan", "publish", "act", "fix"})

    def test_all_copies_are_identical_and_can_never_fail_the_job(self):
        runs = {st.get("run") for _, _, st in self.copies()}
        self.assertEqual(len(runs), 1)
        for jn, _, st in self.copies():
            self.assertEqual(set(st), {"name", "run"}, jn)  # no if, env, continue-on-error or timeout override
            run = st["run"]
            self.assertNotIn("$" + "{{", run, jn)
            lines = [l.strip() for l in run.strip().splitlines()]
            self.assertEqual(lines[-1], "exit 0", jn)
            self.assertIn("set -uo pipefail", lines, jn)
            self.assertFalse(any(re.match(r"set -[a-z]*e", l) for l in lines), jn)

    # ---- behaviour ----
    def body(self):
        runs = {st.get("run") for _, _, st in self.copies()}
        self.assertEqual(len(runs), 1)
        return runs.pop()

    # apt-get's own output can carry mirror URLs, proxy details and paths: the stub prints these markers on both
    # streams on every try, and no row may see them in the step's (public) output (Shield FB-8).
    APT_OUT_MARK, APT_ERR_MARK = "Hit:1 https://user:APT-OUT-SENTINEL@mirror.example", "W: APT-ERR-SENTINEL proxy"

    def run_step(self, files, apt_fail_times=0, symlink=None, fifos=(), dirs=(), fail_sed=False):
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
        if symlink:
            os.symlink(os.path.join(apt, symlink[1]), os.path.join(apt, symlink[0]))
        for rel in dirs:
            os.makedirs(os.path.join(apt, rel))
        for rel in fifos:
            os.mkfifo(os.path.join(apt, rel))
        binn = os.path.join(root, "bin")
        os.makedirs(binn)
        log = os.path.join(root, "calls.log")
        stubs = {
            "sudo": '#!/bin/bash\nexec "$@"\n',
            "apt-get": ('#!/bin/bash\necho "apt-get $*" >> "$APT_CALLS"\n'
                        f'echo "{self.APT_OUT_MARK}"\necho "{self.APT_ERR_MARK}" >&2\n'
                        'n=$(grep -c "^apt-get" "$APT_CALLS")\n'
                        'if [ "$n" -le "$' + '{APT_FAIL_TIMES:-0}" ]; then echo "E: 403" >&2; exit 100; fi\nexit 0\n'),
            "sleep": '#!/bin/bash\necho "sleep $*" >> "$APT_CALLS"\nexit 0\n',
        }
        if fail_sed:
            stubs["sed"] = '#!/bin/bash\necho "sed $*" >> "$APT_CALLS"\nexit 4\n'
        for name, text in stubs.items():
            p = os.path.join(binn, name)
            with open(p, "w") as f:
                f.write(text)
            os.chmod(p, 0o755)
        script = self.body().replace("/etc/apt", apt)
        self.assertNotIn("/etc/apt", script)
        env = {"PATH": binn + ":/usr/bin:/bin", "HOME": root, "APT_CALLS": log,
               "APT_FAIL_TIMES": str(apt_fail_times)}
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
        for mark in (self.APT_OUT_MARK, self.APT_ERR_MARK, "E: 403", "REC-SENTINEL"):
            self.assertNotIn(mark, r.stdout + r.stderr)
        # Shield FB-9 / Critic S22: the public output is the step's fixed messages and nothing else, line for line (a
        # grep without -q would print the matched source records; -s only silences unreadable-file errors).
        self.assertEqual(r.stderr, "")
        for line in r.stdout.splitlines():
            self.assertRegex(line, self.PUBLIC_LINE)
        return r, calls, apt

    PUBLIC_LINE = (r"\A(apt: switched off [\w.-]+|apt: commented out the Microsoft line in sources\.list"
                   r"|apt-get update: (ok|failed) \(try [123]\))\Z")

    # REC-SENTINEL-*: a matching record's own text, which must never reach public output (Shield FB-9)
    MS_LIST = "deb [arch=amd64] https://packages.microsoft.com/REC-SENTINEL-DROPIN/ubuntu/24.04/prod noble main\n"
    MS_SOURCES = "Types: deb\nURIs: https://packages.microsoft.com/REC-SENTINEL-SOURCES/repos/x\n"
    MAIN_MS = "deb https://packages.microsoft.com/REC-SENTINEL-MAIN/repos/y noble main\n"
    UB_LIST = "deb http://archive.ubuntu.com/ubuntu noble main\n"

    def test_microsoft_sources_are_switched_off_and_others_untouched(self):
        r, calls, apt = self.run_step({
            "sources.list.d/microsoft-prod.list": self.MS_LIST,
            "sources.list.d/ms2.sources": self.MS_SOURCES,
            "sources.list.d/ubuntu.sources": "Types: deb\nURIs: http://archive.ubuntu.com/ubuntu\n",
            "sources.list": self.UB_LIST + self.MAIN_MS,
        })
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        d = os.path.join(apt, "sources.list.d")
        self.assertEqual(sorted(os.listdir(d)), ["microsoft-prod.list.disabled-mythos", "ms2.sources.disabled-mythos",
                                                 "ubuntu.sources"])
        with open(os.path.join(apt, "sources.list")) as f:
            self.assertEqual(f.read(), self.UB_LIST + "# " + self.MAIN_MS)
        # Critic H2 (L401 && -> ||): the message follows a sed that worked. Shield FB-9: the whole public output, in
        # order, with both kinds of matching record present (their REC-SENTINEL text is checked absent in run_step).
        self.assertEqual(r.stdout.splitlines(), ["apt: switched off microsoft-prod.list", "apt: switched off ms2.sources",
                                                 "apt: commented out the Microsoft line in sources.list",
                                                 "apt-get update: ok (try 1)"])
        self.assertEqual(calls, ["apt-get update -q"])

    def test_a_symlinked_microsoft_source_is_left_alone(self):
        r, calls, apt = self.run_step({"sources.list.d/real.list": self.MS_LIST},
                                      symlink=("sources.list.d/link.list", "sources.list.d/real.list"))
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertTrue(os.path.islink(os.path.join(apt, "sources.list.d/link.list")))
        self.assertTrue(os.path.exists(os.path.join(apt, "sources.list.d/real.list.disabled-mythos")))
        self.assertEqual(calls, ["apt-get update -q"])

    def test_no_microsoft_source_changes_nothing(self):
        r, calls, apt = self.run_step({"sources.list.d/ubuntu.sources": "Types: deb\nURIs: http://archive.ubuntu.com/ubuntu\n",
                                       "sources.list": self.UB_LIST})
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(os.listdir(os.path.join(apt, "sources.list.d")), ["ubuntu.sources"])
        with open(os.path.join(apt, "sources.list")) as f:
            self.assertEqual(f.read(), self.UB_LIST)
        self.assertNotIn("switched off", r.stdout)
        self.assertNotIn("commented out", r.stdout)
        self.assertEqual(calls, ["apt-get update -q"])

    def test_a_failed_sed_prints_no_success_message(self):
        # Shield INFO-5 (L401 && -> ||): when the sources.list edit fails, no "commented out" line, and the step goes on
        line = self.MAIN_MS
        r, calls, apt = self.run_step({"sources.list": self.UB_LIST + line}, fail_sed=True)
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertNotIn("commented out", r.stdout)
        self.assertEqual([c.split()[0] for c in calls], ["sed", "apt-get"])
        with open(os.path.join(apt, "sources.list")) as f:
            self.assertEqual(f.read(), self.UB_LIST + line)

    def test_only_the_packages_microsoft_com_host_in_list_and_sources_files_is_selected(self):
        # Critic H1 / Shield FB-7 (W_apt_glob_wide, W_apt_host_short, W_apt_host_wildcards): other Microsoft hosts,
        # lookalikes that only match an unescaped dot, and Microsoft sources outside *.list / *.sources (backups,
        # editor saves, an earlier run's .disabled-mythos) stay byte-for-byte as they were.
        # Critic H3 / Shield FB-7 (W_apt_host_first_dot, W_apt_host_second_dot): a lookalike for each single dot.
        keep = {
            "sources.list.d/download.list": "deb https://download.microsoft.com/repo noble main\n",
            "sources.list.d/lookalike.list": "deb https://packagesXmicrosoftYcom/ubuntu noble main\n",
            "sources.list.d/first-dot.list": "deb https://packagesXmicrosoft.com/x noble main\n",
            "sources.list.d/second-dot.list": "deb https://packages.microsoftXcom/x noble main\n",
            "sources.list.d/first-dot.sources": "Types: deb\nURIs: https://packagesXmicrosoft.com/x\n",
            "sources.list.d/second-dot.sources": "Types: deb\nURIs: https://packages.microsoftXcom/x\n",
            "sources.list.d/dash.sources": "Types: deb\nURIs: https://notpackages-microsoft-com.example/x\n",
            "sources.list.d/ms.list.save": self.MS_LIST,
            "sources.list.d/ms.list.bak": self.MS_LIST,
            "sources.list.d/ms.sources~": self.MS_LIST,
            "sources.list.d/old.list.disabled-mythos": self.MS_LIST,
            "sources.list.d/ubuntu.sources": "Types: deb\nURIs: http://archive.ubuntu.com/ubuntu\n",
        }
        main_keep = (self.UB_LIST + "deb https://download.microsoft.com/repo noble main\n"
                     "deb https://packagesXmicrosoftYcom/ubuntu noble main\n"
                     "deb https://packagesXmicrosoft.com/x noble main\n"
                     "deb https://packages.microsoftXcom/x noble main\n")
        main_ms = self.MAIN_MS
        r, calls, apt = self.run_step(dict(keep, **{
            "sources.list.d/microsoft-prod.list": self.MS_LIST,  # positive controls, one per extension and the main list
            "sources.list.d/ms2.sources": self.MS_SOURCES,
            "sources.list": main_keep + main_ms,
        }))
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        d = os.path.join(apt, "sources.list.d")
        self.assertEqual(sorted(os.listdir(d)), sorted([os.path.basename(k) for k in keep]
                                                       + ["microsoft-prod.list.disabled-mythos",
                                                          "ms2.sources.disabled-mythos"]))
        for rel, content in keep.items():
            with open(os.path.join(apt, rel)) as f:
                self.assertEqual(f.read(), content, rel)
        with open(os.path.join(apt, "sources.list")) as f:
            self.assertEqual(f.read(), main_keep + "# " + main_ms)
        self.assertEqual(r.stdout.splitlines(), ["apt: switched off microsoft-prod.list", "apt: switched off ms2.sources",
                                                 "apt: commented out the Microsoft line in sources.list",
                                                 "apt-get update: ok (try 1)"])

    def test_a_main_list_with_only_lookalike_hosts_is_never_edited(self):
        # Critic H3 / Shield FB-7 on the main list alone: no packages.microsoft.com line, so no sed runs at all (the sed
        # stub logs each call) and no "commented out" message, even with either dot of the main grep unescaped.
        main = (self.UB_LIST + "deb https://packagesXmicrosoft.com/x noble main\n"
                "deb https://packages.microsoftXcom/x noble main\ndeb https://packagesXmicrosoftYcom/x noble main\n")
        r, calls, apt = self.run_step({"sources.list": main}, fail_sed=True)
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        with open(os.path.join(apt, "sources.list")) as f:
            self.assertEqual(f.read(), main)
        self.assertEqual(calls, ["apt-get update -q"])
        self.assertEqual(r.stdout.splitlines(), ["apt-get update: ok (try 1)"])

    def test_one_microsoft_entry_switches_off_the_whole_drop_in_file(self):
        # Critic H1 / S6, intended: a drop-in is disabled as a whole on any packages.microsoft.com match (hosted images
        # keep the Microsoft feed in its own file); only sources.list is edited line by line.
        mixed = self.UB_LIST + self.MS_LIST
        r, calls, apt = self.run_step({"sources.list.d/mixed.list": mixed})
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(os.listdir(os.path.join(apt, "sources.list.d")), ["mixed.list.disabled-mythos"])
        with open(os.path.join(apt, "sources.list.d/mixed.list.disabled-mythos")) as f:
            self.assertEqual(f.read(), mixed)

    def test_special_files_named_like_sources_are_never_read_or_moved(self):
        # Critic H1 / Shield FB-6 (W_apt_regular_guard, B_f_guard_to_e): only regular files pass [ -f ]. A FIFO would
        # block grep (here the watcher sees the read attempt and feeds a Microsoft line instead of hanging); a
        # directory named x.list stays too. The regular Microsoft file beside them is still switched off.
        fifos = ("sources.list.d/feed.list", "sources.list.d/feed.sources")
        r, calls, apt = self.run_step({"sources.list.d/microsoft-prod.list": self.MS_LIST}, fifos=fifos,
                                      dirs=("sources.list.d/dir.list", "sources.list.d/dir.sources"))
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(self.fifo_reads, [])
        d = os.path.join(apt, "sources.list.d")
        self.assertEqual(sorted(os.listdir(d)), ["dir.list", "dir.sources", "feed.list", "feed.sources",
                                                 "microsoft-prod.list.disabled-mythos"])
        for rel in fifos:
            self.assertTrue(stat.S_ISFIFO(os.lstat(os.path.join(apt, rel)).st_mode), rel)
        self.assertEqual([l for l in r.stdout.splitlines() if l.startswith("apt: switched off")],
                         ["apt: switched off microsoft-prod.list"])
        self.assertEqual(calls, ["apt-get update -q"])
        self.assertIn("apt-get update: ok (try 1)", r.stdout)

    def test_a_symlinked_or_special_main_sources_list_is_never_read_or_edited(self):
        # #1966 audit S-d (Shield LOW-1): /etc/apt/sources.list is grepped and edited only as a regular file. sed -i on a
        # symlink would replace the link with a copy (and print the success line); a FIFO would block grep (the watcher
        # sees the read attempt and feeds a Microsoft line instead of hanging); a directory is left alone.
        r, calls, apt = self.run_step({"main-target.list": self.UB_LIST + self.MAIN_MS},
                                      symlink=("sources.list", "main-target.list"))
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertTrue(os.path.islink(os.path.join(apt, "sources.list")))
        with open(os.path.join(apt, "main-target.list")) as f:
            self.assertEqual(f.read(), self.UB_LIST + self.MAIN_MS)
        self.assertNotIn("commented out", r.stdout)
        self.assertEqual(calls, ["apt-get update -q"])
        r, calls, apt = self.run_step({}, fifos=("sources.list",))
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(self.fifo_reads, [])
        self.assertTrue(stat.S_ISFIFO(os.lstat(os.path.join(apt, "sources.list")).st_mode))
        self.assertNotIn("commented out", r.stdout)
        r, calls, apt = self.run_step({}, dirs=("sources.list",))
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertTrue(os.path.isdir(os.path.join(apt, "sources.list")))
        self.assertEqual(calls, ["apt-get update -q"])
        # control: the same Microsoft line in a regular sources.list is commented out (the rows above are not vacuous)
        r, calls, apt = self.run_step({"sources.list": self.UB_LIST + self.MAIN_MS})
        self.assertIn("apt: commented out the Microsoft line in sources.list", r.stdout)

    def test_failed_updates_retry_three_times_with_backoff_and_still_exit_0(self):
        r, calls, apt = self.run_step({}, apt_fail_times=99)
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(calls, ["apt-get update -q", "sleep 10", "apt-get update -q", "sleep 20", "apt-get update -q"])
        self.assertIn("apt-get update: failed (try 3)", r.stdout)

    def test_an_update_that_recovers_on_the_second_try_stops_there(self):
        r, calls, apt = self.run_step({}, apt_fail_times=1)
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(calls, ["apt-get update -q", "sleep 10", "apt-get update -q"])
        self.assertIn("apt-get update: ok (try 2)", r.stdout)


class AptSetupGuards(FailClosedFixture):
    """Critic H3 / Shield FB-4, FB-5: the Apt step has no `if:` on purpose (the key-set pin above). It holds no
    secret (no env, no expressions) and only switches off a feed and refreshes indexes on a throwaway hosted runner,
    so on an off tick or a fix run without the write token it costs at most three apt-get updates and 30 s of backoff,
    and all six copies stay one text. The credential-bearing step is the engine-setup right after it: these rows pin
    the tick and fix Setup guards exactly and evaluate them for every value their step outputs can take."""

    def setup_step(self, job):
        sts = [s for s in LANES_DOC["jobs"][job]["steps"] if s.get("uses") == ENGINE_SETUP]
        self.assertEqual(len(sts), 1, job)  # setup runs at most once per job
        return sts[0]

    # Values no admitted run produces: missing, empty, prefix, suffix, whitespace, off and junk (Shield FB-4, FB-10).
    NOT_MODES = (None, "", "off", "pass-x", "passx", "pass ", " pass", "pass\n", "dry-run2", "dry-run ", "selftest.",
                 "selftest\n", "bogus", "pass|dry-run", "*")

    def test_tick_setup_runs_only_for_exactly_an_admitted_mode(self):
        st = self.setup_step("tick")
        self.assertEqual(st["name"], "Setup (read)")
        self.assertEqual(st.get("if"), "steps.mode.outputs.mode == 'pass' || steps.mode.outputs.mode == 'dry-run' || "
                                       "steps.mode.outputs.mode == 'selftest'")
        self.assertEqual(st["with"], {"kind": "read", "read-token": "${{ secrets.MYTHOS_READ_TOKEN || github.token }}"})
        for mode in ("pass", "dry-run", "selftest"):
            self.assertTrue(step_runs(st, {"steps.mode.outputs.mode": mode}), mode)
            self.assertFalse(step_runs(st, {"steps.mode.outputs.mode": mode}, failed=True), mode)
            self.assertFalse(step_runs(st, {"steps.mode.outputs.mode": mode}, cancelled=True), mode)
        # Shield FB-4: refused, not argued unreachable. GitHub's == ignores case, so case variants are stopped by the
        # mode step instead (it writes only the four exact values: next rows).
        for mode in self.NOT_MODES + ("OFF",):
            ctx = {} if mode is None else {"steps.mode.outputs.mode": mode}
            self.assertFalse(step_runs(st, ctx), repr(mode))

    HOSTS = ("actions", "box", "", "bogus", "Actions", "ACTIONS", "actions-x", "xactions", "actions ", " actions")

    def test_the_tick_mode_output_is_exact_for_every_mode_and_host(self):
        # Critic H1 / Shield FB-11 (W_tick_host_box_only, W_tick_host_empty_allowed): pass stays pass only on
        # exactly actions and is off on every other host; dry-run and selftest pass through on every host.
        self.assertIn("needs.admit.outputs.enabled == 'true'", " ".join(LANES_DOC["jobs"]["tick"]["if"].split()))
        self.script("engine_host.py", 'import os\nprint(os.environ["FAKE_HOST"])\n')
        # Critic H2 / Shield FB-14 (W_tick_pr_truncated): the PR comes out whole, up to admit's 7 digits.
        for mode in ("pass", "dry-run", "selftest"):
            for host, pr in [(h, p) for h in self.HOSTS for p in ("", "1958", "1234567")]:
                with self.subTest(mode=mode, host=host, pr=pr):
                    want = "off" if mode == "pass" and host != "actions" else mode
                    r = self.run_named("tick", "mode", {"IN_MODE": mode, "IN_PR": pr, "FAKE_HOST": host})
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual(self.box.outputs(), {"mode": want, "pr": pr, "scope": "pr" if pr else "repo"})
                    self.assertEqual(r.stdout, f"::notice title=Engine host is {host}::scripts/data/engine_host.json; "
                                               "this run gates and posts nothing\n" if want == "off" else "")
                    self.assertEqual(step_runs(self.setup_step("tick"), {"steps.mode.outputs.mode": want}),
                                     want != "off")

    def test_the_tick_mode_step_refuses_a_mode_admit_never_writes(self):
        # Shield FB-4 / Critic H1: a lost (W_tick_mode_output_missing) or malformed admit mode stops the tick red with
        # no mode output, before the host script runs, so Setup (read) and every mode-gated step stay off.
        self.script("engine_host.py", 'import os\nopen(os.environ["FAKE_ARGV_LOG"], "a").write("[]\\n")\n'
                                      'print("actions")\n')
        for mode in self.NOT_MODES + ("PASS", "Dry-Run", "SELFTEST", "keyless"):
            with self.subTest(mode=mode):
                r = self.run_named("tick", "mode", {"IN_MODE": mode, "IN_PR": ""})
                self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                self.assertEqual(r.stdout, "::error title=Mode and host::lanes mode is missing or not an admitted mode; "
                                           "nothing runs\n")
                self.assertEqual(self.box.outputs(), {})
                self.assertEqual(self.argvs(), [])  # engine_host.py never ran
                self.assertFalse(step_runs(self.setup_step("tick"), {}, failed=True))
                self.assertFalse(step_runs(self.setup_step("tick"), {}))

    def test_the_one_mode_allowlist_is_shared(self):
        # The tick mode step and every lanes private log run the same exact case allowlist as MODE_GUARD.
        allow = MODE_GUARD.splitlines()[1]
        run = step(LANES_DOC, "tick", "mode")["run"]
        self.assertIn('case "${IN_MODE-}" in\n' + allow + "\n", run)
        self.assertLess(run.index('case "${IN_MODE-}" in'), run.index('mode="$IN_MODE"'))
        gate = step(LANES_DOC, "gate", "Mode (gate)")["run"]
        self.assertTrue(gate.startswith("set -euo pipefail\n" + SHELLPIN_LANES + "".join(MODE_GUARD.splitlines(True)[:2])),
                        gate)
        # tick mode + gate mode + each private log
        self.assertEqual(LANES_TEXT.count(allow.strip() + "\n"), 2 + len(LOG_JOBS))

    def test_admit_and_tick_hand_the_mode_on_unchanged(self):
        # W_tick_mode_output_missing: admit's job output is its gate step's mode, and the tick's is its mode step's.
        self.assertEqual(LANES_DOC["jobs"]["admit"]["outputs"]["mode"], "${{ steps.gate.outputs.mode }}")
        self.assertEqual(LANES_DOC["jobs"]["tick"]["outputs"]["mode"], "${{ steps.mode.outputs.mode }}")
        self.assertEqual(step(LANES_DOC, "tick", "mode")["env"]["IN_MODE"], "${{ needs.admit.outputs.mode }}")
        self.assertEqual(step(LANES_DOC, "tick", "mode")["id"], "mode")
        self.assertEqual(step(LANES_DOC, "admit", "gate")["id"], "gate")

    admit = AdmitBehaviour.admit
    BASE = AdmitBehaviour.BASE

    def test_an_admitted_mode_reaches_the_tick_through_the_job_outputs(self):
        # Behaviour over the real admit script and the real job-output maps: each admitted mode arrives at the tick
        # mode step as itself; a lost mapping arrives empty and the tick refuses it.
        self.script("engine_host.py", 'print("actions")\n')
        for mode in ("pass", "dry-run", "selftest"):
            with self.subTest(mode=mode):
                r, gate = self.admit({"MYTHOS_LANES_HOST": "writer"}, EVENT="workflow_dispatch", MODE=mode)
                self.assertEqual((r.returncode, gate.get("enabled")), (0, "true"), r.stderr)
                outs = {}
                for k, v in LANES_DOC["jobs"]["admit"]["outputs"].items():
                    m = re.fullmatch(r"\$\{\{\s*steps\.gate\.outputs\.([\w-]+)\s*\}\}", str(v))
                    outs[k] = gate.get(m.group(1), "") if m else ""
                env = step(LANES_DOC, "tick", "mode")["env"]
                ctx = {"${{ needs.admit.outputs.%s }}" % k: v for k, v in outs.items()}
                r = self.run_named("tick", "mode", {k: ctx.get(v, "") for k, v in env.items()})
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertEqual(self.box.outputs().get("mode"), mode)

    def test_fix_setup_runs_only_when_the_write_token_step_says_true(self):
        st = self.setup_step("fix")
        self.assertEqual(st["name"], "Setup (fix)")
        for ctx in ({"steps.token.outputs.ok": "false"}, {"steps.token.outputs.ok": ""}, {},
                    {"steps.token.outputs.ok": "yes"}, {"steps.token.outputs.ok": "1"},
                    {"steps.token.outputs.ok": "true "}, {"steps.token.outputs.ok": "on"}):
            self.assertFalse(step_runs(st, ctx), ctx)
        self.assertTrue(step_runs(st, {"steps.token.outputs.ok": "true"}))
        self.assertFalse(step_runs(st, {"steps.token.outputs.ok": "true"}, failed=True))
        self.assertEqual(st.get("if"), "steps.token.outputs.ok == 'true'")
        self.assertEqual(st["with"], {"kind": "fix", "read-token": "${{ secrets.MYTHOS_READ_TOKEN || github.token }}",
                                      "claude-token": "${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}"})
        # the token step that feeds it, run for real: it writes true only when the write token is set
        for tok, want in (("w-token", "true"), ("", "false")):
            r = self.run_named("fix", "token", {"MYTHOS_WRITE_TOKEN": tok})
            self.assertEqual(r.returncode, 0, r.stderr)
            ok = self.box.outputs().get("ok")
            self.assertEqual(ok, want, tok)
            self.assertEqual(step_runs(st, {"steps.token.outputs.ok": ok}), want == "true")


def ref_of(value):
    """The context name a value is exactly `${{ name }}` of, else None."""
    m = re.fullmatch(r"\$\{\{\s*([\w.\-]+)\s*\}\}", str(value))
    return m.group(1) if m else None


def job_outputs(job, sctx):
    """A job's real output map, resolved against its steps' outputs (dotted name -> value). A missing step output is
    '', as on GitHub; a missing map entry is absent."""
    outs = {}
    for k, v in LANES_DOC["jobs"][job]["outputs"].items():
        name = ref_of(v)
        assert name and name.startswith("steps."), (job, k, v)
        outs[k] = sctx.get(name, "")
    return outs


def dispatch_ctx(mode, pr, chained=""):
    """A workflow_dispatch of the lanes workflow on main with these inputs, as GitHub resolves admit's env; the lanes
    environment's secrets and variable are AdmitBehaviour.BASE's. A name not here resolves to '', as on GitHub."""
    base = AdmitBehaviour.BASE
    return {"github.repository": WRITER, "github.ref": "refs/heads/main", "github.event_name": "workflow_dispatch",
            "github.event.inputs.mode": mode, "github.event.inputs.pr": pr, "github.event.inputs.chained": chained,
            "secrets.MYTHOS_CONTROL_READ_TOKEN": base["CONTROL"], "vars.MYTHOS_DATA_REPO": base["DATA_REPO_VAR"],
            "secrets.MYTHOS_DATA_TOKEN": base["DATA_TOKEN"]}


def dispatch_admit(box, mode, pr, chained=""):
    """Shield FB-14 / Critic H1 / Probe HARD-1 (W_dispatch_pr_lost): the real admit step on a dispatch of mode and pr.
    Its env is the workflow's own env map, each `${{ name }}` resolved from the dispatch and a literal kept as written:
    no input is passed by hand. Returns (result, the gate step's outputs)."""
    st = step(LANES_DOC, "admit", "gate")
    ctx = dispatch_ctx(mode, pr, chained)
    env = {k: ctx.get(ref_of(v), "") if ref_of(v) else str(v) for k, v in st["env"].items()}
    env.update({"FAKE_GH_VARS_JSON": json.dumps([["MYTHOS_LANES_HOST", "writer"]]), "FAKE_GH_VARS_RC": "0"})
    open(box.out, "w").close()
    r = box.run_step(st, env)
    return r, box.outputs()


def ADMIT_READERS(var):
    """#1966 audit A6: admit's own PR or scope, read by every SCOPEPIN step (ADMIT_<var>) and the unscoped stages' ifs."""
    tick = [("tick", "Flow step (trio-wake rows for green non-draft PRs)"), ("tick", "act"), ("tick", "plan"),
            ("tick", "fix"), ("tick", "scan")]
    rest = [("gate", "pass"), ("plan", None), ("publish", None), ("act", "proof"),
            ("act", "Arm auto-merge (gate-green, non-protected Writer PRs; scripts/nogrok_engine_arm.py)"),
            ("fix", "round"), ("chain", None)]
    return [(j, k, f"env ADMIT_{var}") for j, k in tick] + [(j, k, "if" if k is None else f"env ADMIT_{var}")
                                                         for j, k in rest]


def readers(name):
    """(job, step id or name, field) for every place in the lanes workflow that reads `name`."""
    got = []
    for job, body in LANES_DOC["jobs"].items():
        if name in str(body.get("if") or ""):
            got.append((job, None, "if"))
        for st in body.get("steps") or []:
            key = st.get("id") or st.get("name")
            for field in ("env", "with"):
                got += [(job, key, f"{field} {k}") for k, v in (st.get(field) or {}).items() if name in str(v)]
            got += [(job, key, f) for f in ("if", "run") if name in str(st.get(f) or "")]
    return got


class PrScopeHandOff(FailClosedFixture):
    """Critic H1 / Probe HARD-1 / Shield FB-14 (W_admit_pr_output_missing, W_tick_pr_output_missing): a one-PR dispatch
    keeps its PR from admit's validated input to every PR-scoped consumer. The rows run the real admit script, resolve
    admit's real job-output map, run the real tick mode step on it, resolve the tick's real job-output map, and check
    every consumer against that value. An empty PR (repository-wide) is the control. Admit's env comes from the
    workflow's own env map resolved against the dispatch (W_dispatch_pr_lost), and a 7-digit PR, the longest admit
    takes, must come out whole (W_tick_pr_truncated)."""
    admit = AdmitBehaviour.admit
    BASE = AdmitBehaviour.BASE
    PRS = ("1958", "1234567", "")

    def test_admit_reads_mode_and_pr_from_the_dispatch_inputs(self):
        self.assertEqual(step(LANES_DOC, "admit", "gate")["env"], {
            "REPO": "${{ github.repository }}", "REF": "${{ github.ref }}", "EVENT": "${{ github.event_name }}",
            "MODE": "${{ github.event.inputs.mode }}", "PR": "${{ github.event.inputs.pr }}",
            "CHAINED": "${{ github.event.inputs.chained }}", "CONTROL": "${{ secrets.MYTHOS_CONTROL_READ_TOKEN }}",
            "DATA_REPO_VAR": "${{ vars.MYTHOS_DATA_REPO }}", "DATA_TOKEN": "${{ secrets.MYTHOS_DATA_TOKEN }}"})
        for name, var in (("pr", "PR"), ("mode", "MODE")):
            self.assertEqual(readers(f"github.event.inputs.{name}"), [("admit", "gate", f"env {var}")])
            self.assertEqual(LANES_TEXT.count(f"github.event.inputs.{name}"), 1, name)
        # behaviour: admit writes exactly what was dispatched, for each admitted mode and each PR shape
        for mode in ("pass", "dry-run", "selftest"):
            for pr in self.PRS:
                with self.subTest(mode=mode, pr=pr):
                    r, gate = dispatch_admit(self.box, mode, pr)
                    self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                    self.assertEqual((gate.get("enabled"), gate.get("mode"), gate.get("pr")), ("true", mode, pr))

    # Every reader of the PR hand-off. A new reader must be added here (and to the end-to-end row below).
    TICK_PR = [("tick", "Flow step (trio-wake rows for green non-draft PRs)", "env PR"), ("tick", "act", "env PR"),
               ("tick", "plan", "env PR"), ("tick", "plan", "if"), ("tick", "fix", "env PR"),
               ("tick", "Publish mythos/final-gate", "if"), ("tick", "scan", "env PR")]
    NEEDS_PR = [("gate", "pass", "env PR"), ("plan", None, "if"), ("publish", None, "if"), ("act", "proof", "env PR"),
                ("act", "Arm auto-merge (gate-green, non-protected Writer PRs; scripts/nogrok_engine_arm.py)", "env PR"),
                ("fix", "round", "env PR"), ("chain", None, "if")]

    def test_admit_and_tick_hand_the_pr_on_unchanged(self):
        self.assertEqual(LANES_DOC["jobs"]["admit"]["outputs"]["pr"], "${{ steps.gate.outputs.pr }}")
        self.assertEqual(LANES_DOC["jobs"]["tick"]["outputs"]["pr"], "${{ steps.mode.outputs.pr }}")
        self.assertEqual(step(LANES_DOC, "tick", "mode")["env"]["IN_PR"], "${{ needs.admit.outputs.pr }}")
        self.assertEqual(readers("needs.admit.outputs.pr"), [("tick", "mode", "env IN_PR")] + ADMIT_READERS("PR"))
        self.assertEqual(readers("steps.mode.outputs.pr"), self.TICK_PR)
        self.assertEqual(readers("needs.tick.outputs.pr"), self.NEEDS_PR)
        for name, n in (("needs.admit.outputs.pr", 13), ("steps.mode.outputs.pr", 8), ("needs.tick.outputs.pr", 7)):
            self.assertEqual(len(re.findall(re.escape(name) + r"\b", LANES_TEXT)), n, name)  # no reader outside a step
        for job, key, field in self.TICK_PR + self.NEEDS_PR:
            if field == "env PR":
                src = "${{ steps.mode.outputs.pr }}" if job == "tick" else "${{ needs.tick.outputs.pr }}"
                self.assertEqual(step(LANES_DOC, job, key)["env"]["PR"], src, (job, key))

    def carry(self, mode, pr):
        """a dispatch of mode and pr -> admit (real script, real env map) -> admit's job outputs -> the tick mode step
        (real) -> the tick's job outputs. Returns (admit outputs, tick step context, tick outputs)."""
        r, gate = dispatch_admit(self.box, mode, pr)
        self.assertEqual((r.returncode, gate.get("enabled"), gate.get("mode"), gate.get("pr")), (0, "true", mode, pr),
                         (r.stdout, r.stderr))
        admit_outs = job_outputs("admit", {f"steps.gate.outputs.{k}": v for k, v in gate.items()})
        actx = {f"needs.admit.outputs.{k}": v for k, v in admit_outs.items()}
        env = step(LANES_DOC, "tick", "mode")["env"]
        r = self.run_named("tick", "mode", {k: actx.get(ref_of(v), "") for k, v in env.items()})
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(self.box.outputs(), {"mode": mode, "pr": pr, "scope": "pr" if pr else "repo"})
        sctx = {f"steps.mode.outputs.{k}": v for k, v in self.box.outputs().items()}
        # the rest of a tick with work of every kind and nothing busy (the readiness the stages need)
        sctx.update({"steps.ready.outputs.ok": "true", "steps.scan.outputs.work": "true", "steps.act.outputs.act": "true",
                     "steps.plan.outputs.plan": "true", "steps.fix.outputs.fix": "true", "steps.busy.outputs.gate": "false",
                     "steps.busy.outputs.plan": "false", "steps.busy.outputs.fix": "false"})
        return admit_outs, sctx, job_outputs("tick", sctx)

    def test_a_one_pr_dispatch_keeps_its_pr_from_admit_to_every_consumer(self):
        self.script("engine_host.py", 'print("actions")\n')
        for script in {c[2] for c in FailClosedBehaviour.PR_CALLS} | {"nogrok_engine_proof.py"}:
            self.script(script)
        for mode in ("pass", "dry-run", "selftest"):
            for pr in self.PRS:
                with self.subTest(mode=mode, pr=pr):
                    admit_outs, sctx, tick_outs = self.carry(mode, pr)
                    self.assertEqual(admit_outs.get("pr"), pr)
                    self.assertEqual((tick_outs.get("mode"), tick_outs.get("pr")), (mode, pr))
                    nctx = dict(base_ctx(), **{f"needs.admit.outputs.{k}": v for k, v in admit_outs.items()})
                    nctx.update({f"needs.tick.outputs.{k}": v for k, v in tick_outs.items()})
                    nctx.update({"needs.admit.outputs.chain": "on", "needs.plan.result": "success",
                                 "needs.plan.outputs.changed": "true", "needs.plan.outputs.pushed": "true",
                                 "needs.act.result": "success"})
                    # every env reader gets exactly the PR (or nothing for a repository-wide run)
                    for job, key, field in self.TICK_PR + self.NEEDS_PR:
                        if field == "env PR":
                            ctx = sctx if job == "tick" else nctx
                            self.assertEqual(ctx.get(ref_of(step(LANES_DOC, job, key)["env"]["PR"])), pr, (job, key))
                    # the unscoped stages run only without a PR, and only in pass mode (Shield FB-25: publish too)
                    for job in ("plan", "publish", "chain"):
                        expr = re.sub(r"""contains\(fromJSON\('\["success","skipped"\]'\), ([\w.]+)\)""",
                                      r"(\1 == 'success' || \1 == 'skipped')", str(LANES_DOC["jobs"][job]["if"]))
                        self.assertEqual(job_runs(expr, nctx), pr == "" and mode == "pass", job)
                    self.assertEqual(step_runs(step(LANES_DOC, "tick", "plan"), sctx),
                                     pr == "" and mode in ("pass", "dry-run"))
                    self.assertEqual(step_runs(step(LANES_DOC, "tick", "Publish mythos/final-gate"), sctx),
                                     pr == "" and mode == "pass")
                    if mode != "pass":
                        continue
                    # and every live script, run for real on the PR it reads, is scoped to that PR
                    for job, key, script, _ in FailClosedBehaviour.PR_CALLS:
                        got = (sctx if job == "tick" else nctx).get(ref_of(step(LANES_DOC, job, key)["env"]["PR"]))
                        r = self.run_named(job, key, {"PR": got, "FAKE_STDOUT": "0\n"})
                        self.assertEqual(r.returncode, 0, (job, key, r.stdout, r.stderr))
                        calls = [a for a in self.argvs() if a[0] == script]
                        self.assertEqual(len(calls), 1, (job, key, calls))
                        if pr:  # exactly the dispatched PR, whole
                            self.assertEqual(calls[0][-2:], ["--pr", pr], (job, key, calls))
                        self.assertNotIn("--pr", calls[0][:-2] if pr else calls[0], (job, key, calls))


class GateMode(FailClosedFixture):
    """Shield FB-13: the gate job starts only on an admitted tick mode that is admit's own; its state checkout and
    cutover marker run only in pass and dry-run, and Setup (gate) only in an admitted mode. selftest keeps its gate job
    (Preflight and Login checks, H9) without state, exactly as before. GitHub's == ignores case, so case variants pass
    a job or step `if:`; the gate's first step re-checks the exact value before any checkout or credential, and the
    marker re-checks pass|dry-run before it reads the data repo."""
    MODES = ("pass", "dry-run", "selftest")
    BAD = AptSetupGuards.NOT_MODES + ("keyless", "PASS-x")  # None = the output is missing
    CASE = ("PASS", "Dry-Run", "SELFTEST")
    MODE_ERR = "::error title=Gate mode::lanes mode is missing or not an admitted mode; nothing runs\n"
    MISMATCH_ERR = "::error title=Gate mode::the tick mode is not the admitted mode; nothing runs\n"
    MARKER_ERR = "::error title=Cutover marker::lanes mode is not pass or dry-run; the data repo is not read\n"
    STATE_IF = "needs.tick.outputs.mode == 'pass' || needs.tick.outputs.mode == 'dry-run'"
    SETUP_IF = ("needs.tick.outputs.mode == 'pass' || needs.tick.outputs.mode == 'dry-run' || "
                "needs.tick.outputs.mode == 'selftest'")

    @staticmethod
    def ctx(tick_mode, admit_mode="pass"):
        c = base_ctx()
        for k, v in (("needs.tick.outputs.mode", tick_mode), ("needs.admit.outputs.mode", admit_mode)):
            c.pop(k)
            if v is not None:
                c[k] = v
        return c

    def test_the_gate_job_starts_only_for_the_admitted_tick_mode(self):
        expr = str(LANES_DOC["jobs"]["gate"]["if"])
        self.assertIn("(needs.tick.outputs.mode == 'pass' || needs.tick.outputs.mode == 'dry-run' || "
                      "needs.tick.outputs.mode == 'selftest') && needs.tick.outputs.mode == needs.admit.outputs.mode",
                      cond(LANES_DOC["jobs"]["gate"]))
        for mode in self.MODES:  # positive controls, with every prerequisite green
            self.assertTrue(job_runs(expr, self.ctx(mode, mode)), mode)
            self.assertFalse(job_runs(expr, dict(self.ctx(mode, mode), **{"needs.tick.result": "failure"})), mode)
            for admit in self.MODES + (None, "", "off"):  # the tick mode must be admit's own
                if admit != mode:
                    self.assertFalse(job_runs(expr, self.ctx(mode, admit)), (mode, admit))
        for mode in self.BAD:  # missing, empty, off, prefix, suffix, whitespace, junk: never starts
            for admit in self.MODES + (mode,):
                self.assertFalse(job_runs(expr, self.ctx(mode, admit)), (mode, admit))
        for mode in self.CASE:  # GitHub's == ignores case: the job starts and its Mode step stops it (next row)
            self.assertTrue(job_runs(expr, self.ctx(mode, mode.lower())), mode)

    def test_the_gate_mode_step_refuses_before_any_checkout_or_credential(self):
        steps = LANES_DOC["jobs"]["gate"]["steps"]
        st = step(LANES_DOC, "gate", "Mode (gate)")
        i = steps.index(st)
        self.assertEqual(i, 1)  # right after the ref check, before the job clock and the Engine checkout
        self.assertNotIn("if", st)
        self.assertNotIn("continue-on-error", st)
        self.assertEqual(st["env"], {"LANES_MODE": "${{ needs.tick.outputs.mode }}",
                                     "ADMIT_MODE": "${{ needs.admit.outputs.mode }}"})
        for earlier in steps[:i]:
            self.assertNotIn("uses", earlier)
            self.assertNotIn("secrets.", json.dumps(earlier))
        for mode in self.MODES:
            r = self.box.run_step(st, {"LANES_MODE": mode, "ADMIT_MODE": mode})
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), mode)
        for mode in self.BAD + self.CASE + ("selftest ", "Pass"):
            for admit in ("pass", mode):
                with self.subTest(mode=mode, admit=admit):
                    r = self.box.run_step(st, {"LANES_MODE": mode, "ADMIT_MODE": admit})
                    self.assertEqual((r.returncode, r.stdout, r.stderr), (1, self.MODE_ERR, ""))
        for mode, admit in (("dry-run", "pass"), ("pass", "dry-run"), ("selftest", "pass"), ("pass", "selftest"),
                            ("selftest", "dry-run"), ("pass", None), ("pass", ""), ("pass", "PASS"), ("pass", "pass ")):
            with self.subTest(mode=mode, admit=admit):
                r = self.box.run_step(st, {"LANES_MODE": mode, "ADMIT_MODE": admit})
                self.assertEqual((r.returncode, r.stdout, r.stderr), (1, self.MISMATCH_ERR, ""))
        # once it fails, no later checkout, setup or secret-holding step runs, even for a case variant that passed the
        # job `if:`, except the Private log, which checks admit's mode itself (R6DryRun rows)
        for mode in self.CASE + ("pass",):
            ran = [s.get("id") or s["name"] for s in steps[i + 1:]
                   if ("uses" in s or "secrets." in json.dumps(s)) and step_runs(s, self.ctx(mode), failed=True)]
            self.assertEqual(ran, ["privlog"], mode)

    def test_state_and_setup_run_only_for_their_modes(self):
        state, marker = step(LANES_DOC, "gate", "State (engine-state branch)"), step(LANES_DOC, "gate", "marker")
        setup = step(LANES_DOC, "gate", "Setup (gate)")
        self.assertEqual((state.get("if"), marker.get("if"), setup.get("if")), (self.STATE_IF, self.STATE_IF, self.SETUP_IF))
        self.assertEqual(marker["env"], {"LANES_MODE": "${{ needs.tick.outputs.mode }}"})
        self.assertEqual(setup["uses"], ENGINE_SETUP)
        want = {"pass": (True, True, True), "dry-run": (True, True, True), "selftest": (False, False, True)}
        for mode, exp in want.items():  # positive controls: selftest keeps Setup and never touches state
            self.assertEqual(tuple(step_runs(s, self.ctx(mode, mode)) for s in (state, marker, setup)), exp, mode)
            for s in (state, marker, setup):
                self.assertFalse(step_runs(s, self.ctx(mode, mode), failed=True), (mode, s["name"]))
        for mode in self.BAD:
            for s in (state, marker, setup):
                self.assertFalse(step_runs(s, self.ctx(mode)), (repr(mode), s["name"]))

    def test_the_marker_reads_the_data_repo_only_in_pass_and_dry_run(self):
        self.script("data_repo_cutover.py")
        for mode in ("pass", "dry-run"):
            r = self.run_named("gate", "marker", {"LANES_MODE": mode})
            self.assertEqual((r.returncode, r.stdout), (0, ""), (mode, r.stderr))
            self.assertEqual(self.argvs(), [["data_repo_cutover.py", "marker", "--root", "state"]], mode)
        for mode in self.BAD + self.CASE + ("selftest",):
            with self.subTest(mode=mode):
                r = self.run_named("gate", "marker", {"LANES_MODE": mode})
                self.assertEqual((r.returncode, r.stdout, r.stderr), (1, self.MARKER_ERR, ""))
                self.assertEqual(self.argvs(), [])


class TickWorkAndAct(FailClosedFixture):
    """Shield FB-15 / FB-16, Critic S1 / S2, Probe SOFT-1 / SOFT-2 (W_gate_work_unknown, AC1_act_lost_act_opens,
    P3_tick_act_output_lost): the gate job starts only on the tick's work == 'true', and the act job only on its
    act == 'true' or a successful publication. Rows evaluate the real job `if:` with every other prerequisite green and
    the value under test taken out of base_ctx() first. The hand-off rows run the real scan and act scan steps and give
    the jobs only what the tick's real output map resolves to (no synthetic needs.tick.outputs.* left over)."""
    MODES = GateMode.MODES
    # never 'true': missing, empty, false, 0, 1, yes, on, whitespace, junk. GitHub's == ignores case, so 'TRUE' passes an
    # `if:`; the scan and act scan steps write only true or false (the hand-off rows run them).
    NOT_TRUE = (None, "", "false", "0", "1", "yes", "on", "true ", " true", "true\n", "truex", "null", "*")
    PUBLISH_NOT_OK = ("skipped", "failure", "cancelled", None)  # None = no result

    @staticmethod
    def ctx(**vals):
        """base_ctx() with each needs.<job>.<rest> given as job__rest=value replaced (None = absent)."""
        c = base_ctx()
        for k, v in vals.items():
            name = "needs." + k.replace("__", ".")
            c.pop(name, None)
            if v is not None:
                c[name] = v
        return c

    @staticmethod
    def with_tick(outs, **extra):
        """base_ctx() with every needs.tick.outputs.* replaced by outs (the tick's resolved job outputs)."""
        c = {k: v for k, v in base_ctx().items() if not k.startswith("needs.tick.outputs.")}
        c.update({f"needs.tick.outputs.{k}": v for k, v in outs.items()})
        for k, v in extra.items():
            name = "needs." + k.replace("__", ".")
            c.pop(name, None)
            if v is not None:
                c[name] = v
        return c

    def test_the_gate_job_starts_only_when_work_is_true(self):
        gate = LANES_DOC["jobs"]["gate"]
        expr = str(gate["if"])
        self.assertIn("needs.tick.result == 'success' && needs.tick.outputs.work == 'true' &&", cond(gate))
        for mode in self.MODES:
            self.assertTrue(job_runs(expr, self.ctx(tick__outputs__work="true", tick__outputs__mode=mode,
                                                    admit__outputs__mode=mode)), mode)
            for work in self.NOT_TRUE:
                c = self.ctx(tick__outputs__work=work, tick__outputs__mode=mode, admit__outputs__mode=mode)
                self.assertFalse(job_runs(expr, c), (mode, work))

    def test_the_tick_work_output_is_the_scan_steps_and_opens_the_gate_only_when_true(self):
        self.assertEqual(LANES_DOC["jobs"]["tick"]["outputs"]["work"], "${{ steps.scan.outputs.work }}")
        self.assertEqual(step(LANES_DOC, "tick", "scan")["id"], "scan")
        self.assertEqual(readers("needs.tick.outputs.work"), [("gate", None, "if")])
        self.script("nogrok_final_gate.py")
        expr = str(LANES_DOC["jobs"]["gate"]["if"])
        for mode in self.MODES:
            for out, n in ((SCAN_REC + "\n", 1), (SCAN_REC.replace(": candidate", ": waiting (checks)") + "\n", 0), ("", 0)):
                with self.subTest(mode=mode, out=out):
                    r = self.run_named("tick", "scan", {"MODE": mode, "PR": "", "FAKE_STDOUT": out})
                    self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                    want = "true" if mode == "selftest" or n else "false"
                    self.assertEqual(self.box.outputs(), {"work": want})
                    sctx = {"steps.mode.outputs.mode": mode, "steps.mode.outputs.pr": "", "steps.ready.outputs.ok": "true",
                            "steps.scan.outputs.work": self.box.outputs()["work"], "steps.busy.outputs.gate": "false",
                            "steps.busy.outputs.plan": "false", "steps.busy.outputs.fix": "false"}
                    self.assertTrue(step_runs(step(LANES_DOC, "tick", "scan"), sctx))
                    outs = job_outputs("tick", sctx)
                    self.assertEqual(outs.get("work"), want)
                    c = self.with_tick(outs, admit__outputs__mode=mode)
                    self.assertEqual(job_runs(expr, c), want == "true", (mode, outs))
        # a lost scan output (the step never wrote it) resolves to '' and the gate stays shut
        outs = job_outputs("tick", {"steps.mode.outputs.mode": "pass", "steps.busy.outputs.gate": "false"})
        self.assertEqual(outs.get("work"), "")
        self.assertFalse(job_runs(expr, self.with_tick(outs)))

    def test_the_act_job_needs_act_true_or_a_successful_publication(self):
        act = LANES_DOC["jobs"]["act"]
        expr = str(act["if"])
        self.assertIn("(needs.tick.outputs.act == 'true' || (needs.publish.result == 'success' && needs.gate.result == 'success'))",
                      cond(act))
        for pub in self.PUBLISH_NOT_OK:
            # #1966 audit A8 (Shield FB-23): a failed or cancelled publish (or none) opens no act job; only a skipped one
            self.assertEqual(job_runs(expr, self.ctx(tick__outputs__act="true", publish__result=pub)), pub == "skipped", pub)
            for a in self.NOT_TRUE:
                self.assertFalse(job_runs(expr, self.ctx(tick__outputs__act=a, publish__result=pub)), (pub, a))
        for a in self.NOT_TRUE + ("true",):  # the publication route is the other opener
            self.assertTrue(job_runs(expr, self.ctx(tick__outputs__act=a, publish__result="success")), a)

    def test_the_tick_act_output_is_the_act_scan_steps(self):
        self.assertEqual(LANES_DOC["jobs"]["tick"]["outputs"]["act"], "${{ steps.act.outputs.act }}")
        self.assertEqual(step(LANES_DOC, "tick", "act")["id"], "act")
        self.assertEqual(readers("needs.tick.outputs.act"), [("act", None, "if")])
        self.script("nogrok_engine_proof.py")
        self.script("nogrok_engine_arm.py", ARGV_SCRIPT.replace('os.environ.get("FAKE_STDOUT", "")',
                                                                'os.environ.get("FAKE_ARM_OUT", "")'))
        expr = str(LANES_DOC["jobs"]["act"]["if"])
        # (PROOF count, arm dry run) -> act: a PROOF to post or a PR to arm is act=true, neither is act=false
        for proof, arm, want in (("1\n", "", "true"), ("0\n", ARM_REC + "\n", "true"), ("0\n", "", "false")):
            # the step counts whole records in arm-scan.log (written fresh each run); start each case with a fresh log
            log = os.path.join(self.box.log, "act-scan.log")
            if os.path.exists(log):
                os.remove(log)
            r = self.run_named("tick", "act", {"PR": "", "FAKE_STDOUT": proof, "FAKE_ARM_OUT": arm})
            self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
            self.assertEqual(self.box.outputs(), {"act": want}, (proof, arm))
            sctx = {"steps.mode.outputs.mode": "pass", "steps.mode.outputs.pr": "", "steps.ready.outputs.ok": "true",
                    "steps.act.outputs.act": want}
            self.assertTrue(step_runs(step(LANES_DOC, "tick", "act"), sctx))
            outs = job_outputs("tick", sctx)
            self.assertEqual(outs.get("act"), want)
            for pub in self.PUBLISH_NOT_OK + ("success",):
                with self.subTest(proof=proof, arm=arm, pub=pub):
                    # positive controls: act=true with publication skipped; act=false with publication success.
                    # #1966 audit A8: a failed or cancelled publish (or none) opens nothing, whatever act says
                    self.assertEqual(job_runs(expr, self.with_tick(outs, publish__result=pub)),
                                     (want == "true" and pub == "skipped") or pub == "success")
        # a lost act scan output resolves to '' and only a successful publication opens the act job
        outs = job_outputs("tick", {"steps.mode.outputs.mode": "pass", "steps.ready.outputs.ok": "true"})
        self.assertEqual(outs.get("act"), "")
        for pub in self.PUBLISH_NOT_OK:
            self.assertFalse(job_runs(expr, self.with_tick(outs, publish__result=pub)), pub)


REC_TIME = "2026-12-17T01:02:03-07:00"
# Engine's record lines at ENGINE_SHA: nogrok_final_gate.py and nogrok_engine_arm.py say() print "<time> <source>: <text>"
SCAN_REC = REC_TIME + " nogrok_final_gate: PR #1958 @ abcdef12: candidate"
ARM_REC = REC_TIME + " engine_arm: PR #1958 @ abcdef12: ready to arm"
# ARGV_SCRIPT that also writes FAKE_STDERR; ARM_SCRIPT is the same with its own FAKE_ARM_* names (two scripts, one step)
ERR_SCRIPT = ARGV_SCRIPT.replace("sys.exit(", 'sys.stderr.write(os.environ.get("FAKE_STDERR", ""))\nsys.exit(')
ARM_SCRIPT = (ERR_SCRIPT.replace('"FAKE_STDOUT"', '"FAKE_ARM_OUT"').replace('"FAKE_RC"', '"FAKE_ARM_RC"')
              .replace('"FAKE_STDERR"', '"FAKE_ARM_ERR"'))
SCOPE_ERR = "::error title=Run scope::the run scope is missing or does not match its PR; nothing runs\n"
ARM_STEP = "Arm auto-merge (gate-green, non-protected Writer PRs; scripts/nogrok_engine_arm.py)"


def eval_if(job):
    """A job `if:` in the evaluator's subset: chain's contains(fromJSON(...)) spelled out as the same string test."""
    return re.sub(r"""contains\(fromJSON\('\["success","skipped"\]'\), ([\w.]+)\)""",
                  r"(\1 == 'success' || \1 == 'skipped')", str(LANES_DOC["jobs"][job]["if"]))


def green_ctx(**vals):
    """base_ctx() plus what chain needs (chain on, act green, gate the only producer), each job__rest=value replaced
    (None = absent): every job that reads the tick's outputs runs on it."""
    c = base_ctx()
    c.update({"needs.admit.outputs.chain": "on", "needs.act.result": "success", "needs.plan.result": "skipped",
              "needs.fix.result": "skipped"})
    for k, v in vals.items():
        name = "needs." + k.replace("__", ".")
        c.pop(name, None)
        if v is not None:
            c[name] = v
    return c


class HandOffChain(FailClosedFixture):
    """#1966 final round: the whole job-to-job hand-off (admit -> tick -> gate -> plan -> publish -> act -> fix -> chain).
    Critic H1 / H2, Shield FB-20 (C28_act_ready_unknown, C29_fix_ready_unknown): act and fix need ready == 'true'.
    Shield FB-21: every job that reads the tick's outputs needs a green tick, and arming needs its Setup.
    Shield FB-19, Critic S1 / S2 (C31_publish_changed_unknown, *_changed_output_lost): publish and chain need the real
    changed and pushed outputs, exactly true. Shield FB-17 / FB-18 (W_arm_scan_suffix_wide, W_scan_candidate_suffix_wide):
    the two scans count only Engine's whole record lines from a run that exited 0. Shield FB-14: admit says the scope once;
    a lost PR or a lost scope is refused, never read as repo-wide. Rows run the real steps and resolve the real job-output
    maps; each value under test is taken out of the context first."""
    admit = AdmitBehaviour.admit
    BASE = AdmitBehaviour.BASE
    NOT_TRUE = TickWorkAndAct.NOT_TRUE
    OUTCOMES = ("success", "failure", "cancelled", "skipped", "", None)  # None = no outcome
    TICK_STEPS = ("gate", "plan", "publish", "act", "fix", "chain")  # every job that reads needs.tick.outputs
    # (job, step, the Engine script it runs on the scope): every step that carries SCOPEPIN
    SCOPED = (("tick", "Flow step (trio-wake rows for green non-draft PRs)", "nogrok_flow_step.py"),
              ("tick", "act", "nogrok_engine_arm.py"), ("tick", "plan", "nogrok_engine_plan.py"),
              ("tick", "fix", "nogrok_autofix.py"), ("tick", "scan", "nogrok_final_gate.py"),
              ("gate", "pass", "nogrok_final_gate.py"), ("act", "proof", "nogrok_engine_proof.py"),
              ("act", ARM_STEP, "nogrok_engine_arm.py"), ("fix", "round", "nogrok_autofix.py"))
    SCOPE_OK = (("repo", ""), ("pr", "1958"), ("pr", "1234567"), ("pr", "1"))
    # lost (None) or empty scope or PR, a PR on a repo scope, and every PR shape admit never writes
    SCOPE_BAD = ((None, ""), ("", ""), (None, "1958"), ("", "1958"), ("repo", "1958"), ("repo", "1234567"),
                 ("pr", ""), ("pr", None), ("pr", "0"), ("pr", "01958"), ("pr", "12345678"), ("pr", "19 58"),
                 ("pr", "1958 "), ("pr", "abc"), ("pr", "-1"), ("PR", "1958"), ("Repo", ""), ("repo ", ""),
                 ("pr ", "1958"), ("all", ""), ("pr:x", "1958"), ("off", ""), ("*", ""))

    # ------------------------------------------------------------------ ready (H1, H2, FB-20)
    def test_act_and_fix_start_only_on_ready_exactly_true(self):
        for job in ("act", "fix"):
            expr = str(LANES_DOC["jobs"][job]["if"])
            self.assertIn("needs.tick.outputs.ready == 'true'", cond(LANES_DOC["jobs"][job]))
            self.assertTrue(job_runs(expr, base_ctx()), job)  # control: every other prerequisite green
            for ready in self.NOT_TRUE:
                self.assertFalse(job_runs(expr, TickWorkAndAct.ctx(tick__outputs__ready=ready)), (job, ready))
        act = str(LANES_DOC["jobs"]["act"]["if"])
        for pub, a in (("success", "false"), ("skipped", "true"), ("success", "true")):  # each act opener on its own
            self.assertTrue(job_runs(act, TickWorkAndAct.ctx(publish__result=pub, tick__outputs__act=a)), (pub, a))
            for ready in self.NOT_TRUE:
                c = TickWorkAndAct.ctx(publish__result=pub, tick__outputs__act=a, tick__outputs__ready=ready)
                self.assertFalse(job_runs(act, c), (pub, a, ready))

    def test_ready_is_the_ready_steps_own_output_and_a_lost_one_shuts_act_and_fix(self):
        self.assertEqual(LANES_DOC["jobs"]["tick"]["outputs"]["ready"], "${{ steps.ready.outputs.ok }}")
        full = {"steps.mode.outputs.mode": "pass", "steps.mode.outputs.pr": "", "steps.mode.outputs.scope": "repo",
                "steps.ready.outputs.ok": "true", "steps.act.outputs.act": "true", "steps.fix.outputs.fix": "true",
                "steps.busy.outputs.fix": "false"}
        for job in ("act", "fix"):
            expr = str(LANES_DOC["jobs"][job]["if"])
            self.assertTrue(job_runs(expr, TickWorkAndAct.with_tick(job_outputs("tick", full))), job)
            for ok in (None, "", "false"):
                sctx = {k: v for k, v in full.items() if k != "steps.ready.outputs.ok"}
                if ok is not None:
                    sctx["steps.ready.outputs.ok"] = ok
                outs = job_outputs("tick", sctx)
                self.assertEqual(outs.get("ready"), ok or "")
                self.assertFalse(job_runs(expr, TickWorkAndAct.with_tick(outs)), (job, ok))

    # ------------------------------------------------------------------ a green tick (FB-21)
    def test_every_job_that_reads_the_tick_needs_a_green_tick(self):
        for job in self.TICK_STEPS:
            expr = eval_if(job)
            self.assertIn("needs.tick.result == 'success'", cond(LANES_DOC["jobs"][job]), job)
            self.assertTrue(job_runs(expr, green_ctx()), job)  # not vacuous
            for res in ("failure", "cancelled", "skipped", "", None):
                for needs_ok in (True, False):  # with or without GitHub's implicit success()
                    self.assertFalse(job_runs(expr, green_ctx(tick__result=res), needs_ok=needs_ok), (job, res))

    def test_arming_needs_its_setup_as_well_as_the_marker(self):
        setup, arm = step(LANES_DOC, "act", "setup"), step(LANES_DOC, "act", ARM_STEP)
        self.assertEqual((setup["name"], setup["uses"]), ("Setup (read)", ENGINE_SETUP))
        self.assertEqual(arm["if"], "!cancelled() && steps.marker.outcome == 'success' && steps.setup.outcome == 'success'")
        keys = [step_key(s) for s in LANES_DOC["jobs"]["act"]["steps"]]
        self.assertLess(keys.index("setup"), keys.index("proof"))
        self.assertEqual(keys.index(ARM_STEP), keys.index("proof") + 1)
        for marker in self.OUTCOMES:
            for su in self.OUTCOMES:
                ctx = {k: v for k, v in (("steps.marker.outcome", marker), ("steps.setup.outcome", su)) if v is not None}
                want = marker == "success" and su == "success"
                for failed in (False, True):  # a failed PROOF in between still lets a set-up job arm
                    self.assertEqual(step_runs(arm, ctx, failed=failed), want, (marker, su, failed))
                    self.assertFalse(step_runs(arm, ctx, failed=failed, cancelled=True), (marker, su, failed))
        # walked with GitHub's rules: a failed Setup runs neither PROOF nor arming; a failed PROOF still arms
        ran = simulate("act", fail_key="setup")
        self.assertIn("setup", ran)
        self.assertNotIn("proof", ran)
        self.assertNotIn(ARM_STEP, ran)
        self.assertIn(ARM_STEP, simulate("act", fail_at="nogrok_engine_proof.py"))
        self.assertIn(ARM_STEP, simulate("act"))

    # ------------------------------------------------------------------ changed and pushed (FB-19, S1, S2)
    def test_publish_needs_changed_and_pushed_exactly_true(self):
        expr = str(LANES_DOC["jobs"]["publish"]["if"])
        self.assertTrue(job_runs(expr, green_ctx()))
        for v in self.NOT_TRUE + ("TRUE-x", "false "):
            for k in ("changed", "pushed"):
                self.assertFalse(job_runs(expr, green_ctx(**{f"gate__outputs__{k}": v})), (k, v))
        self.assertFalse(job_runs(expr, green_ctx(gate__outputs__changed=None, gate__outputs__pushed=None)))

    def test_the_real_changed_and_pushed_maps_feed_publish_and_chain(self):
        both = {"steps.pack.outputs.changed": "true", "steps.persist.outputs.pushed": "true"}
        for job in ("gate", "plan", "fix"):
            for lost in (None, "steps.pack.outputs.changed", "steps.persist.outputs.pushed"):
                sctx = {k: v for k, v in both.items() if k != lost}
                outs = job_outputs(job, sctx)
                want = {"changed": "" if lost == "steps.pack.outputs.changed" else "true",
                        "pushed": "" if lost == "steps.persist.outputs.pushed" else "true"}
                self.assertEqual(outs, want, (job, lost))
                # this job is the only producer of this run's work: its own outputs decide chain (and gate's, publish)
                vals = {"gate__result": "skipped", "gate__outputs__changed": None, "gate__outputs__pushed": None,
                        f"{job}__result": "success"}
                vals.update({f"{job}__outputs__{k}": v for k, v in outs.items()})
                c = green_ctx(**vals)
                self.assertEqual(job_runs(eval_if("chain"), c), lost is None, (job, lost))
                if job == "gate":
                    self.assertEqual(job_runs(str(LANES_DOC["jobs"]["publish"]["if"]), c), lost is None, lost)

    # ------------------------------------------------------------------ the two scans (FB-17, FB-18)
    SCAN_LOOKALIKE = (SCAN_REC + " (x)", SCAN_REC + " rejected", SCAN_REC + "?", "note: " + SCAN_REC, "#1958: candidate",
                      SCAN_REC.replace("PR #1958", "PR #0"), SCAN_REC.replace("PR #1958", "PR #x"),
                      SCAN_REC.replace("abcdef12", "XYZ"), SCAN_REC.replace(REC_TIME + " ", ""),
                      "Traceback: nogrok_final_gate: candidate", SCAN_REC.replace("nogrok_final_gate", "other_tool"))

    def test_the_gate_scan_counts_only_engines_whole_candidate_records_on_stdout(self):
        self.script("nogrok_final_gate.py", ERR_SCRIPT)
        expr = str(LANES_DOC["jobs"]["gate"]["if"])
        rows = [(SCAN_REC + "\n", "", 1), ("", SCAN_REC + "\n", 0), (SCAN_REC + "\n" + SCAN_REC + " (x)\n", "", 1)]
        rows += [(line + "\n", "", 0) for line in self.SCAN_LOOKALIKE]
        for mode in ("pass", "dry-run"):
            for out, err, n in rows:
                with self.subTest(mode=mode, out=out, err=err):
                    r = self.run_named("tick", "scan", {"MODE": mode, "PR": "", "SCOPE": "repo", "FAKE_STDOUT": out,
                                                        "FAKE_STDERR": err})
                    self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                    self.assertIn(f"scan: {n} candidate(s), ", r.stdout)
                    want = "true" if n else "false"
                    self.assertEqual(self.box.outputs(), {"work": want})
                    sctx = {"steps.mode.outputs.mode": mode, "steps.ready.outputs.ok": "true",
                            "steps.scan.outputs.work": want, "steps.busy.outputs.gate": "false"}
                    c = TickWorkAndAct.with_tick(job_outputs("tick", sctx), admit__outputs__mode=mode)
                    self.assertEqual(job_runs(expr, c), n > 0)

    ARM_LOOKALIKE = (ARM_REC + " later", ARM_REC + "?", "note: " + ARM_REC, "#1958: ready to arm",
                     ARM_REC.replace("PR #1958", "PR #0"), ARM_REC.replace("abcdef12", "XYZ"),
                     REC_TIME + " engine_arm: 1 PR(s) ready to arm (list only, nothing armed)",
                     "Traceback: engine_arm: ready to arm", ARM_REC.replace("engine_arm", "other_tool"))

    def test_the_act_scan_fails_closed_and_counts_only_whole_arm_records(self):
        self.script("nogrok_engine_proof.py", ERR_SCRIPT)
        self.script("nogrok_engine_arm.py", ARM_SCRIPT)
        expr = str(LANES_DOC["jobs"]["act"]["if"])
        R = ARM_REC + "\n"
        rows = [  # (PROOF count stdout, its exit, its stderr, arm dry run stdout, its exit, its stderr, PROOFs, arms)
            ("0\n", "0", "", R, "0", "", 0, 1),             # positive control: a whole record from a clean dry run
            ("1\n", "0", "", "", "0", "", 1, 0),            # positive control: a PROOF to post
            ("0\n", "0", "", R + ARM_REC + " later\n", "0", "", 0, 1),
            ("0\n", "0", "", R, "3", "", 0, 0),             # a record, then the dry run failed
            ("0\n", "0", "", R, "1", "", 0, 0),
            ("0\n", "0", "", "", "0", R, 0, 0),             # a record on the arm's stderr only (a diagnostic)
            ("0\n", "0", R, "", "0", "", 0, 0),             # a record on the PROOF count's stderr only
            ("2\n", "1", "", "", "0", "", 0, 0),            # a count, then the PROOF count failed
            ("2\n", "2", "", R, "0", "", 0, 1),             # a failed count does not cancel a clean arm record
        ] + [("0\n", "0", "", line + "\n", "0", "", 0, 0) for line in self.ARM_LOOKALIKE]
        for pout, prc, perr, aout, arc, aerr, p, a in rows:
            with self.subTest(pout=pout, prc=prc, perr=perr, aout=aout, arc=arc, aerr=aerr):
                r = self.run_named("tick", "act", {"PR": "", "SCOPE": "repo", "FAKE_STDOUT": pout, "FAKE_RC": prc,
                                                   "FAKE_STDERR": perr, "FAKE_ARM_OUT": aout, "FAKE_ARM_RC": arc,
                                                   "FAKE_ARM_ERR": aerr})
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertIn(f"act: {p} PR(s) need a PROOF, {a} ready to arm\n", r.stdout)
                want = "true" if p or a else "false"
                self.assertEqual(self.box.outputs(), {"act": want})
                sctx = {"steps.mode.outputs.mode": "pass", "steps.ready.outputs.ok": "true", "steps.act.outputs.act": want}
                outs = job_outputs("tick", sctx)
                for pub in TickWorkAndAct.PUBLISH_NOT_OK:  # PROOF zero and publication skipped: only the scan opens act
                    # #1966 audit A8: and only past a publish that was skipped (a failed or cancelled one opens nothing)
                    self.assertEqual(job_runs(expr, TickWorkAndAct.with_tick(outs, publish__result=pub)),
                                     want == "true" and pub == "skipped")

    def test_plan_and_chain_start_only_on_ready_exactly_true(self):
        # the sweep (plan.if / chain.if tick.ready): a ready tick, like act and fix
        for job in ("plan", "chain"):
            expr = eval_if(job)
            self.assertTrue(job_runs(expr, green_ctx()), job)
            for ready in self.NOT_TRUE:
                self.assertFalse(job_runs(expr, green_ctx(tick__outputs__ready=ready)), (job, ready))

    def test_chain_needs_each_stage_it_counts_green(self):
        # the sweep (chain's producer results, its publish and act terms): a producer that wrote changed and pushed but
        # did not succeed queues nothing, and neither does a failed or cancelled publish or act
        expr = eval_if("chain")
        for job in ("gate", "plan", "fix"):
            vals = {"gate__result": "skipped", "gate__outputs__changed": None, "gate__outputs__pushed": None,
                    f"{job}__outputs__changed": "true", f"{job}__outputs__pushed": "true"}
            self.assertTrue(job_runs(expr, green_ctx(**dict(vals, **{f"{job}__result": "success"}))), job)
            for res in ("failure", "cancelled", "skipped", "", None):
                self.assertFalse(job_runs(expr, green_ctx(**dict(vals, **{f"{job}__result": res}))), (job, res))
        for job in ("publish", "act"):
            for res in ("success", "skipped"):
                self.assertTrue(job_runs(expr, green_ctx(**{f"{job}__result": res})), (job, res))
            for res in ("failure", "cancelled", "", None):
                self.assertFalse(job_runs(expr, green_ctx(**{f"{job}__result": res})), (job, res))

    def test_the_plan_scan_counts_only_a_whole_work_line(self):
        # the sweep (sweep:sed:plan_work_no_caret / _no_dollar): plan=true opens the plan job (write token)
        self.script("nogrok_engine_plan.py")
        for out, want in (("work=2\n", "true"), ("work=0\n", "false"), ("xwork=2\n", "false"), ("work=2x\n", "false"),
                          ("work=\n", "false"), ("note: work=2\n", "false"), ("work=2 \n", "false"), ("1work=2\n", "false"),
                          ("", "false")):
            with self.subTest(out=out):
                r = self.run_named("tick", "plan", {"PR": "", "SCOPE": "repo", "HAS_WRITE_TOKEN": "true",
                                                    "FAKE_STDOUT": out})
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertEqual(self.box.outputs(), {"plan": want})

    def test_the_wake_count_takes_only_whole_warning_lines(self):
        # the sweep (wake_no_caret): only Engine's own ::warning lines raise the public WAKE annotation
        self.script("engine_state.py", ARGV_SCRIPT)
        for out, n in (("::warning title=Engine WAKE (x)::a\n", 1), ("note ::warning title=x::y\n", 0), ("", 0)):
            for job in ("tick", "publish", "fix"):
                with self.subTest(job=job, out=out):
                    wake = os.path.join(self.box.log, "wake.log")  # the step appends: a fresh log per run
                    if os.path.exists(wake):
                        os.remove(wake)
                    r = self.run_named(job, "WAKE lines", {"FAKE_STDOUT": out})
                    self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                    self.assertEqual(f"::warning title=Engine WAKE ({job})::" in r.stdout, n > 0, r.stdout)
                    if n:
                        self.assertIn(f"::warning title=Engine WAKE ({job})::{n} alert line(s)", r.stdout)

    def test_a_chained_dispatch_reads_chained_from_its_input(self):
        # Critic S4 / Probe SOFT-1 (C4_dispatch_chained_lost): the real admit env map hands the dispatch's chained input
        # on. A chained run with MYTHOS_ENGINE_SCHEDULE off exits without work (nothing enabled); a plain one is admitted.
        r, gate = dispatch_admit(self.box, "pass", "", chained="true")
        self.assertEqual((r.returncode, gate.get("enabled")), (0, None), (r.stdout, r.stderr))
        self.assertIn("MYTHOS_ENGINE_SCHEDULE is not on; exiting without work", r.stdout)
        for chained in ("", "false"):
            r, gate = dispatch_admit(self.box, "pass", "", chained=chained)
            self.assertEqual((r.returncode, gate.get("enabled"), gate.get("scope")), (0, "true", "repo"), chained)

    # ------------------------------------------------------------------ the scope (FB-14)
    def test_admit_says_the_scope_once(self):
        self.assertEqual(LANES_DOC["jobs"]["admit"]["outputs"]["scope"], "${{ steps.gate.outputs.scope }}")
        for mode in ("pass", "dry-run", "selftest"):
            for pr in PrScopeHandOff.PRS:
                r, gate = dispatch_admit(self.box, mode, pr)
                self.assertEqual((r.returncode, gate.get("pr"), gate.get("scope")), (0, pr, "pr" if pr else "repo"),
                                 (mode, pr, r.stdout, r.stderr))
        live = {"MYTHOS_LANES_HOST": "writer", "MYTHOS_ENGINE_SCHEDULE": "on", "MYTHOS_ENGINE_CHAIN": "on"}
        for kw in ({"EVENT": "schedule"}, {"EVENT": "workflow_dispatch", "MODE": "pass", "CHAINED": "true"}):
            r, gate = self.admit(live, **kw)
            self.assertEqual((r.returncode, gate.get("enabled"), gate.get("pr"), gate.get("scope")),
                             (0, "true", "", "repo"), (kw, r.stdout, r.stderr))
        r, gate = self.admit(live, EVENT="workflow_dispatch", MODE="pass", PR="12345678")  # admit's own refusal
        self.assertEqual((r.returncode, gate.get("scope")), (1, None))

    def test_the_scope_hand_off_is_pinned(self):
        self.assertEqual(LANES_DOC["jobs"]["tick"]["outputs"]["scope"], "${{ steps.mode.outputs.scope }}")
        self.assertEqual(step(LANES_DOC, "tick", "mode")["env"]["IN_SCOPE"], "${{ needs.admit.outputs.scope }}")
        self.assertEqual(readers("needs.admit.outputs.scope"), [("tick", "mode", "env IN_SCOPE")] + ADMIT_READERS("SCOPE"))
        self.assertEqual(readers("steps.mode.outputs.scope"), [
            ("tick", self.SCOPED[0][1], "env SCOPE"), ("tick", "act", "env SCOPE"), ("tick", "plan", "env SCOPE"),
            ("tick", "plan", "if"), ("tick", "fix", "env SCOPE"), ("tick", "Publish mythos/final-gate", "if"),
            ("tick", "scan", "env SCOPE")])
        self.assertEqual(readers("needs.tick.outputs.scope"), [
            ("gate", "pass", "env SCOPE"), ("plan", None, "if"), ("publish", None, "if"), ("act", "proof", "env SCOPE"),
            ("act", ARM_STEP, "env SCOPE"), ("fix", "round", "env SCOPE"), ("chain", None, "if")])
        for name, n in (("needs.admit.outputs.scope", 13), ("steps.mode.outputs.scope", 8), ("needs.tick.outputs.scope", 7)):
            self.assertEqual(len(re.findall(re.escape(name) + r"\b", LANES_TEXT)), n, name)  # readers + the output map
        # every step that hands an Engine script the PR carries SCOPEPIN, the same text, before any Engine script runs
        found = sorted((job, step_key(st)) for _, job, st in steps_with_block("SCOPEPIN"))
        self.assertEqual(found, sorted((j, step_key(step(LANES_DOC, j, k))) for j, k, _ in self.SCOPED))
        with_pr = sorted((job, step_key(st)) for job, _, st in all_steps(LANES_DOC)
                         if job != "admit" and "PR" in (st.get("env") or {}))  # admit reads the dispatch input
        self.assertEqual(with_pr, found)
        self.assertEqual(sorted((job, step_key(st)) for job, _, st in all_steps(LANES_DOC)
                                if '${PR:+--pr "$PR"}' in str(st.get("run") or "")),
                         [f for f in found if f != ("tick", "plan")])
        blocks = {between(st["run"], "# SCOPEPIN-BEGIN", "# SCOPEPIN-END") for _, _, st in steps_with_block("SCOPEPIN")}
        self.assertEqual(len(blocks), 1)
        for job, key, script in self.SCOPED:
            st = step(LANES_DOC, job, key)
            src = "${{ steps.mode.outputs.%s }}" if job == "tick" else "${{ needs.tick.outputs.%s }}"
            self.assertEqual((st["env"]["PR"], st["env"]["SCOPE"]), (src % "pr", src % "scope"), (job, key))
            self.assertEqual((st["env"]["ADMIT_PR"], st["env"]["ADMIT_SCOPE"]),
                             ("${{ needs.admit.outputs.pr }}", "${{ needs.admit.outputs.scope }}"), (job, key))  # A6
            run = st["run"]
            self.assertLess(run.index("# SCOPEPIN-END"), INVOKE.search(run).start(), (job, key))

    def test_the_tick_refuses_a_scope_that_does_not_match_its_pr(self):
        self.script("engine_host.py")
        for scope, pr in self.SCOPE_OK:
            r = self.run_named("tick", "mode", {"IN_MODE": "pass", "IN_PR": pr, "IN_SCOPE": scope, "FAKE_STDOUT": "actions\n"})
            self.assertEqual(r.returncode, 0, (scope, pr, r.stdout, r.stderr))
            self.assertEqual(self.box.outputs(), {"mode": "pass", "pr": pr, "scope": scope})
            self.assertEqual(len(self.argvs()), 1)
        for scope, pr in self.SCOPE_BAD:
            with self.subTest(scope=scope, pr=pr):
                r = self.run_named("tick", "mode", {"IN_MODE": "pass", "IN_PR": pr, "IN_SCOPE": scope,
                                                    "FAKE_STDOUT": "actions\n"})
                self.assertEqual((r.returncode, r.stdout, r.stderr), (1, SCOPE_ERR, ""))
                self.assertEqual(self.box.outputs(), {})
                self.assertEqual(self.argvs(), [])  # engine_host.py never ran

    def test_every_scoped_step_refuses_a_scope_that_does_not_match_its_pr(self):
        for _, _, script in self.SCOPED:
            self.script(script)
        self.script("nogrok_engine_proof.py")
        for job, key, script in self.SCOPED:
            for scope, pr in self.SCOPE_OK[:2]:  # controls: the step goes on to its Engine script
                r = self.run_named(job, key, {"PR": pr, "SCOPE": scope, "FAKE_STDOUT": "0\n"})
                self.assertEqual(r.returncode, 0, (job, key, scope, pr, r.stdout, r.stderr))
                self.assertNotIn("title=Run scope", r.stdout)
                self.assertEqual(any(a[0] == script for a in self.argvs()), not (key == "plan" and pr), (job, key, pr))
            for scope, pr in self.SCOPE_BAD:
                with self.subTest(job=job, key=key, scope=scope, pr=pr):
                    r = self.run_named(job, key, {"PR": pr, "SCOPE": scope, "FAKE_STDOUT": "0\n"})
                    self.assertEqual((r.returncode, r.stdout), (1, SCOPE_ERR), r.stderr)
                    self.assertEqual(self.argvs(), [])  # no Engine script ran

    def test_the_unscoped_stages_need_scope_repo_and_no_pr(self):
        for job in ("plan", "publish", "chain"):
            expr = eval_if(job)
            self.assertTrue(job_runs(expr, green_ctx()), job)
            for scope in (None, "", "pr", "all", "off", "*"):
                self.assertFalse(job_runs(expr, green_ctx(tick__outputs__scope=scope)), (job, scope))
            for scope in ("repo", "pr"):
                self.assertFalse(job_runs(expr, green_ctx(tick__outputs__scope=scope, tick__outputs__pr="1958")), job)
        for key in ("plan", "Publish mythos/final-gate"):
            st = step(LANES_DOC, "tick", key)
            self.assertTrue(step_runs(st, base_ctx()), key)
            for scope in (None, "", "pr", "all", "off", "*"):
                c = {k: v for k, v in base_ctx().items() if k != "steps.mode.outputs.scope"}
                if scope is not None:
                    c["steps.mode.outputs.scope"] = scope
                self.assertFalse(step_runs(st, c), (key, scope))
                self.assertFalse(step_runs(st, dict(c, **{"steps.mode.outputs.pr": "1958"})), (key, scope))

    def test_a_lost_pr_or_scope_is_refused_from_admit_to_every_consumer(self):
        for _, _, script in self.SCOPED:
            self.script(script)
        self.script("engine_host.py")
        self.script("nogrok_engine_proof.py")
        mode_env = step(LANES_DOC, "tick", "mode")["env"]
        for pr in PrScopeHandOff.PRS:
            r, gate = dispatch_admit(self.box, "pass", pr)
            self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
            admit_outs = job_outputs("admit", {f"steps.gate.outputs.{k}": v for k, v in gate.items()})
            self.assertEqual((admit_outs["pr"], admit_outs["scope"]), (pr, "pr" if pr else "repo"))
            for lost in (None, "pr", "scope"):
                # admit -> tick: GitHub resolves a lost output to ''
                actx = {f"needs.admit.outputs.{k}": ("" if k == lost else v) for k, v in admit_outs.items()}
                env = {k: actx.get(ref_of(v), "") for k, v in mode_env.items()}
                r = self.run_named("tick", "mode", dict(env, FAKE_STDOUT="actions\n"))
                refused = lost == "scope" or (lost == "pr" and pr != "")
                with self.subTest(pr=pr, lost=lost, hop="admit->tick"):
                    self.assertEqual(r.returncode, 1 if refused else 0, (r.stdout, r.stderr))
                    self.assertEqual(SCOPE_ERR in r.stdout, refused)
                if refused:
                    self.assertEqual(self.box.outputs(), {})
                    continue
                tick_outs = job_outputs("tick", {f"steps.mode.outputs.{k}": v for k, v in self.box.outputs().items()})
                self.argvs()
                # tick -> its own steps and every job that reads it
                for tlost in ("pr", "scope"):
                    gone = tlost == "scope" or pr != ""
                    sctx = dict(base_ctx(), **{f"steps.mode.outputs.{k}": ("" if k == tlost else v)
                                               for k, v in (("pr", tick_outs["pr"]), ("scope", tick_outs["scope"]))})
                    nctx = dict(green_ctx(), **{f"needs.tick.outputs.{k}": ("" if k == tlost else tick_outs[k])
                                                for k in ("mode", "pr", "scope")})
                    for job, key, script in self.SCOPED:
                        ctx = sctx if job == "tick" else nctx
                        st = step(LANES_DOC, job, key)
                        extra = {n: ctx.get(ref_of(st["env"][n]), "") for n in ("PR", "SCOPE")}
                        with self.subTest(pr=pr, lost=tlost, job=job, key=key):
                            r = self.run_named(job, key, dict(extra, FAKE_STDOUT="0\n"))
                            self.assertEqual((r.returncode, SCOPE_ERR in r.stdout), (1, True) if gone else (0, False),
                                             (r.stdout, r.stderr))
                            if gone:
                                self.assertEqual(self.argvs(), [])
                            self.argvs()
                    for job in ("plan", "publish", "chain"):  # repo-wide only on a whole repo-wide hand-off
                        self.assertEqual(job_runs(eval_if(job), nctx), not gone and pr == "", (pr, tlost, job))
                    for key in ("plan", "Publish mythos/final-gate"):
                        self.assertEqual(step_runs(step(LANES_DOC, "tick", key), sctx), not gone and pr == "",
                                         (pr, tlost, key))


# ================================================================ #1966 audit round (r66h AUDIT.md A1-A11, S-a..S-d)
# Engine's record times at ENGINE_SHA are isoformat(timespec=seconds) with the offset; its shas are head[:8].
TIMES_OK = ("2026-12-17T01:02:03-07:00", "2026-12-17T01:02:03+05:30", "2026-01-01T00:00:00+00:00")
TIMES_BAD = ("2026-12-17T01:02:03", "2026-12-17T01:02:03Z", "2026-12-17", "junk", "2026-12-17T01:02:03+0700",
             "2026-12-17T01:02:03.123456-07:00", "2026-12-17T1:02:03-07:00", "26-12-17T01:02:03-07:00",
             "2026-12-17T01:02:03-07", "x2026-12-17T01:02:03-07:00", "2026-12-17 01:02:03-07:00")
SHAS_BAD = ("abcdef1", "abcdef123", "abcdef12" * 5, "ABCDEF12", "abcdeg12", "")
ID_ERR = "::error title=Run scope::the PR or scope is not the one admit admitted; nothing runs\n"
# prints FAKE_GONE_OUT, then replaces the step's record file $LANES_LOG/$FAKE_GONE with a directory: grep exits 2 on it
GONE_SCRIPT = r"""import os, sys
sys.stdout.write(os.environ.get("FAKE_GONE_OUT", ""))
sys.stdout.flush()
p = os.path.join(os.environ["LANES_LOG"], os.environ["FAKE_GONE"])
os.unlink(p)
os.mkdir(p)
sys.exit(0)
"""
PRE_STUBS = {  # A11: the preflight heredocs' imports, failing on demand
    "nogrok_exec.py": ("import os, sys\ndef launch_ok(run=False):\n    return os.environ.get('FAKE_LAUNCH_OK') == '1'\n"
                       "if __name__ == '__main__':\n    print('selftest')\n    sys.exit(int(os.environ.get('FAKE_EXEC_RC', '0')))\n"),
    "nogrok_final_gate.py": ("import os\ndef config():\n    return {'parallel': os.environ.get('FAKE_PARALLEL') == '1', "
                             "'max_concurrent': 2}\ndef group_pidfd_ok():\n    return os.environ.get('FAKE_PIDFD') == '1'\n"),
    "nogrok_probe_tools.py": ("import os\ndef claude_bin():\n    return 'claude'\ndef preflight(root, home, cbin, tag):\n"
                              "    return os.environ.get('FAKE_PT_OK') == '1', ['boundary-x']\n"),
}


def tick_green(**outs):
    """The step context of a green repo-wide pass tick with work of every kind and nothing busy; each
    steps.<id>.outputs.<name> given as id__name=value replaced (None = the step never wrote it)."""
    sctx = {"steps.mode.outputs.mode": "pass", "steps.mode.outputs.pr": "", "steps.mode.outputs.scope": "repo",
            "steps.ready.outputs.ok": "true", "steps.scan.outputs.work": "true", "steps.act.outputs.act": "true",
            "steps.plan.outputs.plan": "true", "steps.fix.outputs.fix": "true", "steps.busy.outputs.gate": "false",
            "steps.busy.outputs.plan": "false", "steps.busy.outputs.fix": "false"}
    for k, v in outs.items():
        name = "steps." + k.replace("__", ".outputs.", 1)
        sctx.pop(name, None)
        if v is not None:
            sctx[name] = v
    return sctx


def through_tick(sctx, **vals):
    """green_ctx(**vals) whose needs.tick.outputs.* are exactly what the tick's real output map resolves sctx to."""
    c = {k: v for k, v in green_ctx(**vals).items() if not k.startswith("needs.tick.outputs.")}
    c.update({f"needs.tick.outputs.{k}": v for k, v in job_outputs("tick", sctx).items()})
    return c


class AuditChain(FailClosedFixture):
    """#1966 audit round (r66h AUDIT.md): the whole hand-off admit -> tick -> gate -> plan -> publish -> act -> fix -> chain.
    A1 plan=true only (Critic H6); A2 / A3 the plan scan's failed exit and its stdout-only, exactly-one work line
    (Critic H3 / H4, Shield FB-24); A4 / A5 the gate and act scans' exit, grep errors and exact records (Critic H5 / S2,
    Shield FB-17 / FB-18); A6 admit's own PR and scope at every scoped step and unscoped stage (Shield FB-14); A7 publish
    needs a green gate (FB-22); A8 act needs gate and publish each succeeded or skipped (FB-23); A10 the busy enumeration
    fails closed (FB-27); A11 the preflight checks hold under python -O (FB-28); S-b the tick scope is written after the
    host call; S-c admit's fix / chain switches and act / chain mode. Every row runs the real step or the real `if:`."""
    admit = AdmitBehaviour.admit
    BASE = AdmitBehaviour.BASE

    # ------------------------------------------------------------------ A1
    def test_a1_the_plan_job_starts_only_on_plan_exactly_true_through_the_tick_map(self):
        self.assertEqual(LANES_DOC["jobs"]["tick"]["outputs"]["plan"], "${{ steps.plan.outputs.plan }}")
        expr = eval_if("plan")
        self.assertTrue(job_runs(expr, through_tick(tick_green())))  # control: plan=true from the plan scan step
        # never 'true' (GitHub's == ignores case, so TRUE would pass: the plan scan writes only true or false, A2 rows)
        for v in TickWorkAndAct.NOT_TRUE + ("TRUE-x", "false ", "2"):
            with self.subTest(plan=v):
                self.assertFalse(job_runs(expr, through_tick(tick_green(plan__plan=v))))

    # ------------------------------------------------------------------ A2 / A3
    PLAN_ROWS = (  # (stdout, stderr, exit, plan, the warning it prints or None)
        ("work=2\n", "", "0", "true", None),
        ("work=2\n", "", "3", "false", "::warning title=Plan scan::failed (exit 3); no plan job this tick"),
        ("work=2\n", "", "1", "false", "::warning title=Plan scan::failed (exit 1); no plan job this tick"),
        ("", "work=2\n", "0", "false", "::warning title=Plan scan::0 work lines, not exactly one; no plan job this tick"),
        ("work=0\n", "work=2\n", "0", "false", None),
        ("work=2\nwork=2\n", "", "0", "false", "::warning title=Plan scan::2 work lines, not exactly one"),
        ("work=0\nwork=2\n", "", "0", "false", "::warning title=Plan scan::2 work lines, not exactly one"),
        ("work=2\nwork=0\n", "", "0", "false", "::warning title=Plan scan::2 work lines, not exactly one"),
        ("work=0\n", "", "0", "false", None),
        ("", "", "0", "false", "::warning title=Plan scan::0 work lines, not exactly one"),
        ("note: 1 issue\nwork=3\n", "work=9\n", "0", "true", None),
        # one whole work line beside lookalikes: only the whole line is read (the sed's own ^ and $ anchors)
        ("xwork=5\nwork=2\n", "", "0", "true", None), ("work=2\nwork=7x\n", "", "0", "true", None),
        ("xwork=5\nwork=0\n", "", "0", "false", None),
    )

    def test_a2_a3_the_plan_scan_takes_one_work_line_from_the_stdout_of_a_clean_run(self):
        self.script("nogrok_engine_plan.py", ERR_SCRIPT)
        expr = eval_if("plan")
        for out, err, rc, want, warn in self.PLAN_ROWS:
            with self.subTest(out=out, err=err, rc=rc):
                r = self.run_named("tick", "plan", {"PR": "", "SCOPE": "repo", "HAS_WRITE_TOKEN": "true",
                                                    "FAKE_STDOUT": out, "FAKE_STDERR": err, "FAKE_RC": rc})
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertEqual(self.box.outputs(), {"plan": want})
                self.assertEqual("::warning title=Plan scan::" in r.stdout, warn is not None, r.stdout)
                if warn:
                    self.assertIn(warn, r.stdout)
                self.assertEqual(job_runs(expr, through_tick(tick_green(plan__plan=self.box.outputs()["plan"]))),
                                 want == "true")
        # the scan's stderr is kept in the private log and never parsed
        with open(os.path.join(self.box.log, "plan-scan-err.log")) as f:
            self.assertIn("work=9", f.read())

    def test_a3_an_unreadable_plan_scan_log_is_no_plan_job(self):
        self.script("nogrok_engine_plan.py", GONE_SCRIPT)
        r = self.run_named("tick", "plan", {"PR": "", "SCOPE": "repo", "HAS_WRITE_TOKEN": "true",
                                            "FAKE_GONE": "plan-scan.log", "FAKE_GONE_OUT": "work=2\n"})
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(self.box.outputs(), {"plan": "false"})
        self.assertIn("::warning title=Plan scan::its output cannot be read (grep exit 2); no plan job this tick", r.stdout)

    # ------------------------------------------------------------------ A4 / A5 (gate scan)
    def gate_opens(self, mode, outs_written):
        sctx = {"steps.mode.outputs.mode": mode, "steps.ready.outputs.ok": "true", "steps.busy.outputs.gate": "false"}
        sctx.update({f"steps.scan.outputs.{k}": v for k, v in outs_written.items()})
        c = TickWorkAndAct.with_tick(job_outputs("tick", sctx), admit__outputs__mode=mode)
        return job_runs(str(LANES_DOC["jobs"]["gate"]["if"]), c)

    def test_a4_a_failed_gate_scan_fails_the_step_and_opens_no_gate(self):
        self.script("nogrok_final_gate.py", ERR_SCRIPT)
        for mode in ("pass", "dry-run"):
            for rc in ("0", "1", "3"):
                with self.subTest(mode=mode, rc=rc):
                    r = self.run_named("tick", "scan", {"MODE": mode, "PR": "", "SCOPE": "repo",
                                                        "FAKE_STDOUT": SCAN_REC + "\n", "FAKE_RC": rc})
                    if rc == "0":  # control: the same record from a clean run opens the gate job
                        self.assertEqual((r.returncode, self.box.outputs()), (0, {"work": "true"}), (r.stdout, r.stderr))
                        self.assertTrue(self.gate_opens(mode, self.box.outputs()))
                        continue
                    self.assertEqual((r.returncode, self.box.outputs()), (1, {}), (r.stdout, r.stderr))
                    self.assertIn(f"::error title=Scan::the final-gate scan exited {rc}; nothing counted, no gate job "
                                  "this tick", r.stdout)
                    self.assertNotIn("candidate(s)", r.stdout)
                    self.assertFalse(self.gate_opens(mode, self.box.outputs()))

    def test_a4_an_unreadable_gate_scan_record_file_fails_the_step(self):
        self.script("nogrok_final_gate.py", GONE_SCRIPT)
        r = self.run_named("tick", "scan", {"MODE": "pass", "PR": "", "SCOPE": "repo", "FAKE_GONE": "scan.log",
                                            "FAKE_GONE_OUT": SCAN_REC + "\n"})
        self.assertEqual((r.returncode, self.box.outputs()), (1, {}), (r.stdout, r.stderr))
        self.assertIn("::error title=Scan::cannot read the scan's record file (grep exit 2, 2); no gate job this tick",
                      r.stdout)
        self.assertFalse(self.gate_opens("pass", self.box.outputs()))

    @staticmethod
    def record_rows(make):
        """(scope, PR, record line, whether it counts) for one record shape: make(time, pr, sha) -> line."""
        rows = [("repo", "", make(REC_TIME, "1958", "abcdef12"), True), ("repo", "", make(REC_TIME, "1959", "abcdef12"), True),
                ("repo", "", make(REC_TIME, "1234567", "0123abcd"), True), ("repo", "", make(REC_TIME, "1", "abcdef12"), True),
                ("repo", "", make(REC_TIME, "12345678", "abcdef12"), False), ("repo", "", make(REC_TIME, "0", "abcdef12"), False),
                ("repo", "", make(REC_TIME, "01958", "abcdef12"), False),
                ("pr", "1958", make(REC_TIME, "1958", "abcdef12"), True), ("pr", "1958", make(REC_TIME, "1959", "abcdef12"), False),
                ("pr", "1958", make(REC_TIME, "195", "abcdef12"), False), ("pr", "1958", make(REC_TIME, "19580", "abcdef12"), False),
                ("pr", "1958", make(REC_TIME, "1", "abcdef12"), False),
                ("pr", "1234567", make(REC_TIME, "1234567", "abcdef12"), True),
                ("pr", "1234567", make(REC_TIME, "123456", "abcdef12"), False)]
        rows += [("repo", "", make(t, "1958", "abcdef12"), True) for t in TIMES_OK]
        rows += [(s, p, make(t, p or "1958", "abcdef12"), False) for t in TIMES_BAD for s, p in (("repo", ""), ("pr", "1958"))]
        rows += [(s, p, make(REC_TIME, p or "1958", sha), False) for sha in SHAS_BAD for s, p in (("repo", ""), ("pr", "1958"))]
        return rows

    def test_a5_the_gate_scan_counts_only_engines_exact_record(self):
        self.script("nogrok_final_gate.py", ERR_SCRIPT)
        for scope, pr, line, counts in self.record_rows(lambda t, p, s: f"{t} nogrok_final_gate: PR #{p} @ {s}: candidate"):
            with self.subTest(scope=scope, pr=pr, line=line):
                r = self.run_named("tick", "scan", {"MODE": "pass", "PR": pr, "SCOPE": scope, "FAKE_STDOUT": line + "\n"})
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertIn(f"scan: {1 if counts else 0} candidate(s), ", r.stdout)
                self.assertEqual(self.box.outputs(), {"work": "true" if counts else "false"})
                self.assertEqual(self.gate_opens("pass", self.box.outputs()), counts)

    # ------------------------------------------------------------------ A4 / A5 (act scan)
    def act_opens(self, outs_written):
        sctx = {"steps.mode.outputs.mode": "pass", "steps.ready.outputs.ok": "true"}
        sctx.update({f"steps.act.outputs.{k}": v for k, v in outs_written.items()})
        # every other act opener off: no publication (publish and gate skipped)
        c = TickWorkAndAct.with_tick(job_outputs("tick", sctx), publish__result="skipped", gate__result="skipped")
        return job_runs(eval_if("act"), c)

    def test_a5_the_act_scan_counts_only_engines_exact_arm_record(self):
        self.script("nogrok_engine_proof.py", ERR_SCRIPT)
        self.script("nogrok_engine_arm.py", ARM_SCRIPT)
        for scope, pr, line, counts in self.record_rows(lambda t, p, s: f"{t} engine_arm: PR #{p} @ {s}: ready to arm"):
            with self.subTest(scope=scope, pr=pr, line=line):
                r = self.run_named("tick", "act", {"PR": pr, "SCOPE": scope, "FAKE_STDOUT": "0\n", "FAKE_ARM_OUT": line + "\n"})
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertIn(f"act: 0 PR(s) need a PROOF, {1 if counts else 0} ready to arm\n", r.stdout)
                self.assertEqual(self.box.outputs(), {"act": "true" if counts else "false"})
                self.assertEqual(self.act_opens(self.box.outputs()), counts)

    def test_a4_an_unreadable_arm_record_file_fails_the_act_scan(self):
        self.script("nogrok_engine_proof.py", ERR_SCRIPT)
        self.script("nogrok_engine_arm.py", GONE_SCRIPT)
        r = self.run_named("tick", "act", {"PR": "", "SCOPE": "repo", "FAKE_STDOUT": "0\n", "FAKE_GONE": "arm-scan.log",
                                           "FAKE_GONE_OUT": ARM_REC + "\n"})
        self.assertEqual((r.returncode, self.box.outputs()), (1, {}), (r.stdout, r.stderr))
        self.assertIn("::error title=Act scan::cannot read the arm dry run's record file (grep exit 2); nothing counted",
                      r.stdout)
        self.assertFalse(self.act_opens(self.box.outputs()))

    # ------------------------------------------------------------------ A6
    ID_CASES = (  # (admit scope, admit PR, the step's scope, the step's PR, refused); None = admit's output is missing
        ("pr", "1958", "pr", "1958", False), ("repo", "", "repo", "", False), ("pr", "1234567", "pr", "1234567", False),
        ("pr", "1958", "pr", "1959", True),        # another valid PR number
        ("pr", "1958", "pr", "195", True),         # cut down
        ("pr", "1234567", "pr", "123456", True),
        ("pr", "1958", "repo", "", True),          # the scope swapped to repo, the PR dropped
        ("repo", "", "pr", "1958", True),          # a PR that admit never admitted
        (None, None, "pr", "1958", True), (None, None, "repo", "", True), ("", "", "repo", "", True),
        ("pr", None, "pr", "1958", True), (None, "1958", "pr", "1958", True), ("repo", "1958", "repo", "", True),
    )

    @staticmethod
    def id_ctx(a_scope, a_pr, t_scope, t_pr):
        ctx = {f"needs.admit.outputs.{k}": v for k, v in (("scope", a_scope), ("pr", a_pr)) if v is not None}
        ctx.update({"steps.mode.outputs.scope": t_scope, "steps.mode.outputs.pr": t_pr,
                    "needs.tick.outputs.scope": t_scope, "needs.tick.outputs.pr": t_pr})
        return ctx

    def test_a6_every_scoped_step_refuses_a_pr_or_scope_that_is_not_admits(self):
        for _, _, script in HandOffChain.SCOPED:
            self.script(script)
        self.script("nogrok_engine_proof.py")
        for a_scope, a_pr, t_scope, t_pr, refused in self.ID_CASES:
            ctx = self.id_ctx(a_scope, a_pr, t_scope, t_pr)
            for job, key, script in HandOffChain.SCOPED:
                st = step(LANES_DOC, job, key)
                # each value from the step's own env map (a lost output resolves to '', as on GitHub)
                extra = {n: ctx.get(ref_of(st["env"][n]), "") for n in ("PR", "SCOPE", "ADMIT_PR", "ADMIT_SCOPE")}
                with self.subTest(admit=(a_scope, a_pr), step=(t_scope, t_pr), job=job, key=key):
                    r = self.run_named(job, key, dict(extra, FAKE_STDOUT="0\n"))
                    if refused:
                        self.assertEqual((r.returncode, r.stdout), (1, ID_ERR), r.stderr)
                        self.assertEqual(self.argvs(), [])  # no Engine script ran
                    else:
                        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                        self.assertNotIn("title=Run scope", r.stdout)
                        self.assertEqual(any(a[0] == script for a in self.argvs()), not (key == "plan" and t_pr))

    def test_a6_the_unscoped_stages_need_admits_own_repo_scope(self):
        for a_scope, a_pr, t_scope, t_pr, _ in self.ID_CASES:
            want = a_scope == "repo" and not a_pr and t_scope == "repo" and t_pr == ""
            c = green_ctx(admit__outputs__scope=a_scope, admit__outputs__pr=a_pr, tick__outputs__scope=t_scope,
                          tick__outputs__pr=t_pr)
            for job in ("plan", "publish", "chain"):
                self.assertEqual(job_runs(eval_if(job), c), want, (job, a_scope, a_pr, t_scope, t_pr))

    # ------------------------------------------------------------------ A7
    def test_a7_publish_needs_a_gate_that_succeeded(self):
        expr = eval_if("publish")
        self.assertIn("needs.gate.result == 'success'", cond(LANES_DOC["jobs"]["publish"]))
        self.assertTrue(job_runs(expr, green_ctx()))  # control: changed and pushed true, gate green
        for res in ("failure", "cancelled", "skipped", "", None):
            for needs_ok in (True, False):
                with self.subTest(gate=res, needs_ok=needs_ok):
                    self.assertFalse(job_runs(expr, green_ctx(gate__result=res), needs_ok=needs_ok))

    # ------------------------------------------------------------------ A8
    def test_a8_act_needs_gate_and_publish_each_succeeded_or_skipped(self):
        expr = eval_if("act")
        ok, bad = ("success", "skipped"), ("failure", "cancelled", "", None)
        n = 0
        for g in ok + bad:
            for p in ok + bad:
                for a in ("true", "false"):  # each act opener on its own: the act scan, or a publication
                    want = g in ok and p in ok and (a == "true" or (p == "success" and g == "success"))
                    n += want
                    with self.subTest(gate=g, publish=p, act=a):
                        self.assertEqual(job_runs(expr, green_ctx(gate__result=g, publish__result=p, tick__outputs__act=a)),
                                         want)
        self.assertEqual(n, 5)  # not vacuous: act=true past any green or skipped pair, act=false past two greens

    # ------------------------------------------------------------------ A10
    def busy(self, **fake):
        return BusyBehaviour.busy(self, **fake)

    def plant(self, tool, body):
        p = os.path.join(self.box.bin, tool)
        with open(p, "w") as f:
            f.write(body)
        os.chmod(p, 0o755)
        self.addCleanup(lambda: os.path.exists(p) and os.remove(p))
        # Shield FB-29: the in-flight check runs /usr/bin/sort and /usr/bin/grep (not a PATH lookup); the box maps that
        # fixed path to the same stand-in, as it maps /usr/bin/git and /usr/bin/gh
        shutil.copy(p, os.path.join(self.box.sys, tool))
        self.box.SYS_TOOL = re.compile(r"/usr/bin/(git|gh|%s)\b" % tool)
        return p

    def assert_busy_red(self, r, out, msg):
        self.assertNotEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertIn(f"::error title=In-flight check::{msg}; nothing gated, planned or fixed this run", r.stdout)
        self.assertEqual((out.get("gate"), out.get("plan"), out.get("fix")), ("true", "true", "true"))
        outs = job_outputs("tick", tick_green(busy__gate=out["gate"], busy__plan=out["plan"], busy__fix=out["fix"]))
        for job in ("gate", "plan", "fix"):  # even past a job condition that forgot tick success
            self.assertFalse(job_runs(str(LANES_DOC["jobs"][job]["if"]), TickWorkAndAct.with_tick(outs)), job)

    def test_a10_an_empty_successful_listing_is_not_busy(self):
        r, out = self.busy(FAKE_GH_RUNS="", FAKE_GH_JOBS="")
        self.assertEqual((r.returncode, out), (0, {"gate": "false", "plan": "false", "fix": "false"}), (r.stdout, r.stderr))

    def test_a10_a_malformed_run_id_marks_every_stage_busy_and_fails(self):
        for runs in ("77\nx9\n", "-1\n", "7 7\n", "1e3\n", "*\n", "77\n../1\n"):
            with self.subTest(runs=runs):
                r, out = self.busy(FAKE_GH_RUNS=runs, FAKE_GH_JOBS="")
                self.assert_busy_red(r, out, "a run id in the in_progress listing is not a number")

    def test_a10_a_failed_id_listing_marks_every_stage_busy_and_fails(self):
        # partial output, then the listing pipeline fails
        self.plant("sort", "#!/bin/sh\necho 77\nexit 1\n")
        r, out = self.busy(FAKE_GH_RUNS="77\n", FAKE_GH_JOBS="")
        self.assert_busy_red(r, out, "cannot list the live run ids (exit 1)")

    def test_a10_a_failed_classification_marks_every_stage_busy_and_fails(self):
        self.plant("grep", "#!/bin/sh\nexit 2\n")
        r, out = self.busy(FAKE_GH_RUNS="77\n", FAKE_GH_JOBS="tick\n")
        self.assert_busy_red(r, out, "cannot classify the jobs of run 77 (grep exit 2)")

    def test_a10_a_live_stage_is_still_found_by_its_whole_job_name(self):
        for jobs, want in (("gate\n", ("true", "false", "false")), ("plan\nfix\n", ("false", "true", "true")),
                           ("gates\nxplan\nfix x\n", ("false", "false", "false"))):
            r, out = self.busy(FAKE_GH_RUNS="77\n78\n", FAKE_GH_JOBS=jobs)
            self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
            self.assertEqual((out["gate"], out["plan"], out["fix"]), want, jobs)

    # ------------------------------------------------------------------ A11
    def test_a11_preflight_checks_hold_under_python_O(self):
        # the rows are only meaningful if -O strips asserts on this interpreter
        self.assertEqual(subprocess.run([sys.executable, "-O", "-c", "assert False"]).returncode, 0)
        for rel, body in PRE_STUBS.items():
            self.script(rel, body)
        log = os.path.join(self.box.log, "preflight.log")
        gate_rows = (({"FAKE_PARALLEL": "1", "FAKE_PIDFD": "1", "FAKE_PT_OK": "1"}, True),
                     ({"FAKE_PARALLEL": "0", "FAKE_PIDFD": "0", "FAKE_PT_OK": "1"}, True),
                     ({"FAKE_PARALLEL": "1", "FAKE_PIDFD": "0", "FAKE_PT_OK": "1"}, False),  # pidfd needed, missing
                     ({"FAKE_PARALLEL": "0", "FAKE_PIDFD": "1", "FAKE_PT_OK": "0"}, False))  # Probe boundary fails
        fix_rows = (({"FAKE_LAUNCH_OK": "1"}, True), ({"FAKE_LAUNCH_OK": "0"}, False))
        for opt in (None, "1"):
            for job, rows, done in (("gate", gate_rows, "Probe sandbox boundary: OK"), ("fix", fix_rows, "sandbox selftest: pass")):
                for fake, ok in rows:
                    with self.subTest(opt=opt, job=job, fake=fake):
                        if os.path.exists(log):
                            os.remove(log)
                        env = dict(fake, PY=self.box.py, PYTHONOPTIMIZE=opt, NOGROK_HOME=self.box.root,
                                   MYTHOS_DATA_ROOT=os.path.join(self.box.tmp, "pre"))
                        r = self.run_named(job, "Preflight", env)
                        self.assertEqual(r.returncode == 0, ok, (r.stdout, r.stderr, open(log).read()))
                        text = open(log).read()
                        self.assertEqual(done in text, ok, text)

    # ------------------------------------------------------------------ S-b
    def test_sb_the_tick_writes_its_scope_only_after_the_host_call(self):
        self.script("engine_host.py")
        r = self.run_named("tick", "mode", {"IN_MODE": "pass", "IN_PR": "", "IN_SCOPE": "repo", "FAKE_RC": "1"})
        self.assertNotEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual(self.box.outputs(), {})  # nothing at all: no scope without the mode and pr beside it
        r = self.run_named("tick", "mode", {"IN_MODE": "pass", "IN_PR": "1958", "IN_SCOPE": "pr", "FAKE_STDOUT": "actions\n"})
        self.assertEqual((r.returncode, self.box.outputs()), (0, {"mode": "pass", "pr": "1958", "scope": "pr"}))

    # ------------------------------------------------------------------ S-c
    def test_sc_admits_fix_and_chain_switches_open_and_close_their_jobs(self):
        for var, job in (("MYTHOS_ENGINE_FIX", "fix"), ("MYTHOS_ENGINE_CHAIN", "chain")):
            for val in ("on", "off", "", "ON", "yes", None):
                with self.subTest(var=var, val=val):
                    live = dict(AdmitBehaviour.LIVE, **({var: val} if val is not None else {}))
                    r, gate = self.admit(live)
                    self.assertEqual((r.returncode, gate.get("enabled")), (0, "true"), (r.stdout, r.stderr))
                    admit_outs = job_outputs("admit", {f"steps.gate.outputs.{k}": v for k, v in gate.items()})
                    self.assertEqual(admit_outs[job], "on" if val == "on" else "off")
                    c = green_ctx(**{f"admit__outputs__{k}": v for k, v in admit_outs.items()})
                    self.assertEqual(job_runs(eval_if(job), c), val == "on")

    def test_sc_act_and_chain_need_the_tick_mode_pass(self):
        for job in ("act", "chain"):
            self.assertTrue(job_runs(eval_if(job), through_tick(tick_green())), job)
            for mode in (None, "", "dry-run", "selftest", "off", "keyless", "pass ", " pass", "PASS-x", "passx", "pass|off"):
                with self.subTest(job=job, mode=mode):
                    self.assertFalse(job_runs(eval_if(job), through_tick(tick_green(mode__mode=mode))))


class AuditPublishAfterGate(PersistFixture):
    """#1966 audit A7 (Shield FB-22), behaviour: the gate's real persist step pushes and then exits 3 (apply exit 3). Its
    outputs say changed and pushed, but the gate job failed: publish (the Gate App key) stays closed."""

    def publish_opens(self, r, out):
        gate_outs = job_outputs("gate", {"steps.pack.outputs.changed": "true", "steps.persist.outputs.pushed": out.get("pushed", "")})
        res = "success" if r.returncode == 0 else "failure"
        return job_runs(eval_if("publish"), green_ctx(gate__result=res, **{f"gate__outputs__{k}": v
                                                                          for k, v in gate_outs.items()}))

    def test_a7_a_persist_that_pushed_then_failed_publishes_nothing(self):
        self.write("gate")
        r, out = self.pack_and_persist("gate", {"FAKE_APPLY_RC": "3"})
        self.assertEqual((r.returncode, out.get("pushed")), (3, "true"))
        self.assertTrue(self.origin_has("data/gate/new.json"))
        self.assertFalse(self.publish_opens(r, out))

    def test_a7_control_a_clean_persist_opens_publish(self):
        self.write("gate")
        r, out = self.pack_and_persist("gate")
        self.assertEqual((r.returncode, out.get("pushed")), (0, "true"), (r.stdout, r.stderr))
        self.assertTrue(self.publish_opens(r, out))


# ================================================================ Shield BLOCK at 4cd4dae7 (FB-25, FB-29..FB-34)
SHELLPIN_HEAD = ("# SHELLPIN (Shield FB-29/FB-30/FB-32: the same lines at the top of every run block in this file). No inherited\n"
                 "# bash option bends a match or exports an assignment, no inherited exported name holds a secret copy, and no\n"
                 "# credential this file hands a step stays exported: each reaches only its own xenv or xpy call, by name.\n"
                 "shopt -u nocasematch nocaseglob extglob; set +a; unset data_token control_token\n")
SHELLPIN_LANES = SHELLPIN_HEAD + "export -n DATA_TOKEN CONTROL GH_TOKEN MYTHOS_WRITE_TOKEN MYTHOS_GATE_APP_PRIVATE_KEY\n"
SHELLPIN_KEYLESS = SHELLPIN_HEAD + "export -n DATA_TOKEN POLICY_TOKEN\n"
FB_SENT = "FBSENT"  # in every secret the rows below hand a step: a child env, argv or public stream holding it is a leak
NOCASE = {"BASHOPTS": "nocasematch"}  # bash turns on each option this lists before it reads the step (an inherited env)


def shellpin_of(doc):
    return SHELLPIN_KEYLESS if doc is KEYLESS_DOC else SHELLPIN_LANES


def map_tool_spies(box, tools, log, fail_flag=None):
    """Shield FB-29 / FB-34: each /usr/bin/<tool> a step names becomes a recorder (the box maps the fixed path, as it does
    for git and gh; the step text is unchanged) that logs its argv and whole env, then runs the real tool. With
    fail_flag, a `grep -xF` call exits 2 while that file exists (the landed check's classifier failing)."""
    for tool in tools:
        p = os.path.join(box.sys, tool)
        with open(p, "w") as f:
            f.write(f'#!/bin/sh\n{{ echo "== {tool} $*"; /usr/bin/env; echo "== end"; }} >> {log}\n')
            if fail_flag:
                f.write(f'if [ -e {fail_flag} ]; then for a in "$@"; do [ "$a" = -xF ] && exit 2; done; fi\n')
            f.write(f'exec /usr/bin/{tool} "$@"\n')
        os.chmod(p, 0o755)
    box.SYS_TOOL = re.compile(r"/usr/bin/(git|gh|" + "|".join(tools) + r")\b")


def plant_tools(root, tools, log):
    """A dir of PATH look-alikes: each logs that it ran (argv and whole env), then runs the real tool."""
    d = os.path.join(root, "planted-bin")
    os.makedirs(d, exist_ok=True)
    for tool in tools:
        p = os.path.join(d, tool)
        with open(p, "w") as f:
            f.write(f'#!/bin/sh\n{{ echo "== planted {tool} $*"; /usr/bin/env; echo "== end"; }} >> {log}\n'
                    f'exec /usr/bin/{tool} "$@"\n')
        os.chmod(p, 0o755)
    return d


def read_and_clear(path):
    if not os.path.exists(path):
        return ""
    with open(path, errors="replace") as f:
        text = f.read()
    os.remove(path)
    return text


def compgen_failing(where, opt, partial_ok=False):
    """Shield FB-31: an inherited exported function named compgen (bash runs it instead of the builtin). Inside `where`
    (xenv or xpy_run) a `compgen <opt>` call lists only PATH and fails, or (partial_ok) reports success."""
    body = ('() { if [ "${FUNCNAME[1]-}" = %s ] && [ "$1" = %s ]; then echo PATH; return %d; fi; builtin compgen "$@"; }'
            % (where, opt, 0 if partial_ok else 1))
    return {"BASH_FUNC_compgen%%": body}


def busy_step(box, fake):
    env = {"REPO": WRITER, "RUN_ID": "100", "GH_TOKEN": "x", "MODE": "pass"}
    env.update(fake)
    open(box.out, "w").close()
    return box.run_step(step(LANES_DOC, "tick", "busy"), env), box.outputs()


def job_step_text(job, name):
    """(start, end) of one job's step whose name starts with name, in the lanes text (for offset-free pins)."""
    j = LANES_TEXT.index(f"\n  {job}:\n")
    s0 = LANES_TEXT.index("      - name: " + name, j)
    s1 = LANES_TEXT.find("\n      - name: ", s0 + 1)
    return LANES_TEXT[s0:(len(LANES_TEXT) if s1 < 0 else s1)]


class ShieldShellPin(unittest.TestCase):
    """Shield FB-29 / FB-30 / FB-32 (static, beside the behaviour rows below): every run block starts with its file's
    one SHELLPIN text, and SHELLPIN unexports every credential any step of that file holds."""

    BUILTINS_ONLY = ("Write token present (no model here)",)  # holds MYTHOS_WRITE_TOKEN for one [ -n ] test, no child

    def test_every_run_block_starts_with_its_files_shellpin(self):
        n = 0
        for doc in (LANES_DOC, KEYLESS_DOC):
            for job, _, st in all_steps(doc):
                run = str(st.get("run") or "")
                if not run.startswith("set -"):
                    continue
                n += 1
                first, rest = run.split("\n", 1)
                self.assertRegex(first, r"\Aset -[euo]+ pipefail\Z", (job, st.get("name")))
                self.assertTrue(rest.startswith(shellpin_of(doc)), (job, st.get("name")))
                self.assertEqual(run.count("# SHELLPIN"), 1, (job, st.get("name")))
        self.assertEqual(n, 72 + 6)

    def test_shellpin_unexports_every_credential_a_step_holds(self):
        for doc in (LANES_DOC, KEYLESS_DOC):
            names = set(shellpin_of(doc).splitlines()[-1].split()[2:])
            for job, _, st in all_steps(doc):
                held = {k for k, v in (st.get("env") or {}).items()
                        if re.search(r"secrets\.|github\.token", str(v)) and "!= ''" not in str(v)}
                if not held or not st.get("run"):
                    continue
                with self.subTest(job=job, step=st.get("name")):
                    if st.get("name") in self.BUILTINS_ONLY:
                        self.assertFalse(re.search(r"\$\(|\|", st["run"]), st["run"])
                        continue
                    self.assertTrue(st["run"].startswith("set -"), st.get("name"))
                    self.assertLessEqual(held, names, (job, st.get("name"), sorted(held - names)))


class ShieldFB29AuxTools(FailClosedFixture):
    """Shield FB-29: no auxiliary process a credential step starts (the pass clocks' date, the in-flight check's sort and
    grep) inherits a credential, and each is the system tool, never a look-alike first on PATH. The real steps run with a
    distinct sentinel per secret; /usr/bin/date, sort and grep record their whole env, and a planted PATH copy of each
    records that it ran (W_plan_clock_token, W_busy_sort_token, W_busy_grep_token)."""

    CLOCKS = (("gate", "pass", "nogrok_final_gate.py"), ("plan", "pass", "nogrok_engine_plan.py"),
              ("fix", "round", "nogrok_autofix.py"))

    def setUp(self):
        super().setUp()
        self.spylog = os.path.join(self.box.root, "spy-log")
        self.planted_log = os.path.join(self.box.root, "planted-log")

    def test_fb29_the_pass_clocks_run_the_system_date_and_it_holds_no_credential(self):
        map_tool_spies(self.box, ("date", "mktemp", "ln"), self.spylog)  # mktemp: CLEANTOOLS' clean HOME, ln: xpy_model
        planted = plant_tools(self.box.root, ("date",), self.planted_log)
        for job, key, script in self.CLOCKS:
            with self.subTest(job=job):
                self.script(script)
                env = {"PATH": os.pathsep.join((planted, self.box.env({})["PATH"]))}
                for name in step(LANES_DOC, job, key).get("env") or {}:
                    if name in ("CONTROL", "MYTHOS_WRITE_TOKEN"):
                        env[name] = f"{name.lower()}-{FB_SENT}"
                # Shield FB-30: inherited exported copy holders never carry the control token past HOSTCHECK either
                env.update({"control_token": "inherited", "data_token": "inherited"})
                r = self.run_named(job, key, env)
                self.assertEqual(r.returncode, 0, (job, r.stdout, r.stderr))
                got = read_and_clear(self.spylog)
                self.assertIn("== date +%s\n", got, job)  # not vacuous: the clock ran, through the recorder
                self.assertIn("== mktemp -d ", got, job)  # and so did CLEANTOOLS' clean-HOME mktemp, before any token use
                self.assertNotIn(FB_SENT, got, job)
                self.assertEqual(read_and_clear(self.planted_log), "", job)
                self.assertNotIn(FB_SENT, r.stdout + r.stderr)
                self.assertTrue([a for a in self.argvs() if a[0] == script], job)  # and the pass itself ran

    def test_fb29_the_in_flight_check_sorts_and_classifies_with_system_tools_that_hold_no_token(self):
        map_tool_spies(self.box, ("sort", "grep", "mktemp"), self.spylog)
        planted = plant_tools(self.box.root, ("sort", "grep"), self.planted_log)
        open(self.box.rec_on, "w").close()
        jobs = {"total_count": 2, "jobs": [{"name": "tick", "status": "completed"}, {"name": "gate", "status": "in_progress"}]}
        r, out = busy_step(self.box, {"PATH": os.pathsep.join((planted, self.box.env({})["PATH"])),
                                      "GH_TOKEN": f"gh-{FB_SENT}", "FAKE_GH_RUNS": "78\n77\n",
                                      "FAKE_GH_JOBS_JSON": json.dumps(jobs)})
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        self.assertEqual((out["gate"], out["plan"], out["fix"]), ("true", "false", "false"))
        got = read_and_clear(self.spylog)
        self.assertIn("== sort -u\n", got)
        self.assertIn("== mktemp -d ", got)
        for stage in ("gate", "plan", "fix"):
            self.assertIn(f"== grep -x {stage}\n", got)
        self.assertNotIn(FB_SENT, got)
        self.assertEqual(read_and_clear(self.planted_log), "")
        calls = self.box.tool_calls()
        self.assertTrue(calls)
        for tool, argv, env in calls:  # the token reached only its own authorized gh calls, under its own name
            self.assertEqual(tool, "gh", argv)
            self.assertEqual(sorted(k for k, v in env.items() if FB_SENT in v), ["GH_TOKEN"], argv)
        self.assertNotIn(FB_SENT, r.stdout + r.stderr)


class ShieldFB30CopyHolders(PersistFixture):
    """Shield FB-30: bash keeps the export flag of an inherited exported name it assigns. data_token and control_token
    (each step's copies of DATA_TOKEN and CONTROL) arrive exported from an earlier step, or an inherited allexport exports
    every assignment; SHELLPIN unsets both names and turns allexport off first. Every persist and private-log copy
    (keyless's too) runs with a sentinel per secret: no Python, find, grep, sort or date child sees one, and git and gh
    get each only under its own name (W_data_token_export_collision, W_control_token_export_collision)."""

    INHERITED = {"data_token": "inherited", "control_token": "inherited"}
    ALLEXPORT = {"SHELLOPTS": "allexport"}

    def setUp(self):
        super().setUp()
        self.site = os.path.join(self.box.root, "site")
        os.makedirs(self.site)
        with open(os.path.join(self.site, "sitecustomize.py"), "w") as f:
            f.write(SITECUSTOMIZE)
        self.envlog = os.path.join(self.box.root, "env-log")
        self.planted_log = os.path.join(self.box.root, "planted-log")

    def py_seen(self):
        rows = [l.split() for l in read_and_clear(self.envlog).splitlines()]
        return [r for r in rows if r[0] != "gh"]  # the gh stub gets its token on purpose

    def assert_own_names_only(self, label, want):
        carried = set()
        for tool, argv, env in self.box.tool_calls():
            names = {k for k, v in env.items() if FB_SENT in v}
            self.assertLessEqual(names, {"GH_TOKEN" if tool == "gh" else "DATA_TOKEN"}, (label, tool, argv, names))
            carried |= names
        self.assertEqual(carried, want, label)  # not vacuous: each token reached its own call

    def test_fb30_no_persist_child_sees_a_secret_through_an_inherited_name_or_allexport(self):
        for extra in (self.INHERITED, self.ALLEXPORT):
            for job in STATE_JOBS:
                with self.subTest(job=job, extra=sorted(extra)):
                    self.box.git("fetch", "-q", "origin", cwd=self.state)
                    self.box.git("reset", "-q", "--hard", "origin/engine-state", cwd=self.state)
                    self.write(job, name=f"fb30-{sorted(extra)[0]}.json")
                    open(self.box.rec_on, "w").close()
                    env = {"PYTHONPATH": self.site, "FAKE_ENV_LOG": self.envlog,
                           "DATA_TOKEN": f"data-SENTINEL-{FB_SENT}", "CONTROL": f"ctl-SENTINEL-{FB_SENT}"}
                    env.update(extra)
                    r, out = self.pack_and_persist(job, env)
                    self.assertEqual((r.returncode, out.get("pushed")), (0, "true"), (r.stdout, r.stderr))
                    rows = self.py_seen()
                    self.assertTrue({"engine_state.py"} <= {x[0] for x in rows}, rows)  # apply and list ran
                    self.assertEqual([x for x in rows if x[1] != "clean"], [], rows)
                    self.assert_own_names_only(job, {"GH_TOKEN", "DATA_TOKEN"})
                    self.assertNotIn(FB_SENT, r.stdout + r.stderr)

    def test_fb30_no_private_log_child_sees_the_data_token_through_an_inherited_name_or_allexport(self):
        planted = plant_tools(self.box.root, ("find", "grep", "sort", "date"), self.planted_log)
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("::error title=Engine problem::x\n")
        for extra in (self.INHERITED, self.ALLEXPORT):
            for i, (job, doc) in enumerate(R5IsolatedGit.privlog_steps(self)):
                with self.subTest(job=job, extra=sorted(extra)):
                    open(self.box.rec_on, "w").close()
                    env = {"PATH": os.pathsep.join((planted, self.box.env({})["PATH"])), "PYTHONPATH": self.site,
                           "FAKE_ENV_LOG": self.envlog, "DATA_TOKEN": f"data-SENTINEL-{FB_SENT}"}
                    env.update(extra)
                    r = R5IsolatedGit.privlog(self, job, doc, f"fb30-{i}-{sorted(extra)[0]}", **env)
                    self.assertEqual(r.returncode, 0, (job, r.stdout, r.stderr))
                    self.assertIn("private log: saved", r.stdout)
                    rows = self.py_seen()
                    self.assertTrue(rows, "the copy ran under Python")
                    self.assertEqual([x for x in rows if x[1] != "clean"], [], rows)
                    seen = read_and_clear(self.planted_log)
                    for tool in ("find", "grep", "sort", "date"):  # not vacuous: each ran outside CLEANTOOLS
                        self.assertIn(f"== planted {tool} ", seen, tool)
                    self.assertNotIn(FB_SENT, seen)
                    self.assert_own_names_only(job, {"GH_TOKEN", "DATA_TOKEN"})
                    self.assertNotIn(FB_SENT, r.stdout + r.stderr)


class ShieldFB31CleanTools(PersistFixture):
    """Shield FB-31: CLEANTOOLS reads compgen -e, compgen -A function and /proc/$$/environ each on its own line and checks
    it in any context. Every CLEANTOOLS copy (R6CleanTools.runs: 23 runs) with bash's compgen replaced inside xenv by an
    inherited function that fails (W_compgen_env_failure, W_compgen_function_failure), or with /proc/$$/environ unreadable
    (W_proc_environ_failure): the step is red, no git or gh ran, and no sentinel is public. A short list that reports
    success still leaves no inherited name in the child (each inherited name is unexported from /proc/$$/environ too)."""

    SENT = {"GH_TOKEN": f"gh-{FB_SENT}", "DATA_TOKEN": f"data-{FB_SENT}", "CONTROL": f"ctl-{FB_SENT}",
            "POLICY_TOKEN": f"pol-{FB_SENT}"}

    def refused_everywhere(self, extra):
        self.extra = dict(self.SENT, **extra)
        open(self.box.rec_on, "w").close()
        n = 0
        for label, run in R6CleanTools.runs(self):
            with self.subTest(step=label):
                n += 1
                r = run()
                self.assertNotEqual(r.returncode, 0, (label, r.stdout, r.stderr))
                self.assertEqual(self.box.tool_calls(), [], label)  # no git or gh ran, with or without a token
                self.assertNotIn(FB_SENT, r.stdout + r.stderr, label)
                self.assertNotIn(FB_SENT, self.box.logs_text(), label)
        self.assertEqual(n, 23)

    def test_fb31_a_failed_variable_list_refuses_every_cleantools_copy(self):
        self.refused_everywhere(compgen_failing("xenv", "-e"))

    def test_fb31_a_failed_function_list_refuses_every_cleantools_copy(self):
        self.refused_everywhere(compgen_failing("xenv", "-A"))

    def test_fb31_an_unreadable_inherited_env_refuses_every_cleantools_copy(self):
        self.box.PROC_ENVIRON = os.path.join(self.box.root, "no-proc", "environ")
        self.refused_everywhere({})

    def test_fb31_a_short_variable_list_still_leaves_no_inherited_name_in_a_git_or_gh_child(self):
        self.extra = dict(self.SENT, FB31_INHERITED=f"inh-{FB_SENT}", **compgen_failing("xenv", "-e", partial_ok=True))
        open(self.box.rec_on, "w").close()
        n = 0
        for label, run in R6CleanTools.runs(self):
            with self.subTest(step=label):
                n += 1
                r = run()
                self.assertEqual(r.returncode, 0, (label, r.stdout, r.stderr))
                calls = self.box.tool_calls()
                self.assertTrue(calls, label)
                for tool, argv, env in calls:
                    self.assertNotIn("FB31_INHERITED", env, (label, tool, argv))
                    names = {k for k, v in env.items() if FB_SENT in v}
                    self.assertLessEqual(names, {"GH_TOKEN" if tool == "gh" else "DATA_TOKEN"}, (label, tool, names))
        self.assertEqual(n, 23)


class ShieldFB31Xpy(FailClosedFixture):
    """Shield FB-31, XPY: every XPY site with compgen failing inside xpy_run (variables or functions), or /proc/$$/environ
    unreadable: no Engine script ran, the step is not green and no sentinel is public. A short list that reports success
    still leaves no inherited name in the Engine child."""

    def setUp(self):
        super().setUp()
        os.makedirs(os.path.join(self.box.tmp, "fix-stage"))
        open(os.path.join(self.box.tmp, "fix-stage", "round.json"), "w").close()
        self.child_log = os.path.join(self.box.root, "child-log")

    def run_site(self, job, key, script, tok, extra):
        self.script(script, R7_CHILD)
        env = {"FAKE_CHILD_LOG": self.child_log}
        for name in step(LANES_DOC, job, key).get("env") or {}:
            if name in ("CONTROL", "DATA_TOKEN"):
                env[name] = f"{name.lower()}-SENTINEL-{FB_SENT}"
        if tok:
            env[tok] = f"{tok.lower()}-SENTINEL-{FB_SENT}"
        env.update(extra)
        return self.run_named(job, key, env)

    def children(self):
        return [json.loads(l) for l in read_and_clear(self.child_log).splitlines()]

    def assert_refused(self, label, r):
        self.assertEqual(self.children(), [], label)  # no Engine script ran
        self.assertTrue(r.returncode != 0 or self.box.outputs().get("rc") not in (None, "0"), (label, r.stdout, r.stderr))
        self.assertNotIn(FB_SENT, r.stdout + r.stderr, label)

    def test_fb31_a_failed_list_in_xpy_refuses_every_site(self):
        for opt in ("-e", "-A"):
            for job, key, script, tok in XPY_SITES:
                with self.subTest(opt=opt, job=job, key=key):
                    r = self.run_site(job, key, script, tok, compgen_failing("xpy_run", opt))
                    self.assert_refused((opt, job, key), r)

    def test_fb31_an_unreadable_inherited_env_refuses_every_xpy_site(self):
        # only XPY's read is unreadable (CLEANTOOLS' still works, so HOSTCHECK passes): XPY's own check must refuse, in
        # the sites that call xpy inside || (errexit off there) as well as the Gate App key steps
        self.box.PROC_ENVIRON = os.path.join(self.box.root, "no-proc", "environ")
        self.box.PROC_ENVIRON_LEAD = '"$v"); fi\n    done < '
        for job, key, script, tok in XPY_SITES:
            with self.subTest(job=job, key=key):
                r = self.run_site(job, key, script, tok, {})
                self.assert_refused((job, key), r)
                if key == "Gate App key":
                    self.assertNotEqual(r.returncode, 0)

    def test_fb31_a_short_list_still_leaves_no_inherited_name_in_an_engine_child(self):
        for job, key, script, tok in XPY_SITES:
            with self.subTest(job=job, key=key):
                r = self.run_site(job, key, script, tok, dict(FB31_INHERITED="inh-SENTINEL-31",
                                                              **compgen_failing("xpy_run", "-e", partial_ok=True)))
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                rows = self.children()
                self.assertEqual([x["script"] for x in rows], [script], (job, key))
                self.assertNotIn("FB31_INHERITED", rows[0]["env"])
                self.assertEqual(rows[0]["sentinels"], [tok] if tok else [])


class ShieldFB32Guards(FailClosedFixture):
    """Shield FB-32: an inherited nocasematch (BASHOPTS) never bends a security match. The real admit, tick mode, gate
    mode, every SCOPEPIN step and every XPY site run with nocasematch on and mixed-case modes, scopes and names: each
    refuses as it does with exact text, and XPY keeps no case variant of a kept name (W_xpy_nocasematch)."""

    def admit_nocase(self, mode):
        st = step(LANES_DOC, "admit", "gate")
        ctx = dispatch_ctx(mode, "")
        env = {k: ctx.get(ref_of(v), "") if ref_of(v) else str(v) for k, v in st["env"].items()}
        env.update({"FAKE_GH_VARS_JSON": json.dumps([["MYTHOS_LANES_HOST", "writer"]]), "FAKE_GH_VARS_RC": "0"}, **NOCASE)
        open(self.box.out, "w").close()
        return self.box.run_step(st, env), self.box.outputs()

    def test_fb32_admit_admits_only_an_exact_mode(self):
        for mode in ("PASS", "Pass", "DRY-RUN", "Dry-Run", "SELFTEST"):
            with self.subTest(mode=mode):
                r, out = self.admit_nocase(mode)
                self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                self.assertIn("reject: mode", r.stderr)
                self.assertNotIn("enabled", out)
        for mode in ("pass", "dry-run", "selftest"):  # control: nocasematch on, the exact modes still admit
            with self.subTest(mode=mode):
                r, out = self.admit_nocase(mode)
                self.assertEqual((r.returncode, out.get("mode"), out.get("enabled")), (0, mode, "true"), (r.stdout, r.stderr))

    def test_fb32_the_tick_mode_step_takes_only_exact_modes_and_scopes(self):
        self.script("engine_host.py", 'print("actions")\n')
        for vals in ({"IN_MODE": "PASS", "IN_PR": "", "IN_SCOPE": "repo"},
                     {"IN_MODE": "Dry-Run", "IN_PR": "", "IN_SCOPE": "repo"},
                     {"IN_MODE": "pass", "IN_PR": "", "IN_SCOPE": "REPO"},
                     {"IN_MODE": "pass", "IN_PR": "1958", "IN_SCOPE": "PR"}):
            with self.subTest(vals=vals):
                r = self.run_named("tick", "mode", dict(vals, **NOCASE))
                self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                self.assertEqual(self.box.outputs(), {})
        for vals in ({"IN_MODE": "pass", "IN_PR": "", "IN_SCOPE": "repo"},
                     {"IN_MODE": "dry-run", "IN_PR": "1958", "IN_SCOPE": "pr"}):
            with self.subTest(vals=vals):
                r = self.run_named("tick", "mode", dict(vals, **NOCASE))
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertEqual(self.box.outputs().get("mode"), vals["IN_MODE"])

    def test_fb32_the_gate_mode_step_takes_only_an_exact_mode(self):
        for lm, am in (("PASS", "PASS"), ("Dry-Run", "Dry-Run"), ("SELFTEST", "SELFTEST"), ("Pass", "pass")):
            with self.subTest(tick=lm, admit=am):
                r = self.run_named("gate", "Mode (gate)", dict({"LANES_MODE": lm, "ADMIT_MODE": am}, **NOCASE))
                self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                self.assertIn("::error title=Gate mode::", r.stdout)
        r = self.run_named("gate", "Mode (gate)", dict({"LANES_MODE": "pass", "ADMIT_MODE": "pass"}, **NOCASE))
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))

    def test_fb32_every_scopepin_step_takes_only_an_exact_scope(self):
        scripts = os.path.join(self.box.root, "code", "scripts")
        for rel in os.listdir(scripts):
            if rel.endswith(".py"):
                self.script(rel)
        n = 0
        for doc, job, st in steps_with_block("SCOPEPIN"):
            for vals in ({"SCOPE": "REPO", "ADMIT_SCOPE": "REPO", "PR": "", "ADMIT_PR": ""},
                         {"SCOPE": "Pr", "ADMIT_SCOPE": "Pr", "PR": "1958", "ADMIT_PR": "1958"}):
                with self.subTest(job=job, step=st.get("name"), vals=vals):
                    open(self.box.out, "w").close()
                    env = {"MYTHOS_DATA_ROOT": os.path.join(self.box.root, "state"), "JOB_T0": str(int(time.time())),
                           "MODE": "pass", "FIX_ON": "on", "FAKE_ARGV_LOG": self.argv_log, "ROUND_RC": "0"}
                    env.update(vals, **NOCASE)
                    r = self.box.run_step(st, env, doc["jobs"][job].get("env"))
                    self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                    self.assertIn(SCOPE_ERR, r.stdout)
                    self.assertEqual(self.argvs(), [])  # no Engine script ran
            n += 1
        self.assertEqual(n, 9)

    def test_fb32_xpy_keeps_no_case_variant_of_a_kept_name(self):
        os.makedirs(os.path.join(self.box.tmp, "fix-stage"))
        open(os.path.join(self.box.tmp, "fix-stage", "round.json"), "w").close()
        child_log = os.path.join(self.box.root, "child-log")
        for job, key, script, tok in XPY_SITES:
            with self.subTest(job=job, key=key):
                self.script(script, R7_CHILD)
                extra = {"FAKE_CHILD_LOG": child_log, "runner_temp": "xpy-SENTINEL-32", "Mythos_Data_Root": "xpy-SENTINEL-32"}
                extra.update(NOCASE)
                if tok:
                    extra[tok] = f"{tok.lower()}-SENTINEL-32"
                r = self.run_named(job, key, extra)
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                rows = [json.loads(l) for l in read_and_clear(child_log).splitlines()]
                self.assertEqual([x["script"] for x in rows], [script])
                self.assertFalse({"runner_temp", "Mythos_Data_Root"} & set(rows[0]["env"]), rows[0]["env"])
                self.assertEqual(rows[0]["sentinels"], [tok] if tok else [])


class ShieldFB32PrivateLog(PersistFixture):
    """Shield FB-32: a case-variant mode never passes the private log's mode guard under an inherited nocasematch (where
    DRY-RUN would pass the case and miss the dry-run test, then push). Every lanes copy and keyless's (W_privlog_nocasematch)."""

    def test_fb32_a_case_variant_mode_never_reaches_the_private_log_push(self):
        with open(os.path.join(self.box.log, "scan.log"), "w") as f:
            f.write("x\n")
        for i, (job, doc) in enumerate(R5IsolatedGit.privlog_steps(self)):
            for mode in (("KEYLESS", "Keyless") if doc is KEYLESS_DOC else ("DRY-RUN", "Dry-Run", "PASS")):
                with self.subTest(job=job, mode=mode):
                    r = R5IsolatedGit.privlog(self, job, doc, f"fb32-{i}-{mode}", LANES_MODE=mode, **NOCASE)
                    self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                    self.assertIn("::error title=Private log::lanes mode is missing or not an admitted mode; nothing pushed",
                                  r.stdout)
                    self.assertIsNone(R5IsolatedGit.log_tree(self))
        for i, job in enumerate(LOG_JOBS):  # control: the exact dry-run mode, nocasematch on, still pushes nothing
            with self.subTest(job=job, mode="dry-run"):
                r = R5IsolatedGit.privlog(self, job, LANES_DOC, f"fb32-c{i}", LANES_MODE="dry-run", **NOCASE)
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertIn("private log: dry run, nothing pushed", r.stdout)
                self.assertIsNone(R5IsolatedGit.log_tree(self))


class ShieldFB25PublishLive(FailClosedFixture):
    """Shield FB-25: publish (the Gate App key, nogrok_gate_publish.py --live) runs only in a live pass: admit's and the
    tick's mode exactly pass and the tick exactly ready. Rows resolve admit's and the tick's real output maps from the
    step outputs, evaluate publish's real `if:` with the rest green, and run the real Mode (publish) step whenever the
    `if:` opens (GitHub's == ignores case) (W_publish_mode_missing, W_publish_admit_mode_missing, W_publish_ready_missing)."""

    BAD_MODES = (None, "", "dry-run", "selftest", "off", "PASS", "Pass", "pass ", "x-unknown")
    BAD_READY = (None, "", "false", "TRUE", "True", "yes", "1", "true ")

    def posts(self, admit_mode, tick_mode, ready):
        """(publish's `if:` opens, the Mode (publish) step's result or None) for these step outputs (None = never written)."""
        a = {} if admit_mode is None else {"steps.gate.outputs.mode": admit_mode}
        t = {k: v for k, v in (("steps.mode.outputs.mode", tick_mode), ("steps.ready.outputs.ok", ready)) if v is not None}
        vals = {"admit__outputs__mode": job_outputs("admit", a)["mode"]}
        touts = job_outputs("tick", t)
        vals.update({"tick__outputs__mode": touts["mode"], "tick__outputs__ready": touts["ready"]})
        ctx = green_ctx(**vals)
        if not job_runs(eval_if("publish"), ctx):
            return False, None
        st = step(LANES_DOC, "publish", "Mode (publish)")
        open(self.box.out, "w").close()
        return True, self.box.run_step(st, {k: ctx.get(ref_of(v), "") for k, v in st["env"].items()})

    def assert_never_posts(self, label, opens, r, exact_differs):
        if opens:
            self.assertFalse(exact_differs, (label, "the job if: alone must hold"))
            self.assertEqual(r.returncode, 1, (label, r.stdout, r.stderr))
            self.assertIn("::error title=Publish mode::", r.stdout, label)

    def test_fb25_control_a_live_ready_pass_posts(self):
        opens, r = self.posts("pass", "pass", "true")
        self.assertTrue(opens)
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))

    def test_fb25_publish_needs_admit_and_tick_mode_exactly_pass(self):
        for v in self.BAD_MODES:
            for which in ("admit", "tick", "both"):
                with self.subTest(mode=v, which=which):
                    a = v if which in ("admit", "both") else "pass"
                    t = v if which in ("tick", "both") else "pass"
                    opens, r = self.posts(a, t, "true")
                    self.assert_never_posts((v, which), opens, r, (v or "").lower() != "pass")
        for a, t in (("pass", "dry-run"), ("dry-run", "pass"), ("selftest", "pass"), ("pass", "off"), ("dry-run", "dry-run"),
                     ("selftest", "selftest")):
            with self.subTest(admit=a, tick=t):
                self.assertFalse(self.posts(a, t, "true")[0])

    def test_fb25_publish_needs_a_tick_exactly_ready(self):
        for v in self.BAD_READY:
            with self.subTest(ready=v):
                opens, r = self.posts("pass", "pass", v)
                self.assert_never_posts(v, opens, r, (v or "").lower() != "true")

    def test_fb25_the_mode_check_runs_before_any_checkout_or_credential(self):
        steps = LANES_DOC["jobs"]["publish"]["steps"]
        names = [s.get("name") for s in steps]
        i = names.index("Mode (publish)")
        self.assertEqual(names[:i], ["Confirm the trusted ref before checkout"])
        ran = simulate("publish", fail_key="Mode (publish)")
        for s in steps[i + 1:]:
            if s.get("uses") or re.search(r"secrets\.", str(s.get("env"))) or "XPY-BEGIN" in str(s.get("run")):
                if s.get("id") != "privlog":  # always(): its own guard reads admit's mode; it holds no Gate App key
                    self.assertNotIn(step_key(s), ran, s.get("name"))


class ShieldFB33RawJobs(Sandboxed):
    """Shield FB-33: the in-flight check classifies each raw job object (the step's own --jq on a raw jobs page): an active
    status holds its stage, completed does not, and a malformed object or a missing or unknown status marks every stage
    busy and fails the tick (W_busy_unknown_status, W_busy_missing_status)."""

    ACTIVE = ("queued", "in_progress", "waiting", "pending", "requested")
    MALFORMED = (
        {"jobs": [{"name": "gate"}]},                                    # no status
        {"jobs": [{"name": "gate", "status": None}]},
        {"jobs": [{"name": "gate", "status": 3}]},
        {"jobs": [{"name": "gate", "status": ""}]},
        {"jobs": [{"name": "gate", "status": "mystery"}]},
        {"jobs": [{"name": "gate", "status": "COMPLETED"}]},
        {"jobs": [{"name": "gate", "status": "In_Progress"}]},
        {"jobs": [{"name": "tick", "status": "completed"}, {"name": "plan", "status": "paused"}]},
        {"jobs": [{"name": "tick", "status": "completed"}, {"name": "fix"}]},
        {"jobs": [{"status": "in_progress"}]},                           # no name
        {"jobs": [{"name": 5, "status": "in_progress"}]},
        {"jobs": [{"name": None, "status": "completed"}]},
        {"jobs": ["gate"]},
        {"jobs": [None]},
        {"jobs": {"a": {"name": "gate", "status": "in_progress"}}},     # not a list
        {"jobs": None}, {}, [], None,
    )

    def busy(self, page):
        return busy_step(self.box, {"FAKE_GH_RUNS": "77\n", "FAKE_GH_JOBS_JSON": json.dumps(page)})

    def test_fb33_each_active_status_holds_its_stage(self):
        for status in self.ACTIVE:
            for stage in ("gate", "plan", "fix"):
                with self.subTest(status=status, stage=stage):
                    r, out = self.busy({"total_count": 2, "jobs": [{"name": "tick", "status": "completed"},
                                                                   {"name": stage, "status": status}]})
                    self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                    self.assertEqual({k: out[k] for k in ("gate", "plan", "fix")},
                                     {s: "true" if s == stage else "false" for s in ("gate", "plan", "fix")})

    def test_fb33_completed_jobs_and_an_empty_page_hold_nothing(self):
        for page in ({"jobs": [{"name": s, "status": "completed"} for s in ("tick", "gate", "plan", "fix")]},
                     {"total_count": 0, "jobs": []}):
            with self.subTest(page=page):
                r, out = self.busy(page)
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertEqual((out["gate"], out["plan"], out["fix"]), ("false", "false", "false"))

    def test_fb33_a_malformed_job_or_an_unknown_status_marks_every_stage_busy_and_fails(self):
        for page in self.MALFORMED:
            with self.subTest(page=page):
                r, out = self.busy(page)
                self.assertNotEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertIn("::error title=In-flight check::cannot read the jobs of run 77", r.stdout)
                self.assertEqual((out.get("gate"), out.get("plan"), out.get("fix")), ("true", "true", "true"))
                outs = job_outputs("tick", tick_green(busy__gate=out["gate"], busy__plan=out["plan"], busy__fix=out["fix"]))
                for job in ("gate", "plan", "fix"):
                    self.assertFalse(job_runs(str(LANES_DOC["jobs"][job]["if"]), TickWorkAndAct.with_tick(outs)), job)


class ShieldFB34LandedCheck(PersistFixture):
    """Shield FB-34: the push lands but reports failure, then the landed check's classifier (grep -xF) exits 2. Every
    persist copy stops red before another apply or push (W_persist_grep_error, W_persist_classifier_failure_retry); a
    clean no-match (exit 1) still re-applies onto the newest state (W_persist_landed_check_removed: the lied push alone)."""

    def setUp(self):
        super().setUp()
        self.spylog = os.path.join(self.box.root, "spy-log")
        self.fail = os.path.join(self.box.root, "classifier-fails")
        map_tool_spies(self.box, ("grep",), self.spylog, fail_flag=self.fail)

    def origin_msgs(self):
        return subprocess.run(["git", "--git-dir", self.bare, "log", "--format=%s", "engine-state"], capture_output=True,
                              text=True, env=self.box.env({})).stdout.splitlines()

    def origin_text(self, rel):
        return subprocess.run(["git", "--git-dir", self.bare, "show", f"engine-state:{rel}"], capture_output=True,
                              text=True, env=self.box.env({})).stdout

    def test_fb34_a_failed_landed_check_after_a_lied_push_stops_before_another_apply(self):
        open(self.fail, "w").close()
        real = self.box.netgit
        wrapper = os.path.join(self.box.bin, "git")
        self.addCleanup(lambda: os.path.exists(wrapper) and os.unlink(wrapper))
        for job in STATE_JOBS:
            with self.subTest(job=job):
                flag = os.path.join(self.box.root, f"push-lied-{job}")
                with open(wrapper, "w") as f:
                    f.write(f'#!/bin/sh\nfor a in "$@"; do\n  if [ "$a" = push ] && [ ! -e {flag} ]; then\n'
                            f'    : > {flag}; {real} "$@"; echo "timed out" >&2; exit 1\n  fi\ndone\nexec {real} "$@"\n')
                os.chmod(wrapper, 0o755)
                self.write(job, "rows.jsonl", '{"a": 1}\n')  # an append row: a re-apply would double it
                r, out = self.pack_and_persist(job)
                os.unlink(wrapper)
                self.assertTrue(os.path.exists(flag))
                msg = f"engine: {job} state (https://example.invalid/run/1)"
                self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                self.assertIn(f'::error title=Persist::cannot check engine-state for this push (exit 2); the push may have '
                              f'landed: check engine-state for "{msg}" before re-running', r.stdout)
                self.assertIn(f"== grep -xF -- {msg}\n", read_and_clear(self.spylog))  # the classifier ran, and failed
                self.assertNotEqual(out.get("pushed"), "true")
                self.assertEqual(self.origin_msgs().count(msg), 1)
                self.assertEqual(self.origin_text(f"data/{job}/rows.jsonl"), '{"a": 1}\n')
                self.box.git("fetch", "-q", "origin", "engine-state", cwd=self.state)
                self.box.git("reset", "-q", "--hard", "FETCH_HEAD", cwd=self.state)

    def test_fb34_control_a_clean_no_match_re_applies_onto_the_newest_state(self):
        self.hook(reject=1)  # the first push is refused (it did not land): the classifier finds no match, exit 1
        for job in STATE_JOBS:
            with self.subTest(job=job):
                if os.path.exists(os.path.join(self.box.root, "push-count")):
                    os.remove(os.path.join(self.box.root, "push-count"))
                self.box.git("fetch", "-q", "origin", cwd=self.state)
                self.box.git("reset", "-q", "--hard", "origin/engine-state", cwd=self.state)
                self.write(job, name="fb34.json")
                r, out = self.pack_and_persist(job)
                self.assertEqual((r.returncode, out.get("pushed")), (0, "true"), (r.stdout, r.stderr))
                self.assertIn(f"== grep -xF -- engine: {job} state", read_and_clear(self.spylog))
                self.assertTrue(self.origin_has(f"data/{job}/fb34.json"))


class ShieldSpecRows(FailClosedFixture):
    """Shield's frozen-head spec mutants that the existing rows did not reach (W_busy_drop_waiting, W_plan_token_missing):
    real steps, one failure at a time."""

    def test_spec_a_run_listed_under_any_one_live_status_holds_its_stage(self):
        page = json.dumps({"jobs": [{"name": "gate", "status": "in_progress"}]})
        for st in ("in_progress", "queued", "waiting", "pending", "requested"):
            with self.subTest(status=st):
                r, out = busy_step(self.box, {"FAKE_GH_RUNS": "", f"FAKE_GH_RUNS_{st}": "77\n", "FAKE_GH_JOBS_JSON": page})
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertEqual((out["gate"], out["plan"], out["fix"]), ("true", "false", "false"), st)

    def test_spec_a_plan_scan_without_an_exactly_true_token_flag_opens_no_plan(self):
        self.script("nogrok_engine_plan.py")
        for flag in ("", "TRUE", "yes", "false"):  # GitHub always sets it (true or false); unset fails under set -u
            with self.subTest(flag=flag):
                r = self.run_named("tick", "plan", {"MODE": "pass", "PR": "", "SCOPE": "repo", "FAKE_STDOUT": "work=3\n",
                                                    "HAS_WRITE_TOKEN": flag})
                self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
                self.assertEqual(self.box.outputs().get("plan"), "false", flag)
                self.assertIn("::notice title=Plan lane off::", r.stdout)
        r = self.run_named("tick", "plan", {"MODE": "pass", "PR": "", "SCOPE": "repo", "FAKE_STDOUT": "work=3\n",
                                            "HAS_WRITE_TOKEN": "true"})
        self.assertEqual(self.box.outputs().get("plan"), "true", (r.stdout, r.stderr))  # control


if __name__ == "__main__":
    unittest.main()
