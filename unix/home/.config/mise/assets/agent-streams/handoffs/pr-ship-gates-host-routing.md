# Handoff: pr:ship-gates host routing (Mac|pc) with a receipt valid for the shipped SHA (shepherd, 2026-12-06)

unblocks: none

## Why

On 2026-12-06 the shepherd needed to route work by available hardware, runners and parallelism. At the time the shipping gates ran on the caller under `gate:slot`. With the Mac saturated (73% sys), two READY-grade PRs (#595 and receipt-input-hash) could not ship while pc had capacity. Since #821, `pr:ship-gates` runs the heavy checks on pc by default.

## Scope

- A host option for the full-suite gates (Mac|pc), default Mac, chosen by the scheduler from `gate:slot --status` plus pc load.
- The receipt must name host, exact HEAD SHA and gate set, and be verifiable by pr:ship's existing receipt check (no weakening: same checks, different host; fail closed if the pc run's SHA differs from the shipped SHA).
- Ties in with the 40-min full-suite backlog item and the pytest-vs-checks migration (profile on pc first).

## Constraints

Touches the launcher, pr_finish.py and possibly hk.pkl: serialise AFTER overlapping `pr_finish.py` / launcher streams (such as `ready-means-finishable` or `held-reship-visibility`; `sanctioned-shim-shrink` #610 already merged, and #603 is a pending owner-decision issue, not a queued stream); no overlapping stream. D103: same rules on both hosts, host is a mechanism with one owner and one check, not a policy. Receipt-trust change is security-relevant: Stage 1/2 must cover how pc's result is authenticated (no copied credentials, bundle by SHA).

## Order

Wave 3, after the Mac sys-CPU diagnosis lands (it may show the Mac is fine and this is lower priority).
