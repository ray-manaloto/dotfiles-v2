# Handoff: mac-build-disk-guard (lead ruling 2026-12-06 17:5x; goal stream, v8 position 8)

unblocks: [ctr-mac/*]
Why: ctr-mac lock-step is HELD (since 2026-12-03) because a per-merge Mac build filled the disk on Dec 2 (mac-disk-incident section 10). G6 (#529) narrowed image inputs, but the lead's `git grep` of tasks/container, tasks/sync, tasks/py/lockstep* and host tasks found NO free-space guard in the build path. The G6 brief (brief-g6-ctr-mac-no-rebuild.md) required one.
Build: before ANY ctr-mac (Mac) docker buildx build, require >= 40 GiB free on the Docker/data volume; abort a running build if free space drops under 25 GiB. Reuse the existing mac-disk-guard (#463) code, do not build a second one. Red first: a unit test with a stubbed free-space reading (39 GiB refuses, 41 GiB proceeds, mid-build 24 GiB aborts). Keep ctr-pc unchanged. Clears: ctr-mac 4 held cells (after the hold is lifted).
Do NOT lift the hold (`sync:hold --off`): the lead runs the manual rebuild below while held, then lifts the hold and watches one lock-step sync for no per-merge buildx and re-holds if it rebuilds.
Rules: merge main, never rebase; gates via `gate:slot` and `pr:ship-gates` per task-agent-brief step 4; pr:ship to READY; the lead merges.

## Added scope (lead, retro-2026-12-06-after-launcher.md, 17:5x)

- Prove the guard on the FIRST manual ctr-mac rebuild after this PR merges (while ctr-mac remains held in `<state>/hold` before `sync:hold --off`, per the post-merge rebuild sequence below): the lead runs `mise run container:up --target mac` manually at a quiet time (never merge-triggered) and records `df` before, during, and after into the PR merge note. Do not lift the hold yourself.

## Post-merge rebuild owner (queue PR review, 2026-12-06)

The task agent stops at READY. The first ctr-mac rebuild after this merges belongs to the lead, run manually as `mise run container:up --target mac` with the lead's approval, never merge-triggered. Clearing the file-backed hold (`mise run sync:hold --off`) immediately calls `lockstep_sync.cmd_trigger` to start a catch-up `sync:all` run. Therefore, before running `sync:hold --off`, inspect `${XDG_STATE_HOME:-~/.local/state}/dotfiles-v2/lockstep/pending-recreate-mac.json`: keep `ctr-mac` held in `<state>/hold` so catch-up `sync:all` cannot run or rebuild `ctr-mac` first, and run the approved manual `mise run container:up --target mac` (`container:up` ignores `<state>/hold`, checks the new disk guard, and `session_gate` removes `pending-recreate-mac.json` before recreation and bootstrap finish). Only after `mise run container:up --target mac` exits `0` (recreation and bootstrap complete; if deferred by live sessions, wait for sessions to drain and re-run `container:up --target mac`), `pending-recreate-mac.json` is absent, and `df` before, during, and after is recorded in the PR merge note does the lead run `mise run sync:hold --off` and watch the catch-up `sync:all` confirm zero second rebuild.
