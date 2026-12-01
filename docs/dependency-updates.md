# Daily zero-touch dependency updates

Renovate (the GitHub app, configured by `.github/renovate.json5`, which extends
`ray-manaloto/renovate-config`, pinned to a release tag) opens, tests and merges
dependency updates every day with no human step.

## Single source of truth

The shared preset owns the policy that every consumer repo shares: majors and
policy-repo approval, the `1 hour` release age (and its `0` for `ray-manaloto/**` and
`jdx/**`), `timestamp-optional` only for datasources that publish no release
timestamp (`timestamp-required` stays the default for third parties), the single
`mise` group, `hk` lockstep, `lockFileMaintenance` age `null`, and the `4`/hour,
`10` concurrent PR limits. This repo extends it at an exact tag
(`#v1.2.1`; Renovate bumps it, with approval) and keeps only dotfiles-specific
rules in `.github/renovate.json5`: the regex managers for mise pin sites the preset
cannot see, the `deb` apt manager and its registry rules, the `hk` and `tailscale`
holds, the `hk-config` commit-pin gate, and the Ubuntu `NN.MM` tag rules. Do not
re-add a rule the preset covers; change the preset instead.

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
| `mise` version pins (`min_version` in mise configs) | preset `jsonata` manager |
| `mise` version pins (`MISE_VER`, `mise-action`, `env:doctor`, `AGENTS.md`, skill prose) | regex managers here; they use the `jdx/mise` and `ghcr.io/jdx/mise` packages, so the preset's one `mise` group covers them |
| apt pins `"apt:<pkg>" = "<version>"` in `config.container*.toml` | regex manager with the `deb` datasource |

## Known behaviours

- `before 6am` is UTC (no `timezone` is set). Merging is not time-limited
  (`automergeSchedule` defaults to any time).
- The `hk-config` commit pins in `hk.pkl` follow `main` of
  `ray-manaloto/hk-config`, not its releases; only the SHA is bumped, so the
  version in that file's header comment can go stale.
- Every major (preset rule; for example `valkey/valkey` 8 to 9, or the runner image `ubuntu` 24.04 to
  26.04, which Renovate titles "update dependency ubuntu to v26") needs a tick on the
  Dependency Dashboard (`dependencyDashboardApproval`). The `ubuntu:26.10` Docker tag
  is not rewritten: its rule only allows `NN.MM` tags.
