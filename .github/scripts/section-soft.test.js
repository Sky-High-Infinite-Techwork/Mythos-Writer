'use strict';
// Regression rows for .github/workflows/section-soft.yml (PR #1970 fix round).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const yaml = require('js-yaml');

const FILE = path.join(__dirname, '..', 'workflows', 'section-soft.yml');
const text = () => fs.readFileSync(FILE, 'utf8');
const doc = () => yaml.load(text());
const trigger = () => {
  const d = doc();
  return Object.prototype.hasOwnProperty.call(d, 'on') ? d.on : d[true];
};
const steps = () => doc().jobs['section-soft'].steps;
const runs = () => steps().map((s) => s.run || '').join('\n');

test('section-soft triggers on pull_request to section/** only', () => {
  const on = trigger();
  assert.deepEqual(Object.keys(on), ['pull_request']);
  assert.deepEqual(on.pull_request.branches, ['section/**']);
  assert.equal(on.pull_request['branches-ignore'], undefined);
});

test('section-soft also runs on edited, so a retarget to a section branch reports the check', () => {
  const types = trigger().pull_request.types;
  assert.ok(Array.isArray(types), 'types must be listed');
  for (const t of ['opened', 'synchronize', 'reopened', 'edited']) assert.ok(types.includes(t), t);
});

