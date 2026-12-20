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

## Pre-push review

See [pre-push review](shipping/review-and-receipts.md#pre-push-review). `pr:ship` runs Codex and Claude `/code-review` (with the
repo-root `REVIEW.md`) before every push. A Codex P0/P1 blocks. The Claude pass is advisory (D160): it never blocks. The READY
report lists every Claude finding and every Codex P2/P3.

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
