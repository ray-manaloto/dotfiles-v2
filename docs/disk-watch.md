# Disk watch on the Mac host

On 2026-12-02 the Mac's data volume filled and every agent and gate failed on ENOSPC. The warning that should
have fired was the sunset repository's monit disk watch, which had been stopped on 2026-11-23 and never ported.
This page covers its port and the guards added around it. The owner's ruling (2026-12-02): reuse the existing
monitoring; do not build a new cron or alerting script.

## Layers

| Layer | What | Where |
|---|---|---|
| On-host alarm | monit checks the data volume every minute and runs `monit:alert` (macOS notification plus `monit-alert.json` for agents) | `config.macos.toml`: `[bootstrap.files."~/.config/monit/monitrc"]`, `[bootstrap.macos.launchd.agents.monit]`, `"brew:monit"` |
| Writer record | `disk:log` appends free space and the processes that wrote most since the previous minute | `~/.local/state/dotfiles-v2/disk-watch/samples.jsonl` |
| Snapshot | `disk:snapshot` records the biggest folders (`du -k`, allocated blocks), `ps` and big or deleted-but-open files | `~/.local/state/dotfiles-v2/disk-watch/snapshots/<time>/` |
| Off-host alarm | Beszel hub Disk alert for the `Mac` system at 85% for 10 minutes | `mise run hub:alerts` in the `ray-manaloto/pc-hub` checkout (repo task) |
| Doctor | `disk-host` in the global `mise -C ~ doctor project` runs `disk:check` (pass or fail only; `mise run disk:check` prints the details) | `unix/home/.config/mise/conf.d/doctor-host.toml` |
| Guards | `gate:slot` (exit 73) refuses to start at the fail threshold | `docs/pr-shipping-protocol.md`, Shared gate slots |
| Build guard | `mac_build_guard.py` wraps every Mac Docker Desktop image build: 40 GiB free to start, stopped under 25 GiB (exit 73); it holds the shared `docker-build` lock and exits 75 (retryable) when a cache prune holds it | `tasks/py/mac_build_guard.py`, `docs/shipping/lockstep-sync.md` |

## Thresholds

All of them come from the fleet registry's `retention` block (`unix/home/.config/mise/assets/fleet-registry.json`):
warn at 85% used, fail at 95%. The doctor check `disk-watch-config` keeps the monitrc percentages equal to the registry.
The sunset monitrc's absolute floors stay as well: alerts under 150 and 100 GiB free.

| Rule (monitrc) | Action | Repeats while it holds |
|---|---|---|
| `space usage >= 85 %` | `monit:alert` | every 240 cycles (4 h) |
| `space usage >= 95 %` | `monit:alert`, `disk:snapshot` | every 60 and 30 cycles |
| `space free < 150 GB`, `< 100 GB` | `monit:alert` (and `disk:snapshot` under 100) | every 240 (and 30) cycles |
| `check program disk-log` | `disk:log` every cycle (task file run directly, 90 s timeout); `monit:alert` if it exits 1; `monit:probe-slow` (status above 1, which includes the timeout kill, status 9) | every 240 cycles |
| `swap usage > 10 GB for 5 cycles` | `monit:alert` shows current swap use and free disk space | every 240 cycles |

macOS grows swap in steps. When 2 GB of 3 GB is in use, a percentage alarm can ring even with 515 GB of disk
free. The absolute limit catches sustained growth like the 40 GB that swap occupied on the data volume on 2026-12-02.

An interrupted `disk:log` cannot tell how full the disk is now. On 2026-12-04, seven kills at load 120 on 12 cores
raised seven disk alerts at 81% used. `monit:probe-slow` now shows **Mac overloaded** at most once per 3.5 hours.
The warning starts with load and cores, then gives the free space from the last complete sample if available.
`probe-slow.json` keeps the raw Monit description and the count of events since the last warning.

The doctor's `host-load` check warns when the 1-minute load exceeds twice the cores and names the busiest worktrees.
`py:test`, the hk pytest steps and the pre-push pytest run inside a shared `gate:slot` lane
(`DOTFILES_GATE_NO_AUTO_SLOT=1` opts out), so concurrent agents cannot each start a full-core `-n auto`.