test('section-soft never fetches or uses credentials after checkout', () => {
  const all = runs();
  assert.doesNotMatch(all, /\bgit\b[^\n]*\b(?:fetch|pull|ls-remote)\b/);
  assert.doesNotMatch(text(), /persist-credentials:\s*true/);
  assert.doesNotMatch(all, /x-access-token|GITHUB_TOKEN|gh auth/);
  const checkout = steps().find((s) => String(s.uses || '').startsWith('actions/checkout@'));
  assert.equal(checkout.with['persist-credentials'], false);
  assert.equal(checkout.with['fetch-depth'], 0);
  assert.equal(doc().jobs['section-soft'].env.BASE_SHA, '${{ github.event.pull_request.base.sha }}');
  assert.match(all, /git merge-base "\$BASE_SHA" HEAD/);
  assert.doesNotMatch(all, /origin\/\$\{?BASE_REF/);
});

test('section-soft filename guard is NUL-safe (-z)', () => {
  const guard = steps().find((s) => String(s.name || '').includes('Windows-illegal'));
  assert.ok(guard, 'filename guard step');
  assert.match(guard.run, /git ls-files -z/);
  assert.match(guard.run, /grep -zqP/);
  assert.match(guard.run, /grep -zP/);
  assert.doesNotMatch(guard.run, /\|\| true/);
  assert.doesNotMatch(guard.run, /git ls-files \|/);
});

test('section-soft quick tests keep --changed test selection', () => {
  const quick = steps().filter((s) => String(s.name || '').startsWith('Quick tests'));
  assert.equal(quick.length, 2);
  for (const s of quick) assert.match(s.run, /--changed "\$mb"/);
});

test('section-soft run steps never inline ${{ }} expressions', () => {
  assert.doesNotMatch(runs(), /\$\{\{/);
});

// Behavioral rows (PR #1970 re-gate fix round): run the real guard script in a temp git repo.
const { spawnSync } = require('node:child_process');
const os = require('node:os');

function runGuard(names) {
  const guard = steps().find((s) => String(s.name || '').includes('Windows-illegal'));
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'section-soft-guard-'));
  const rt = fs.mkdtempSync(path.join(os.tmpdir(), 'section-soft-rt-'));
  try {
    const git = (...a) => {
      const r = spawnSync('git', ['-c', 'user.name=t', '-c', 'user.email=t@t', ...a], { cwd: dir, encoding: 'utf8' });
      assert.equal(r.status, 0, r.stderr);
    };
    git('init', '-q');
    for (const n of names) {
      // Buffer names keep raw bytes (e.g. 0xFF) that a JS string cannot hold.
      const full = Buffer.concat([Buffer.from(dir + '/'), Buffer.isBuffer(n) ? n : Buffer.from(n)]);
      fs.mkdirSync(full.subarray(0, full.lastIndexOf(0x2f)), { recursive: true });
      fs.writeFileSync(full, 'x');
    }
    git('add', '-A');
    fs.writeFileSync(path.join(rt, 'guard.sh'), guard.run);
    const r = spawnSync('bash', [path.join(rt, 'guard.sh')], {
      cwd: dir,
      env: { ...process.env, RUNNER_TEMP: rt },
      encoding: 'utf8',
    });
    return { status: r.status, out: r.stdout + r.stderr };
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
    fs.rmSync(rt, { recursive: true, force: true });
  }
}

test('filename guard rejects a tracked name with a tab', () => {
  const r = runGuard(['ok.md', 'tab\tname.md']);
  assert.notEqual(r.status, 0, r.out);
});

test('filename guard rejects a tracked name with a newline', () => {
  const r = runGuard(['ok.md', 'nl\nname.md']);
  assert.notEqual(r.status, 0, r.out);
});

test('filename guard accepts a non-ASCII name like café.md', () => {
  const r = runGuard(['café.md', 'naïve résumé.md']);
  assert.equal(r.status, 0, r.out);
});

test('filename guard still rejects a Windows-illegal backslash name', () => {
  const r = runGuard(['back\\slash.md']);
  assert.notEqual(r.status, 0, r.out);
});

// PR #1970 re-gate, Shield: the vault-uninstaller oracle sweeps are excluded from the soft check on purpose
// (slow, ~22 min; PLAN.md section 2: part PRs get no oracle-sweeps; they run in full CI on the section-to-main PR).
// This row goes red if the exclusion loses that stated reason, or if the job timeout stops leaving room for it.
test('oracle-sweep exclusions in the soft check are deliberate and documented', () => {
  const step = steps().find((s) => String(s.name || '').startsWith('Quick tests (electron-main'));
  for (const s of [
    'src/uninstallVaultsNsh.oracleClassSweep.*.test.ts',
    'src/uninstallVaultsNsh.guardRegionSweep.equiv*.test.ts',
    'src/uninstallVaultsNsh.hardAC.nestedDownloads.test.ts',
  ]) assert.ok(step.run.includes(`--exclude '${s}'`), s); // quoted globs (Claude note)
  assert.match(step.run, /stay excluded here on purpose/);
  assert.match(step.run, /PLAN\.md section 2/);
  assert.match(step.run, /section-to-main PR/);
  assert.ok(doc().jobs['section-soft']['timeout-minutes'] <= 15, 'soft check stays short');
});

// Final-gate fix round (Codex Critic): the base-ref guard must accept every branch name git allows under
// section/, matching the section/** trigger. These rows run the real guard step in a temp git repo.
function runBaseGuard(baseRef) {
  const guard = steps().find((s) => String(s.name || '').includes('base is a section branch'));
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'section-soft-base-'));
  try {
    const git = (...a) => {
      const r = spawnSync('git', ['-c', 'user.name=t', '-c', 'user.email=t@t', ...a], { cwd: dir, encoding: 'utf8' });
      assert.equal(r.status, 0, r.stderr);
      return r.stdout.trim();
    };
    git('init', '-q');
    fs.writeFileSync(path.join(dir, 'README.md'), 'base');
    git('add', '-A');
    git('commit', '-q', '-m', 'base');
    const sha = git('rev-parse', 'HEAD');
    fs.writeFileSync(path.join(dir, 'guard.sh'), guard.run);
    const r = spawnSync('bash', [path.join(dir, 'guard.sh')], {
      cwd: dir,
      env: { ...process.env, BASE_REF: baseRef, BASE_SHA: sha },
      encoding: 'utf8',
    });
    return { status: r.status, out: r.stdout + r.stderr };
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

for (const name of ['section/fix+docs', 'section/café', 'section/a&b', 'section/x', 'section/a/b.c_d-e', 'section/-a', 'section/foo/-bar']) {
  test(`base guard accepts the valid section branch ${name}`, () => {
    const r = runBaseGuard(name);
    assert.equal(r.status, 0, r.out);
  });
}

const badNames = {
  'space': 'section/a b',
  'tab': 'section/a\tb',
  'newline': 'section/a\nb',
  'DEL': 'section/a\x7fb',
  'tilde': 'section/a~b',
  'caret': 'section/a^b',
  'colon': 'section/a:b',
  'question mark': 'section/a?b',
  'asterisk': 'section/a*b',
  'open bracket': 'section/a[b',
  'backslash': 'section/a\\b',
  'double dot': 'section/a..b',
  '@{': 'section/a@{b',
  'trailing dot': 'section/a.',
  'trailing .lock': 'section/a.lock',
  'double slash': 'section/a//b',
  'trailing slash': 'section/a/',
  'component starting with dot': 'section/.a',
  'empty name': 'section/',
  'not a section branch': 'main',
  'shell metacharacters only outside section/': 'feature/$(touch pwned)',
};
for (const [why, name] of Object.entries(badNames)) {
  test(`base guard rejects a base with ${why}`, () => {
    const r = runBaseGuard(name);
    assert.notEqual(r.status, 0, r.out);
    assert.match(r.out, /not a valid section\/\*\* branch/);
  });
}

test('base guard passes BASE_REF only quoted, from the job env', () => {
  const guard = steps().find((s) => String(s.name || '').includes('base is a section branch'));
  for (const line of guard.run.split('\n')) {
    if (line.trim().startsWith('#')) continue;
    for (const m of line.matchAll(/\$BASE_REF/g)) {
      const before = line[m.index - 1];
      const after = line[m.index + m[0].length];
      assert.ok(before === '"' && after === '"', `unquoted $BASE_REF in: ${line}`);
    }
  }
  assert.equal(doc().jobs['section-soft'].env.BASE_REF, '${{ github.base_ref }}');
});

// Final-gate fix round 3 (Codex Critic): per path component, reject Windows-reserved device names and
// components ending in "." or " ". Behavioral rows run the real guard step in a temp git repo.
for (const names of [
  ['console.ts'],
  ['src/nullable.txt'],
  ['a.b/c.ts'],
  ['src/com10.js', 'lpt0.txt', 'auxiliary.md', 'src/dir.d/file e.ts'],
  ['café/naïve.md'],
]) {
  test(`filename guard accepts ${names.join(', ')}`, () => {
    const r = runGuard(names);
    assert.equal(r.status, 0, r.out);
  });
}

for (const name of [
  'CON.ts', 'src/nul.txt', 'Aux', 'com1.js', 'lpt9', 'PRN', 'COM9.tar.gz', 'LPT1.log',
  'dir./x', 'dir /x', 'file.', 'file ',
]) {
  test(`filename guard rejects ${JSON.stringify(name)}`, () => {
    const r = runGuard(['ok.md', name]);
    assert.notEqual(r.status, 0, r.out);
    assert.match(r.out, /Windows-reserved device name|component ending/);
  });
}

test('filename guard fails closed when the component check errors (grep exit 2)', () => {
  const guard = steps().find((s) => String(s.name || '').includes('Windows-illegal'));
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'section-soft-guard-'));
  const rt = fs.mkdtempSync(path.join(os.tmpdir(), 'section-soft-rt-'));
  try {
    const git = (...a) => assert.equal(spawnSync('git', ['-c', 'user.name=t', '-c', 'user.email=t@t', ...a], { cwd: dir }).status, 0);
    git('init', '-q');
    fs.writeFileSync(path.join(dir, 'ok.md'), 'x');
    git('add', '-A');
    // grep stub: the component rules (they start with "(?i)^" or "[. ]") fail with exit 2; others run real grep.
    const realGrep = spawnSync('bash', ['-c', 'command -v grep'], { encoding: 'utf8' }).stdout.trim();
    fs.writeFileSync(path.join(rt, 'grep'), `#!/bin/sh\nfor a in "$@"; do case "$a" in '(?i)^'*|'[. ]$'*) exit 2;; esac; done\nexec '${realGrep}' "$@"\n`, { mode: 0o755 });
    fs.writeFileSync(path.join(rt, 'guard.sh'), guard.run);
    const r = spawnSync('bash', [path.join(rt, 'guard.sh')], {
      cwd: dir,
      env: { ...process.env, RUNNER_TEMP: rt, PATH: `${rt}:${process.env.PATH}` },
      encoding: 'utf8',
    });
    const out = r.stdout + r.stderr;
    assert.notEqual(r.status, 0, out);
    assert.match(out, /filename check failed \(grep exit 2\)/);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
    fs.rmSync(rt, { recursive: true, force: true });
  }
});

