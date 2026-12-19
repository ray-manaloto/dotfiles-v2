# Dependency updates: `mise upgrade --pr`

Every dependency this repository pins is updated by `mise upgrade --pr` (mise 2026.12.14 or newer). The
`[upgrade_prs]` groups in the root `mise.toml` say what each pull request updates. The
`.github/workflows/mise-upgrade.yml` workflow runs the groups and opens or updates one pull request per group,
on branch `mise/upgrade-<group>`. `tasks/py/mise_upgrade_policy.py` decides when each group runs and whether its
pull request may merge itself. The `upgrade-prs-groups` doctor check fails when the two disagree.

Renovate and `deps:bulk` were removed when this replaced them (refs #1004). apt pins stay with
`.github/workflows/apt-bump.yml` and `mise run deps:apt-pin` ([apt-pins.md](apt-pins.md)).

## Groups

| Group | What it updates | Schedule | Auto-merge |
| --- | --- | --- | --- |
| `tools` | Every tool in `unix/home/.config/mise` (base config and the `pc` and `container` overlays, their locks and `locks/` sidecars), Tailscale included, raising exact pins (`bump`) | daily | yes, unless a tool's major version moves |
| `ollama` | `ollama` (pinned only in `config.pc.toml`) | daily | no: CI never installs it, so the pc proves it |
| `held-hk`, `held-agentsview`, `held-hk-config`, `held-herdr-mods` | hk; agentsview; the `hk.pkl` hk-config commit; `HERDR_MODS_PIN` in `config.macos.toml` (private repository, read with its own App token) | dispatch only | no |
| `mise` | the mise release and packslip at every pin site (`bootstrap-pins` provider) | daily | no: a new floor needs a live proof on every environment (#858) |
| `python` | `uv.lock` (`uv lock --upgrade`, mise's built-in `uv` provider) | daily | yes, unless a package's major version moves in `uv.lock` |
| `npm` | `tasks/doctor/.deps` | daily | yes; a major opens its own pull request (`breaking = "separate"`), never auto-merged |
| `actions` | GitHub Actions in `.github/workflows` (arbitre, `actions.lock`) | daily | yes; a major opens its own pull request, never auto-merged |
| `docker` | literal `FROM` images in Dockerfiles and workflows (`tests/` excluded) | daily | yes |
| `llvm` | `docker/ubuntu/llvm/mise.toml` and `mise.lock`: the LLVM release tarballs and source within the `"23"` request | daily | no: merge after the image build and `cpp:cert` |
| `llvm-major` | the same, raising the `"23"` request | dispatch only | no: the Dockerfile's `/usr/lib/llvm-<major>` paths move by hand |
| `gha-runner` | the pc runner image pins (`RUNNER_VERSION@digest`, `SCCACHE_VERSION`, `UV_VERSION`) | daily | yes; a major opens its own pull request |
| `images` | the scrutiny unit and the mac-agent compose image (tag and digest) | daily | yes; a major opens its own pull request |
| `codex-marketplaces` | the three commit-pinned Codex marketplaces in `reviewer-plugins.json` | monthly (1st) | no: every bump re-prompts Codex hook approval |

Preview what each group would open: `MISE_EXPERIMENTAL=1 mise upgrade --pr --dry-run --json`. Run a held group
by dispatching the workflow with `group` set to its name (a glob also works).

## Custom providers

`tasks/py/deps_upgrade_providers.py` holds the `[deps.<name>.upgrade]` providers for the pins no built-in provider
reads: `bootstrap-pins`, `gha-runner`, `images`, `codex-marketplaces`, `hk-config` and `herdr-mods`. Everything else is a mise
tool or a built-in provider (`uv`, `npm`, `github-actions`, `docker`).

- **Tailscale** is a mise `http:` tool in `config.container.toml` whose version list is the stable track's JSON
  index (`https://pkgs.tailscale.com/stable/?mode=json`, `.TarballsVersion`). The index names only a version
  whose tarballs are published, so the `tools` group never proposes a GitHub tag without Linux archives.
- **LLVM** is the mise tool `github:llvm/llvm-project` (aliases `llvm` and `llvm-src`) in
  `docker/ubuntu/llvm/mise.toml`. Its lock records each platform's URL, sha256 and GitHub attestation; the
  Dockerfile `llvm-tarball` stage runs `mise install --locked` from it and trims the install into
  `/usr/lib/llvm-23`. Relocking downloads each platform's tarball (about 1 GB each) for provenance.
- **Python**: `pyproject.toml` declares lower bounds (`>=`); `uv.lock` holds the exact versions
  ([python.md](python.md)).

## Locking

The global config sets no persistent locked mode (owner ruling 2026-12-19, matching jdx's repositories): `lockfile
= true` and the committed locks are the record, and every install in CI and images is read-only against them
with `--locked` or `MISE_LOCKED=1`. The `mise-install-locked` doctor check fails on a `mise install` in
`.github/`, `docker/` or any Dockerfile without one. A host `mise install` that does not match the lock rewrites
the linked `mise.lock`, which `mise-lock-fresh` and hk then report.

## Workflow

The workflow was generated with `mise generate github-action --upgrade-pr` and changed only where its header says.

- It authenticates as a keyless GitHub App (`actions/create-github-app-token` with `client-id` and the job's OIDC
  token), so the pull requests it opens start CI. Until the App exists the job's `TODO(mise-upgrade App)` blocks
  stand, and the workflow cannot open pull requests.
- The `tools` group runs with no global config (`MISE_CONFIG_DIR` pointed at an empty directory): a config that is
  both global and the group's project config gives the group no tools. `MISE_ENV=pc,container` makes it install
  and lock every environment's tools.
- Auto-merge is armed with `gh pr merge --auto --squash` for the pull requests the policy allows. Under the
  `main` merge queue the queue's own merge method applies.
- A pull request whose checks failed is listed in one tracking issue, `mise upgrade: failed checks`. The fix lands
  on `main`; the next run rebuilds the branch from it. A commit pushed to a `mise/upgrade-*` branch makes mise
  leave that branch alone until it merges or is deleted.
