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

1. **Overnight batching.** Renovate creates and refreshes eligible update branches between midnight and 6 a.m. in
   `America/Chicago`. The existing non-major grouping and package-specific schedules still apply.
2. **PR and checks.** Every non-major update is a normal PR; CI runs on it as on
   any other PR. Majors, `hk` and `tailscale` wait for approval on the Dependency
   Dashboard (see Known behaviours), because required CI cannot catch what they
   break.
3. **Renovate merges it.** `platformAutomerge: false` and `automergeType: "pr"`:
   GitHub-native auto-merge is available on this repo (`allow_auto_merge=true` since
   2026-12-08, gated by the `main: required CI` ruleset), but Renovate does not use
   it. Renovate merges its own PR when every
   status check on the branch is green (`ignoreTests` is unset, so a red or
   pending check blocks it). `lockFileMaintenance` runs weekly (`before 6am on monday`, Chicago time) and
   follows the same merge path.
   The `mise` group (below) is the exception: Renovate opens and updates it but never merges it.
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
| `mise` version pins (`MISE_VER` and the per-platform `PACKSLIP_VER` blocks in `unix/home/.config/mise/assets/mise-install.sh`, `mise-action`, `env:doctor`, `AGENTS.md`, skill prose) | regex managers here; they use the `jdx/mise` and `ghcr.io/jdx/mise` packages, so the preset's one `mise` group covers them |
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
receipt steps in the [shipping protocol](../pr-shipping-protocol.md#steps), then
resume from that same worktree with `~/.local/bin/dotfiles-sanctioned --slot pr:ship --title "chore(deps): update selected dependencies" --body-file <printed-pr-body-path> </dev/null`.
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
first move the host binary forward if it is older (below).

Before discovery and before every gate, `deps:bulk` compares the standalone
host mise with the proposed checkout's root `mise.toml` `min_version`. If mise
rejects `mise run deps:bulk` before the task starts, invoke the task script
directly with the same options, for example `tasks/deps/bulk --dry-run`. It
prints the required version and stops before discovery when the host version
is too old. Every environment runs the root-owned `/usr/local/bin/mise`, which
refuses a plain `mise self-update`, so move it forward with the installer that
owns it: `mise run host:mise-install` (asks for the sudo password; installs the
`MISE_VER` pin from `unix/home/.config/mise/assets/mise-install.sh`), `pc:up`,
`vm:up`, or `container:sync` in a guest. Then retry through `mise run deps:bulk`.

Never approve all items on the Dependency Dashboard. Use `deps:bulk` to make a
single reviewed batch, and keep dashboard approval for the specific held items
that require owner review.

## Known behaviours

- Doctor-canary trees are never managed: `ignorePaths` in `.github/renovate.json5` covers
  `tests/fixtures/doctor-canaries/**`. Each canary tree is a known-bad repo fed to a check by the
  `check-canaries` hk step, so a bot bump would rewrite the fact it asserts. The shared preset
  deliberately disables `:ignoreModulesAndTests`, and `ignorePaths` does not merge upstream, so this
  list is the repo's whole ignore policy; the `renovate-canary-ignores` doctor check fails when a
  canary falls outside it.
- `gha-runner.Dockerfile` FROM ARGs have one owner each: `RUNNER_VERSION` is the regex manager
  (docker datasource `ghcr.io/actions/actions-runner`; its optional digest group is skipped by
  `deps:bulk` when absent), and the dockerfile manager's dep for that image is disabled; `MISE_VERSION`
  stays with the built-in dockerfile manager, whose `jdxcode/mise` package name keeps it in the
  preset's mise group. `SCCACHE_VERSION` and `UV_VERSION` stay version-only regex (mise
  `install-into`, no image digest).
- `ryl`'s comments rule runs with `min-spaces-from-content = 1`: Renovate writes exactly one space
  before the version comment when it creates a new pin (renovatebot/renovate#14093; existing spacing
  is preserved), and this is what konflux-ci, giantswarm, benbalter and luminartech relax instead of
  post-processing every Renovate branch. A missing starting space is still flagged.
