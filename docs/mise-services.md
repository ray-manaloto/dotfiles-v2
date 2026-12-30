# Background services under mise

Every long-running service, timer and scheduled job on a dotfiles-v2 host should be declared in a
`unix/home/.config/mise/config*.toml` file and applied by `mise bootstrap`, not written by hand
with `launchctl`, `systemctl --user enable` or `crontab`. The services still installed by hand are
listed at the end of this page.

| Need | Declare it in | mise writes |
|---|---|---|
| A program that keeps running, on macOS and Linux | `[bootstrap.services.<name>]` with `scope = "user"` | `dev.mise.<name>` LaunchAgent or systemd user unit |
| mise's own watchers (`mise dot watch`, tool auto-update) | `[bootstrap.services.<name>]` with `builtin = "history-watch"` or `"tool-update"` | same |
| A unit a package ships (ufw, nvidia-cdi-refresh) | `[bootstrap.services.<unit>]` with `state` and `enabled` | nothing; it starts and enables the unit |
| launchd-only features (calendar schedule, own PATH, log paths) | `[bootstrap.macos.launchd.agents.<name>]` | `~/Library/LaunchAgents/dev.mise.<name>.plist` |
| systemd-only features (timers, `Type=`, env files) | `[bootstrap.linux.systemd.units.<name>]` (pc schedules, including the `pc:update` timers) | `~/.config/systemd/user/dev.mise.<name>.{service,timer}` |
| A daemon or cron job that should run while the machine is up | `~/.config/pitchfork/config.toml` (`boot_start = true` or `cron = {...}`) | supervised by the pitchfork supervisor: the `dev.mise.pitchfork-supervisor` launchd job where it is declared, otherwise one that `supervisor.auto_start` started on the first pitchfork call |

## Applying and checking

- **pc** applies services only through `mise run pc:apply-system --apply` (`pc:sync` runs just `dotfiles,tools,task`, and `pc:up` only installs mise then runs `pc:sync`). **The VM** applies them as part of its full bootstrap, `vm:up`. <!-- env-policy: ok pc applies services through its own system task, a mechanism -->
- **Mac host:** nothing there runs a full bootstrap, so run `mise run host:services`. It applies <!-- env-policy: ok the Mac host has no full bootstrap command -->
  `[bootstrap.services]` and the launchd agents, then prints their status. It previews `[bootstrap.files]` and
  `[bootstrap.packages]`; `--apply-files` applies them too.
- **Drift check:** `mise run host:services --check` changes nothing and exits 1 when a declared
  service is missing or differs from its declaration.
- **Idempotent:** a second apply of an unchanged declaration restarts nothing. Checked live on
  2026-11-28: the supervisor kept its PID across a re-apply.

## Native status coverage

`mise bootstrap plan` does not show every service kind, so never read a clean plan as "nothing
drifted" for a kind outside it. Checked against mise 2026.11.16 (`mise bootstrap plan --help` and the jdx/mise docs):

| Kind (declared in) | In `bootstrap plan` | Status command | Native probe in this repo |
|---|---|---|---|
| `service` (`[bootstrap.services.<unit>]`, system scope) | yes | `mise bootstrap services status` | none needed |
| `user-service` (`scope = "user"`, `builtin`, `command`) | yes | `mise bootstrap services status` | none needed |
| `launchd-agent` (`[bootstrap.macos.launchd.agents]`) | no | `mise bootstrap macos launchd-agents status` | `host:services` |
| `launchd-daemon` (`[bootstrap.macos.launchd.daemons]`) | no | `mise bootstrap macos launchd-daemons status` | none; none declared |
| `systemd-unit` (`[bootstrap.linux.systemd.units]`) | no | `mise bootstrap linux systemd-units status` | `pc:apply-system` (fails closed, rc 12) |
| `compose` (`[bootstrap.compose]`) | yes | `mise bootstrap compose status` | none needed; the doctor check `mac-compose-current` runs it |
| `pitchfork` (`boot_start`, `cron`) | no (not in `bootstrap status` either) | `pitchfork list --json` | none yet: `host:prune` lists daemons but swallows errors, so it is not fail-closed; the check warns |

