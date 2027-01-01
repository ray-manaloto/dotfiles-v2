# Dependency updates: `mise upgrade --pr`

Almost every dependency this repository pins is updated by `mise upgrade --pr` (mise 2026.12.19 or newer). The
`[upgrade_prs]` groups in the root `mise.toml` say what each pull request updates. The
`.github/workflows/mise-upgrade.yml` workflow runs the groups and opens or updates one pull request per group,
on branch `mise/upgrade-<group>`. `tasks/py/mise_upgrade_policy.py` decides when each group runs and whether its
pull request may merge itself. The `upgrade-prs-groups` doctor check fails when the two disagree.

Renovate and `deps:bulk` were removed when this replaced them (refs #1004). `.github/renovate.json5` stays as
`{"enabled": false}` only, because the org-wide Renovate App opens an onboarding pull request in a repository
without a config (owner ruling 2026-12-20, "Tiny config: enabled false (Recommended)"; doctor `renovate-disabled`).

## Groups

| Group | What it updates | Schedule | Auto-merge |
| --- | --- | --- | --- |
| `tools` | Every tool in `unix/home/.config/mise` (base config and the `pc` and `container` overlays, their locks and `locks/` sidecars), Tailscale included, raising exact pins (`bump`), except `exclude_tools`. The compiler clang-p2996 is one of those: people raise it on all platforms at once ([how](https://github.com/ray-manaloto/dotfiles-v2/issues/1674#issuecomment-8269272691)) | scheduled | yes, unless a tool's major version moves |
| `ollama` | `ollama` (pinned only in `config.pc.toml`) | scheduled | no: CI never installs it, so the pc proves it |
| `held-hk`, `held-agentsview`, `held-hk-config`, `held-herdr-mods` | hk; agentsview; the `hk.pkl` hk-config commit; `HERDR_MODS_PIN` in `config.macos.toml` (private repository, read with its own App token) | dispatch only | no |
| `mise` | the mise release at every binary pin site (images, the pc runner, mise-action `version`), never a floor (`bootstrap-pins` provider; the machines update themselves: see "Raising the mise floor") | scheduled | yes, when only pins move (D411) |
| `python` | `uv.lock` (`uv lock --upgrade`, `uv-lock` provider) | scheduled | yes, unless a package's major version moves in `uv.lock` |
| `npm` | `tasks/doctor/.deps` | scheduled | yes; a major opens its own pull request (`breaking = "separate"`), never auto-merged |
| `actions` | GitHub Actions commit pins and [the workflow lockfile](#workflow-lockfile) in the same pull request | scheduled | yes, when only pins move (D411); a major opens its own pull request, never auto-merged |
| `docker` | literal `FROM` images in Dockerfiles and workflows (`tests/` excluded) | scheduled | no: CI and image build files wait for a yes (D198) |
| `llvm` | `docker/ubuntu/llvm/mise.toml` and `mise.lock`: the LLVM release tarballs and source within the `"23"` request | scheduled | no: merge after the image build and `cpp:cert` |
| `llvm-major` | the same, raising the `"23"` request | dispatch only | no: the Dockerfile's `/usr/lib/llvm-<major>` paths move by hand |
| `apt` | the image's Ubuntu pins and `APT::Snapshot`, then the digest of their mirror ([Daily update](apt-pins.md)) | daily (`APT_EVERY_DAYS`), not while its pull request is open | yes (D287), when only pins, the snapshot and the mirror digest change |
| `gha-runner` | the pc runner image pins (`RUNNER_VERSION@digest`, `SCCACHE_VERSION`, `UV_VERSION`) | scheduled | no: the CI runner's image waits for a yes (D198); a major opens its own pull request |
| `images` | the scrutiny unit and the mac-agent compose image (tag and digest) | scheduled | no: service files wait for a yes (D198), and the Mac applies a merged one by itself (`host:compose`); a major opens its own pull request |
| `macos-images` | the Tart macOS VM image digest in `tasks/vm/up` (`ghcr.io/cirruslabs/macos-golden-gate-xcode`) and the newest GitHub `macos-arm64` runner label in `.github/workflows/webclaw-browser-release.yml` | scheduled | no: Tart VM and macOS runner bumps need live verification on the Mac and workflow; a major opens its own pull request |
| `codex-marketplaces` | all commit-pinned Codex marketplaces in `reviewer-plugins.json`, including Gemini Skills | monthly (every run on the 1st) | no, review new plugin code and renew affected hook approvals |
| `apm-catalog` | the `ray-manaloto/skills` release tag of `catalog` in `unix/home/.config/mise/assets/apm/apm.yml`, and of `catalog-live` in `live/apm.yml` beside it (own repo, no cooldown) | scheduled | yes, when only the tag in `apm.yml` moves up (D441): the skills repository releases a plugin update only after it was read; a pull request that also changes `live/apm.yml` waits for a yes; a major opens its own pull request (`breaking = "separate"`), never auto-merged |

When pinning a Codex marketplace, add its repository and branch to `COMMIT_SITES` in
`tasks/py/deps_upgrade_providers.py`. The `upgrade-prs-groups` doctor check matches the monthly updater to
the pins in both directions. Removing a pin requires removing its updater entry in the same change.

Preview what each group would open: `MISE_EXPERIMENTAL=1 mise upgrade --pr --dry-run --json`. Run a held group
by dispatching the workflow with `group` set to its name (a glob also works).

## Custom providers

`tasks/py/deps_upgrade_providers.py` holds the `[deps.<name>.upgrade]` providers for the pins no built-in provider
reads: `bootstrap-pins`, `gha-runner`, `images`, `macos-images`, `codex-marketplaces`, `hk-config`, `herdr-mods` and `apm-catalog`. Everything else is a mise
tool or a built-in provider (`npm`, `github-actions`, `docker`), except `uv-lock`, which runs one uv command (below),
and `apt`, which runs `deps:apt-pin`.

- **Tailscale** is a mise `http:` tool in `config.container.toml` whose version list is the stable track's JSON
  index (`https://pkgs.tailscale.com/stable/?mode=json`, `.TarballsVersion`). The index names only a version
  whose tarballs are published, so the `tools` group never proposes a GitHub tag without Linux archives.
- **LLVM** is the mise tool `github:llvm/llvm-project` (aliases `llvm` and `llvm-src`) in
  `docker/ubuntu/llvm/mise.toml`. Its lock records each platform's URL, sha256 and GitHub attestation; the
  Dockerfile `llvm-tarball` stage runs `mise install --locked` from it and trims the install into
  `/usr/lib/llvm-23`. Relocking downloads each platform's tarball (about 1 GB each) for provenance.
- **Python**: `pyproject.toml` declares lower bounds (`>=`); `uv.lock` holds the exact versions
  ([python.md](python.md)). The `uv-lock` provider runs `uv lock --upgrade`. The one-hour wait is `exclude-newer` in
  `pyproject.toml`, so the `python` group sets `minimum_release_age = "0s"`. mise's built-in `uv` provider passes the
  wait as a fixed date, which `uv sync --locked` then refuses (#1398).

## Locking

The global config sets no persistent locked mode (owner ruling 2026-12-19, matching jdx's repositories): `lockfile
= true` and the committed locks are the record, and every install in CI and images is read-only against them
with `--locked` or `MISE_LOCKED=1`. The `mise-install-locked` doctor check fails on a `mise install` in
`.github/`, `docker/` or any Dockerfile without one. A host `mise install` that does not match the lock rewrites
the linked `mise.lock`, which `mise-lock-fresh` and hk then report.

## Workflow lockfile

Keep each direct `uses:` pinned to a full commit SHA. After adding, renaming or deleting a workflow or changing an
action reference, run these commands from the repository root with an authenticated GitHub CLI (D175).

```sh
gh actions-lock --no-interactive --no-narrow
gh actions-lock --verify
```

Review and commit `.github/workflows/actions.lock` with the workflow changes. Running without a path covers the
whole directory and removes entries for deleted workflows. After merging `main`, check again. Each workflow
needs its own entry even when another workflow already uses the same action and commit.

The `actions-lock` pre-push step runs `gh-actions-lock --verify-local` offline across the whole tree. If it
reports a missing pin, run the commands above and commit the refreshed lockfile. The `Verify actions.lock` job
also checks upstream provenance on pull requests, merge groups and pushes to `main`.

The `actions` group uses mise's `github-actions` provider. Arbitre selects the new commits, then mise runs
`gh-actions-lock` on the selected changes and checks the result with `--verify-local` before writing the
workflows and lockfile back. A dry run skips the relock. The upgrade workflow gives these tools the job's read-only token
because mise removes the App's publishing credentials from provider processes.

The [extension's limits](https://github.com/github/gh-actions-lock#limitations) matter when adding dependencies.
It follows transitive actions, but excludes cross-repository reusable workflow calls and container images.
For a local `./` action that calls remote actions, review the change to `$/` with `--migrate-local-actions`.

## Workflow

The workflow was generated with `mise generate github-action --upgrade-pr` and changed only where its header says.

- **Cadence.** The workflow requests an hourly run (cron `7 * * * *`, owner ruling 2026-12-19,
  "i want the dependency update to run hourly (make configurable)"). The repository variable
  `MISE_UPGRADE_EVERY_HOURS` (default `1`) controls how often it runs. The
  [pc timer](../mise-services.md#hourly-github-workflows) sends `hourly-mise-upgrade` when a run is due.
  That event follows the schedule's cadence, rebase boxes, groups and auto-merge policy. Only manual dispatch
  bypasses the cadence and takes inputs. The
  `gate` job runs the groups only in UTC hours that are a multiple of it. `codex-marketplaces` runs with every scheduled
  run on the 1st of the month (UTC). "scheduled" in the table above means every run the gate lets
  through. All runs share one concurrency queue, so only one run at a time moves branches and decides auto-merge;
  a pending run is replaced by a newer one (a replaced owner dispatch needs dispatching again).
  GitHub [can delay or drop scheduled runs](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule).
  A missing run in the Actions history is distinct from a run whose Cadence job skipped the upgrade.
- **Python provider.** The install step links the locked `mise which uv` executable into the temporary directory
  already on `GITHUB_PATH` for the actions provider. A mise-managed install directory ahead of shims is
  removed when mise builds the provider's PATH. With the global config disabled for the tools group,
  the remaining shim has no selected uv version. A dry run only prints the command. To test resolution,
  run `mise deps upgrade uv-lock` in a disposable checkout with the workflow's environment.
- **Rebase boxes.** Every pull request mise opens has a rebase box: at the end of its description, or in a comment
  by the App since mise 2026.12.16. The workflow reads both. Each scheduled run first redoes, one
  `mise upgrade --pr --pr-rebase <number>` each, every open pull request of this App whose box is ticked, then
  runs the groups (owner ruling 2026-12-19, "Hourly run honors ticked boxes"). The owner can also dispatch the
  workflow with `rebase: <number>`. There is no `pull_request` trigger, so editing a pull request never starts a
  run with the App token (doctor `mise-upgrade-no-pr-trigger`).
- **Identity.** It authenticates as a keyless GitHub App (`actions/create-github-app-token` with `client-id` and
  the job's OIDC token), so the pull requests it opens start CI. The App is `ray-manaloto-mise-upgrade`, installed
  on this repository only; its client ID is the repository variable `MISE_UPGRADE_APP_CLIENT_ID`. Its
  workload-federation policy `mise-upgrade-main` trusts only this workflow file on `main`, for schedule and
  `workflow_dispatch` runs, in the `mise-upgrade` environment (deployment branches: `main`). The timer needs
  separate trust for `repository_dispatch` with the same constraints and the agents App actor. The token requests contents,
  pull requests and Workflows write: the `actions`, `docker` and `mise` groups edit `.github/workflows/*`. A
  permission the installation lacks fails token creation (HTTP 422), and with it every group.
- **mise version.** The mise-action step sets `version` (moved by the `mise` group) and `min_version` (the
  repository floor, doctor `mise-version-parity`): an older mise has no `--group` or `--pr-rebase` and ignores
  `[upgrade_prs]`.
- **Credentials (open, owner decision, #1062).** Tool install code (npm install scripts, a pypi sdist build) runs in
  the upgrade step, where `GITHUB_TOKEN` and `GH_TOKEN` hold the App token mise needs to push; `MISE_NO_HOOKS`
  stops config-level hooks only. Every run step re-runs itself through `env -u` without the OIDC request pair,
  which keeps it out of the step's processes, `/proc/<pid>/environ` included, but the runner process above the
  step still holds it. Only a job without `id-token: write` keeps tool installs from minting a fresh App token.
- **No global config.** The `tools` group runs with `MISE_CONFIG_DIR` pointed at an empty directory: a config that
  is both global and the group's project config gives the group no tools. `MISE_ENV=pc,container` makes it install
  and lock every environment's tools.
- **Auto-merge.** On every run each open pull request of this App from this repository is decided again: armed
  with `gh pr merge --auto --merge --match-head-commit <head>` when the policy allows it, disarmed when a newer
  push brought a major update. Under the `main` merge queue the queue's own merge method applies. The policy reads
  the major versions from both body tables (tools and provider dependencies) and from the `uv.lock` diff. A pull
  request whose tip is not mise's own commit (one parent, and the `Mise-Upgrade-Branch` and `Mise-Upgrade-Tree`
  trailer lines, as mise's own check) is never armed; the `apt` tip must be the App's signed digest commit on top
  of one. After an unsuccessful upgrade, only a previously
  recorded, unchanged head can be armed. The log gives the final decision after the head and ownership
  checks. An `arm` decision still requires the subsequent GitHub request to succeed.
- **Files that wait for a yes (D198).** A pull request is armed only when every path its exact head changes is in
  `VERSION_FILES` in `tasks/py/mise_upgrade_policy.py`: the mise configs, lockfiles and `locks/` sidecars, `uv.lock`,
  and the doctor's `package.json` and `bun.lock`. The `apt` group has its own list, `APT_FILES`, and every changed
  line must also be a pin, the snapshot or the mirror digest (D287). Any other path, an empty list and a list GitHub cannot return in
  full (300 files or more) hold it, and the log names the path. The list decides by path, not content: it relies on
  the tip being mise's own commit. mise may also write a tool's signer fields (`identity_prefix`, `issuer`) into the
  config, as it does for `packslip`; those merge with the version. A draft is never armed; mark it ready and the next
  run decides it again.
- **Pins in CI files (D411).** One case no longer waits for that yes: a pull request in which every changed line only
  moves the version, commit or digest of an action or tool that was already there, in the workflows and `actions.lock`.
  The mise image pin counts too, because the pull requests for mise itself change it: in `docker/ubuntu/Dockerfile`,
  `docker/apt-mirror/Dockerfile` and the pc runner's `gha-runner.Dockerfile`. `CI_PIN_LINES` in the same file lists the
  files and the line shapes. The diff decides, not the title or the branch. Any other line in these files (so the
  `docker` and `gha-runner` groups), any other file next to them, a new, removed or moved line, a `min_version` floor, a
  new file mode and a major version still wait. So does a commit or digest that changes without a newer version (a
  moved tag can bring other code), and so does an older version. A release named after its year, as mise's, has no major. The
  required checks build only `docker/ubuntu/Dockerfile` and run `ci.yml`: a bad pin in the other two Dockerfiles, or in
  a workflow that a pull request does not start (`mise-upgrade`, `apt-mirror`, `health`, `webclaw-browser-release`),
  shows only after the merge. `Verify actions.lock`, the job that checks each action commit against its repository, is
  not a required check: the merge does not wait for it, and a red one does not stop it.
- **The skills catalog (D441).** The tag of `ray-manaloto/skills/catalog` in `apm.yml` follows the same rule through
  `CI_PIN_LINES`: a pull request in which only this tag moves to a higher minor or patch release merges by itself. Its
  plugins were read before that release, by an AI or a person, in the skills repository. Any other line in `apm.yml`,
  another repository and a major version still wait.
- **Tool entries.** A `[tools.<name>]` table comes last in the file and so on `PATH`: before moving an entry between
  the inline and the table form, check that no other tool ships the same command.
- **Failures.** `mise-upgrade-report.yml` lists every open upgrade pull request whose checks failed, and a failed
  `mise-upgrade` run, in one tracking issue, `mise upgrade: failed checks`. It runs when CI finishes on a
  `mise/upgrade-*` branch and when `mise-upgrade` finishes, and says how many days each pull request has been open.
  It also lists the `apt` pull request when it conflicts with `main` or is still open after 2 days.
  The fix lands on `main`; the next run rebuilds the branch from it (`apt`: after its rebase box is ticked). A commit pushed to a `mise/upgrade-*` branch makes mise leave that branch alone until it merges,
  is deleted, or its rebase box is ticked.
- The herdr-mods read token is best effort. The App is not installed on `herdr-mods`, so `held-herdr-mods`
  reads the private repository unauthenticated, and fails, until that is decided; every other group still runs.
- **Rebase boxes.** Each run first resets its checkout to the latest `main` (mise refuses `--pr-rebase` on any
  other commit), then redoes every pull request of this App whose box is ticked.
- **Checks instead of `verify` tasks.** No group runs a mise `verify` task (owner ruling 2026-12-19). Each pull
  request is checked by CI, the hk steps and `mise doctor project`, including `image-mise-locks` (the image's
  LLVM and CUDA locks pass a locked install on their platforms) and `mise-install-locked` (every install site in
  `.github/` and `docker/` is locked).

## First run

1. Dry run: in a clean clone of the commit (not a working tree with changes), inside a pc container with mise
   2026.12.19, run the groups as the workflow does, with no push, no pull request and no token:

   ```sh
   MISE_CONFIG_DIR=<empty dir> MISE_ENV=pc,container MISE_NO_HOOKS=1 MISE_EXPERIMENTAL=1 \
     mise upgrade --pr --dry-run --json --group <group>
   ```

   It prints each group's branch, directory, tools and provider packages. It still runs the planners (`arbitre`,
   `uv`, the custom providers) and, for `llvm`, downloads the release artifacts.

2. Canary: after the App has Workflows write, the owner dispatches one group from the Actions tab. Pick one the
   dry run shows with a pending update, that edits a workflow file and is never auto-merged (`actions`: its major
   pull requests are held). Check the pull request it opens: author, body table, CI starts.

3. Then let the schedule run.

## Raising the mise floor

The `mise` group moves only binary pins. A floor (`min_version` in `mise.toml` and
`unix/home/.config/mise/config.toml`, the floor in `tasks/env/doctor`, every mise-action `min_version`) never moves
in that pull request, for two reasons:

- `mise upgrade --pr` reloads the checkout after a provider writes it, and refuses a floor above the running mise,
  so the group could never open its pull request.
- A host that still runs the old release refuses every mise command under a newer floor.

The machines (pc, the Mac, the VM) carry no binary pin: every one runs the root-owned `/usr/local/bin/mise`, and
`host:mise-install` (`unix/home/.config/mise/tasks/host/mise-install`, plain bash) installs or moves it forward to a
version, the floor by default, with jdx's `mise.run` for a first install and a signature-checked
`sudo -H mise self-update <version> --yes --no-plugins` otherwise; it never downgrades. `pc:up` and `vm:up` pipe it to
their machine with the floor. A new container starts with the image pin the `mise` group moves.

After that every machine moves its own mise forward (D407): `host:mise-update`, the last step of `maintenance:daily` on
pc, the Mac and the VM, passes mise's newest release (past the global `minimum_release_age`) to `host:mise-install`, on
the machine and then in each of its running `dotfiles-v2`/`proj-*` containers. So a machine is often ahead of the pins
and of the other machines; every check asks only for the floor or newer. mise's own `self_update.auto` stays off: it
needs a person's terminal and write access to the mise folder, and `/usr/local/bin` is root-only
(`mise-sanctioned-path`).

The lead raises a floor by hand in its own pull request, after the `mise` group's pull request has merged and every
machine runs the new release: run `bash ~/.config/mise/tasks/host/mise-install <version>` on the Mac and the same
script with that version on pc and the VM, then check that `mise run env:doctor --target all` shows every environment
on it (pc, the Mac, the VM, the pc gate guest). `mise-version-parity` fails until every floor site agrees.
