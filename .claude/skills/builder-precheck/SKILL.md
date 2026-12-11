---
name: builder-precheck
description: REQUIRED before you push, open or update a PR, or say a build or fix round is done. Check your own work (repo tests with no regressions vs main, named mutants, prior findings) and loop back on any failure before asking for review.
---

# Builder pre-check

Owner rule (Skyy, 2026-12-11): every builder checks its own work before calling it done or pushing. A failed self-check sends the work back to the builder and does not use a review round.

This is a builder self-check only. It never approves anything. The external Critic, Shield and Probe reviews remain the review of record.

## Steps

1. **Repo tests.** Run the repo's own tests (see CLAUDE.md "Validate locally"):
   - `npm run lint`
   - `npm run typecheck`
   - `npm test`
   - If UI changed: `rm -rf out/ && npm run build:electron`, then the matching `npm run test:e2e:<name>` script. Prefix it with `xvfb-run --auto-servernum` when no display exists.

   Any test that fails on your head but passes on `origin/main` is a FAIL. Re-run each failing test on a clean `origin/main` worktree and report that command and result. Never weaken a test to get green.

2. **Named mutants.** If a reviewer named mutants, commit first, then apply each one and confirm a test goes red. After each one, restore the files and verify a clean tree: `git diff --exit-code <pre-mutation commit>` is clean and `git status --porcelain` matches its pre-mutation output. A surviving mutant that is not equivalent means not done.

3. **Prior findings.** Re-read every prior Critic, Shield and Probe finding. For each one, state: fixed (with file:line evidence) or still open. Any open HARD means not done.

4. **Credentials.** Never push if a credential is in the diff or in any commit you will push (`git log -p origin/main..HEAD`). If one was already pushed, stop and escalate so it can be rotated.

5. **Loop limit.** Fix and re-run. After 3 failed attempts, stop and escalate. Don't push further.

## Report

Put a short `Pre-check:` block in your report. List the exact commands you ran and their results. Anything not run is written "not run", never PASS. Writer has no shared suite runner, so write suite evidence as "none".

```
Pre-check: PASS | FAIL (attempt N of 3)
- lint: <command> -> <result>
- typecheck: <command> -> <result>
- unit: <command> -> <result>
- e2e: <command> -> <result> | not run (<why>)
- vs origin/main: no new failures | <failing tests>
- mutants: <each mutant> -> killed | survived | none named
- prior findings: <reviewer id> -> fixed <file:line> | still open
- credentials in diff: none | found (escalated)
- suite evidence: none
```
