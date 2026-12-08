# Cross-repo release notifications

When one of the five `ray-manaloto` source repos releases, dotfiles-v2 should
learn about it immediately instead of on the next manual check.
`.github/workflows/cross-repo-release.yml` is the receiver: each source sends a
`repository_dispatch` event (`<source>-released`) after its release step, and
the receiver validates the payload, runs the sanctioned `deps:bulk` dry-run
discovery, and publishes a job summary (current pin + next action) plus the
plan artifact. Renovate remains the bumper and merger; nothing here edits a
pin or merges unattended.

## How it works

```text
hk-config        push main -> semantic-release -> tag vX.Y.Z ─┐
renovate-config  push main -> semantic-release -> tag vX.Y.Z ─┤
shipkit          push tag v* -> gh release create ────────────┤
toolchains       workflow_dispatch publish.yml -> release ────┤
skills           sync squash-merge -> push on main ───────────┘
                              │ mint a token scoped to dotfiles-v2 only
                              ▼
        POST /repos/ray-manaloto/dotfiles-v2/dispatches
        event_type=<source>-released
        client_payload={source, version, tag?}
                              ▼
        cross-repo-release.yml (loads from the default branch)
        validate binding + format -> deps:bulk --dry-run -> artifact + summary
                              ▼
        owner applies the bump in a worktree, or ticks the Renovate dashboard
```

Payload contract (`client_payload`, at most 10 top-level keys per the API):

| Key | Value |
|-----|-------|
| `source` | `ray-manaloto/<repo>`; must match `event_type` (receiver enforces) |
| `version` | `vX.Y.Z` for hk-config/shipkit/renovate-config; bare `X.Y.Z` for toolchains; 40-hex main SHA for skills |
| `tag` | Release tag (`vX.Y.Z`, or `<tool>-vX.Y.Z` for toolchains); optional for toolchains, must equal `version` for the `vX.Y.Z` repos |

## Per-source release state (2026-12-08)

| Repo | Release today | Latest | Hook point |
|------|---------------|--------|------------|
| hk-config | `release.yml` on push to `main`: one `semantic-release` step (`.releaserc.json`), `GITHUB_TOKEN` with `contents: write` | v2.0.0 | After the Release step; must detect whether a release happened (see snippet) |
| renovate-config | Identical semantic-release setup | v1.2.1 | Same as hk-config |
| shipkit | `release.yml` on push of `v*` tags: build matrix, attest, `gh release create` | v0.1.6 | Step after "Publish release" in job `release` |
| skills | No releases or tags. `sync.yml` (cron + dispatch) mirrors upstream skills and squash-merges md/license changes via its own App | none | None today; needs the small notify workflow below |
| toolchains | `publish.yml` manual dispatch: signs locally built archives, publishes the draft with `--latest=false` | `clang-p2996-v21.20261103.0` | Step after publish in job `publish` |

How dotfiles-v2 consumes each source, and who bumps the pin today:

| Source | Pin site | Bumped today by |
|--------|----------|-----------------|
| hk-config | `hk.pkl`: header version + two raw URLs at one commit SHA | Renovate git-refs manager; dashboard approval, never automerge (local rule in `.github/renovate.json5`) |
| renovate-config | `.github/renovate.json5` preset tag `github>ray-manaloto/renovate-config#v1.2.1` | Renovate; preset policy requires dashboard approval, never automerges |
| shipkit | `unix/home/.config/mise/config.toml` `github:ray-manaloto/shipkit` version | Renovate mise manager (non-major automerge group) |
| toolchains | `packslip:github.com/ray-manaloto/toolchains/clang-p2996` version in `config.toml` and `config.container.toml` | Renovate / `deps:bulk` |
| skills | Unpinned marketplace ref `ray-manaloto/skills` (`assets/reviewer-plugins.json`, `assets/codex/marketplaces.json`) | Nothing to bump; the host refreshes on its next sync |

## What the receiver does

`.github/workflows/cross-repo-release.yml` triggers on the five
`repository_dispatch` types plus a manual `workflow_dispatch` twin (source
choice + version) for smoke tests before any sender exists.

1. **Validate.** Bind `event_type` to exactly one `source` and regex-check
   `version`/`tag` per source (see the contract table). A mismatch fails the
   run before any other step. Payload values reach later steps only as
   validated step outputs passed through `env:` — never interpolated into a
   `run:` script — and the receiver executes no payload code.
2. **Plan.** For every source except skills, install the locked tools and run
   `mise run deps:bulk --dry-run`, uploading the log and the
   `.planning/deps-bulk/` summary as a run artifact (the plan step carries a
   read-only `GH_TOKEN`/`MISE_GITHUB_TOKEN`: `deps:bulk` discovery shells out
   to `gh api`). A discovery failure is logged as an error with the log tail
   and recorded in the summary, not fatal: the notification itself must not be
   lost because an unrelated registry is down.
