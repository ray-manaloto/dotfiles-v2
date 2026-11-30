# Daily zero-touch dependency updates

Renovate (the GitHub app, configured by `.github/renovate.json5`, which extends
`ray-manaloto/renovate-config`) opens, tests and merges dependency updates every
day with no human step.

## Flow

1. **Daily window.** `schedule` is `before 6am`; the app runs hourly, so each
   update branch is created in that window and merged on a later run.
2. **PR and checks.** Every non-major update is a normal PR; CI runs on it as on
   any other PR. Majors, `hk` and `tailscale` wait for approval on the Dependency
   Dashboard (see Known behaviours), because required CI cannot catch what they
   break.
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
- Every major (for example `valkey/valkey` 8 to 9, or the runner image `ubuntu` 24.04 to
  26.04, which Renovate titles "update dependency ubuntu to v26") needs a tick on the
  Dependency Dashboard (`dependencyDashboardApproval`). The `ubuntu:26.10` Docker tag
  is not rewritten: its rule only allows `NN.MM` tags.
- `hk` is held on the dashboard: a new `hk` breaks knowledge-base-v2's `hk-pin-match`
  doctor check and `GATE_INERT_BASELINE_HK`. Its PR already moves `[tools].hk` and the
  `hk.pkl` `Builtins.pkl` package tag together (the preset's `hk` manager); approve it
  only when knowledge-base-v2 can follow in lockstep.
- Policy presets (`ray-manaloto/renovate-config`, and the `hk-config` commit pins in
  `hk.pkl`, which track a mutable `main` tip) also wait for dashboard approval and never
  automerge. `lockFileMaintenance` sets `minimumReleaseAge: null` so the 1 hour age cannot
  strand it (a maintenance run has no single release timestamp).
- `tailscale` is held on the dashboard while its release asset 404s on
  `pkgs.tailscale.com/stable`; `allowedVersions` keeps the `>= 1.104.4` floor.
- `minimumReleaseAge` is `1 hour` (mise's global `minimum_release_age = "1h"`), and
  `0 days` for `ray-manaloto/*` and `jdx/*` packages (mise's per-tool `"0s"` overrides).
  `minimumReleaseAgeBehaviour: "timestamp-optional"` keeps datasources without release
  timestamps (`deb`, `git-refs`, `github-release-attachments`) from being held forever.
- The mise version is pinned in many files; `tasks/pc/doctor` derives its expectation
  from `MISE_VER` in `tasks/pc/up`, and `mise-version-parity` rejects a hardcoded
  version there. `PACKSLIP_MISE_PIN` is a publisher identity that Renovate cannot bump;
  it stays valid across mise releases, and the `packslip-mise-pin` check fails the
  `mise` PR if a release stops matching it.
- Docker and compose digest and minor bumps merge on green CI. The `Image Build`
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

## Verify locally

```sh
renovate-config-validator --strict .github/renovate.json5
LOG_LEVEL=debug renovate --platform=local --dry-run=lookup </dev/null
```

The debug log's `packageFiles with updates` message lists every detected
dependency and its pending updates (without a GitHub token, GitHub-hosted
lookups report `github-token-required`).