- `hk` is held on the dashboard: a new `hk` breaks knowledge-base-v2's `hk-pin-match`
  doctor check and `GATE_INERT_BASELINE_HK`. Its PR already moves `[tools].hk` and the
  `hk.pkl` `Builtins.pkl` package tag together (the preset's `hk` manager); approve it
  only when knowledge-base-v2 can follow in lockstep.
- Policy presets (`ray-manaloto/renovate-config` by the preset's own rule, and the
  `hk-config` commit pins in `hk.pkl`, which track a mutable `main` tip, by a local rule
  because their git-refs package name is a URL) also wait for dashboard approval and
  never automerge. `lockFileMaintenance` age is `null` in the preset.
- `tailscale` is held on the dashboard while its release asset 404s on
  `pkgs.tailscale.com/stable`; `allowedVersions` keeps the `>= 1.104.4` floor.
- `minimumReleaseAge` is `1 hour` (the preset, matching mise's global
  `minimum_release_age = "1h"`), and none for `ray-manaloto/**` and `jdx/**` packages
  (mise's per-tool `"0s"` overrides). `minimumReleaseAgeBehaviour` is
  `timestamp-optional` only for the datasources that publish no release timestamp
  (`deb`, `docker`, `git-refs`, `git-tags`, `github-release-attachments`, `java-version`)
  and for digest bumps; everything else, including `github-releases`, `github-tags`,
  `npm` and `pypi`, stays `timestamp-required`. By inspection of the preset and a lookup
  dry run (which exercised `github-releases`, `github-tags`, `git-refs`, `docker` and
  `github-release-attachments`, but not `deb`, whose Ubuntu lookups are disabled), every
  datasource this repo uses that lacks timestamps is in that list, so none freezes.
- The mise version is pinned in many files; `tasks/pc/doctor` derives its expectation
  from `MISE_VER` in `tasks/pc/up`, and `mise-version-parity` rejects a hardcoded
  version there. `PACKSLIP_MISE_PIN` is a publisher identity that Renovate cannot bump;
  it stays valid across mise releases, and the `packslip-mise-pin` check fails the
  `mise` PR if a release stops matching it.
- Docker and compose digest and minor bumps merge on green CI. The `Image Build`
  check builds `docker/ubuntu/Dockerfile` (linux/amd64 and linux/arm64, GHA
  BuildKit cache) and runs `docker compose config` on every compose file.
  GitHub-hosted runs build with no `DOTFILES_APT_CACHE`; the tailnet cache path is
  dormant (see [CI apt cache over the tailnet](#ci-apt-cache-over-the-tailnet)).
- `PACKSLIP_MISE_PIN` is enforced by the `packslip-mise-pin` doctor check, which
  verifies the pin against the pinned mise release's packslip bundle using the
  pinned packslip binary. It warns and skips when the network is unavailable;
  CI has the network, so the `mise` group PR cannot merge with a stale pin.
- A new `ray-manaloto/renovate-config` release is itself an automerged update, so
  it can change this policy without a human step.

## CI apt cache over the tailnet

**Dormant on GitHub-hosted runners.** The join step runs only when
`runner.environment == 'self-hosted'`. Measured on 2026-11-30 (run 46570869206): the
path works (tag:ci join, healthz, acu-trial served both arches), but pc's home uplink
(~10-25 Mbit/s) caps it at 1-3 MB/s, against ~200 MB/s from the runners' own Ubuntu
mirrors, so it added 2-5 minutes per build. A direct (non-DERP) path would not help,
because the uplink is the limit. The cache stays in use for local pc and mac builds.

`Image Build` (`.github/workflows/ci.yml`) can use the pc `acu-trial` apt cache
(`:3142`). The GitHub-hosted runner joins the tailnet with
`tailscale/github-action` using workload identity federation (OIDC, `id-token: write`
on that job only), so no Tailscale secret is stored in GitHub. No self-hosted runner is
involved (the repo is public and the pc runner slots cannot run docker).

Flow: join (`continue-on-error`) -> probe `http://<host>:3142/healthz` (the same probe as
`tasks/container/up`) -> pass `DOTFILES_APT_CACHE` as a build-arg only when the probe
succeeds. Any miss in the join or probe builds with an empty build-arg. The probe runs on the runner host, so a cache that passes it but is unreachable from the BuildKit container (or drops mid-build) can still fail the build; verify once on the first trusted run after owner setup. The
build-arg changes the layer cache key, so cached and uncached builds do not share `type=gha`
layers.

Security boundary:

- **Trusted events only.** The join and probe steps run for `push` to main,
  `workflow_dispatch` on `refs/heads/main`, and `pull_request` whose head
  repository is this repository and whose actor is not Dependabot. Fork PRs and Dependabot
  never join (fork and Dependabot tokens also cannot mint the OIDC token).
- **Ephemeral node, tag-only identity.** The node carries `tag:ci` and no user identity,
  disappears when the job ends, and has only the access the tag ACLs grant.
- **Bots.** Same-repo bot PRs (Renovate) count as trusted; the `ci-tailnet` environment has no protection rules, so the narrow grant is the real boundary. Each run records a `ci-tailnet` deployment.
- **One port.** `tasks/py/tailnet_policy.py` requires the grant
  `tag:ci -> tag:pc-x86` on `tcp:3142` only, with policy tests that accept `:3142` and deny
  `:22` and `:443`. Tailscale calls the sample `tag:ci -> *` grant demo-only; do not widen it.
  Same-repo PR authors can run code on the node, so keep the grant this narrow.
- **No hostname in the repo.** The pc address comes from the `PC_APT_CACHE_HOST` environment secret (`ci-tailnet`) (masked in logs).
  Prefer pc's tailnet IP over a MagicDNS name: BuildKit containers may not use the runner's
  tailnet DNS.

Owner setup (account changes; not done by CI or by the task agent):

1. `mise run tailnet:policy --check`, then `mise run tailnet:policy --apply` (adds the
   `tag:ci` tag with an empty owner list (Tailscale KB 1068/1586), the grant and the policy tests).
2. In the Tailscale admin console, Settings > Trust credentials > Credential > OpenID
   Connect: issuer GitHub Actions, subject exactly
   `repo:<owner>/<repo>:environment:ci-tailnet` (the job declares `environment: ci-tailnet`, which
   replaces the ref or pull_request subject; do not narrow by branch), scope `auth_keys` (write) with tag `tag:ci`. See
   <https://tailscale.com/kb/1581/workload-identity-federation> and
   <https://tailscale.com/kb/1623/trust-credentials>.
3. Set the repository variables `TS_CI_CLIENT_ID` and `TS_CI_AUDIENCE` (not secrets), and the
   `ci-tailnet` environment secret `PC_APT_CACHE_HOST` (pc tailnet IP; a secret so a public repo never logs it).
   While any is unset, the join step is skipped.

## apt pins

Pins must stay exact — `"apt:<pkg>" = "<version>"` (or per-arch inline tables below) — under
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

### Bump paths and `deps:apt-pin`

- **LLVM (`apt.llvm.org`)**: Renovate's `deb` customManager handles daily/grouped
  `llvm-23` updates directly. `minimumReleaseAge: "1 hour"` (matching mise's
  global `minimum_release_age = "1h"`) and `minimumReleaseAgeBehaviour:
  "timestamp-optional"` for `deb` are provided by the shared
  `ray-manaloto/renovate-config` preset (not duplicated in
  [`.github/renovate.json5`](../.github/renovate.json5)), so undated `deb`
  entries without a release timestamp are not stalled indefinitely (undated
  entries bypass the 1-hour wait).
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
renovate-config-validator --strict --no-global .github/renovate.json5
LOG_LEVEL=debug renovate --platform=local --dry-run=lookup </dev/null
```

The debug log's `packageFiles with updates` message lists every detected
dependency and its pending updates (without a GitHub token, GitHub-hosted
lookups report `github-token-required`).

`--no-global` matters: without it the validator reads global config and can pass a
file it should reject. To compare policy before and after a change, run the lookup
with `RENOVATE_LOG_FILE` set and feed the `Resolved shallow` config and the
`packageFiles with updates` updates through Renovate's own `applyPackageRules`, as the
preset's `test/assert-lookup.mjs` does.
