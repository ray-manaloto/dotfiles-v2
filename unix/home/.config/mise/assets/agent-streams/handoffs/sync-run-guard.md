# Handoff: foreground `sync:all` refuses to start while a lock-step runner is live

unblocks: none

Date: 2026-12-06. From: lead (retro). To: shepherd. Priority: P1, small. It caused spurious red syncs today.

## Owner request (verbatim)

"focus on why the lead hand-killed the agents-secrets fnox daemon 4 times today and the sync kept colliding with the land-triggered sync, and turn it into a sync:all guard that refuses to start while another runner is live"

## Root cause (seen, origin/main bf60629d)

- tasks/py/lockstep_sync.py:1237 cmd_trigger (what pr:land calls) takes `runner.lock` (LOCK_EX|LOCK_NB, :1246-1262) and coalesces.
- cmd_run (:949, the foreground `mise run sync:all`) does NOT take runner.lock. A manual sync started while a land-triggered runner is live
  runs concurrently and collides on per-target locks.
- Evidence: run 1796601027113159000-bf60629dff2e. vm.log has "flock_exec: vm-sync is busy (another run holds .../vm-sync.lock)"; the proj-* logs have
  "ln: failed to create symbolic link '.local/state/dotfiles-v2/project-locks/<uuid>/proj-…': File exists". The same run, repeated alone
  (1796601181393425000), passed those targets.

## Do

1. cmd_run takes runner.lock non-blocking. If it's held, refuse (exit 75) with: the live runner's pid, the sha it's syncing, its start time, and the
   next step (`sync:all --status` to watch, or `--trigger` to coalesce one more run). Optional `--wait` blocks until free.
2. Unit tests, red first: a held runner.lock makes cmd_run refuse with exit 75 and names the holder; a free lock lets it proceed.
3. `sync:all --status` shows "RUNNING: pid, sha, started, trigger" when the lock is held, so a live run is visible before anyone starts one.
Gates via `gate:slot` and `pr:ship-gates` per task-agent-brief step 4; pr:ship to READY; the lead merges.

## Scope add (lead, 2026-12-06 18:50)

env:doctor drift must compare against the run's recorded sha, not live origin/main. Evidence: ctr-pc went red on bf60629d only because #615 merged mid-run (ctr-pc.log:333). Red first: a fixture where origin/main advances mid-run and the row stays green.

## Scope add (lead, 2026-12-06 ~18:45): bound the deploy lag (retro-2026-12-06-undeployed-fix.md)

1. doctor `lockstep-lag`: WARN when a target misses a green-CI sha for >15 min, FAIL past 60. Name the newest green sha, the sha waited on, and the pending job.
2. `ci_wait` writes lockstep/waiting.json (sha, pending jobs, since); `sync:all --status` prints it.
3. Deploy the newest green sha that contains the dirty work while the newest sha is pending, then rerun for the newest. Never deploy red.
4. Per-target CI gate: host targets (mac, pc, vm) wait for Changes, Lint/Gates/Tests and Bootstrap Convergence; container targets also wait for their arch's Image Build.
Each step starts red on a unit-test or fixture. Seen 2026-12-06: #615 (39d89bbc) green at 18:28:36 but not deployed. It waited behind f091c87f's amd64 Image Build.

## Review amendments (queue PR review, 2026-12-06)

1. The runner's own child: `cmd_runner` holds `runner.lock` while `run_once` starts a separate `cmd_run` process. If every `cmd_run` takes the lock, the runner's child refuses and land-triggered syncs stop. Specify an ownership handoff (for example the runner passes its held lock to the child through an inherited descriptor or an environment marker the child verifies), while unrelated `cmd_run` processes still refuse on a held lock without blocking. Red-first test: a runner-spawned `cmd_run` runs; a foreign `cmd_run` refuses.
2. Pending triggers: if a land triggers sync while a foreground `cmd_run` holds `runner.lock`, `cmd_trigger` writes the dirty marker and returns without starting a runner. The foreground run must, when it releases the lock, start a runner if a dirty marker exists at release, whatever its timestamp (`cmd_trigger` writes the marker before it tries the lock, so the marker can predate the foreground run), or `cmd_trigger` must schedule one. Red-first test: a trigger during a foreground run produces a follow-up sync after it exits.
