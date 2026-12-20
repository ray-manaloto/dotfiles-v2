# Daily zero-touch dependency updates

- [mise upgrade pull requests](deps/upgrade-prs.md) covers the `[upgrade_prs]` groups in the root
  `mise.toml`, their schedules, held groups, auto-merge and failure reporting.
- [APT pins](deps/apt-pins.md) explains how to update exact package versions and snapshot IDs with
  `deps:apt-pin`.
- [Lockfiles and env locks](deps/lockfiles.md) explains how the mise lockfiles and env locks are
  relocked.
- [Python interpreter policy](deps/python.md) records why `UV_PYTHON` is per-project only and what
  is planned after the dotfiles-v2 trial.