// Fix round 5 (Codex Critic): superscript device names COM/LPT ¹ ² ³, plus CONIN$ and CONOUT$.
const superscriptRows = [];
for (const dev of ['COM', 'LPT']) {
  for (const sup of ['\u00b9', '\u00b2', '\u00b3']) {
    superscriptRows.push(`${dev}${sup}`, `${dev}${sup}.txt`, `src/${dev.toLowerCase()}${sup}/file.ts`, `${dev}${sup}.tar.gz`);
  }
}
for (const name of [...superscriptRows, 'CONIN$', 'conout$.txt', 'src/ConIn$/x.ts']) {
  test(`filename guard rejects reserved device name ${JSON.stringify(name)}`, () => {
    const r = runGuard(['ok.md', name]);
    assert.notEqual(r.status, 0, r.out);
    assert.match(r.out, /Windows-reserved device name/);
  });
}

for (const name of ['COM10.txt', 'COMET.txt', 'LPT10', 'src/LPT²x.txt', 'console¹.md', 'CONINPUT.txt']) {
  test(`filename guard accepts the normal name ${JSON.stringify(name)}`, () => {
    const r = runGuard([name]);
    assert.equal(r.status, 0, r.out);
  });
}

test('component checks run grep in a UTF-8 locale so superscripts match', () => {
  const guard = steps().find((s) => String(s.name || '').includes('Windows-illegal'));
  const greps = guard.run.split('\n').filter((l) => /grep -z/.test(l) && /comps/.test(l));
  assert.ok(greps.length >= 2);
  for (const l of greps) assert.match(l, /LC_ALL=C\.UTF-8 grep/);
});

