# Relock workflow for Renovate branches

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
  Renovate rebases it. The one exception is the calendar `version:` value of the `jdx/mise-action`
  step: both copies are compared with only that value masked, so a mise bump still relocks (a
  non-calendar value, another action or any other edit still blocks); the `renovate[bot]` actor id is what authenticates the push). The App
  key is reachable only through the default branch's publish workflow and the environment's
  branch rule.
- A backend that emits a lock sidecar other than the four sidecar names listed in the publish-workflow bullet makes the publish step fail
  until the allowlist in `renovate-relock-publish.yml` learns it.
- Remove both workflows, the environment and the `gitIgnoredAuthors` entry once
  renovatebot/renovate#47884 ships.
