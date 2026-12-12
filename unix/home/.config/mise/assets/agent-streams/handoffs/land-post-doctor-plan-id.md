# Handoff: pr:land's post-land doctor fails pwf-worktree-plan on an inherited PLAN_ID

unblocks: none

Date: 2026-12-06. From: lead (retro). To: shepherd. Priority: P2, tiny. Queued as its own stream in `queue.json` (separate worktree from `pr-finish-ordering-test-paths` per `docs/agent-streams.md`).

## Owner request (verbatim)

"focus on why pr:land's live mise doctor project failed pwf-worktree-plan mid-removal, and turn it into a fix in tasks/pr/land so the post-land doctor runs after the worktree is gone"

## Root cause (seen, not inferred)

- It was not mid-removal. shipkit `pr land` runs the land_post hook (.shipkit.toml:9 → tasks/pr/land-post) BEFORE it copies the
  plan files to main and removes the worktree (shipkit src/lib/pr_land.cpp:284 hook, :331 "kept plan files", :358 "removed worktree").
  The #613 output order matches: the doctor WARNING comes before "kept plan files" and "removed worktree".
- tasks/pr/land-post step 3b runs `mise doctor project` in the main checkout with `env -u DOTFILES_DOCTOR_SCOPE -u VIRTUAL_ENV`,
  but PLAN_ID is still set: the worktree's PLAN_ID is inherited, and shipkit's helper allowlist passes it. Main has no
  .planning/<PLAN_ID> yet, so pwf-worktree-plan fails.
- Red loop (lead, on main 36e94088):
  `PLAN_ID=2026-12-06-not-copied-yet mise doctor project` → `FAIL pwf-worktree-plan`;
  `env -u PLAN_ID mise doctor project` → `PASS pwf-worktree-plan`.

## Fix

- tasks/pr/land-post: run every main-checkout step (at least 3b's doctor; check 3a/3c/3d too) with `-u PLAN_ID`. The
  main checkout never pins a PLAN_ID (AGENTS.md; doctor main-checkout-plan-pin), so the doctor must check main as main.
- **Doctor-run ordering (lead ruling 2026-12-06, confirmed by lead-agy 2026-12-07):** Keep `tasks/pr/land-post` in its current shipkit hook position without changing `shipkit` (`src/lib/pr_land.cpp`) hook ordering. Empirical root-cause proof (`PLAN_ID=... mise doctor project` -> `FAIL`, `env -u PLAN_ID mise doctor project` -> `PASS`) established that inherited `PLAN_ID` caused `pwf-worktree-plan` to fail, not mid-removal timing, so moving the doctor after worktree removal is unnecessary (consistent with the owner's 2026-12-07 `"dont overcomplicate this"` directive). If the owner ever explicitly asks to revisit shipkit ordering despite the `-u PLAN_ID` fix, surface via `ask_question` before changing `shipkit`.
- Test: the land-post test runs with PLAN_ID set to a plan absent from main and asserts that no pwf-worktree-plan FAIL
  reaches the land output. Red first.
Gates: `mise run gate:slot -- mise run pr:ship-gates`, then `~/.local/bin/dotfiles-sanctioned --slot pr:ship`; the lead merges.

## Scope add (lead, 2026-12-06 ~19:10; retro-2026-12-06-lead-session-1910.md item 5)

- **Doctor-time pending-sync signal (`tasks/pr/land-post`):** Because `tasks/pr/land-post` runs `mise doctor project` *before* `tasks/pr/land-after` calls `lockstep_sync.py trigger` (which writes the dirty marker), when the prior lock-step sync completed cleanly there is no dirty marker yet at doctor time for the newly merged `main` commit. Define and use a pending-sync signal available when `land-post`'s doctor runs (e.g., comparing `main` `HEAD` SHA directly against the last-applied sync receipt SHA, or writing the pending-sync marker before `land-post` invokes `mise doctor project`) so "rendered file differs" rows (`harness-config-drift`, `host-option-a` dotfiles status) WARN as `pending-sync` when the newly merged `HEAD` is newer than the last applied sync, and otherwise FAIL. Seen with #567: `pr:finish` exited 1 after a good merge.
- **Separate post-land dotfiles check (`tasks/pr/land-after:26` and `tasks/py/pr_land_handoff.py:291`):** Both `tasks/pr/land-after:26` and `tasks/py/pr_land_handoff.py:291` independently run non-strict `bash "${main_root}/tasks/pr/land-dotfiles" --check "${main_root}"` (`mise dot status`), which exits 1 without consulting doctor rows. Apply the pending-sync rule to non-strict `tasks/pr/land-dotfiles --check` (called by `tasks/pr/land-after:26` and `tasks/py/pr_land_handoff.py:291`): when a lock-step sync for the newly merged `main` `HEAD` is pending (pending-sync signal / dirty marker newer than last applied sync), differing rendered files WARN as `pending-sync` rather than failing the land; unexplained drift with no pending sync still exits 1. Keep `tasks/pr/land-dotfiles --check --strict` (`tasks/env/doctor:770`, `check_mac_host`) **strictly fail-closed** on any dotfile drift even while a lock-step sync is running so `env:doctor --target mac-host` never reports a false green.
- **Red-first tests:** Cover (1) clean previous sync + newly merged differing rendered file where `land-post`'s doctor runs *before* `land-after` creates the dirty marker, (2) the full `land-post` + `land-after` / `pr_land_handoff` / `land-dotfiles --check` path confirming pending-sync does not fail a valid merge while unexplained drift still fails, and (3) `--strict` failing closed even when a lock-step sync is pending.