monit's `GB` is 1024^3 bytes. Its `space free` is `f_bavail`, the space a normal user can write
(`src/device/sysdep_DARWIN.c`). Its percent can differ from `df`'s `used/(used+avail)` by the volume's reserved blocks.
`disk:log` also starts `disk:snapshot` when free space drops by 20 GiB or more between two samples a minute apart. Both see only what is
visible at a poll: a write and delete between two samples leaves no drop, and writes are named only for processes
still running at a scan. A snapshot that fails to start
leaves its error in `snapshot.err` in the state folder; when that file cannot be opened, `disk:log` exits 1 (so
monit alerts) and the snapshot's errors go to `disk:log`'s own stderr.

macOS holds monit responsible for what the snapshot's `du` reads, so the snapshot leaves out other apps' private
data: of `~/Library/Containers` it measures only Docker's folder, and in `~/Library/Caches` it skips `com.apple.*`
(#1485). monit needs no Full Disk Access; do not grant it.

## What disk:log can and cannot see

macOS gives a normal user the byte counters of their own processes (`proc_pid_rusage`). Root daemons such as the
Content Caching server, kernel swap and `fseventsd` are invisible to it. Each sample counts them in `unreadable_pids`.
For those writers, run `sudo powermetrics --samplers tasks --show-process-io` by hand.

## Doctor: disk:check

`mise run disk:check` on the Mac host reports the findings below. `mise -C ~ doctor project` runs it as the
`disk-host` check, which shows only pass or fail (plain `mise doctor` does not run `[doctor.checks]`).

- `disk_pressure`: fails at the registry's fail percent and warns at the warn percent.
- `content_cache_limit`: warns when Content Caching is on with no `CacheLimit`. On 2026-12-02 it held 156 GB.
- `docker_raw`: Docker.raw allocated vs logical size, the same numbers as `ls -ls`. The file is sparse and only grows.
- `monit`: warns when monit is not answering, or answers without the `data` and `disk-log` services monitored.

The global doctor's `disk-host` skips the Tart VM and dev containers. Run directly in the VM, `disk:check`
reports only `disk_pressure` and skips the Mac-host checks. It needs no root.

## Applying it on the Mac host

`mise run host:services --apply-files` applies `[bootstrap.files]`, `[bootstrap.packages]`, the services and the
launchd agents (without `--apply-files` the files and packages parts are only previewed, because they act on every
declaration in the home config). That writes the 0600 monitrc, replacing the stale one the sunset repo generated, installs `brew:monit`, and starts
`dev.mise.monit`. The files part also enforces every declared directory mode in `conf.d/dotfiles.toml`. On first apply it
tightens `~/.claude`, `~/.codex`, `~/.codex/agents` and `~/.codex/rules` from 0755 to the declared 0700. Check
with `mise run host:services --check` and `mise run disk:check`. After a monitrc change, `mise run host:services --apply-files` reloads monit
automatically when the live file changes.

## Beszel (off-host second alarm)

`mise run hub:alerts` in the `ray-manaloto/pc-hub` checkout reads the hub through the tailnet and shows the current Disk alert for the `Mac` system.
`--apply` upserts it at 85% for 10 minutes. The hub trusts Tailscale Serve's `Tailscale-User-Login` header, so no
Beszel credential is involved, and a rerun converges. Beszel 0.21.2 keeps one Disk alert per system and user
(unique index on user, system and name; declarative alerts are henrygd/beszel#2527), so the 95% line is monit's job.
Beszel's Disk alert is not per-filesystem (henrygd/beszel#889).

`mise run hub:alerts --notify-from-pc` previews the change. Add `--apply` to read the private ntfy topic over
SSH, configure it alongside existing channels, and send a test notification. The task reports the result
without displaying the topic. Repeating the command sends another test and preserves one matching destination.

## Tools considered (2026-11-12 research, still valid)

monit (C, Homebrew 6.0.0, not in the mise registry) is the only maintained native daemon that alerts on low disk
space by itself. dust, dua, gdu and duf are viewers (dust, dua and gdu are in the mise registry for interactive
use). Beszel needs its hub (already on pc). `disk:snapshot` uses `du` rather than `dust` so the watch adds no tool.
