# pr-finish-error-refs

`<scratch>` below means the lead scratch directory `~/dev/tmp` on the Mac host.

Owner answer (2026-12-06, verbatim, to "Which retro candidates should I hand to the shepherd as handoffs for queue PR 3?"): "1 + 2, with 4 folded into 1 (Recommended)", "Also 3"
Retro: <scratch>/lead-2026-11-30/retro-2026-12-06-tab-close-and-error-refs.md

## Why

When a no_new_proposals review lacks `--plan-error-ref`, pr:finish refuses with "the plan logged N error(s)" (tasks/py/pr_finish.py around line 1006). It names no rows, so callers re-parse the Errors table. The lead's wrapper got it wrong twice on 2026-12-06: its awk missed a `|-------|` separator and dropped the one data row, and a hand loop picked rows from another table.

## Do

1. Red first in tests/test_pr_finish.py: the refusal prints one `--plan-error-ref .planning/<PLAN_ID>/task_plan.md:<line>` per data row, for a table whose separator is `|-------|`, and for a plan with a second table above the Errors section.
2. Make `count_plan_errors` (line 195), or a sibling, return the line numbers, and print the refs in the refusal. The gate is unchanged: the caller still passes the refs explicitly.
3. Add one line in the pr:finish section of docs/pr-shipping-protocol.md.

Serialise after pr-finish-coderabbit-status merges (same file and doc). Ship to READY with pr:ship and stop. The lead merges.
