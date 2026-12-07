# plan-errors-parser

`<scratch>` below means the lead scratch directory `~/dev/tmp` on the Mac host.

Owner answer (2026-12-06, verbatim, to "Which retro candidates should I hand to the shepherd as handoffs for queue PR 3?"): "1 + 2, with 4 folded into 1 (Recommended)", "Also 3"
Retro: <scratch>/lead-2026-11-30/retro-2026-12-06-tab-close-and-error-refs.md

## Why

Three parsers read the same `## Errors Encountered` table, and they already differ:

- tasks/py/pr_finish.py:195 `count_plan_errors` ends the section at `^##\s`.
- tasks/py/pr_ship_receipts.py:343 `errors_table_rows` ends it at `^#{1,2}\s`.
- unix/home/.config/mise/tasks/pwf/status:294 is an awk copy.

A plan can be counted differently at ship time and at finish time.

## Do

1. Red first: one table of plan fixtures, including:
   - a `|-------|` separator
   - an aligned `|:---|`
   - a `###` subheading inside the section
   - a second table before the section
   - an empty table
   - a missing section

   Each fixture asserts the same rows from every caller.

2. One parser in tasks/py, returning line numbers so pr-finish-error-refs can use it. pr_finish and pr_ship_receipts import it. pwf/status calls it, for example through `python3 -I -B`, instead of its awk.

3. Run after pr-finish-error-refs, since both touch pr_finish.py.

Ship to READY with pr:ship and stop. The lead merges.