3. **Summarize.** The job summary names the released version, the currently
   pinned value (hk.pkl SHA/header, preset tag, shipkit/toolchains versions),
   and the next action for that source. For hk-config it also resolves the
   tag to its commit SHA with the job's authenticated token (a real
   installation token can read public repos outside its installation) —
   the value to pin in `hk.pkl`.

The receiver has no write permission anywhere (`permissions: {}` at the top;
`contents: read`, `pull-requests: read` and `issues: read` on the one job —
the latter two because `deps:bulk` discovery runs `gh pr list` and
`gh issue view`). Applying a bump stays a reviewed worktree
change through `deps:bulk --apply` or the normal shipping protocol, and the
Renovate dashboard gates for hk-config/renovate-config are unchanged.

## Auth model

Receiving needs no secret: a `repository_dispatch` workflow loads from the
default branch of this repo. Sending needs a token that is valid **in
dotfiles-v2**, presented from the source repo's workflow. What exists today:

| Credential | Scope | Can it dispatch to dotfiles-v2? |
|------------|-------|----------------------------------|
| `ray-manaloto-admin` App (D94) | dotfiles-v2 (and shipkit if needed); workflow/actions/secret/env administration | Not today: admin scope, not evidenced installed on the five sources, and far broader than a notifier needs |
| apt-bump App | dotfiles-v2 `apt-bump` environment only | No: installed/scoped for this repo's bump PRs |
| renovate-relock App | dotfiles-v2 `renovate-relock` environment only | No: same |
| skills sync App (`SYNC_APP_*`) | `ray-manaloto/skills` only (`repositories:` in `sync.yml`) | No: its token acts in skills only |
| Per-repo `GITHUB_TOKEN` | The workflow's own repo | No: the dispatch endpoint requires auth in the target repo (classic PATs need the `repo` scope per the GitHub REST docs) |

So the receiver is inert until the owner creates the sender credential.
Two owner options, in preference order:

### Preferred: one narrow GitHub App installed only on dotfiles-v2

Installation tokens only reach repositories granted to the installation, and
the mint step requests a token scoped to `dotfiles-v2`
(`repositories: dotfiles-v2`), so the App needs an installation on
**dotfiles-v2 only** — the dispatch target. A sender repo needs no
installation: its workflow authenticates as the App with the private key
(JWT) and mints the dotfiles-v2-scoped token. Installing the App on the five
sources too would only widen what a leaked key can mint.

1. Create (or extend) a narrow App, e.g. `ray-manaloto-release`:
   repository permissions `Contents: read and write` (the dispatch endpoint
   requires push-equivalent auth in the target repo; verify with the manual
   test in the rollout below before wiring senders), no other permissions.
   Install it on `dotfiles-v2` only. These are web steps in the owner's
   browser (consent/2FA are handed off, per D94 practice).
2. In each source repo, set variable `DOTFILES_DISPATCH_APP_CLIENT_ID` (the
   App's client ID) and secret `DOTFILES_DISPATCH_APP_PRIVATE_KEY` (the App's
   private key). Sender workflows then mint a per-run token scoped to
   `dotfiles-v2` with `actions/create-github-app-token` (see snippets).
   Keep the key in Doppler through the `secret` mise tasks as the master
   copy, as with the other App keys.

### Fallback: fine-grained PAT secret per source repo

Create one fine-grained personal access token with access to **dotfiles-v2
only** and the `Contents: read and write` repository permission (classic
PATs need the `repo` scope). Store it in each source repo as secret
`DOTFILES_DISPATCH_TOKEN` and use it directly as `GH_TOKEN` in the snippets
below (skip the mint step). Simpler to set up today; weaker: a standing
credential in five repos, manual rotation, and a user token rather than an
App identity. Record the token name in Doppler via `secret:set` as the
master copy.

## Sending: per-source snippets

Add these steps to each source repo's release workflow in a small PR there.
The mint step is identical everywhere (App variant); with the PAT fallback,
delete the mint step and set `GH_TOKEN: ${{ secrets.DOTFILES_DISPATCH_TOKEN }}`
in the notify step.

Common mint step:

```yaml
      - name: Mint a dotfiles-v2 dispatch token
        id: dispatch-app
        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc # v3.4.0
        with:
          client-id: ${{ vars.DOTFILES_DISPATCH_APP_CLIENT_ID }}
          private-key: ${{ secrets.DOTFILES_DISPATCH_APP_PRIVATE_KEY }}
          repositories: dotfiles-v2
          permission-contents: write
```

