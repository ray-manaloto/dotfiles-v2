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

1. **Any time.** `schedule` is `at any time` (it was `before 6am` UTC, which left PRs awaiting schedule, #376); the app runs hourly, so each
   update branch is created as soon as it is eligible and merged on a later run.
2. **PR and checks.** Every non-major update is a normal PR; CI runs on it as on
   any other PR. Majors, `hk` and `tailscale` wait for approval on the Dependency
   Dashboard (see Known behaviours), because required CI cannot catch what they
   break.
3. **Renovate merges it.** `platformAutomerge: false` and `automergeType: "pr"`:
   this repo has `allow_auto_merge=false` and no branch protection, so
   GitHub-native auto-merge never fires. Renovate merges its own PR when every
   status check on the branch is green (`ignoreTests` is unset, so a red or
   pending check blocks it). `lockFileMaintenance` runs weekly (`before 6am on monday`, UTC) and
   follows the same merge path.
4. **Target sync.** Merging updates the repo only. Rolling the new pins onto the
   Day-1 targets (`pc`, `mac`, `vm`) is `env:converge` (planned, not shipped: no such task exists yet); until it lands,
   `container:up` / `container:sync` and `vm:up` / `vm:sync` apply them.

## What is covered

| Surface | Manager |
| --- | --- |
| mise `[tools]` in `unix/home/.config/mise/config*.toml` | built-in `mise` |
| `mise*.lock` | built-in `mise` (locked versions; its `lockFileMaintenance` is disabled, see below) |
| `docker/**` base images with digests, compose files | built-in `dockerfile`, `docker-compose` |
| GitHub Actions and runner images | built-in `github-actions` |
| `pyproject.toml` / `uv.lock` | built-in `pep621` |
| hk package and `hk-config` preset URLs in `hk.pkl` | preset regex manager (`v` tags) and the `git-refs` manager here (commit pins) |
| `mise` version pins (`min_version` in mise configs) | preset `jsonata` manager |
| `mise` version pins (`MISE_VER`, `mise-action`, `env:doctor`, `AGENTS.md`, skill prose) | regex managers here; they use the `jdx/mise` and `ghcr.io/jdx/mise` packages, so the preset's one `mise` group covers them |
| apt pins `"apt:<pkg>" = "<version>"` in `config.container*.toml` | regex manager with the `deb` datasource |

For GHCR Docker pins, `deps:bulk` reads the registry tag inventory and uses the
configured Renovate `versioningTemplate` to select the newest matching tag. It
then resolves that tag's manifest digest, including when only the digest changed.
Registry pagination is accepted only for the same GHCR repository path, and the
registry token is sent only after that check. The Scrutiny `-omnibus` tag uses
this path instead of relying on a matching GitHub release.

## Coordinated bulk updates

Use Renovate for routine updates that fit its existing groups and checks. Use
`mise run deps:bulk` when you want to discover and review a broad set of updates
in one batch, especially when a dependency needs repository-specific fixups or
lock regeneration. It prints a plan first and defaults to a dry run. Pass
`--apply` to create one update worktree. `--ship` asks the task to invoke
`pr:ship` after its local verification gates pass; the task cannot create the
independent Stage 1 review or Stage 2 verification receipts that `pr:ship`
requires for that exact commit. If the receipt gate stops the first
`--apply --ship` run, keep the printed worktree and PR body, complete the
receipt steps in the [shipping protocol](pr-shipping-protocol.md#steps), then
resume from that same worktree with `MISE_YES=1 mise run gate:slot -- mise run pr:ship --title "chore(deps): update selected dependencies" --body-file <printed-pr-body-path> </dev/null`.
Each `--apply` starts a new batch. If a run stops in `pending-commit`, do not
start another batch. The JSON summary records the existing `branch`, expected
parent `head`, and accepted `index_tree`. In that worktree, confirm
`git rev-parse HEAD` equals `head`, `git symbolic-ref --short HEAD` equals
`branch`, and `git write-tree` equals `index_tree`. Confirm `git diff --quiet` succeeds,
`git ls-files --others --exclude-standard` lists no paths and the run directory
contains a readable `pr-body.md` before retrying the commit:
`git -C <worktree> commit -m "chore(deps): update selected dependencies"`.
Afterward, confirm the commit has parent `head` and tree `index_tree` before
running `mise run gate:slot -- mise run pr:ship-gates` from that worktree.
Afterward, use the saved branch and PR body for shipping. If any identity
differs, stop and inspect that worktree; do not apply the batch again.
Incomplete discovery exits before the task creates a worktree. Majors require
`--include-majors`. Select a held dependency with `--only <name>`, or include
all held dependencies with `--include-held`. When selecting a new mise version,
first run `mise self-update <version>` if the host binary is older.

Before discovery and before every gate, `deps:bulk` compares the standalone
host mise with the proposed checkout's root `mise.toml` `min_version`. If mise
rejects `mise run deps:bulk` before the task starts, invoke the task script
directly with the same options, for example `tasks/deps/bulk --dry-run`. It
prints the required `mise self-update <version>` command and stops before
discovery when the host version is too old. Run that command with the
standalone binary (`~/.local/bin/mise self-update <version>` on the host or
`/usr/local/bin/mise self-update <version>` in a container), then retry through
`mise run deps:bulk`.

Never approve all items on the Dependency Dashboard. Use `deps:bulk` to make a
single reviewed batch, and keep dashboard approval for the specific held items
that require owner review.

## Known behaviours

- There is no schedule window and no `timezone`; `minimumReleaseAge` is the settling guard. Merging is not time-limited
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
- `github:kenn-io/agentsview` is held on the dashboard: the pc hub's AgentsView daemon
  runs the long embedding build, so a new release waits for the owner's go-ahead.
- `ollama` gets its own PR and never automerges: it is pinned in `config.pc.toml`,
  `tasks/hub/up` (`ollama_ver`) and `lib/pc_hub/config.py` (`OLLAMA_VERSION`), and
  Renovate bumps only the first, so bump the other two on its branch.
- mise `pypi:*` tools get their own PR and never automerge while
  [renovatebot/renovate#47884](https://github.com/renovatebot/renovate/pull/47884) is
  open: Renovate runs `mise lock` without `uv`, so mise skips the tool's uv dependency
  graph (a warning, exit 0), prunes the old `locks/pypi-*` sidecar, and CI fails with
  `pypi:<tool> has no uv dependency graph; run mise lock`. To land one, relock its
  branch with `uv` on `PATH`:
  `MISE_CONFIG_DIR=$PWD/unix/home/.config/mise mise -C unix/home/.config/mise lock --global`,
  then stage the new `locks/pypi-<tool>/<version>~*` directory. Mend-hosted Renovate
  cannot run `postUpgradeTasks`, so this stays manual until #47884 ships.
- mise `lockFileMaintenance` is disabled: its maintenance PR (#402) changed the
  `locks/` sidecars while leaving `mise.lock`, which records their digests, untouched,
  and `mise install --locked` failed with `digest mismatch`. Refresh sidecars with a
  local `mise lock --global` instead. `pep621` maintenance of the root `uv.lock` stays on.
- `rebaseWhen` is `conflicted`: Renovate rebases a branch only when it conflicts. The
  default (`auto`) force-pushed each Renovate PR about 15 times in 6 hours, and every
  push cancelled the in-flight CI run (`cancel-in-progress` in `ci.yml`).
- `tailscale` remains held on the dashboard while its stable release asset is
  unavailable; `allowedVersions` keeps the `>= 1.104.4` floor. The container
  pin is separately configured against Tailscale's `release-candidate` track
  with explicit `http:tailscale` URLs. The dependency audit reads that track
  only when the configured amd64 and arm64 URLs name the same channel and
  pinned version. For bulk updates, `deps:bulk` also matches archive and `.sha256` sidecar URLs exactly and
  requires successful availability checks for both architecture tarballs and
  checksum sidecars before reporting an update. The isolated relock updates
  both architecture URLs and checksum URLs for the selected channel before
  writing the lock. A transport failure or ambiguous channel is `unknown`; an older
  channel version is not reported as an update. This avoids comparing a
  release-candidate pin against stale stable-track results.
  This does not change Renovate's stable-track hold policy; revisit that policy
  separately if Renovate should manage the container's release-candidate pin.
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

- LLVM 23 (clang, clang-tidy, clang-format, clangd, lld, lldb, llvm-*, bolt, libc++,
  compiler-rt, libomp) is not an apt pin any more. `apt.llvm.org` keeps only the
  newest build of a suite, so exact pins expired in about a day and broke image
  builds until the daily bump landed. The Dockerfile `llvm-tarball` stage installs
  the official `llvmorg-<version>` release tarball to `/usr/lib/llvm-23`, verified
  against a pinned sha256 per architecture (`LLVM_VER`, `LLVM_SHA256_AMD64`,
  `LLVM_SHA256_ARM64` in
  [`docker/ubuntu/Dockerfile`](../docker/ubuntu/Dockerfile); the sha256 is the
  GitHub release asset digest). A release never disappears, so these pins do not
  expire. Renovate opens a non-automerged PR when a new `23.x` release appears;
  to land it, change the three `ARG`s together (the digests are on the release
  asset page). A mismatched digest fails the image build. The pc-cuda-only
  `offload-runtimes` stage reads the version, asset and sha256 from the
  tarball provenance marker and also pins `LLVM_SRC_SHA256` (digest of the
  matching `llvm-project-<version>.src.tar.xz` release asset): bump it in the
  same PR, with a fourth digest from the same release page.
- C++ compiler lanes (every project container): (1) GCC 16 with P2996 (primary,
  `g++-16`); (2) the pinned `clang-p2996` packslip tool (Bloomberg LLVM 21 fork:
  reflection, IWYU, flang), reached through `mise run cpp:reflection` (run it from the
  dotfiles checkout, or `mise -C <checkout> run cpp:reflection`) or by full path with
  `"$(mise which --tool packslip:github.com/ray-manaloto/toolchains/clang-p2996 clang++)"`;
  (3) official LLVM 23 plus libc++, which owns the unversioned `clang`, `clang++`,
  `clangd`, `clang-tidy`, `clang-format` and `lldb` names (`/usr/lib/llvm-23/bin`).
  The packslip archive lists unversioned bin names, which a consumer cannot rename, so
  two native controls in `config.container.toml` keep LLVM 23 in front. `shims.exclude`
  keeps the p2996 shims for `clang`, `clang++`, `clang-format`, `clang-tidy`, `clangd`,
  `lldb`, `lldb-dap`, `llvm-bolt` and `opt` out of `/opt/mise/shims` (shim-only shells
  such as non-login SSH and agents). `env._.path` puts `/usr/lib/llvm-23/bin` ahead of
  tool bin dirs for `mise activate`, `mise x` and `mise run` (the macOS config uses the
  same ordering for Homebrew LLVM). mise still installs the tool, and its unique
  `include-what-you-use`, `flang` and `mlir-opt` shims remain. A container that already
  has the old shims needs `mise reshim` as `dev` (a fresh image or `container:sync`
  regenerates them). The Mac host and Tart VM are unchanged: their shims stay, because a
  shim-only shell there has no Homebrew LLVM on `PATH`.
  `cpp:cert` probes B2 (including the `mise x` ordering), C1, C4, E2 and H2 catch a
  regression.
- Ubuntu archive pins are skipped (`enabled: false` for the `deb` datasource) because
  the Ubuntu 26.10 archive `InRelease` is SHA512-only and the `deb` datasource
  cannot validate it yet
  ([renovatebot/renovate#48216](https://github.com/renovatebot/renovate/pull/48216)).
  Delete that package rule once the fix ships in the Renovate release in use.
- Ubuntu image tags stay `NN.MM`; a new Ubuntu release (`27.04`) opens a PR but is
  not automerged, because it needs re-pinned apt packages. Digest updates for the
  current release are automerged.

### Bump paths and `deps:apt-pin`

- **Ubuntu archive (`stonking`)**: Renovate skips Ubuntu archive lookups while
  [renovatebot/renovate#48216](https://github.com/renovatebot/renovate/pull/48216)
  (SHA512 `InRelease` support) is open, so **`mise run deps:apt-pin`** is the bump
  path, run daily by the [`apt-bump`](../.github/workflows/apt-bump.yml) workflow
  (`check` job plus one bump pull request per group; now only `ubuntu`).
  Once `#48216` ships, remove the Ubuntu-disabled `packageRules` entry in
  [`.github/renovate.json5`](../.github/renovate.json5) so Renovate can bump
  Ubuntu archive pins too. Ubuntu pins must keep moving together with
  `APT::Snapshot`, so a Renovate-only bump needs the same snapshot move (a pin
  the snapshot does not serve is reported `unavailable` by `--check`).
- **How `deps:apt-pin` works (direct resolver, the default)**: it reads the
  `InRelease` and `Packages.xz` indexes of the Ubuntu archive (`stonking`,
  `-updates`, `-security`; `main` and `universe`), for both `amd64` and `arm64`,
  over https only. Every index is verified against the `InRelease` checksum
  (SHA512 for Ubuntu) and size. The resolver still understands an optional
  `[bootstrap.apt.sources.llvm]` source (the `llvm` group); no config declares one now. It picks
  the newest version by dpkg ordering, never moves a pin backwards (unless
  `--allow-downgrade`), and rewrites only the pin versions. Every `InRelease` is
  first verified with `gpgv` against the pinned keyring (`ubuntu-keyring` for
  Ubuntu, the fingerprint-checked `signed-by` key for llvm; override paths with
  `DEPS_APT_PIN_KEYRING_UBUNTU` and `_LLVM`) and refused when unsigned, tampered or
  signed by another key; `Release` is never used. Ubuntu pins move
  only on an unfiltered run, together with the snapshot, so `--package` refuses to bump
  them and `--file` skips them. `--fail-on gone`, `--group` and
  `--max-snapshot-age` need the direct resolver (the age check needs `--check`). A group with any
  refusal changes nothing, and an unreadable source refuses only its own group.
  `--group llvm|ubuntu` limits a run to one group; `--indexes <dir>` reads
  `<dir>/{ubuntu,ubuntu-snapshot,llvm}` instead of the network (test vectors).
  `--resolver container` keeps the older path (`apt-cache policy` inside
  throwaway `-e container=docker` containers); it never moves the snapshot.
- **`APT::Snapshot` is the single source of truth**: the snapshot ID lives only in
  [`apt-snapshot.conf`](../unix/home/.config/mise/assets/container/apt-snapshot.conf),
  applied to `/etc/apt/apt.conf.d/50-snapshot` by `mise bootstrap` in both image
  phases, and apt fetches the Ubuntu pins from `https://snapshot.ubuntu.com/ubuntu/<id>/`.
  A full, unfiltered `deps:apt-pin` run that changes at least one Ubuntu pin moves
  the ID forward, in the same commit, to the newest Ubuntu release file `Date` it
  read the new pins from. It never moves backwards, and a partial or llvm-only run
  never moves it. `--check` judges Ubuntu pins against the snapshot that serves
  them and reports `unavailable` when a pinned version is not in it
  (`--fail-on gone` fails only on that). With `DOTFILES_APT_CACHE`,
  `config.ubuntu-cache.toml` remaps the snapshot hosts through
  `http://HTTPS///snapshot.ubuntu.com/...` (never the ID itself), and the image
  normalizes back to https at the end of the build.
- **Stale snapshots never pass silently**: a snapshot pin freezes Ubuntu security
  fixes until the date moves. The warn-only `apt-snapshot-age` doctor check warns
  after 7 days, and `deps:apt-pin --check --max-snapshot-age <days>` (used by the
  `apt-bump` check job with `APT_SNAPSHOT_MAX_AGE_DAYS`, default 14) fails.
- **`apt-bump` credentials**: the bump jobs run in the `apt-bump` environment
  (deployment branches: `main` only) and read the variable `APT_BUMP_CLIENT_ID`
  and the secret `APT_BUMP_PRIVATE_KEY`. A missing value fails the job with an
  `::error::` annotation instead of skipping. The pull requests are not
  auto-merged; they ship through the usual review path.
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
mise run deps:apt-pin --group ubuntu      # one group; moves APT::Snapshot with the Ubuntu pins
mise run deps:apt-pin --check --fail-on gone --max-snapshot-age 14  # what the daily workflow runs
mise run deps:apt-pin --resolver container --no-cache  # older container path, bypass pc:3142 cache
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

## Relock workflow for Renovate branches

Mend-hosted Renovate cannot run `postUpgradeTasks`, and its `mise lock` runs without
`uv`, so a bumped mise `pypi:` tool lands without its uv dependency graph
(renovatebot/renovate#47884). Two workflows close that gap until the upstream fix ships:

- `.github/workflows/renovate-relock.yml` runs on a `push` to `renovate/**` only when the
  sender is `renovate[bot]` (id `29139614`), and skips a head commit already authored by
  `github-actions[bot]`, so its own push cannot re-enter it. It has no secrets and
  `contents: read`: it installs the pinned `uv`, runs the isolated `mise lock --global`
  that the `mise-lock-fresh` doctor check also runs, requires `mise lock --check --global`
  to pass, and uploads a patch of `mise.lock`, the env locks and `locks/`.
- Env locks: `mise.container.lock` and `mise.pc.lock` hold the container-only and pc-only
  pins (tailscale, clang-p2996, ollama). `MISE_ENV` selects which lock a `mise lock --global`
  run writes, so the relock runs it once for the base config and once per env, read from
  `python3 -I -B tasks/py/doctor_checks.py mise-lock-envs` (every `config.<env>.toml` that
  declares `[tools]`, plus every committed `mise.<env>.lock`), so a new env needs no workflow
  edit. mise writes the env locks only when the config directory is the global one, so the
  workflow links the empty scratch HOME's `~/.config/mise` to the checkout's
  `unix/home/.config/mise`; `MISE_CONFIG_DIR` or `MISE_GLOBAL_CONFIG_FILE` pointing at it
  relocks `mise.lock` alone and leaves a stale env lock. A Mac resolves the Linux entries too
  (mise locks every platform), so the same commands relock the env locks by hand:
  `MISE_ENV=container mise lock --global` in that scratch HOME. The `mise-lock-fresh` doctor
  check does the same per-env comparison, so a stale env lock fails CI as well as being fixed
  on Renovate branches.
- `.github/workflows/renovate-relock-publish.yml` is a `workflow_run` workflow, so it always
  loads from the default branch. It runs only for a successful `push` run by `renovate[bot]`
  on a `renovate/*` branch of this repository, downloads the patch, and accepts it only when
  every path is `mise.lock`, `mise.<env>.lock` (in the mise config directory) or a
  `locks/<tool>/<version>/<file>` sidecar
  (`aube-lock.yaml`, `package.json`, `uv.lock` or `pyproject.toml`). It commits as
  `github-actions[bot]` and pushes with a lease on the relocked commit, so a branch that
  moved or was rewound is never overwritten. `gitIgnoredAuthors` in `renovate.json5` lists
  that author so Renovate keeps updating the branch.
- Push token: set the environment variable `RENOVATE_RELOCK_APP_CLIENT_ID` and the
  environment secret `RENOVATE_RELOCK_APP_PRIVATE_KEY` (a GitHub App with only
  `contents: write` on this repository) in the `renovate-relock` environment, with
  deployment branches limited to the default branch (required: without it any pushed branch
  could declare the environment and read the key; the publish job runs on the default branch,
  not on `renovate/**`). The push then starts the `pull_request` checks. Without them the job pushes
  with `GITHUB_TOKEN`, which starts no workflow, and dispatches `ci.yml` for the new commit.
- Threat model: a branch writer can edit `renovate-relock.yml` on a `renovate/*` branch, but
  that workflow holds no secret and its only output is a patch that the publish workflow
  re-validates from the default branch (it also runs only for the run of
  `.github/workflows/renovate-relock.yml` and publishes only when the branch's copy equals the
  default branch's, so a branch that bumps an action pin there is skipped, with a warning, until
  Renovate rebases it; the `renovate[bot]` actor id is what authenticates the push). The App
  key is reachable only through the default branch's publish workflow and the environment's
  branch rule.
- A backend that emits a lock sidecar other than the four sidecar names listed in the publish-workflow bullet makes the publish step fail
  until the allowlist in `renovate-relock-publish.yml` learns it.
- Remove both workflows, the environment and the `gitIgnoredAuthors` entry once
  renovatebot/renovate#47884 ships.
