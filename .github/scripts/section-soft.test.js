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
    for (const n of names) fs.writeFileSync(path.join(dir, n), 'x');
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
  ]) assert.ok(step.run.includes(`--exclude ${s}`), s);
  assert.match(step.run, /stay excluded here on purpose/);
  assert.match(step.run, /PLAN\.md section 2/);
  assert.match(step.run, /section-to-main PR/);
  assert.ok(doc().jobs['section-soft']['timeout-minutes'] <= 15, 'soft check stays short');
});