- `renovate-config-validator --strict --no-global` runs in `hk check` for `.github/renovate.json5`. It
  resolves the shared preset from GitHub (the CI hk step passes `GITHUB_TOKEN`, which also serves
  the pinact step), and because CI runs `hk check --all` it runs on every CI run, not only when the
  config changes; it is excluded from pre-push.
- The overnight schedule applies to branch updates. `minimumReleaseAge` is the settling guard. Merging is not time-limited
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
- The `mise` group (the pin sites of mise, including `min_version` in `mise.toml` and the user-global config, the
  `jdx/mise-action` version, `MISE_VER`, the `ghcr.io/jdx/mise` image) never automerges: a local `packageRules`
  entry sets `automerge: false` for `jdx/mise`, `jdxcode/mise` and `ghcr.io/jdx/mise`, which applies after the
  shared preset's group. A bump raises the mise floor on every host, so a host with an older binary refuses every
  mise call until mise is updated by hand, and a release can add a
  deprecation warning that turns `mise-doctor-clean` red; required CI sees neither (#858 merged itself
  that way). The lead merges it after a live proof on every environment that runs it. The
  `renovate-mise-no-automerge` doctor check fails if the rule goes missing.
  Landing such a bump no longer locks the host out. `~/.config/mise` resolves into the main checkout, so the
  fast-forward of that checkout is what makes a new `min_version` live. `pr:land` and `pr:finish` therefore run
  `tasks/py/mise_host_floor.py ensure` first: it reads the incoming `min_version` from `origin/main` and, when the
  host binary is older, runs `mise self-update <version> --yes` on the standalone install (while the old config
  still lets mise run). If the binary cannot be moved (a system install the user cannot write, a failed update,
  a failed fetch) it stops before the fast-forward and prints the command for a human. The Mac lock-step target
  runs the same step first as a repair for a fast-forward done by hand (`mise --version` still answers on a
  refused host). Before any target starts, the lock-step runner also checks the floor, because every target runs
  the local mise: it moves the binary only when the Mac target runs; with the Mac held or not selected it stops
  with the command for a person instead of starting targets that cannot run. pc, the VM and containers install the pinned version through `pc:up`, `vm:up` and
  `container:up`, which the lock-step sync runs when the pin changes. The `mise-host-floor` doctor check reports
  a live host whose binary is below the floor; it cannot protect a host below the floor, because mise
  refuses `mise doctor project` there.
- `ollama` gets its own PR and never automerges: it is pinned in `config.pc.toml`
  and `mise.pc.lock`. The pc Hub installer and service constants moved to
  `ray-manaloto/pc-hub`, so dotfiles no longer carries the other two pins.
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
- `http:webclaw` is a manual bump (no Renovate datasource for an `http:` tool).
  The webclaw CLI must be built with its `browser` feature (`webclaw --version`
  prints `+browser`), while upstream release assets are a plain
  `cargo build --release` without `--features`. dotfiles-v2 therefore publishes
  its own artifacts: `.github/workflows/webclaw-browser-release.yml` builds
  `webclaw-cli` with `--features browser` on macOS arm64, Linux x64 and Linux
  arm64, verifies the `+browser` marker, and uploads
  `webclaw-cli-<version>-<platform>.tar.gz`, its `.sha256` sidecar and
  `SHA256SUMS` to the `webclaw-browser-v<version>` GitHub Release. To bump:
  dispatch the workflow for the new upstream tag, then update the
  `http:webclaw` `version` in `unix/home/.config/mise/config.toml` (the URLs are
  `{{ version }}`-templated) and relock (`mise lock --global`). The release is
  immutable once published; an explicit `force=true` dispatch is the reviewed way
  to replace it. webclaw is AGPL-3.0-only: the release notes name the exact
  upstream commit as the source offer, and this repo only redistributes the
  compiled binary.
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
- The mise version is pinned in many files. The shared installer
  `unix/home/.config/mise/assets/mise-install.sh` holds the only `MISE_VER`,
  `PACKSLIP_VER` and `PACKSLIP_MISE_PIN`; `pc:up`, `vm:up` and `host:mise-install`
  run it and carry no pin (`mise-version-parity` fails on one). `tasks/pc/doctor`
  derives its minimum from that `MISE_VER` with `is-at-least` (a mise ahead of the
  pin is healthy: never downgrade), and `mise-version-parity` rejects a hardcoded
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
