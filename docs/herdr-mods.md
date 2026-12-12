# Herdr tooling and mods (`herdr-mods`)

Status: extraction in progress (2026-12-09); owned dashboard mods migrated to `opencode-utils` (2026-12-10).

The Herdr terminal tooling and dashboard mods are moving out of this repository
into `ray-manaloto/herdr-mods` and `ray-manaloto/opencode-utils`. This page
records what left, what remains and why, so a later change can finish the move
without re-discovering the dependencies.

## Moved

- The `herdr_roll` rolling-restart engine (`cli.py`, `engine.py`) and its unit
  tests, with the canonical `herdr-roll` skill and the `roll:*` tasks
  (`snapshot`, `restart`, `stop`, `start`, `verify`, `self`), plus the
  `herdr-roll` doctor check.
- `herdr-mods` is the canonical upstream for the `herdr-roll` skill and the
  `roll:*` tasks; this repository keeps a working copy only of what it still
  runs (`roll:session`).
- The owned dashboard mods `pr-flow`, `hft-repair-status` and `usage-limits`
  plus the shared kit now live in `ray-manaloto/opencode-utils`
  (`tools/herdr-mods/{mods,kit}`). `bootstrap:herdr-mods` deploys them as a
  managed rsync copy into `~/.config/herdr-app/mods/<name>/` (upstream `test/`
  and app-written `generated/` excluded) and copies the canonical kit into each
  mod's `lib/`. The old upstream `nozikov/herdr-usage-limits` clone-rsync is
  gone: it `--delete`d the live diverged fork on every run.

## Remains here

- `herdr_roll` core: `models.py`, `herdr.py`, `adapters.py` and `graph.py` are
  imported by `lib/fleet/watch.py` and `watch_stream.py` (fleet watch). They
  stay until fleet watch moves too or depends on `herdr-mods`.
- `roll:session` stays because shipkit calls
  `mise -C $HOME run -q roll:session <address>` when it removes a worktree.
- The Herdr dashboard mods (`disk-stats`, `env-board-controls`, `env-stats`)
  and the `herdr:tidy` wrapper.

## Running the moved tasks

```sh
mise -C <herdr-mods checkout> run roll:snapshot
```

`herdr-mods` runs in this repository's environment (D39/D103): it declares no
tools of its own and uses the same global mise toolchain.
