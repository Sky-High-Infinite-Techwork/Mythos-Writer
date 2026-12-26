# Builder evidence for the Engine re-pin PR (Engine pin 64445bb6 -> ed3eb444)

Tested tree: Writer e4ad05ba5bc6e1b26fad8decb4d2ac1a0b25a1cc. The commit that adds this file changes nothing else, so every code and test file is byte-identical to the tested tree.


Local sandboxed proof for Probe's must-fix items. Writer tip e4ad05ba5bc6e1b26fad8decb4d2ac1a0b25a1cc, Engine ed3eb4448936b1102062b39be9ddb417f329fb4a (the ENGINE_SHA pinned in both lane workflows). Runs were made in a network-isolated user namespace, with the live trees mounted read-only and a private tmpfs over the live lock dir.

**1. Engine worker isolation rows (Round5EngineWorkerIsolation)**

Command: MYTHOS_ENGINE_GIT=<private Engine clone at ed3eb444> python3 .github/scripts/test_engine_lanes_workflow.py Round5EngineWorkerIsolation -v

- test_the_pinned_engine_worker_launcher_cannot_read_the_write_token_file ... ok (PASS, not skipped)
- test_the_pinned_engine_worker_launcher_cannot_read_the_credential_screen_copy ... ok (PASS, not skipped)

Targeted run: Ran 2 tests, OK. Passed 2, skipped 0, failed 0.

Full suite: MYTHOS_ENGINE_GIT=<private Engine clone at ed3eb444> python3 .github/scripts/test_engine_lanes_workflow.py -v

Ran 337 tests, OK (skipped=4). Passed 333, skipped 4, failed 0. Both Round5EngineWorkerIsolation rows show ok in the full run too. The 4 skips are unrelated rows that skip when run as root, because root can read mode-000 paths (the sandbox maps the user to root):
- BuildWatchRound5Tests.test_cleanup_fails_closed_on_an_unreadable_directory_this_user_owns
- BuildWatchRound5Tests.test_cleanup_skips_an_unreadable_directory_another_user_owns
- R5LogDirs.test_an_unreadable_log_dir_is_red_not_nothing_to_save
- TokenAndLogCopy.test_a_log_that_cannot_be_read_saves_nothing

**2. Engine diff 64445bb6..ed3eb444 under scripts/**

`git diff --stat 64445bb6..ed3eb444 -- scripts/`: 39 files changed, 8378 insertions(+), 2591 deletions(-) (per-file list kept in the private Engine repo; Engine is private).


Import closure at ed3eb444, following every import transitively inside scripts/ (static imports, dynamic import calls, and any text mention of the names):

- scripts/engine_state.py: reaches gh_ro, gh_fallback, gh_auth, gate_arm_automerge or nogrok_engine_proof: no. Closure: data_repo, data_root, safe_write.
- scripts/data_repo_cutover.py: reaches any of those five: no. Closure: engine_state, data_repo, data_root, safe_write.
- scripts/electron_cache.py: reaches any of those five: no. Closure: none (no imports from scripts/).

**3. Scope**

The live self-hosted lanes and keyless runs are not part of this proof. They will be covered by the first real dispatch after merge.

**4. Why no lanes dispatch at the new pin before merge**

mythos-engine-lanes.yml and mythos-engine-keyless.yml only run on main: the lanes environment allows main only, and keyless admit rejects any other ref ("ref is not main"). A real dispatch at ed3eb444 can only run after this merges; the first post-merge run is the live check, and a rollback is moving ENGINE_SHA back.