### shipkit — after "Publish release" in job `release`

```yaml
      - name: Mint a dotfiles-v2 dispatch token
        id: dispatch-app
        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc # v3.4.0
        with:
          client-id: ${{ vars.DOTFILES_DISPATCH_APP_CLIENT_ID }}
          private-key: ${{ secrets.DOTFILES_DISPATCH_APP_PRIVATE_KEY }}
          repositories: dotfiles-v2
          permission-contents: write

      - name: Notify dotfiles-v2 of the release
        if: success()
        env:
          GH_TOKEN: ${{ steps.dispatch-app.outputs.token }}
          VERSION: ${{ github.ref_name }}
        run: |
          gh api --method POST repos/ray-manaloto/dotfiles-v2/dispatches \
            -f event_type=shipkit-released \
            -f "client_payload[source]=ray-manaloto/shipkit" \
            -f "client_payload[version]=${VERSION}" \
            -f "client_payload[tag]=${VERSION}"
```

### toolchains — after publish in job `publish`

```yaml
      - name: Mint a dotfiles-v2 dispatch token
        id: dispatch-app
        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc # v3.4.0
        with:
          client-id: ${{ vars.DOTFILES_DISPATCH_APP_CLIENT_ID }}
          private-key: ${{ secrets.DOTFILES_DISPATCH_APP_PRIVATE_KEY }}
          repositories: dotfiles-v2
          permission-contents: write

      - name: Notify dotfiles-v2 of the release
        if: success()
        env:
          GH_TOKEN: ${{ steps.dispatch-app.outputs.token }}
          VERSION: ${{ inputs.version }}
          TAG: ${{ inputs.tag }}
        run: |
          gh api --method POST repos/ray-manaloto/dotfiles-v2/dispatches \
            -f event_type=toolchains-released \
            -f "client_payload[source]=ray-manaloto/toolchains" \
            -f "client_payload[version]=${VERSION}" \
            -f "client_payload[tag]=${TAG}"
```

### hk-config and renovate-config — after the semantic-release step

`semantic-release` produces no step outputs in these workflows and no-ops
when a push has no releasable commits, so the snippet first checks whether
the latest release tag points at this run's commit. Shown for hk-config;
for renovate-config change the event type, source, and repo names.

```yaml
      - name: Check for a new release
        id: release-check
        env:
          GH_TOKEN: ${{ github.token }}
        run: |
          set -euo pipefail
          tag="$(gh api "repos/${GITHUB_REPOSITORY}/releases/latest" --jq '.tag_name' || true)"
          if [[ -z "${tag}" ]]; then
            echo "No release yet in this repo; nothing to notify."
            echo "notify=false" >> "${GITHUB_OUTPUT}"
            exit 0
          fi
          head_sha="$(gh api "repos/${GITHUB_REPOSITORY}/commits/${tag}" --jq '.sha')"
          if [[ "${head_sha}" == "${GITHUB_SHA}" ]]; then
            echo "tag=${tag}" >> "${GITHUB_OUTPUT}"
            echo "notify=true" >> "${GITHUB_OUTPUT}"
          else
            echo "No new release for ${GITHUB_SHA}; nothing to notify."
            echo "notify=false" >> "${GITHUB_OUTPUT}"
          fi

      - name: Mint a dotfiles-v2 dispatch token
        id: dispatch-app
        if: ${{ success() && steps.release-check.outputs.notify == 'true' }}
        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc # v3.4.0
        with:
          client-id: ${{ vars.DOTFILES_DISPATCH_APP_CLIENT_ID }}
          private-key: ${{ secrets.DOTFILES_DISPATCH_APP_PRIVATE_KEY }}
          repositories: dotfiles-v2
          permission-contents: write

      - name: Notify dotfiles-v2 of the release
        if: ${{ success() && steps.release-check.outputs.notify == 'true' }}
        env:
          GH_TOKEN: ${{ steps.dispatch-app.outputs.token }}
          TAG: ${{ steps.release-check.outputs.tag }}
        run: |
          gh api --method POST repos/ray-manaloto/dotfiles-v2/dispatches \
            -f event_type=hk-config-released \
            -f "client_payload[source]=ray-manaloto/hk-config" \
            -f "client_payload[version]=${TAG}" \
            -f "client_payload[tag]=${TAG}"
```

### skills — new notify workflow (no release hook exists today)

`skills` has no release workflow to extend: `sync.yml` merges to `main` by
squash, so a push-to-main workflow is the hook. Every push to `main` fires
it (sync merges and manual pushes alike); the receiver treats skills as
summary-only, so the extra runs are harmless. Add this file as
`.github/workflows/notify-dotfiles-v2.yml` in `ray-manaloto/skills`:

