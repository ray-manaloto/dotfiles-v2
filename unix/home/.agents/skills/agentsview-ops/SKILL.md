---
name: agentsview-ops
description: Operate the AgentsView archive on the pc hub - inspect version parity, restart the daemon onto a newly installed binary after an upgrade, and run daemon-aware retention or remote-mirror maintenance. Use when agentsview lags a release, a prune fails because the daemon owns the SQLite archive, or remote mirrors need cleanup.
metadata:
  upstream-kind: original
---

# AgentsView operations

AgentsView runs as the single server on `pc` (the hub); a Mac only runs the CLI
client wrapper. The pc daemon keeps its process (and its loaded version) until it
is restarted, so a lockstep install of a new binary changes nothing until
`agentsview:upgrade --apply` runs.

## Tasks

| Task | What it does |
| --- | --- |
| `mise run agentsview:status` | Read-only: binary path, installed version, config pin, local daemon version/pid, archive/mirror/Trash sizes, disk. |
| `mise run agentsview:upgrade` | Parity check only: exits 1 when the daemon runs a different version than the installed binary. |
| `mise run agentsview:upgrade --apply` | Restarts a **running** local daemon and verifies it reports the installed version. Never starts a daemon when none runs (that would violate the pc-only rule on a Mac). |
| `mise run agentsview:maintenance` | Dry run of the 90-day archive prune + compact (delegates to `maintenance:agentsview-retention`). |
| `mise run agentsview:maintenance --apply` | Stops the daemon that owns the archive, prunes, compacts, restarts it, and reports the archive size before/after. |
| `mise run agentsview:maintenance --mirrors --apply` | Also runs `maintenance:mirror-retention --apply`: moves session-mirror units with no file newer than `DOTFILES_MIRROR_RETENTION_DAYS` (default 90) to the Trash; a host still in `[[remote_hosts]]` is never one. |

## Rules

- Run daemon commands **on pc**, where the hub daemon runs. The tasks never
  start a daemon: on a Mac they report that none runs and stop there.
  `agentsview:maintenance` still acts on the archive of whichever machine runs
  it (that is the existing retention task's scope); only the daemon stop and
  restart are pc-side.
- Never point `session` commands at the local archive through the wrapper; the
  tasks resolve the real mise-installed binary themselves.
- `maintenance:agentsview-retention` never touches `remote-mirrors`. The
  separate `maintenance:mirror-retention` leaf (run by `maintenance:daily`, and
  by `agentsview:maintenance --mirrors`) moves a whole mirror unit with no file
  newer than `DOTFILES_MIRROR_RETENTION_DAYS` to the Trash via `gio trash`: a
  retired remote host's mirror (one no longer in `[[remote_hosts]]`), a pc-hub
  Mac-copy project or day directory. It never touches a configured host's
  mirror: agentsview re-fetches every file the remote still lists.
- While a running daemon owns the archive, `maintenance:agentsview-retention`
  never prunes or compacts (agentsview refuses a direct writer, a preview
  included, and has no prune through the daemon). It prints `BLOCKED`, a dry
  run adds the daemon-side estimates, and an applying run is `DEFERRED` until
  the date in the task and fails after it. Only `agentsview:maintenance
  --apply` stops the daemon to prune.
- The archive prune is irreversible: check `agentsview:status` (or the dry run)
  before `--apply`. The retention cutoff is `--days` (default 90).
- After an upgrade the daemon restart invalidates other long-running clients;
  restart harness sessions that still talk to the old process.
