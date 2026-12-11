---
name: builder-precheck
description: REQUIRED before you push, open or update a PR, or say a build or fix round is done. Run the pre-check (tests with no regressions vs main, mutation check, fresh-session Critic/Shield/Probe self-review) and loop back on any failure before asking for review.
---

# Builder pre-check (run it before every push or "done")

Owner rule (Skyy, 2026-12-11): every builder checks its own work before it pushes or calls the work done. Review rounds are capped at 3, so work that fails an obvious check wastes a round. The pre-check costs no review round. It can only send work back to you. It never approves.

## The four checks (all must pass)

1. **Tests, no regressions vs `main`.**
   - Run `npm run lint`, `npm run typecheck` and `npm test` on your final commit (`npm run preflight -- --fast` covers all three).
   - If you touched renderer UI or e2e-covered flows, run the matching `test:e2e:*` script after `rm -rf out/ && npm run build:electron`.
   - Anything that passes on `origin/main` must pass on your head. If a test is red, run it on a clean `origin/main` worktree. Red there too means it's a pre-existing failure: name it in your report. Red only on your head means you fix it.
   - Never weaken a test to get green (see CLAUDE.md "Tests").
2. **Mutation check (the tests prove the change).**
   - For each changed source function, break it by hand: flip the key condition, return early, drop the call. Run the tests that cover it and confirm at least one goes red. Then restore the file and check `git diff` is clean.
   - Kill every mutant a reviewer named in an earlier round, and confirm each kill.
   - A mutant that no input can tell apart from the real code is "equivalent". Write `<mutant>: EQUIVALENT <why>` in your report. Any other survivor needs a new test.
3. **Fresh-session self-review.**
   - Start a NEW session or subagent that did not write the code (Claude Code: a Task subagent; Cursor: a new chat or subagent). Give it only `git diff origin/main...HEAD` and the checklist below.
   - It lists every HARD finding as `- [critic|shield|probe] HARD: <file:line> <problem> -> <fix>` and ends with `PRECHECK-REVIEW: PASS` or `PRECHECK-REVIEW: FAIL`.
   - Fix every HARD, then run checks 1-3 again on the new commit.
4. **Loop limit.**
   - A failed check goes back to you, the builder: fix it and re-run the pre-check. You get up to 3 internal tries, and they don't count as review rounds.
   - Still failing after 3 tries: don't push. Write a short escalation in your final report (what still fails and why) so the coordinator can decide.

## Self-review checklist (same as the real reviewers)

- **Critic (code):** the diff matches the task's scope with no stray files. Edge cases, error paths, empty or null values and ordering are handled. Guards, parsers and timeouts fail closed. Every prior reviewer finding is really fixed. Each new guard has a test that goes red when the guard is removed. No dead code, and no duplicate logic that should be a util.
- **Shield (security):** no secrets, tokens or `.env` values in code, tests, logs or fixtures. No new IPC or `nodeIntegration` holes, unsafe `shell.openExternal` calls, path traversal, or `eval` or HTML injection. Input from vault files, imports or the network is validated. Nothing changed under the carve-out paths (`.github/**`, migrations, auth, release config) unless the task approved it. No new or bumped dependency unless the task asked for it.
- **Probe (QA / proof):** a user can reach the feature from a fresh profile by clicking, and tests don't pre-seed the thing under test. New tests fail on the old code. Required checks are expected to pass (`ci`, `notes-windows`, `screenshot-check`; renderer UI needs a screenshot or `screenshot-exempt`). Cross-platform rules are followed: exact import casing and `path` helpers.

## Report (add to your final report or PR body)

```
Pre-check: PASS (try N of 3)
- tests: lint / typecheck / npm test green; e2e: <specs or N/A>; pre-existing reds on main: <list or none>
- mutants: <n> checked, all killed; equivalent: <list or none>; reviewer-named: <list> killed
- self-review: fresh session, PRECHECK-REVIEW: PASS (HARDs fixed: <list or none>)
```