```yaml
name: Notify dotfiles-v2

on:
  push:
    branches:
      - main

permissions: {}

defaults:
  run:
    shell: bash

jobs:
  notify:
    name: Notify dotfiles-v2 of the new main SHA
    runs-on: ubuntu-26.04
    timeout-minutes: 5
    permissions: {}
    steps:
      - name: Mint a dotfiles-v2 dispatch token
        id: dispatch-app
        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc # v3.4.0
        with:
          client-id: ${{ vars.DOTFILES_DISPATCH_APP_CLIENT_ID }}
          private-key: ${{ secrets.DOTFILES_DISPATCH_APP_PRIVATE_KEY }}
          repositories: dotfiles-v2
          permission-contents: write

      - name: Notify dotfiles-v2 of the new main SHA
        if: success()
        env:
          GH_TOKEN: ${{ steps.dispatch-app.outputs.token }}
          VERSION: ${{ github.sha }}
        run: |
          gh api --method POST repos/ray-manaloto/dotfiles-v2/dispatches \
            -f event_type=skills-released \
            -f "client_payload[source]=ray-manaloto/skills" \
            -f "client_payload[version]=${VERSION}"
```

## Rollout order

1. **Merge the receiver** (this repo). It is inert: no sender exists yet.
   Smoke-test it with the manual `workflow_dispatch` twin (Actions tab →
   `cross-repo-release` → Run workflow) for each source.
2. **Owner creates the sender credential** (App preferred, PAT fallback) and
   sets the variable/secret in each source repo. Verify it with one manual
   dispatch from the owner's terminal (see Test plan) — a 403 here names the
   missing permission before any sender PR depends on it.
3. **Sender PRs**, cleanest hooks first: shipkit, toolchains, then
   hk-config and renovate-config (semantic-release guard), then skills
   (new workflow file).
4. **Verify per repo**: the next real release in each source produces a
   receiver run whose summary shows the new version against the old pin.

## Test plan

After the receiver merges (owner terminal, owner token; never in a repo file):

```sh
# Manual twin smoke test (no sender credential needed):
# Actions tab -> cross-repo-release -> Run workflow, source + a plausible next version.
# Negative case: version "v1.2" or "x; rm -rf" must fail the validate step.

# Real dispatch simulation with the new sender credential:
gh api --method POST repos/ray-manaloto/dotfiles-v2/dispatches \
  -f event_type=shipkit-released \
  -f "client_payload[source]=ray-manaloto/shipkit" \
  -f "client_payload[version]=v0.1.6" \
  -f "client_payload[tag]=v0.1.6"
# Expect: a cross-repo-release run, summary shows current pin 0.1.6, artifact uploaded.

# Binding negative case: same event with source=ray-manaloto/hk-config must be rejected.
```

Then confirm each sender PR by watching the first real release per repo
produce a receiver run with no manual step.

## Risks and limits

- **Duplicate signal with Renovate.** The overnight Renovate run will usually
  open its PR for the same bump. The receiver never edits pins, so the worst
  case is a redundant notification; dashboard gates are unchanged.
- **Discovery cost.** Each non-skills notification runs a full `deps:bulk`
  dry-run (bounded by the 30-minute job timeout). Releases are infrequent;
  the plan artifact doubles as the apply input.
- **Sender credential is a dotfiles-v2 writer — treat it that way.** The
  dispatch endpoint needs push-equivalent auth in the target repo and GitHub
  offers no dispatch-only permission (known grants: `Contents: write` for
  Apps/fine-grained PATs, `repo` scope for classic PATs), so whoever holds
  the App key or PAT can write to dotfiles-v2 directly (direct pushes to
  `main` still face the active `main: required CI` ruleset's required
  checks, but writes to other branches and pull requests do not) — the
  receiver's read-only permissions do not bound
  the sender token. Least privilege within that constraint: install the App
  on dotfiles-v2 only, mint per-run tokens scoped `repositories: dotfiles-v2`
  (preferred over a standing PAT), keep the master key in Doppler, and
  rotate on suspicion. At setup, verify whether a narrower fine-grained
  grant (e.g. metadata read) is accepted by the endpoint; if it is, prefer
  it over `Contents: write`.
- **skills noise.** The skills notify workflow fires on every push to
  `main` in that repo, not only sync merges. Acceptable while the receiver
  is summary-only for skills; add a `paths:` filter there if it grows.
- **No on-demand Renovate.** Mend-hosted Renovate cannot be triggered from
  this repo, which is why the receiver accelerates discovery instead of
  dispatching Renovate. Revisit if a self-hosted Renovate workflow ever
  replaces the Mend app.
