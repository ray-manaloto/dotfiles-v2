# GHA PR-workflow automation

Status: slice 1 implemented (2026-12-08, PLAN_ID `2026-12-08-gha-pr-automation`). This page records
which GitHub events drive which automation, what exists now, and what still needs an owner action.
Research base: the 2026-12-08 event-stream brief (event catalog, live ruleset read, `[U]` unknowns).

## Architecture: event → workflow → effect

| Event | Workflow / action | Effect |
| --- | --- | --- |
| `pull_request` (`opened`, `synchronize`, `ready_for_review`, `reopened`, `edited`) | `pr-policy.yml` (`branch-and-plan`, `receipts`, `bots-settled` jobs) | PR-invariant checks on the PR head tree (data only; read-only token) |
| `merge_group` (`checks_requested`) | `pr-policy.yml`, `ci.yml` | Same checks on the queue SHA; the branch-convention check is skipped for queue builds |
| `workflow_call` | `pr-policy.yml` reusable unit (`advisory`, `head_sha`, `pr_number` inputs) | Callable from any future caller; pinning is an owner ruleset action (below) |
| (none — build-time helper) | `.github/actions/mise-locked` composite action | Pinned mise + retry-wrapped `mise install --locked` |
| `pull_request closed` / `workflow_run`, bot review and comment events | Designed, not built (bot-sweep aggregator, below) | Digest + `bots-settled` status; post-merge learn/land requesting |

Delivery facts that shape every row (verified in the brief, restated because they bite):

- `workflow_run` is the only reliable GHA-native reaction to GHA checks. `check_run`/`check_suite`
  triggers are suppressed when the suite was created by GitHub Actions; `pull_request_review_thread`
  and `workflow_job` are webhook-only; `gh event listen` is preview (no replay, duplicates, 24 h).
- A `GITHUB_TOKEN` push starts no workflows (except `workflow_dispatch`/`repository_dispatch`).
- Merge-queue merges ignore `--match-head-commit`/`--author-email`; `gh pr merge` enables auto-merge
  while checks are pending. Queue adoption is therefore an owner decision, not a workflow change.
- Native GitHub stacked PRs merge atomically bottom-up and `gh pr merge` does not work on them.

## Implemented in slice 1

### `mise-locked` composite action (`.github/actions/mise-locked/action.yml`)

Inputs: `working-directory` (optional, default `.`). Steps: `jdx/mise-action` at the repo pin
(`7e2b3c3…`, mise `2026.12.2`, `install: false`, `cache: false` — byte-identical to the inline
steps it replaced), then the unchanged `mise trust --all` + retry-wrapped
`MISE_YES=1 … install --locked` with `MISE_GITHUB_TOKEN` scoped to that step. Checkout stays
per-job. Enabling the mise-action cache (keyed by lock hash) is a separate decision: the repo
bans `actions/cache` in `ci.yml` (doctor `image-build-cache`), so it needs its own review.

Converted (byte-identical setups only): `health.yml` weekly audit and the `ci.yml`
bootstrap-convergence job. Deliberately not converted, because their installs are subsets or carry
extra steps and converting would change semantics: `pc-hub-qualify.yml` (Python only), the CI
leak-scan job (betterleaks only), `ci.yml` lint-and-test and the `apt-*` captures (extra
`mise deps`), `renovate-relock.yml` (relock, not install), `openai-pr-autofix.yml` (trusted-tree
layout). The composite pin is covered by the `mise-version-parity` doctor glob
(`.github/actions/**/action.yml`) and the renovate mise-action manager, so it cannot drift stale.

### `pr-policy` reusable workflow (`.github/workflows/pr-policy.yml`)

Triggers: `workflow_call`, `pull_request`, `merge_group`. Permissions are per-job
`contents: read` (+ `pull-requests: read`); no job creates check runs, so there is no
`checks: write`. Kill switch: the `advisory` input or the `PR_POLICY_ADVISORY` repository
variable downgrades every failure to a warning.

| Job | Enforces | Notes |
| --- | --- | --- |
| `branch-and-plan` | Head is `wt/*`; base is `main` or `wt/*` (skipped on `merge_group`) | PLAN_ID: read from `mise.local.toml` in the head tree when present (present-but-unpinned fails); absent pin is a warning — see limitation below |
| `receipts` | Runs `python3 -I -B tasks/py/pr_ship_receipts.py --repo .` (default check mode) | Receipts live in the local git common dir, so in CI this is near-vacuous today; the hk pre-push `review-receipts` step stays the blocking authority |
| `bots-settled` | Nothing (non-blocking) | Job-summary digest of bot comments with no non-bot reply, mirroring `pr:finish`; the aggregator design below replaces it |

