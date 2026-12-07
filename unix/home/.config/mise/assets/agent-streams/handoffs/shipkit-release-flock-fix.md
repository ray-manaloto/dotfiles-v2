# shipkit-release-flock-fix

**Why:** pr:land fails to retire a worktree whenever our gates have left their flock files in its gitdir: `.git/worktrees/<wt>/dotfiles-local-{gates,pytest}-v2.lock`, created by `tasks/py/local_gate_receipt.py:190,330`. Installed shipkit 0.1.5 treats any `*.lock` file in the admin dir as a held git lock. Seen in land logs 517, 526 and 567. There are 48 such files across the current worktrees, so every land can hit it.

**The fix already exists upstream, unreleased:** ray-manaloto/shipkit `630d8ab fix(worktree): count a persistent flock lockfile as held only while a process holds it`, in `src/lib/git.cpp:654-665` (`probe_flock_holder`). The latest tag is v0.1.5, and it does not contain 630d8ab.

**Work:**

1. Red-first: write a land-retirement test or fixture with an unheld `dotfiles-local-gates-v2.lock` in the gitdir. It must refuse under 0.1.5 and retire under 0.1.6.
2. Release shipkit v0.1.6 from main through shipkit's own release route (D67 trusted base; check that route's current state in shipkit#23).
3. Bump the dotfiles-v2 shipkit pin to 0.1.6 through the usual deps path.
4. Optional hardening, ours: decide whether `local_gate_receipt.py` should keep its flock file in the gitdir at all. Record the decision in the PR.

**Interim, lead ruling 2026-12-06:** for a land refused this way, soft-delete (`trash`) only `dotfiles-local-*-v2.lock` files that `lsof` shows no holder for, then rerun pr:land. That is exactly what 630d8ab decides; no control is relaxed. The lsof check alone does not prevent a race: a gate started between the check and the trash would lock the old inode, so no gate may run in that worktree until the trash and the pr:land rerun have finished.
Added bound (lead ruling 2026-12-06): the v0.1.6 release contains only shipkit main up to and including 630d8ab plus what is already on main; no new code goes in. If main has unreleased changes beyond the fix, list them in the report. No owner approval needed for the release itself (internal repo; v0.1.3-v0.1.5 cut the same way).
