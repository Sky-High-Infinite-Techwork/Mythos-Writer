# Mythos Writer — agent rules

## Source of truth
- The task's dispatch (plan slice + design delta) sets scope. Don't add surfaces it doesn't name.
- Owner decisions: `plans/ProjectGoalOverView/00-decisions-log.md`. Design: `plans/design-handoff/v2/`; the prototype wins any disagreement with `FULL-SPEC.md`.

## Done = required checks green on the PR head
Required: `ci`, `notes-windows`, `screenshot-check`. A branch with any red required check is not done.
- `ci` aggregates lint, typecheck, unit, `build-electron` and four Playwright e2e shards (path-filtered; docs-only diffs may skip e2e).
- `notes-windows` runs native Windows notes/vault suites that Linux CI can't see.
- `screenshot-check`: PRs that touch renderer UI need a screenshot in the PR body or a comment, or the `screenshot-exempt` label.
- `build-linux` / `build-windows` run on `main` pushes, `workflow_dispatch`, and `release.yml` (not on pull requests). There is no `build-macos` job.
- A red required check that is unrelated to your diff still blocks. Report it; don't work around it.

## Never merge
Builders never merge or enable auto-merge. `.github/workflows/mythos-gate-auto-merge.yml` was removed. A human merges only after tip-bound Critic + Shield + Probe and the required checks (`docs/MERGE_GATE.md`).

## Validate locally (repo root, npm workspaces: frontend, electron-main, shared)
```bash
npm ci
npm run lint -w frontend
npm run typecheck
npm run test
rm -rf out/ && npm run build:electron   # e2e launches out/main/main.js, so rebuild first
xvfb-run --auto-servernum npx playwright test e2e/<spec>.spec.ts --reporter=list --workers=1   # drop xvfb-run if a display exists
npm run preflight                       # full CI-parity gate; `-- --fast` skips e2e (CI-PREFLIGHT.md)
```

## Tests
- If a change alters behavior, add or update tests in the same PR. Each new test must fail before the fix.
- Never weaken a test to get green: no deleted assertions, `.skip`/`.only`, widened timeouts or looser locators.
- Reachability: a user must reach the feature from a fresh profile by clicking. Tests must not pre-seed the thing under test.
- Wire a new e2e spec into an existing `test:e2e:*` script in `package.json` that `ci.yml` already runs. Don't edit `.github/`.

## No-touch without owner approval (carve-outs)
`.github/**`, migrations (`electron-main/src/db.ts`, vault migrations), auth, secrets / `.env*`, release config (`release.yml`, `electron-builder.*`). Make dependency or lockfile changes, and version bumps, only when the task asks for them.

## Cross-platform
- Match import casing exactly (Linux CI is case-sensitive).
- Build filesystem paths with `path` helpers; never hardcode separators.

## Keep sessions small (Skyy, 2026-12-27)
1. One session, one job. When the job is finished, write the note and stop. New work goes to a new session.
2. Read only what the job needs: one section or a line range, not whole files. Never skip a safety or checking rule to save tokens. When unsure, read it.
3. Take fewer, bigger steps. Put commands that don't depend on each other in one call. Print only the lines you need; save long output to a file and search it.
4. Save the job's note at each finished piece of work and before any wait, not after every small step. Keep it to about one screen, with links, and no secrets. Lane builders: the note is your one `HANDOFF` comment on the PR, edited in place. Other jobs: one comment on the issue or PR with Goal, Now, Next step, Branch and last commit, Decisions, Key facts, Ruled out.
5. After a compression, or when picking up a job, read the note first. Then recheck the current commit, whether each approval still covers it, and the required checks. The live state wins over the note. Don't re-read files the note covers unless they changed.
6. Wake up less: wait for an event, not a timer. Message another session only for a result, a blocker or a question.
7. If a session has been quiet for over an hour and new work comes in, start a new session from the note (review and CI-fix rounds still go to the lane's own agent).
8. When the note passes its cap, tidy it, but keep a line for every decision and everything ruled out.

## Compact instructions
When you compress this conversation, keep these word for word: the job and its links, the branch and last commit, the exact next step, every decision or approval from Skyy with its date, everything ruled out and why, open blockers, and the ids of anything still running or waited on. Drop file contents, logs and finished steps, and keep a path or link to each instead.
After a compression, read the job's note first. Then recheck the current commit, the approvals and the required checks.

## Code hygiene

- ARIA: prefer native elements; any role you add follows its full WAI-ARIA pattern; never aria-label a plain span/div; never leave a focusable control inside an aria-hidden subtree; run axe on changed components.
- After deleting, renaming or moving a file, symbol, view or path, rg the repo for the old name and fix every comment, doc and spec that still names it in the same PR.

## Final report
What changed; tests added or relied on; why `ci` and `notes-windows` should pass (or why N/A); remaining risks.