`systemd-unit` is `[bootstrap.linux.systemd.units]` (the help's "systemd user units"), distinct from the planned
`user-service`. The VM applies launchd agents through `vm:up` and shares the `launchd-agents status` command.

Before adding a service kind or relying on a plan for one, confirm its row. The doctor check
`native-status-coverage` (warn-only) flags a declared kind that is outside the plan and has no probe,
or a kind missing from this table; `SERVICE_KIND_COVERAGE` in `tasks/py/doctor_checks.py` is its source.

A probe is a mise task named in `SERVICE_KIND_COVERAGE` (`host:services` for launchd agents, `pc:apply-system` for
systemd units). The doctor check only verifies that the task file exists; it never parses shell. The guarantee that
the task really runs the kind's native status command is behavioural: `tests/test_native_status_probes.py` and
`tests/test_pc_apply_system.py` run each task against a fake `mise` and assert the exact `bootstrap <part> status`
argv. A config or doc that cannot be decoded, or a service table of the wrong TOML type, warns instead of being read
as empty.

## pitchfork at login

The pitchfork supervisor runs the `sync-watch` (5 minutes) and `sync-watch-fallback` (2 hours) crons that start the lock-step sync (see `docs/pr-shipping-protocol.md`), `allowance-watch` (15 minutes, `docs/allowance-watch.md`), the daily `plugins-update`, `host-reclaim`, `drive-offload`, `harness-upgrade` and `console-balance` (the Herdr usage-limits Console balance, `docs/herdr-mods.md`) crons (see `docs/harness-upgrades.md`), and the hourly `maintenance-daily` cron that runs `maintenance:daily` at `DOTFILES_MAINTENANCE_HOUR` (default 04:00, `docs/fleet-registry.md`)
(`pc` runs `host-reclaim`, `drive-offload` and `maintenance-daily` from systemd user timers in `config.pc.toml` instead, and renders this config as a template without `host-reclaim`;
see `docs/fleet-registry.md` and `docs/offload.md`). It also keeps the paid OpenCode server
(`[daemons.opencode]`, `boot_start = true`: `fnox proxy run` around standalone `opencode serve`;
`mise run opencode:paid --restart` drains and restarts it, and `docs/harness-config.md` covers the
client wiring). (Boards are hosted only on pc, as
the `dev.mise.vercel-board` unit `hub:up` in `ray-manaloto/pc-hub` installs; no board runs on the Mac host or the VM.) Before 2026-11-28 nothing started the supervisor after a reboot, so the
cron only fired if a shell happened to have started it. It is now the
`dev.mise.pitchfork-supervisor` LaunchAgent in `config.macos.toml`.

Two details matter:

- **PATH:** launchd gives agents a bare `PATH`. Without one that contains mise, every pitchfork
  daemon whose `run` calls `mise` exits 127. The agent sets `PATH` itself, and `/usr/bin/env`
  resolves `mise` through it: `/usr/local/bin/mise` on every Mac host and VM. `~/.local/bin` stays in that
  `PATH` for other user tools, and a leftover `~/.local/bin/mise` there is reported by `mise-sanctioned-path`.
- **`--force`:** the supervisor runs with `--force`, so it replaces any supervisor that a shell
  started earlier. Daemons with `boot_start = true` come back on their own.

Where no launchd job is declared (pc and the dev containers), pitchfork's default `supervisor.auto_start` starts a
plain `supervisor run` (no `--boot`) on the first pitchfork call, and that supervisor fires the same crons.

### Refreshing the supervisor

mise installs a new pitchfork without restarting the supervisor: mise reloads the launchd agent only when its plist
changes, and pitchfork never restarts itself. The old supervisor keeps running and every CLI call warns
`CLI version X differs from supervisor version Y. Restart the supervisor with: pitchfork supervisor start --force`.
That command is wrong for the launchd job: it replaces the job's process with a detached supervisor without `--boot`,
the job exits 0 so `keep_alive_on_failure` never restarts it, and boot_start daemons stay down (the 2026-12-11 OpenCode
outage). Run `mise -C ~ run host:pitchfork-refresh` instead. It does nothing unless the supervisor is stale; otherwise it
prints the running daemons, stops them through pitchfork, restarts the supervisor (`launchctl kickstart -k
gui/<uid>/dev.mise.pitchfork-supervisor` for the launchd job, `pitchfork supervisor start --force` for an auto-started
one), starts any long-running daemon that did not come back, and fails unless the new supervisor answers on the
installed version. The doctor check `pitchfork-supervisor-version` runs it with `--check`.

The lock-step sync runs it on every target: the pc, VM and container syncs through the `[bootstrap.hooks.post-tools]`
hook of their `mise bootstrap` (its `tools` part), the Mac host as a step of its plan right after the dotfiles apply (it runs no
bootstrap). Measured on 2026-12-19 with a throwaway launchd job:

- A lock-step runner keeps running through the kickstart even when a `sync-watch` cron run started it: `sync:all
  --trigger` starts the runner in its own session, and pitchfork and launchd signal only process groups.
- launchd gives the job 5 s (`exit timeout = 5`, and `[bootstrap.macos.launchd.agents]` has no key to change it) before
  SIGKILL. A bare kickstart while a daemon is still stopping (opencode allows 20 s) orphans that daemon: the new
  supervisor re-adopts it without its log capture and `--boot` starts a second copy. Stopping the daemons through
  pitchfork first, as the task does, makes the supervisor exit within the 5 s and avoids both.
- On macOS pitchfork's stop timeout runs about three times its configured length (it counts poll sleeps, not wall time),
  and `pitchfork stop` gives up after its 27 s IPC timeout while the supervisor keeps stopping the daemon, so the task
  waits on the daemon's status rather than the CLI's exit status.

## When mise is missing

If the `mise` binary disappears (the 2026-12-19 incident: a user-scope `packslip install` moved it and deleted
`~/.local/bin/mise`), pitchfork runs each `run` line under plain `sh` without mise. Every line that needs mise carries,
before its first mise call, `command -v mise >/dev/null || . "$HOME/.config/pitchfork/mise-missing.sh" || exit 78`. The helper prints the
restore for the machine and exits 78, so `pitchfork logs <daemon>` names the cause instead of `sh: mise: command not
found` every 5 minutes. Each zsh login shell also warns on stderr (`.zprofile`). Doctor cannot report a missing mise, because doctor runs
through mise; the `pitchfork-mise-guard` check keeps the guard on every run line that mentions mise or fnox.

The guard needs a running supervisor. The `dev.mise.pitchfork-supervisor` LaunchAgent itself starts through
`/usr/bin/env mise exec pitchfork`, so after a reboot without mise no job runs at all and the only trace is
`env: mise: No such file or directory` in `~/Library/Logs/pitchfork-supervisor.log`.

| Machine | mise location | Restore |
|---|---|---|
| Mac host | `/usr/local/bin/mise` (root-owned) | `bash ~/.config/mise/tasks/host/mise-install`: plain bash that needs no mise. It reads the floor (`min_version`) from the global config and runs jdx's installer, `curl -fsSL https://mise.run \| sudo -H env MISE_INSTALL_PATH=/usr/local/bin/mise MISE_VERSION=v<floor> sh`. While mise still works, `mise run host:mise-install` moves it forward with `sudo -H mise self-update <floor> --yes --no-plugins` (signature-checked) and never downgrades. |
| VM | `/usr/local/bin/mise` (root-owned) | From the Mac host: `mise run vm:up` (pipes `host:mise-install` to the VM with the floor). |
| pc | `/usr/local/bin/mise` (root-owned) | From the Mac host: `mise run pc:up` (pipes `host:mise-install` to pc with the floor). pc declares no pitchfork job (only the supervisor `supervisor.auto_start` starts); its systemd units call `/usr/local/bin/mise` directly and fail visibly in `systemctl --user --failed`. |
| Container | `/usr/local/bin/mise` (image layer) | Rebuild: `mise run container:up`. |

Before running or installing mise, `host:mise-install` secures `/usr/local/bin`, including on a rerun
at the current floor. It repairs a user-owned or writable directory to root ownership and mode `0755`.
It refuses an unsafe ancestor, link or binary. `vm:sync` checks the path read-only. Run `vm:up` with the
same `--name` and `--ref` to repair the directory.

After the restore, `pitchfork logs <daemon>` shows the next tick running normally.

## Not managed by mise

| Unit or job | Why it stays outside mise |
|---|---|
| `av-embed-*` transient units on pc (`hub:embed`) | A one-off build. mise has no `RuntimeMaxSec`, and `hub:embed` pauses and resumes them. |
| `/etc/systemd/system/*.service.d/10-omarchy*.conf` and similar on pc | Owned by the `omarchy-settings` package (`pacman -Qo`). |
| `sunshine.service` on pc | A vendor-style user unit, currently inactive. |
| `com.google.antigravity-cli-daemon` on the Mac | `agy remote-control start` creates it; `host:agy-rc-guard` heals it. |
| The lock-step sync runner (`sync:all --trigger`, started by `pr:land`) | A transient child of one land, not a service or timer: it holds a kernel `flock` for its life, exits when nothing is dirty, and a missed run is re-triggered by the next land. Nothing is written to launchd, systemd or crontab. State and hold switch: `~/.local/state/dotfiles-v2/lockstep/` (`mise run sync:hold`). |
| Claude session crons and cloud scheduled tasks | They run a model, so they live in Claude, not on a host. |

## monit disk watch (Mac host)

`dev.mise.monit` is declared in `config.macos.toml` with its 0600 monitrc (`[bootstrap.files]`) and `brew:monit`
(`[bootstrap.packages]`); `host:services --apply-files` applies all three on the Mac host. In the Tart VM the agent exits 0. See
`docs/disk-watch.md`.

## Declared Homebrew packages (Mac host)

`[bootstrap.packages]` in `config.macos.toml` declares git, monit and rsync. `latest` accepts any installed version, so
`apply` never upgrades one. `maintenance:daily` therefore runs `host:packages` once a day: `mise bootstrap packages upgrade`
for the declared packages and the libraries they need, never the rest of the prefix. By hand: `mise run host:packages`
previews, `--apply` upgrades.

- It refuses, and changes nothing, when the plan names a formula that `brew pin` holds (the C++ toolchain, #275), needs a
  source build or cannot be read. The daily run then still passes, as it does when a download breaks off; the doctor row `brew-packages-current` turns red once
  the packages have not been seen current for more than 3 days.
- It keeps the replaced versions, because running programs still use them and they are the way back. git takes about
  70 MB per version; remove old ones with `brew cleanup git`.
- The row also asks `brew linkage --test`, and is red at once when any installed formula loads a library that is gone. It names
  both, and is green again once the library is back. Programs outside Homebrew are not checked.

**The way back**, here for git. `brew link` picks the newest version left, so move the new one away first. The pin keeps
the daily run from upgrading again; it also holds back the other declared packages, and the row turns red after 3 days:

```sh
brew unlink git && mv /opt/homebrew/Cellar/git/<new version> ~/.Trash/ && brew link --overwrite git && brew pin git
```

If a library came along (pcre2 with git 2.98.0), go back with git first and then with the library, in the same way but
without the pin: the new git needs the new library, while the old git runs with both. `brew unpin git` ends the hold.

## Compose services (Mac host)

`[bootstrap.compose.mac-agent]` in `config.macos.toml` declares `docker/mac-agent/compose.yaml`, and
`mise -C ~ bootstrap compose status` compares it with what runs. `mise run host:compose` updates it. Nobody has to run
that: `pr:land`, the Mac step of the lock-step sync and `maintenance:daily` do, so a merged version reaches the running
container by itself (#1821). `config.vm.toml` sets `skip` for it.

- **Update:** `docker compose up -d --wait`. A container is replaced only when its image or options changed, and the
  update counts only once the service's `healthcheck` passes. Every service in the file needs one.
- **The download fails:** the old container keeps running and the next run tries again.
- **The new version is not healthy:** the last good version comes back, image and options. It is kept in
  `~/.local/state/dotfiles-v2/host-compose/good.yaml`, so an interrupted run finds its way back too. The first run on a
  machine has none yet. The failed version goes to `bad.yaml` beside it and is not tried again until the compose file
  changes or `bad.yaml` is removed.
- **Visible:** the doctor check `mac-compose-current` is red while a service differs from the file or is not healthy, and
  the hourly check sends one phone message when that lasts longer than 6 hours. A failed update does not fail the
  rollout, because that would block the merge that repairs it.
- **The way back:** revert the merge. The next sync applies the old version.

`mise bootstrap compose apply` runs the same `up`, but it cannot go back, and it takes a container that is still starting
for a finished update (mise 2026.12.22).

## beszel-agent (Mac host and VM)

`dev.mise.beszel-agent` is declared in `config.macos.toml`. Its hub URL names pc's tailnet host, so
the per-machine values (`HUB_URL`, `KEY`, `TOKEN_FILE`, and `GPU_COLLECTOR`/`DOCKER_HOST` on the
host or `ALL_PROXY` on the VM) live in the 0600 `~/.config/beszel/agent.env` that
`mise run hub:agent-up --target mac|vm` in the `ray-manaloto/pc-hub` checkout writes. The agent sources that file and exits 0 while it is
missing, so a fresh bootstrap leaves it stopped instead of retrying.

The remaining hand-installed services (pc's four hub user units and the compose stacks) are being
moved under mise one group at a time.

## Codex catalog warmer (Mac host and VM)

`dev.mise.codex-catalog-warmer` is declared in `config.macos.toml`. Codex caches the ~360 MB (measured 357–359 MB on
2026-12-27; grew from ~120 MB in Codex 0.174) `openai-curated-remote` plugin catalog
(`~/.codex/cache/remote_plugin_catalog/*.json`, `fetched_at` field) for 3 hours, and
`codex plugin list -m openai-curated-remote` refetches it synchronously when it is older: several minutes on a busy or
slow line, longer than the 180 s `bootstrap:reviewer-plugins` bound, and a killed fetch writes nothing. Routine syncs
and checks (`reviewer_plugins.py`) now verify declared remote plugins from local install records when valid, while
`maintenance:daily` runs the full remote check (`codex:remote-plugins-check`) sequentially across hosts and running
containers. Codex has no flag to force a refresh, so
every 10 minutes the agent runs `mise run codex:catalog-warm`, which calls Codex (15 minute bound) only once the cache is
181 minutes old (just past the TTL; the run then fetches and writes the cache, so the stale window is at most ~13 minutes), takes a lock so runs never overlap, runs no login shell and touches no credentials (Codex reads its own).
`fetched_at` is read by streaming the top-level keys of the file (read in 1 MiB chunks, never loaded whole), so it is found wherever
it sits. A failed fetch (error, timeout, no Codex) backs the warmer off: 10, 20, 40 ... minutes, capped at 3 h, kept in
`backoff.json` and logged as `backoff:`; a fresh cache or a successful run clears it.
Log, lock, backoff and launchd output: `~/.local/state/dotfiles-v2/codex-catalog-warm/`. Doctor: `codex-catalog-warmer` (the
declaration; fails) and `codex-catalog-cache` (cache missing or older than 3.5 h; warn-only; names the backoff and its failure count). Apply with
`mise run host:services` on the Mac and `vm:up` in the VM.

## Codex hook monitor (Mac host and VM)

`dev.mise.codex-hook-monitor` is declared in `config.macos.toml` and runs the `[dotfiles]`-managed
`~/.local/bin/codex-hook-monitor` wrapper every 15 minutes. The watchdog stays on Apple's
`/usr/bin/python3`, but its hook children spawn bare `node`/`python3`, so the job's
`environment` sets a mise-shims-first PATH. The wrapper exits 0 where `~/.codex/tools/hook-monitor/watchdog.py` is not installed.
Retire the old hand-written `com.rmanaloto.codex-hook-monitor` plist only after a live hook test.

## OpenWiki ingestion (Mac host and VM)

`dev.mise.openwiki-ingestion` runs `~/.local/bin/openwiki-ingest` daily at 02:00. The wrapper cds
into the demo checkout (whose `mise.toml` supplies `OPENWIKI_PROVIDER`/`OPENWIKI_MODEL_ID`) and runs
`mise exec -- openwiki ingest all --scheduled --print`, so openwiki and node come from mise instead
of the node path `openwiki setup` bakes into its plist. It exits 0 where the demo checkout is absent,
and the declaration sets no `working_directory` (launchd cannot spawn a job whose directory is
missing). Retire the old `com.openwiki.ingestion` plist after one real ingest run.

## Hourly GitHub workflows

GitHub [can delay or drop schedules](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule).
At 31 minutes past each hour on pc, `dev.mise.hourly-dispatch-timer.timer` checks
[`hourly-dispatch.json`](../unix/home/.config/mise/assets/hourly-dispatch.json). It catches up after downtime.
Both native schedules remain enabled. They can still start after pc sends an event. Each workflow keeps its
existing concurrency group.

| Workflow on main | GitHub fallback (UTC) | Repository event |
| --- | --- | --- |
| `skills/catalog-bump.yml` | hourly at :23 | `hourly-catalog-bump` |
| `dotfiles-v2/mise-upgrade.yml` | hourly at :07 | `hourly-mise-upgrade` |

The service skips a workflow with a start less than 45 minutes ago or an active or queued run. It uses the
existing one-hour `gh-<repository>` fnox lease to read Actions and send only the event type. The event
[runs on the default branch](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#repository_dispatch),
so pc checks that branch is still `main`. The receivers check main and the immutable sender ID of
`ray-manaloto-agents[bot]` (358133101). Any [Contents writer can send the event](https://docs.github.com/en/rest/repos/repos#create-a-repository-dispatch-event).
Other senders get skipped runs. Anyone holding the matching agents App lease can trigger the same scheduled
work, including normal PR updates and auto-merge. No payload, group, ref or other inputs are consumed.
The agent command `gh:dispatch` and its allowlist are separate.

**Before enabling the timer**, land both receivers. For `ray-manaloto-mise-upgrade`, an App manager must add
a [workload federation policy](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/creating-a-workload-federation-policy-for-a-github-app)
for `ray-manaloto/dotfiles-v2`, `.github/workflows/mise-upgrade.yml`, branch `main`, event
`repository_dispatch` only, actor `ray-manaloto-agents[bot]` and the same `environment_node_id` as
`mise-upgrade-main`. Keep the existing policy for schedule and manual runs. The lead applies the pc
units with `mise run pc:apply-system --apply` and observes the next timer tick. Do not dispatch a test run.

An accepted event without a new matching start within a minute fails the service. It tries both targets,
reports failures without printing API responses and never retries an uncertain write. `mise run pc:doctor`
checks the timer and its last service result through `timer-health`. Its read-only GitHub check names the timer
and workflow if the last start is missing, unreadable or over two hours old. On pc, inspect
`journalctl --user -u dev.mise.hourly-dispatch.service` and the receiving workflow's Actions history.

## Weekly GitHub Actions audit

Pitchfork refreshes the read-only snapshot every Monday at 06:11 using the
checkout that provides the installed mise configuration. Run
`mise run gh:actions-audit --json` for a fresh inventory or add `--check`
to inspect the saved weekly snapshot.

`[daemons.actions-audit.hooks]` runs `tasks/py/tell_owner.py --actions-audit-exit`
on `on_exit`. On the Mac owner-notice route, a terminal `fail` with exit code
`1`–`255` sends one fixed notice (`Mac weekly Actions audit failed.`) under key
`pitchfork-actions-audit`; a clean `exit` (`0`) clears the key silently,
intentional `stop` and `restart` events are ignored, and unknown (`-1`) or
invalid fields leave prior state unchanged. Undelivered notices leave
`pitchfork-actions-audit.unsent`, which `sync-notice-route` reports.

`mise run gh:actions-audit --prune-closed-pr-caches` deletes merged PR caches
after checking each PR immediately before deletion. Closed-unmerged caches
require the additional `--include-closed-unmerged` flag and confirmation in
an interactive terminal. A closed-unmerged PR can reopen between the check
and the deletion. The weekly timer only collects data. JSON prune results
identify deleted, skipped, failed and unattempted cache IDs. Usage totals
describe the collection before pruning.
