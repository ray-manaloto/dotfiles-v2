# Handoff: every scheduled job of ours is mise-managed (inventory + doctor check)

unblocks: none

Date: 2026-12-06. From: lead (/verify run). To: shepherd. Priority P2.
Rule: global AGENTS.md "Reuse before you build; declare services in mise" (docs/mise-services.md).

## Live inventory 2026-12-06 15:50 (lead)

Managed, as required:

- Mac launchd dev.mise.*: pitchfork-supervisor, beszel-agent, monit, agents-secrets, codex-catalog-warmer
  (config.macos.toml), mise-history ([bootstrap.services]).
- Mac/pc pitchfork crons: unix/home/.config/pitchfork/config.toml (plugins-update, host-reclaim, drive-offload, ...).
- pc user timers dev.mise.*: agents-secrets, pc-update-detect/window, harness-upgrade, host-reclaim,
  drive-offload (config.pc.toml).
- pc system timers hw-watch, hw-heartbeat: repo assets applied by `pc:apply-system` (root units, which are
  outside mise's user-unit support; documented in docs/pc-machine-bootstrap.md). Decide whether this is the declared exception.
NOT mise-declared (ours):

1. ~/Library/LaunchAgents/com.<owner>.codex-hook-monitor.plist: StartInterval 900,
   /usr/bin/python3 ~/.codex/tools/hook-monitor/watchdog.py. Hand-written 2026-09-28; not in the repo.
2. ~/Library/LaunchAgents/dev.agy.pwf-sync.plist: written by the repo hook
   unix/home/.gemini/config/hooks/agy-pwf-sync.py (LAUNCHAGENT_LABEL, "--write plist"). The code is in the repo,
   but the plist is not declared in [bootstrap.macos.launchd.agents].
3. ~/Library/LaunchAgents/com.openwiki.ingestion.plist: StartCalendarInterval,
   `openwiki ingest all --scheduled`. Written by the openwiki CLI itself, and it pins the node 26.12.1 and
   openwiki 0.7.2 install paths, so it breaks on the next upgrade.
4. com.opensymphony.codex-otel.plist (OpenSymphony otelcol, KeepAlive, 2026-07-28): not a timer. Decide
   whether to keep it, adopt it, or remove it (doctor already has dead-codex-otel / host:prune-codex-otel).
Vendor-owned, out of scope: Google, Adobe, OpenAI Atlas, JetBrains, traycer, antigravity-cli-daemon,
omarchy-clock-resync, the Arch system timers. The homebrew-autoupdate .bak is a leftover.
Also: the Mac pitchfork global/host-reclaim is "errored exit 1". Its 04:46 run skipped uv_cache on a lock timeout and
the task then failed. A skip on a busy lock should not fail the job.

## Scope

- Declare 1-3 in mise (or retire them, with a reason), removing the hand-written plists via the same change.
  Fix 3's pinned install paths (use a mise shim or `mise x`).
- Doctor check `scheduled-jobs-managed` (online/host): list live launchd agents with StartInterval or
  StartCalendarInterval in ~/Library/LaunchAgents, user and system systemd timers on pc, and crontab. Fail on
  any job not in the declared set (mise bootstrap config, pitchfork config, pc:apply-system assets) and not
  on a vendor allowlist kept in the repo. Red first: today it flags 1-3.
- host-reclaim: a lock-timeout SKIP should exit 0 (or a distinct "partial" code that pitchfork does not treat as errored).
- Gates: sanctioned-shim-shrink has landed, so the temporary gate:pc-only routing no longer applies. Run `mise run gate:slot -- mise run pr:ship-gates`, plus `mise run gate:pc` for Python changes as the task-agent-brief says; then pr:ship to READY.
