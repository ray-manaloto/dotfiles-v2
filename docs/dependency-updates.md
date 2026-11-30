# Daily zero-touch dependency updates

Renovate (the GitHub app, configured by `.github/renovate.json5`, which extends
`ray-manaloto/renovate-config`) opens, tests and merges dependency updates every
day with no human step.

## Flow

1. **Daily window.** `schedule` is `before 6am`; the app runs hourly, so each
   update branch is created in that window and merged on a later run.
2. **PR and checks.** Every update, majors included, is a normal PR. CI runs on
   it as on any other PR.
3. **Renovate merges it.** `platformAutomerge: false` and `automergeType: "pr"`:
   this repo has `allow_auto_merge=false` and no branch protection, so
   GitHub-native auto-merge never fires. Renovate merges its own PR when every
   status check on the branch is green (`ignoreTests` is unset, so a red or
   pending check blocks it). `lockFileMaintenance` follows the same schedule and
   merge path.
4. **Target sync.** Merging updates the repo only. Rolling the new pins onto the
   Day-1 targets (`pc`, `mac`, `vm`) is `env:converge` (coming); until it lands,
   `container:up` / `container:sync` and `vm:up` / `vm:sync` apply them.

## What is covered

| Surface | Manager |
| --- | --- |
| mise `[tools]` in `unix/home/.config/mise/config*.toml` | built-in `mise` |
| `mise*.lock` | built-in `mise` (locked versions; `lockFileMaintenance` runs `mise lock`) |
| `docker/**` base images with digests, compose files | built-in `dockerfile`, `docker-compose` |
| GitHub Actions and runner images | built-in `github-actions` |
| `pyproject.toml` / `uv.lock` | built-in `pep621` |
| hk package and `hk-config` preset URLs in `hk.pkl` | preset regex manager (`v` tags) and the `git-refs` manager here (commit pins) |
| `mise` version pins (`MISE_VER`, `min_version`, `mise-action`, `AGENTS.md`) | regex managers here, grouped as one `mise` PR |
| apt pins `"apt:<pkg>" = "<version>"` in `config.container*.toml` | regex manager with the `deb` datasource |

## Known behaviours

- `before 6am` is UTC (no `timezone` is set). Merging is not time-limited
  (`automergeSchedule` defaults to any time).
- The `hk-config` commit pins in `hk.pkl` follow `main` of
  `ray-manaloto/hk-config`, not its releases; only the SHA is bumped, so the
  version in that file's header comment can go stale.
- Docker, compose and runner-image major bumps merge on green CI. The `Image Build`
  check builds `docker/ubuntu/Dockerfile` (linux/amd64 and linux/arm64, GHA
  BuildKit cache) and runs `docker compose config` on every compose file.
  It skips the pc-only apt cache, so it does not exercise `DOTFILES_APT_CACHE`.
- `PACKSLIP_MISE_PIN` is enforced by the `packslip-mise-pin` doctor check, which
  verifies the pin against the pinned mise release's packslip bundle using the
  pinned packslip binary. It warns and skips when the network is unavailable;
  CI has the network, so the `mise` group PR cannot merge with a stale pin.
- A new `ray-manaloto/renovate-config` release is itself an automerged update, so
  it can change this policy without a human step.

## apt pins

Pins must stay in the form `"apt:<pkg>" = "<version>"` under
`[bootstrap.packages]` in a `config.container*.toml` file.

- LLVM 23 packages (`clang-23*`, `lld-23`, `llvm-23*`, `lldb-23`, `bolt-23`,
  `libc++-23-dev`, `libfuzzer-23-dev`, `python3-lldb-23`, ...) resolve against
  `apt.llvm.org` (SHA256 `InRelease`) under suite `llvm-toolchain-resolute-23`
  (switch to `stonking` once `apt.llvm.org` publishes it) and update today as
  one grouped `llvm-23` PR so lockstep `(= version)` dependencies bump together.
  That suite is a daily snapshot (versions like `1:23.1.7~++2026...`), and old
  pinned versions disappear from the index after snapshot rotation.
- Ubuntu archive pins are skipped (`enabled: false` for the `deb` datasource) because
  the Ubuntu 26.10 archive `InRelease` is SHA512-only and the `deb` datasource
  cannot validate it yet
  ([renovatebot/renovate#48216](https://github.com/renovatebot/renovate/pull/48216)).
  Delete that package rule once the fix ships in the Renovate release in use.
- Ubuntu image tags stay `NN.MM`; a new Ubuntu release (`27.04`) opens a PR but is
  not automerged, because it needs re-pinned apt packages. Digest updates for the
  current release are automerged.

## Verify locally

```sh
renovate-config-validator --strict .github/renovate.json5
LOG_LEVEL=debug renovate --platform=local --dry-run=lookup </dev/null
```

The debug log's `packageFiles with updates` message lists every detected
dependency and its pending updates (without a GitHub token, GitHub-hosted
lookups report `github-token-required`).
