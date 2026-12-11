# Daily zero-touch dependency updates

- [Renovate policy and verification](deps/renovate.md) covers update schedules, grouped updates,
  held dependencies, and local validation.
- [APT pins](deps/apt-pins.md) explains how to update exact package versions and snapshot IDs with
  `deps:apt-pin`.
- [Relocking Renovate branches](deps/lockfiles.md) explains how the two relock workflows rebuild
  and publish the lockfile for a dependency update.
- [Python interpreter policy](deps/python.md) records why `UV_PYTHON` is per-project only and what
  is planned after the dotfiles-v2 trial.
