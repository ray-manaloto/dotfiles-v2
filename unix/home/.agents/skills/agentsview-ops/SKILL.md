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
| `mise run agentsview:maintenance` | Dry run: how much is past this machine's limit (`DOTFILES_AGENTSVIEW_RETENTION_DAYS`: pc 365 days, Mac and VM 90) and what a compaction would free. |
| `mise run agentsview:maintenance --apply` | Prunes, then compacts when something was pruned. On pc it stops the hub's systemd unit for that time; when nothing is past the limit, the hub keeps running. |
| `mise run agentsview:maintenance --mirrors --apply` | Also soft-deletes remote-mirror host copies with no file newer than `--mirror-days` (default 30) into the Trash. |

## Rules

- Run daemon commands **on pc**, where the hub daemon runs. The tasks never
  start a daemon: on a Mac they report that none runs and stop there.
  `agentsview:maintenance` acts on the archive of whichever machine runs it.
- Never point `session` commands at the local archive through the wrapper; the
  tasks resolve the real mise-installed binary themselves.
- The archive prune never touches `remote-mirrors`; only the explicit `--mirrors` flag does, and it soft-deletes via `gio trash`.
- agentsview refuses a direct prune, a preview included, while a daemon owns the
  archive. The nightly `maintenance:daily` runs `agentsview:maintenance
  --scheduled`, which on pc cleans up at most once a week.
- Never start the hub with `agentsview daemon start` or `daemon restart`: they
  read only the saved config, not the port, path and URL in the hub's unit.
  `agentsview:upgrade --apply` still does this; on pc restart the unit instead.
- The archive prune is irreversible: check `agentsview:status` (or the dry run)
  before `--apply`. It also deletes the original transcript files on that
  machine, and a pruned session is never imported again.
- After an upgrade the daemon restart invalidates other long-running clients;
  restart harness sessions that still talk to the old process.
