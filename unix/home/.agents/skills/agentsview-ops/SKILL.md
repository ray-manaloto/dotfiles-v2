---
name: agentsview-ops
description: Operate the AgentsView archive on the pc hub - inspect version parity, restart the daemon onto a newly installed binary after an upgrade, and run daemon-aware retention or remote-mirror maintenance. Use when agentsview lags a release, a prune fails because the daemon owns the SQLite archive, or remote mirrors need cleanup.
metadata:
  upstream-kind: original
---

# AgentsView operations

The only server runs on pc. Mac, VM and container clients use the managed
wrapper for remote reads. `--local` requests the caller's own archive and can
fail if no daemon runs. Keep `AGENTSVIEW_NO_DAEMON=1` on clients.

## Check parity and upgrade safely

1. Run `mise run agentsview:status` on pc. Compare the global pin, installed
   binary and running daemon. `mise run agentsview:upgrade` checks running
   version parity. Installing a binary leaves a running daemon unchanged.
2. Follow `docs/agentsview-hub.md` in dotfiles-v2. Before a data upgrade,
   finish embedding work, coordinate maintenance, stop the user unit and
   prove a cold backup restores. Include the whole data directory, mirrors,
   images, config, vectors and matching source roots. Older binaries can
   refuse the new archive. Rollback requires the matching snapshot.
3. Start or restart `dev.mise.agentsview-hub.service` through
   `systemctl --user`. Avoid `agentsview:upgrade --apply` and `daemon restart`
   on pc. They lose the unit's port, path and URL. Check parity again and
   compare import totals, `mise run hub:status` in pc-hub and
   `agentsview index embeddings list --json`. A partial import can exit 0.
   Check `failed`, `journal_outcome` and `fallback_sources` before forcing
   any sync. Keep mirror WAL files intact.
4. Refresh the upstream finding-history skill with `mise run bootstrap:skills`.
   Restart long-lived MCP clients. For a growing conversation, pass a search
   hit's `transcript_revision` to `get_messages` as `expected_revision`.
   Finish `body_cursor` before `next_from` and search again on `source_changed`.
   Recent edits and reads share `calls` and `call_count` on daemon API 77+.

## Retention

- Preview with `mise run agentsview:maintenance`. The task acts on the
  machine where it runs. `DOTFILES_AGENTSVIEW_RETENTION_DAYS` sets 365 days
  on pc and 90 on Mac and VM. While the daemon owns the archive the preview
  reports a local count. The scheduled cleanup on pc runs at most weekly.
- `mise run agentsview:maintenance --apply` prunes and compacts when needed.
  It verifies the pc unit's PID before stopping the hub and checks the
  restarted process. Deletion can include original transcripts and blocks
  future reimport. Keep a verified backup.
- For a single case, use the real binary from `agentsview:status` during an
  approved offline window. Preview with
  `"$bin" session prune --id "$session_id" --dry-run`. Check every ID,
  including descendants and trash. An unknown ID invalidates the selection.
  Keep the scheduled age policy unchanged.
- Archive retention leaves remote mirrors alone. Use `--mirrors` to preview
  stale copies separately. Adding `--apply` also runs archive retention and
  moves stale copies to Trash with `gio trash` (default age 30 days).
