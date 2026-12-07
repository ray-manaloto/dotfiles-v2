# Handoff: mac-build-disk-guard (lead ruling 2026-12-06 17:5x; goal stream, v8 position 8)

unblocks: [ctr-mac/*]
Why: ctr-mac lock-step is HELD (since 2026-12-03) because a per-merge Mac build filled the disk on Dec 2 (mac-disk-incident section 10). G6 (#529) narrowed image inputs, but the lead's `git grep` of tasks/container, tasks/sync, tasks/py/lockstep* and host tasks found NO free-space guard in the build path. The G6 brief (brief-g6-ctr-mac-no-rebuild.md) required one.
Build: before ANY ctr-mac (Mac) docker buildx build, require >= 40 GiB free on the Docker/data volume; abort a running build if free space drops under 25 GiB. Reuse the existing mac-disk-guard (#463) code, do not build a second one. Red first: a unit test with a stubbed free-space reading (39 GiB refuses, 41 GiB proceeds, mid-build 24 GiB aborts). Keep ctr-pc unchanged. Clears: ctr-mac 4 held cells (after the hold is lifted).
Do NOT lift the hold (`sync:hold --off`): the lead lifts after this merges, then watches one lock-step sync for no per-merge buildx and re-holds if it rebuilds.
Rules: merge main, never rebase; gates via gate:slot / gate:pc; pr:ship to READY; the lead merges.

## Added scope (lead, retro-2026-12-06-after-launcher.md, 17:5x)

- Prove the guard on the FIRST ctr-mac rebuild after the hold lift (it is a full rebuild): record `df` before, during and after into the PR evidence. Run it at a quiet time the agent chooses with the lead's OK; it must NOT be triggered by a merge (run `container:up --target mac` by hand under the lead's go). Do not lift the hold yourself.

## Post-merge rebuild owner (queue PR review, 2026-12-06)

The task agent stops at READY. The first ctr-mac rebuild after this merges belongs to the lead, run manually as `mise run container:up --target mac` with the lead's approval, never merge-triggered. Clearing the file-backed hold (`mise run sync:hold --off`) immediately calls `lockstep_sync.cmd_trigger` to start a catch-up `sync:all` run. Therefore, before running `sync:hold --off`, inspect `${XDG_STATE_HOME:-~/.local/state}/dotfiles-v2/lockstep/pending-recreate-mac.json`: if a `ctr-mac` recreate is pending (or to force the manual rebuild first regardless), keep `ctr-mac` held in `<state>/hold` so catch-up `sync:all` cannot run or rebuild `ctr-mac` yet. While held, run the approved manual `mise run container:up --target mac` (`container:up` ignores `<state>/hold`, checks the new disk guard, and clears `pending-recreate-mac.json` via `session_gate` once idle — if deferred by live sessions, wait for sessions to drain and re-run `container:up --target mac`) while recording `df` before, during, and after into the PR merge note. Only after `pending-recreate-mac.json` is cleared does the lead run `mise run sync:hold --off` and watch the catch-up `sync:all` confirm zero second rebuild.
