# Harness upgrades and the release event

`claude`, `codex`, `opencode` and `agy` are installed by their native installers (`bootstrap:<tool>`), so neither mise nor
the mise upgrade groups see new releases. `mise run bootstrap:upgrade` closes that gap on every environment.

## What runs, and where

| Environment | Scheduler | Declared in |
|---|---|---|
| Mac host and Tart VM | pitchfork daemon `harness-upgrade`, daily 03:47 | `unix/home/.config/pitchfork/config.toml` |
| pc | systemd user timer `harness-upgrade-timer`, daily | `unix/home/.config/mise/config.pc.toml` |
| Containers (`ctr-mac`, `ctr-pc`) | the same daily run upgrades them in place: the Mac host upgrades `ctr-mac` (`desktop-linux` context), the pc timer upgrades `ctr-pc` | n/a |

`mise run bootstrap:upgrade [--scheduled] [--no-upgrade] [--dry-run] [--tool <name>]` does two independent things per tool:

1. **Upgrade** when the installed version (`<tool> --version`) is older than the upstream latest, by running
   `bootstrap:<tool> --upgrade`. Upstream latest comes from public endpoints that need no secret
   (`unix/home/.config/mise/lib/deps_audit/harness_versions.py`): the Claude release bucket, GitHub `openai/codex`, the
   opencode update API and the Antigravity updater manifest for this platform. zcode has no native installer, so mise and
   the mise upgrade tools group cover it.
2. **Announce** (the `--scheduled` run on the Mac host only, so pc, the VM and manual runs neither repeat it nor move the state) when the upstream latest is newer than the last version <!-- env-policy: ok one scheduled announcer owns the state, a mechanism -->
   announced on this machine. The first sight of a tool only records a baseline. The announcement is
   `dev.dotfiles-v2.release.detected` through `tasks/py/event_source.py` `emit()`, with data
   `{"tool", "old_version", "new_version", "notes_url"}`. It fires even when a native auto-updater already installed the
   version, because the event is about the upstream release.

State lives in `~/.local/state/dotfiles-v2/harness-watch/state.json`. One failed lookup or upgrade never blocks the others;
the task exits 1 when any step failed.

## Subscribing to the event

The watcher holds no review logic. A consumer (the planned release-review) either tails
`~/.local/state/dotfiles-v2/events/events.jsonl` or drops an executable into
`~/.config/dotfiles-v2/hooks/dev.dotfiles-v2.release.detected.d/` (see `tasks/py/event_source.py`).

## Native auto-update

Claude native installs also update themselves in the background (`autoUpdatesChannel` only picks `stable` or `latest`;
`DISABLE_AUTOUPDATER=1` stops it). Codex checks on startup (`check_for_update_on_startup`). opencode keeps `update: disable`,
so `bootstrap:opencode --upgrade` is its only upgrade path. The daily task is the single reproducible upgrade path for all
four and the only source of the release event.

## `deps:audit`

The native-harness rows now report the real upstream `latest_version` and `release_url`, and `outdated` when behind. `--offline`
skips the lookup.

## Containers

After the host pass, a `--scheduled` run execs `MISE_YES=1 mise run bootstrap:upgrade` inside each running `dotfiles-v2` container
(`docker exec -i -e container=docker -u dev -w /workspace`). It never recreates a container, skips one that is
not running or whose docker is unreachable, and a failure in one container leaves the other and the host unblocked (the task exits 1
at the end). In-container runs are not `--scheduled`, so they never emit release events; only the Mac host does.
`mise run bootstrap:upgrade --containers <local|mac|pc|all>` adds that step by hand (the host pass still runs first; add `--no-upgrade` to skip host upgrades).

## Container image refresh

A weekly unattended `container:up --target all` is deliberately not scheduled: `container:up` force-removes and
recreates the container, which would kill live agent sessions inside it (for example the knowledge-base lead in the pc
container). It needs a build-only or idle-checked mode first; until then refresh containers with `mise run container:up`
when no session is running. The `docker` mise upgrade group already bumps the pinned base digest.

## Not covered

`apt` package releases are not announced: they have no cheap public feed that matches the pinned `deps:apt-pin` set, so the
release event covers the four native harnesses only.

The `agy` `notes_url` is the updater manifest for this platform (it carries the version and download, not prose notes),
because the CLI publishes no changelog URL.
