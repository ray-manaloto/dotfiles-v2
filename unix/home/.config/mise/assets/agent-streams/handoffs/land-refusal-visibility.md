# land-refusal-visibility

unblocks: none

Source: retro-2026-12-06-land-gate-locks.md (checks 1-3).

1. doctor `worktree-gate-locks`: for each linked worktree, list `*.lock` files in its admin dir that pinned shipkit would refuse, with the
   lsof holder state. WARN in general; FAIL when the worktree's PR is merged.
2. The pr:land preflight runs the same scan before shipkit and names our file and the fix, instead of shipkit's "Git lock". Checks 1 and 2 call one shared, version-aware refusal predicate (the pinned shipkit version decides which lock names refuse), so the preflight never refuses a land the pinned shipkit would allow. Test: an unheld lock that the newer pinned shipkit allows does not block pr:land.
3. doctor `land-refusals`: REFUSED lines in land/*.log from the last 7 days whose cause has no open stream or issue. WARN.
Each check starts red on a fixture. Coordinate with shipkit-release-flock-fix: after 0.1.6, check 1 FAILs only for exclusive
git lock names or held locks.
The "upstream fix sha" field and the pinned-tag doctor row belong to decisions-findable; this stream does not implement them.
