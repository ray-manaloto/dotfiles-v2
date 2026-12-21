# Lockfiles and env locks

`mise upgrade --pr` relocks as part of each update: every group's commit carries the
relocked `mise.lock`, the env locks and the `locks/` sidecars it changed, so no separate
relock workflow exists (see [mise upgrade pull requests](upgrade-prs.md)).

- Env locks: `mise.container.lock` and `mise.pc.lock` hold the container-only and pc-only
  pins (tailscale, clang-p2996, ollama). `MISE_ENV` selects which lock a `mise lock --global`
  run writes, so relock once for the base config and once per env, read from
  `python3 -I -B tasks/py/doctor_checks.py mise-lock-envs` (every `config.<env>.toml` that
  declares `[tools]`, plus every committed `mise.<env>.lock`). mise writes the env locks only
  when the config directory is the global one, so a by-hand relock links an empty scratch
  HOME's `~/.config/mise` to the checkout's `unix/home/.config/mise`; `MISE_CONFIG_DIR` or
  `MISE_GLOBAL_CONFIG_FILE` pointing at it relocks `mise.lock` alone and leaves a stale env
  lock. A Mac resolves the Linux entries too (mise locks every platform), so
  `MISE_ENV=container mise lock --global` in that scratch HOME relocks the container lock.
- The `mise-lock-fresh` doctor check does the same per-env comparison, so a stale env lock
  fails CI.
- A mise `pypi:` tool relocks with its uv dependency graph only when `uv` is on `PATH`: the
  mise-upgrade workflow installs the locked tools first and puts `uv` on `PATH` before the
  groups run.