Limitation driving the warnings: `mise.local.toml` matches the `*.local.*` git-ignore and Stage 1/2
receipts live outside the tree, so the PLAN_ID pin and receipts cannot be read from a PR head tree
today. Making them blocking needs a transport (upload the pin/receipt digest from `pr:ship`, an
artifact/attestation, or an App-posted check) — deferred item 6/7 of the brief, not built here.

### Native-stack guard in `pr:finish`

`tasks/py/pr_finish.py` refuses an open PR only on positive native-stack evidence, for every
base, before merging, and re-reads immediately before the merge for every base. Source, verified
live on PR #694: the REST pulls payload has **no** `stack` key at all (an earlier
`jq`-based probe misread a missing key as null and briefly shipped a fail-closed-on-absent guard —
the CodeRabbit Major on #694); `GET /pulls/N/stacks` is 404; `GET /repos/…/stacks` lists stacks
(`[]` here); per-PR membership is GraphQL `pullRequest.stack` (null standalone, object for a
member; a body-level GraphQL `errors` array counts as unknown, never standalone). Evidence is
tri-state: a non-null GraphQL `stack` (or a non-null REST `stack`, should GitHub expose one)
refuses; explicit null proceeds; unknown (query failed/absent/errors) proceeds early with a
`[U]` note but fails closed at the late pre-merge re-read unless the stacks list proves absence
(empty). A MERGED
PR skips the guard so a resumed learn/land run can finish. Local `wt/*` stacks are ordinary
parent-targeting PRs with no GraphQL stack and are unaffected; see
[stacked PRs](shipping/stacked-prs.md#stacked-pull-requests).

## Requires owner action (not built here)

1. **Ruleset required-workflow pin.** Add a `workflows` rule for `.github/workflows/pr-policy.yml`
   pinned to `ref`/`sha` on `main` (otherwise a PR can weaken the workflow it must pass), and
   decide whether the three job names also become required status checks. Availability of the
   `workflows` rule on this plan is `[U]` — verify in the ruleset UI/API first. Until then
   `pr-policy` checks are visible but not merge-blocking.
2. **Merge queue.** Enabling the `merge_queue` ruleset rule replaces the lead's manual merge
   timing, but queue merges ignore `--match-head-commit` and `--author-email`, so the saved
   owner-identity merge commit must be relaxed or kept outside the queue. If adopted, `pr:finish`
   must enqueue via GraphQL `enqueuePullRequest` — never `gh pr merge`, which silently enables
   auto-merge while checks are pending. Receipts bound to the PR head SHA also need a defined
   mapping to the `merge_group` queue SHA.
3. **GitHub App (only if a real check gate is wanted).** A `ship-ready`/`receipts-valid` check run
   pinned by `integration_id` needs an App identity; a job-status check cannot be spoof-pinned the
   same way. `GITHUB_TOKEN` check runs are accepted as required checks only with the right
   `integration_id` — `[U]`, verify before building on it.
4. **Kill switch.** Set the repository variable `PR_POLICY_ADVISORY=true` to downgrade all
   `pr-policy` failures to warnings without a merge.

## Designed, not built: bot-sweep aggregator

Trigger set: `workflow_run` completed for each review workflow (the reliable GHA-native signal),
plus `pull_request_review_comment`, `issue_comment`, and `pull_request_review` handlers. Effect:
collect bot findings once (comment surfaces + bot check conclusions via the checks API), post one
digest comment idempotently (keyed on workflow run id + head SHA in a concurrency group), and
report a single `bots-settled` status so `pr:finish --ack-comments` bookkeeping shrinks to the
digest. Triage judgment stays with an agent; the aggregator only gathers and deduplicates. A
nightly `schedule` reconciliation sweep covers missed webhook/API gaps (no auto-redelivery,
`gh event listen` has no replay). The slice-1 `bots-settled` job is the placeholder: correct
digest content, no posting, no status.

## Rollout order

1. Merge slice 1; `pr-policy` runs visibly but is not required. Watch the first CI runs for false
   positives (branch/base). Before promoting `receipts` to blocking, run the base-pinned script
   instead of the head-tree copy it executes today (a PR could weaken its own gate).
2. Owner pins the required workflow (and optionally required checks) in the `main` ruleset.
3. Decide merge queue vs owner-identity merge commit; only then touch `pr:finish` enqueueing.
4. Build a receipt/PLAN_ID transport from `pr:ship`; then promote the `receipts` and PLAN_ID
   checks from warning to blocking.
5. Build the bot-sweep aggregator and the post-merge learn/land dispatcher
   (`pull_request closed` merged → local listener runs `pr:land` + lockstep sync; host-local steps
   stay host-local — events can only request them).