// Fix round 5 (Codex Critic): the base commit SHA must be a 40-hex id of a commit that exists.
function runBaseGuardSha(pick) {
  const guard = steps().find((s) => String(s.name || '').includes('base is a section branch'));
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'section-soft-sha-'));
  try {
    const git = (...a) => {
      const r = spawnSync('git', ['-c', 'user.name=t', '-c', 'user.email=t@t', ...a], { cwd: dir, encoding: 'utf8' });
      assert.equal(r.status, 0, r.stderr);
      return r.stdout.trim();
    };
    git('init', '-q');
    fs.writeFileSync(path.join(dir, 'README.md'), 'base');
    git('add', '-A');
    git('commit', '-q', '-m', 'base');
    const ids = {
      commit: git('rev-parse', 'HEAD'),
      blob: git('rev-parse', 'HEAD:README.md'),
      tree: git('rev-parse', 'HEAD^{tree}'),
    };
    fs.writeFileSync(path.join(dir, 'guard.sh'), guard.run);
    const r = spawnSync('bash', [path.join(dir, 'guard.sh')], {
      cwd: dir,
      env: { ...process.env, BASE_REF: 'section/x', BASE_SHA: pick(ids) },
      encoding: 'utf8',
    });
    return { status: r.status, out: r.stdout + r.stderr };
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test('base guard accepts a real commit SHA', () => {
  const r = runBaseGuardSha((ids) => ids.commit);
  assert.equal(r.status, 0, r.out);
});

const badShas = {
  'a short SHA': () => 'abc123',
  'a non-hex 40-char SHA': () => 'g'.repeat(40),
  'a 41-char SHA': (ids) => ids.commit + 'a',
  'an uppercase SHA': (ids) => ids.commit.toUpperCase(),
  'an empty SHA': () => '',
  'a well-formed SHA that is not in the repo': () => '0123456789abcdef0123456789abcdef01234567',
  'a blob SHA': (ids) => ids.blob,
  'a tree SHA': (ids) => ids.tree,
};
for (const [why, pick] of Object.entries(badShas)) {
  test(`base guard fails closed on ${why}`, () => {
    const r = runBaseGuardSha(pick);
    assert.notEqual(r.status, 0, r.out);
    assert.match(r.out, /base commit is missing or not a 40-char sha/);
  });
}

// Fix round 6 (Codex Critic): Windows ignores spaces before the extension, and trailing dots or spaces,
// when it recognizes reserved device names.
for (const name of [
  'NUL .txt', 'src/COM1  .log', 'COM\u00b9 .x', 'nul  .txt', 'src/LPT\u00b2 .dat', 'CONIN$ .txt',
  'NUL.', 'AUX ', 'com1 ', 'src/LPT9.',
]) {
  test(`filename guard rejects reserved device name with spaces or trailing dots: ${JSON.stringify(name)}`, () => {
    const r = runGuard(['ok.md', name]);
    assert.notEqual(r.status, 0, r.out);
  });
}

for (const name of ['NULL .txt', 'COMET .md', 'CON-x .txt', 'src/nullable .txt', 'COM10 .txt', 'console .md']) {
  test(`filename guard accepts the normal name with a space before the extension: ${JSON.stringify(name)}`, () => {
    const r = runGuard([name]);
    assert.equal(r.status, 0, r.out);
  });
}

// Fix round 7 (Codex Critic): git allows raw bytes in filenames, so the reserved rule must not have to match
// the rest of the component after the stem. Raw-byte names are passed as Buffers.
// Each name is a list of UTF-8 text pieces and raw byte values, e.g. ['NUL.', 0xff, '.txt'].
const raw = (...parts) => Buffer.concat(parts.map((p) => (typeof p === 'number' ? Buffer.from([p]) : Buffer.from(p, 'utf8'))));
for (const name of [
  ['NUL.', 0xff, '.txt'], ['src/COM1 .', 0xff], ['COM\u00b9.', 0xff], ['nul .', 0xc0, 0xaf, '.log'],
]) {
  test(`filename guard rejects reserved device name with raw bytes after the stem: ${JSON.stringify(name)}`, () => {
    const r = runGuard(['ok.md', raw(...name)]);
    assert.notEqual(r.status, 0, r.out);
    assert.match(r.out, /Windows-reserved device name/);
  });
}

// \xffNUL.txt and NUL\xff.txt are accepted: the component does not start with a reserved stem followed by the
// end, spaces, or a dot, so Windows does not treat it as a device name. ok\xff.txt is an ordinary name.
// grep -P in C.UTF-8 returns 1 (no match) on these invalid UTF-8 bytes rather than erroring, so they pass
// the reserved and trailing rules normally; a grep error would still fail the step (exit other than 0 or 1).
for (const name of [
  [0xff, 'NUL.txt'], ['NUL', 0xff, '.txt'], ['ok', 0xff, '.txt'], ['src/ok', 0xff],
]) {
  test(`filename guard accepts a non-reserved name with raw bytes: ${JSON.stringify(name)}`, () => {
    const r = runGuard([raw(...name)]);
    assert.equal(r.status, 0, r.out);
  });
}

test('reserved-name rule does not consume the extension (no .*)', () => {
  const guard = steps().find((s) => String(s.name || '').includes('Windows-illegal'));
  const line = guard.run.split('\n').find((l) => l.trim().startsWith('reserved='));
  assert.ok(line);
  assert.doesNotMatch(line, /\.\*/);
});

// Raw bytes next to the other rules: the trailing-dot/space rule and the illegal-character rule must still
// reject when the component also holds an invalid UTF-8 byte.
for (const name of [['ok', 0xff, '.'], ['ok', 0xff, ' '], ['dir', 0xff, './x'], ['a', 0xff, ':b'], ['a', 0xff, '\tb']]) {
  test(`filename guard rejects a raw-byte name that breaks another rule: ${JSON.stringify(name)}`, () => {
    const r = runGuard(['fine.md', raw(...name)]);
    assert.notEqual(r.status, 0, r.out);
  });
}
