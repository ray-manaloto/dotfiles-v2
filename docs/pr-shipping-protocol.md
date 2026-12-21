# PR shipping protocol (dotfiles-v2)

Status: v2, adopted 2026-11-25 after an adversarial (EGM) review of v1.
Applies to every agent-authored change in this public repository.

This page is the shipping guide hub. The procedures are organized by topic below.

## Decision

See [the shipping decision](shipping/review-and-receipts.md#decision).

## Roles

See [shipping roles](shipping/review-and-receipts.md#roles).

## Steps

See [worktree, gate, review, and receipt steps](shipping/review-and-receipts.md#steps) and [shipping, waiting, merging, and landing](shipping/pr-finish.md#pr-finish).

### Pre-merge doctor canary

Before a new merge or queue request into `dotfiles-v2` main, `pr:finish` runs
`mise run doctor:canary --pr <number> --sha <full-head-sha>`. A lead can run that task
earlier to publish a comparison. Each run reads the open PR from GitHub and requires
the same repository and expected head. Changes under `tasks/`, `mise/`, `unix/home/`,
`docker/` or `.github/` trigger the comparison. Root inputs include `mise.toml`,
`mise.lock`, `.miserc.toml`, `hk.pkl`, `.dockerignore`, `pyproject.toml`, `uv.lock`
and `.mode`. Both sides of a rename count. Unrelated changes skip the containers.

The task bootstraps main and the head separately in two disposable pc containers
from one installed image. In each guest, the local `main` branch points at the
revision under test. It runs `mise doctor project --json` in each checkout and
comments on the PR with both SHAs. **PASS** means no new failing rows. A new failure
or a change between fail and error blocks the merge. A blocked dependent leaves
the verdict to its prerequisite. A hold, failed setup, unreadable
report, unconfirmed cleanup, moved revision or failed comment also stops the merge.
Fix the cause and rerun. The merge step never accepts a previous comment as proof.

This covers a fresh guest on the existing image. CI covers image builds and
[lock-step sync](shipping/lockstep-sync.md) checks deployed environments after merge.
The task leaves long-lived guests and their volumes alone.

## Finishing a PR shipped from a guest

See [pr:finish --guest](shipping/pr-finish.md#finishing-a-pr-shipped-from-a-guest).

## Lock-step sync

See the [lock-step sync procedure](shipping/lockstep-sync.md#lock-step-sync).

## One batched fix round per push

See [the batched fix round](shipping/review-and-receipts.md#one-batched-fix-round-per-push).

## Re-shipping a finished head

See [pr:reship](shipping/reship.md#re-shipping-a-finished-head).

## Stacked pull requests

See the [stacked pull request procedure](shipping/stacked-prs.md#stacked-pull-requests).

## Shared gate slots

See [shared gate slots](shipping/gate-slots.md#shared-gate-slots).

### Measured on the Mac host (2026-12-01)

See [measurements](shipping/gate-slots.md#measured-on-the-mac-host-2026-12-01).

## Enforcement

See [shipping enforcement](shipping/review-and-receipts.md#enforcement).

## Preconditions kept by guards

See [preconditions kept by guards](shipping/review-and-receipts.md#preconditions-kept-by-guards).

## Known limits

See [shipping limits](shipping/pr-finish.md#known-limits) and [lock-step sync limits](shipping/lockstep-sync.md#known-limits-follow-up).
