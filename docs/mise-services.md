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
| systemd-only features (timers, `Type=`, env files) | `[bootstrap.linux.systemd.units.<name>]` | `~/.config/systemd/user/dev.mise.<name>.{service,timer}` |
| A daemon or cron job that should run while the machine is up | `~/.config/pitchfork/config.toml` (`boot_start = true` or `cron = {...}`) | supervised by the login pitchfork supervisor (Mac host and VM only) |

## Applying and checking

- **pc and the VM** apply services as part of their full bootstrap: `pc:sync` and `vm:up` respectively.
- **Mac host:** nothing there runs a full bootstrap, so run `mise run host:services`. It applies
  `[bootstrap.services]` and the launchd agents, then prints their status.
- **Drift check:** `mise run host:services --check` changes nothing and exits 1 when a declared
  service is missing or differs from its declaration.
- **Idempotent:** a second apply of an unchanged declaration restarts nothing. Checked live on
  2026-11-28: the supervisor kept its PID across a re-apply.

## pitchfork at login

The pitchfork supervisor runs the board (`vercel-board`, `boot_start = true`) and the daily
`plugins-update` cron. Before 2026-11-28 nothing started the supervisor after a reboot, so the
cron only fired if a shell happened to have started it. It is now the
`dev.mise.pitchfork-supervisor` LaunchAgent in `config.macos.toml`.

Two details matter:

- **PATH:** launchd gives agents a bare `PATH`. Without one that contains mise, every pitchfork
  daemon whose `run` calls `mise` exits 127. The agent sets `PATH` itself, and `/usr/bin/env`
  resolves `mise` through it: `~/.local/bin` on the host, `/usr/local/bin` on the VM.
- **`--force`:** the supervisor runs with `--force`, so it replaces any supervisor that a shell
  started earlier. Daemons with `boot_start = true` come back on their own; others must be
  restarted (`mise run board:up` for the board).
- **VM:** the same agent runs on the Tart VM, but `board:serve` exits there without starting:
  the VM's agents use the Mac host's board through the `env.sh` that `board:sync-envs` writes.

## Not managed by mise

| Unit or job | Why it stays outside mise |
|---|---|
| `av-embed-*` transient units on pc (`hub:embed`) | A one-off build. mise has no `RuntimeMaxSec`, and `hub:embed` pauses and resumes them. |
| `/etc/systemd/system/*.service.d/10-omarchy*.conf` and similar on pc | Owned by the `omarchy-settings` package (`pacman -Qo`). |
| `sunshine.service` on pc | A vendor-style user unit, currently inactive. |
| `com.google.antigravity-cli-daemon` on the Mac | `agy remote-control start` creates it; `host:agy-rc-guard` heals it. |
| Claude session crons and cloud scheduled tasks | They run a model, so they live in Claude, not on a host. |

## beszel-agent (Mac host and VM)

`dev.mise.beszel-agent` is declared in `config.macos.toml`. Its hub URL names pc's tailnet host, so
the per-machine values (`HUB_URL`, `KEY`, `TOKEN_FILE`, and `GPU_COLLECTOR`/`DOCKER_HOST` on the
host or `ALL_PROXY` on the VM) live in the 0600 `~/.config/beszel/agent.env` that
`mise run hub:agent-up --target mac|vm` writes. The agent sources that file and exits 0 while it is
missing, so a fresh bootstrap leaves it stopped instead of retrying.

The remaining hand-installed services (pc's four hub user units and the compose stacks) are being
moved under mise one group at a time.
