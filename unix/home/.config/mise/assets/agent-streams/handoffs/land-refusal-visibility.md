# land-refusal-visibility

unblocks: none

Source: retro-2026-12-06-land-gate-locks.md (checks 1-3).

1. doctor `worktree-gate-locks`: for each linked worktree, list `*.lock` files in its admin dir that pinned shipkit would refuse, with the
   lsof holder state. WARN in general; FAIL when the worktree's PR is merged.
2. The pr:land preflight runs the same scan before shipkit and names our file and the fix, instead of shipkit's "Git lock".
3. doctor `land-refusals`: REFUSED lines in land/*.log from the last 7 days whose cause has no open stream or issue. WARN.
Each check starts red on a fixture. Coordinate with shipkit-release-flock-fix: after 0.1.6, check 1 FAILs only for exclusive
git lock names or held locks.
Also add to decisions-findable: an "upstream fix sha" field, plus a doctor row that checks the pinned tool's tag contains it.
