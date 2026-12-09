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

## Lock-step sync

See the [lock-step sync procedure](shipping/lockstep-sync.md#lock-step-sync).

## Re-shipping a finished head

See [pr:reship](shipping/reship.md#re-shipping-a-finished-head).

## Stacked pull requests

See the [stacked pull request procedure](shipping/stacked-prs.md#stacked-pull-requests).

## GHA PR-workflow automation

See [GHA PR-workflow automation](gha-pr-automation.md) for the `mise-locked` composite action, the
reusable `pr-policy` workflow, the native-stack guard in `pr:finish`, and the owner actions still
outstanding (ruleset required-workflow pin, merge queue).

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
