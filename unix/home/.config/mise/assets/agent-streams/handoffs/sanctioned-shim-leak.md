# Handoff: sanctioned-shim-leak (P1, shepherd-requested)

unblocks: none

## Goal and current state

Stop orphaned `libexec/sanctioned/git` shim processes leaking from pytest (load ~380 on the Mac).

- Worktree: ~/dev/github/ray-manaloto/dotfiles-v2-sanctioned-shim-leak
- Branch: wt/sanctioned-shim-leak, PLAN_ID 2026-12-06-sanctioned-shim-leak
- Head sha: 7874a88328cc098301e40d6f139ecd7777b90258 (= origin/main at creation; NO commits made)
- PR: none
- Uncommitted (all intended): libexec/sanctioned/git, tests/test_container_sync_workspace_ready.py, tests/test_dotfiles_sanctioned.py

## Root cause (verified)

`tests/test_container_sync_workspace_ready.py::_run` set `REAL_GIT = shutil.which("git")`. When the test runs under the
sanctioned PATH (shim dir first, as in pr:ship gates), that resolves to the shim itself. Chain:
fake git (bin_dir) -> `exec $REAL_GIT` = shim -> shim strips its own dir, picks next `git` on PATH = the fake git -> fake
git execs the shim again -> infinite exec loop. `subprocess.run(timeout=60)` kills only the direct child, so grandchildren
survive as launchd orphans.

## Changes made

1. libexec/sanctioned/git: re-entry guard, env counter `DOTFILES_GIT_SHIM_DEPTH`; at depth >= 8 prints "re-entered 8 times"
   and exits 126.
2. test_container_sync_workspace_ready.py: `_real_git()` skips sanctioned shims; `_run_group()` runs the sync script in its own
   session (`start_new_session`) and `killpg(SIGKILL)` in `finally`; `_run` uses both; `import signal` added.
3. test_dotfiles_sanctioned.py: new `test_git_shim_fails_fast_when_a_git_on_path_bounces_back_to_it` (bounce git on PATH;
   expects rc 126 + "re-entered" within 20s; kills its pgid in finally).

## Verified / not verified

- Red loop (scratchpad script <scratch path> own pgid, timeout 30): before the fix
  `-k sccache_path_failure` with shim first on PATH hit rc=124 (hang); after the fixture fix: rc=0, 0 survivors in the pgid.
- New regression test: green on new shim, RED (Failed: "looped instead of failing fast") on old shim (HEAD version); no
  leftover processes after.
- NOT finished: a background run of both full test files plus `ruff format`/`ruff check` on the two test files was started
  (task bsywchupx, output <scratch path>
  Result not seen; ruff format may have rewritten the test files, so re-check `git diff`.
- Not done: plan files update, Stage 1 review, commit, gates, ship.
- Stray shim processes seen in `ps` from other exports (b114a421..., 7874a883...) are not mine; do not kill them.

## Next steps (in order)

1. Read the bsywchupx output; re-run
   `PATH="$PWD/libexec/sanctioned:$PATH" timeout 300 .venv/bin/python -m pytest -p no:cacheprovider -q tests/test_dotfiles_sanctioned.py tests/test_container_sync_workspace_ready.py`
   (no -n auto) and `ruff check` those files. Confirm `ps` shows no leftover shim processes you started.
2. Update .planning/2026-12-06-sanctioned-shim-leak/task_plan.md (phases, Errors table); if edited, run pwf attest-plan.sh --target 2026-12-06-sanctioned-shim-leak.
3. Commit by file name (message via file + `git commit -F`), ending with `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`; commit message should state the root cause above.
4. Stage 1 review loop per task-agent-brief (independent reviewer on the exact sha).
5. HOLD before gates: wait until the shepherd releases a slot, then `mise run gate:slot -- ...pr:ship-gates`, record Stage 1/2,
   `dotfiles-sanctioned --slot pr:ship`, stop at READY. Wave position: set by the shepherd (not assigned to me).

## Open questions / rulings

- Lead ruling: while `mise run gate:slot --status --json` shows a hold, targeted single tests only; stop before gate:slot/pr:ship-gates/pr:ship and reply "ready for slot".
- Open: is depth limit 8 acceptable (legit nesting is 1-2 levels)? Does the `push` branch's `env -u` path need the counter unset? (It is inherited; harmless.)
- One dcg block hit (redirect to dynamic path in a heredoc script); resolved by writing the script with the Write tool, no re-run of the same command.

## Suggested skills

mattpocock-skills:diagnosing-bugs, task-agent-brief, verification-altitude, post-task-learn (before pr:land).

## Update (lead, after handoff)

- First full run of both test files passed (summary line cut off). ruff: 2 of 3 fixed; SIM102 in tests/test_container_sync_workspace_ready.py still open.
- A re-run after lint fixes was background task bl2kl5749 in the old lead session (output may be gone): re-run both test files yourself, fix SIM102, then continue from step 2.

## Final (lead, supersedes the "not finished" notes above)

- ruff check clean, ruff format no changes; targeted tests pass (sccache/stale fixture + git-shim tests); regression test red on old shim, green on new. Loop: rc=124 before, rc=0 no survivors after. Ready for slot: commit, Stage 1/2, gates, pr:ship.

## Reconcile with current main first (queue PR review, 2026-12-06)

This handoff was written against an older main. `origin/main` has since removed `libexec/sanctioned/git`, and the test helper in `tests/proc_group.py` already provides `run_in_group`. Pre-launch check confirmed `wt/sanctioned-shim-leak` (`7874a883`) still holds uncommitted edits to `libexec/sanctioned/git` (+10), `tests/test_container_sync_workspace_ready.py` (+46/-7), and `tests/test_dotfiles_sanctioned.py` (+30).

1. Run `git status --short` first:
   - **If the uncommitted edits listed above are present:** stash them, merge `origin/main` (never rebase), drop the obsolete `libexec/sanctioned/git` edit (and any `git_shim` bounce test that targets the removed file), pop/re-apply only the process-group / test fixes that still apply on top of `tests/proc_group.py::run_in_group`, and verify against current `main`.
   - **If those edits are absent (clean or fresh worktree):** verify `origin/main` directly to confirm whether `tests/test_container_sync_workspace_ready.py` and `tests/test_dotfiles_sanctioned.py` still leak any subprocesses or miss `run_in_group` cleanup, implement/fix only what `origin/main` still lacks, and describe the remaining scope against current `main` in your plan before editing.
2. Tests: run targeted single tests only, one pytest process at a time, with the existing no-parallelism and process-cleanup constraints. A full-file run is allowed only when the lead permits it in writing.
