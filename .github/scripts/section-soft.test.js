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
