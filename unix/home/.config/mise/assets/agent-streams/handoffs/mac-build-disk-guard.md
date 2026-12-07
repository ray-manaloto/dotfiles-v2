# Handoff: mac-build-disk-guard (lead ruling 2026-12-06 17:5x; goal stream, v8 position 8)

unblocks: [ctr-mac/*]
Why: ctr-mac lock-step is HELD (since 2026-12-03) because a per-merge Mac build filled the disk on Dec 2 (mac-disk-incident section 10). G6 (#529) narrowed image inputs, but the lead's `git grep` of tasks/container, tasks/sync, tasks/py/lockstep* and host tasks found NO free-space guard in the build path. The G6 brief (brief-g6-ctr-mac-no-rebuild.md) required one.
Build: before ANY ctr-mac (Mac) docker buildx build, require >= 40 GiB free on the Docker/data volume; abort a running build if free space drops under 25 GiB. Reuse the existing mac-disk-guard (#463) code, do not build a second one. Red first: a unit test with a stubbed free-space reading (39 GiB refuses, 41 GiB proceeds, mid-build 24 GiB aborts). Keep ctr-pc unchanged. Clears: ctr-mac 4 held cells (after the hold is lifted).
Do NOT lift the hold (`sync:hold --off`): the lead lifts after this merges, then watches one lock-step sync for no per-merge buildx and re-holds if it rebuilds.
Rules: merge main, never rebase; gates via gate:slot / gate:pc; pr:ship to READY; the lead merges.

## Added scope (lead, retro-2026-12-06-after-launcher.md, 17:5x)

- Prove the guard on the FIRST ctr-mac rebuild after the hold lift (it is a full rebuild): record `df` before, during and after into the PR evidence. Run it at a quiet time the agent chooses with the lead's OK; it must NOT be triggered by a merge (run `container:up --target mac` by hand under the lead's go). Do not lift the hold yourself.

## Post-merge rebuild owner (queue PR review, 2026-12-06)

The task agent stops at READY. The first ctr-mac rebuild after the hold is lifted belongs to the lead, run manually as `container:up --target mac` with the lead's approval, never merge-triggered. Clearing a file-backed hold starts a catch-up sync, so before lifting it the lead checks that no pending ctr-mac recreate would let that sync rebuild first; if one would, the hold stays until the lead's manual build is armed to record `df`. Record the `df` readings before, during and after the build in the PR evidence (the lead pastes them in the merge note).
