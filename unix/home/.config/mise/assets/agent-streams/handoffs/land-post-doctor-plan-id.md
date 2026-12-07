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
- Moving the doctor after worktree removal would need a shipkit ordering change and isn't required. Don't do it.
- Test: the land-post test runs with PLAN_ID set to a plan absent from main and asserts that no pwf-worktree-plan FAIL
  reaches the land output. Red first.
Gates: `mise run gate:slot -- mise run pr:ship-gates`, then `~/.local/bin/dotfiles-sanctioned --slot pr:ship`; the lead merges.

## Scope add (lead, 2026-12-06 ~19:10; retro-2026-12-06-lead-session-1910.md item 5)

Post-land doctor: "rendered file differs" rows (harness-config-drift, host-option-a dotfiles status) WARN as pending-sync when the lock-step dirty marker names a sha newer than the last applied sync. Otherwise they FAIL. Seen with #567: pr:finish exited 1 after a good merge. Red-first fixture: a dirty marker newer than last-success plus a differing rendered file.
