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

Pins must stay exact — `"apt:<pkg>" = "<version>"` (or per-arch inline tables below) — under
`[bootstrap.packages]` in a `config.container*.toml` file.

- LLVM packages (`clang*`, `lld*`, `llvm*`, `lldb*`, ...) resolve against
  `apt.llvm.org` (SHA256 `InRelease`) and update today. The suite is
  `resolute`; switch it to `stonking` when apt.llvm.org publishes it. That
  suite is a nightly snapshot (versions like `1:24~++2026...`), so expect a PR
  per day per pin and old pinned versions disappearing from the index.
- Ubuntu archive pins are skipped (`enabled: false` for the `deb` datasource) because
  the Ubuntu 26.10 archive `InRelease` is SHA512-only and the `deb` datasource
  cannot validate it yet
  ([renovatebot/renovate#48216](https://github.com/renovatebot/renovate/pull/48216)).
  Delete that package rule once the fix ships in the Renovate release in use.
- Ubuntu image tags stay `NN.MM`; a new Ubuntu release (`27.04`) opens a PR but is
  not automerged, because it needs re-pinned apt packages. Digest updates for the
  current release are automerged.

### Bump paths and `deps:apt-pin`

- **LLVM (`apt.llvm.org`)**: Renovate's `deb` customManager handles daily/grouped
  `llvm-23` updates directly, with `minimumReleaseAge: "1 hour"` matching
  mise's global `minimum_release_age = "1h"` and
  `minimumReleaseAgeBehaviour: "timestamp-optional"` so undated `deb` entries
  without a release timestamp are not stalled indefinitely (undated entries
  bypass the 1-hour wait).
- **Ubuntu archive (`stonking`)**: Renovate skips Ubuntu archive lookups while
  [renovatebot/renovate#48216](https://github.com/renovatebot/renovate/pull/48216)
  (SHA512 `InRelease` support) is open. Until `#48216` ships in the Renovate
  release in use, **`mise run deps:apt-pin`** (run on demand today, and intended
  to be invoked by the external scheduled update pipeline tracked in the
  `update-egm` plan) is the bump path.
  Once `#48216` ships, remove the Ubuntu-disabled `packageRules` entry in
  [`.github/renovate.json5`](../.github/renovate.json5) so Renovate bumps
  Ubuntu archive pins automatically too.
- **How `deps:apt-pin` works**: it reads the pinned `ubuntu:26.10@sha256:...`
  image from [`docker/ubuntu/Dockerfile`](../docker/ubuntu/Dockerfile), verifies
  any declared `[bootstrap.apt.sources.*]` keys by OpenPGP fingerprint, resolves
  `apt-cache policy` candidates inside throwaway `-e container=docker`
  containers for both `amd64` and `arm64` (probing `acu-trial` on `pc:3142`
  first when reachable), and rewrites exact pins atomically in
  `config.container*.toml` (`mise` does not lock `[bootstrap.packages]`).
- **Per-arch skew & exact-pin guard**: matching candidates across both arches
  stay `"apt:<pkg>" = "<ver>"`; packages whose candidate differs by arch split
  into `"apt:<pkg>:amd64" = { version = "...", os = "linux/x64" }` and
  `"apt:<pkg>:arm64" = { version = "...", os = "linux/arm64" }` (and collapse
  back once versions align again). Both forms match Renovate's `deb` manager.
  The `container-apt-pins` hk step and `mise doctor project` check fail if any
  `config.container*.toml` uses `"latest"` or any non-exact value.

```sh
mise run deps:apt-pin --check              # exit non-zero on drift or non-exact pins
mise run deps:apt-pin                      # update pins in place across amd64 & arm64
mise run deps:apt-pin --file config.container.toml --package curl --json
mise run deps:apt-pin --no-cache           # bypass pc:3142 acu-trial cache
```

## Verify locally

```sh
renovate-config-validator --strict .github/renovate.json5
LOG_LEVEL=debug renovate --platform=local --dry-run=lookup </dev/null
```

The debug log's `packageFiles with updates` message lists every detected
dependency and its pending updates (without a GitHub token, GitHub-hosted
lookups report `github-token-required`).
