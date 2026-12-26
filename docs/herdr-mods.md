# Herdr tooling and mods (`herdr-mods`)

Status: extraction complete for the panels (2026-12-13); the roll tasks moved earlier.

The Herdr terminal tooling and dashboard panels (mods) live in
`ray-manaloto/herdr-mods`, a private repository. This repository carries no panel
source: it installs the panels at a pinned commit and fails a doctor check when
the installed copy drifts. Tracking issue: #892.

## Moved

- The `herdr_roll` rolling-restart engine (`cli.py`, `engine.py`) and its unit
  tests, with the canonical `herdr-roll` skill and the `roll:*` tasks
  (`snapshot`, `restart`, `stop`, `start`, `verify`, `self`), plus the
  `herdr-roll` doctor check.
- `herdr-mods` is the canonical upstream for the `herdr-roll` skill and the
  `roll:*` tasks; this repository keeps a working copy only of what it still
  runs (`roll:session`).
- All seven panels: `disk-stats`, `env-stats`, `env-board-controls`,
  `hft-repair-status`, `pr-flow`, `session-tree` and `usage-limits`, plus the
  `main-stats` layout.

## How the panels get installed

- The pin is one line, `HERDR_MODS_PIN` (repository and full commit), in
  `unix/home/.config/mise/config.macos.toml`. The held `held-herdr-mods` group of
  `mise upgrade --pr` moves it to the newest `main` commit when the workflow is
  dispatched with that group ([deps/upgrade-prs.md](deps/upgrade-prs.md)); the
  pull request is reviewed and never merged automatically.
- `mise run bootstrap:herdr-mods` (part of `mise run bootstrap`, macOS host
  only) reads exactly that commit out of the local checkout at
  `<DOTFILES_REPOS_ROOT>/ray-manaloto/herdr-mods` with `git archive`. It never
  copies the checkout's working tree. If the commit is missing it tries one
  fetch with your existing git credentials.
- It then syncs only the seven panel folders under
  `~/.config/herdr-app/mods/` and copies the committed
  `layouts/main-stats.json`. It never touches the built-in mods. Each panel
  carries its own `lib/` copy of the kit, and `usage-limits/test/` is not
  installed.
- These stay untouched in the installed folders: `generated/`, `gpui-kit.d.ts`,
  `jsconfig.json` and Python caches (app-written), and in `session-tree` its
  own `.git`, `.github` and the untracked seed `history.json`. Any other file
  in an owned folder that the commit does not have is listed and kept; it counts
  as drift until you remove it or run `mise run bootstrap:herdr-mods --prune`.
- Without the checkout or access to the private repository, on a machine
  without Herdr, in a guest or in CI, the task prints one `skipped:` line and
  exits 0. A bootstrap never fails for that. Only `--check` with a checkout that
  lacks the pinned commit fails, because it cannot verify anything.

## Checking for drift

`mise run bootstrap:herdr-mods --check` changes nothing. It lists each panel
file that differs from the pinned commit or is missing, each extra file in an
owned folder, and a differing `main-stats.json`, then exits 1. The doctor
check `herdr-mods-drift` runs it, so `mise doctor` fails on drift and says to
run the install. To move to a newer panel version, merge the change in
`herdr-mods`, edit the commit in `HERDR_MODS_PIN`, run the install, and check
again.

## Daily Console balance refresh

The usage-limits panel reads a cache that its helper writes
(`<herdr-app config>/mods/usage-limits/helpers/console-balance.sh refresh`). The
pitchfork daemon `console-balance` (`unix/home/.config/pitchfork/config.toml`) runs it
once a day at 10:07 local, with no retry. The helper exits 0 even when the read
fails: it records the reason in `~/.cache/herdr-usage-limits/console-balance.json` (the job and the check pin that path, because mise sets `XDG_CACHE_HOME` to `~/Library/Caches` for its children)
(`attempted_at`, `error`, last good `reading`), and opens no Chrome tab when Chrome is
closed. Where the helper is not installed (the VM, a host without the panels) the job
prints one `skipped:` line and exits 0. After the helper, the job reads the OpenAI balance
(`api:openai-balance`) into `openai-balance.json` in the same folder; a failed read keeps the
last good one. `env:quota` shows both. The doctor check `console-balance-job` (Mac host
only) fails when the pitchfork supervisor does not list the enabled daemon and warns when
the `attempted_at` of either file is missing or older than two days.

## Remains here

- `herdr_roll` core: `models.py`, `herdr.py`, `adapters.py` and `graph.py` are
  imported by `lib/fleet/watch.py` and `watch_stream.py` (fleet watch). They
  stay until fleet watch moves too or depends on `herdr-mods`.
- `roll:session` stays because shipkit calls
  `mise -C $HOME run -q roll:session <address>` when it removes a worktree.
- The `herdr:tidy` wrapper and `herdr:realtime-stats`, which open tabs for the
  installed panels, and the env-stats collector they read.

## Running the moved tasks

```sh
mise -C <herdr-mods checkout> run roll:snapshot
```

`herdr-mods` runs in this repository's environment (D39/D103): it declares no
tools of its own and uses the same global mise toolchain.
