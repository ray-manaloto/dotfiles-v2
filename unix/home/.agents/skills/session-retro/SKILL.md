---
name: session-retro
description: >-
  Use at the end of a session, a wave of PRs, or a wiki round, or when asked for
  a retrospective: collect the owner's asks from agentsview and agy history,
  check each against what shipped, flag repeated owner corrections, and escalate
  any that happened twice or more up the 5-tier ladder. Complements the
  per-task post-task-learn skill.
---

# Session Retro

A retro looks at a whole session or wave from outside it. `post-task-learn`
reviews one finished task; this skill asks what the owner requested across the
window and whether it was delivered. Reuse `post-task-learn` for every ledger
write. Do not edit rules, skills, hooks, or config before the owner approves.

## Steps

1. Before drafting any skill, rule, or `AGENTS.md` text, load
   `mattpocock-skills:writing-for-agents` if the harness has it.
2. Fix the window: the current session by default, else the sessions or date
   range the owner names. State it in the retro.
3. Collect the owner asks (below), then check coverage (below).
4. Flag repeated corrections and escalate (below).
5. Write the retro (below) and report findings, most severe first.

## Collect owner asks

Run both routes. AgentsView does not index agy sessions yet (#90), so a hit
count from one route never proves the other is empty.

- AgentsView: use the `agentsview-finding-history` skill. If its MCP tools are
  not registered, follow that skill's `## CLI fallback` section as written.
- agy: run the `agy-history-fallback` skill on every machine that ran agy.
- Also read the plan files: `.planning/<PLAN_ID>/` `task_plan.md`
  (`Errors Encountered`, `Decisions Made`), `findings.md`, `progress.md`.

Extract only owner messages. Give each ask a type:

| Type | Meaning |
|------|---------|
| `directive` | something to build, fix, or change |
| `constraint` | a rule that holds for the rest of the work ("never", "always") |
| `correction` | the owner reversing or fixing something the agent did |
| `question` | a decision or fact the owner wanted answered |
| `ruling` | a decision the owner made; append new rulings to `Decisions Made` in `task_plan.md` (or the decisions log, if one exists) |

Quote the ask in a few words and cite its session id and ordinal. Skip
pleasantries and re-statements of the same ask; merge duplicates under one
entry.

## Check coverage

For each `directive`, `constraint`, and `question`, find the evidence in what was
delivered. Check it, do not recall it:

- PRs and merges: `gh pr list --state all --search "<term>"`, `git log origin/main`.
- Verify results: the Stage 1 and Stage 2 receipts and gate output under
  `.planning/<PLAN_ID>/reviews/`.
- Open work: issues, worktrees (`mise run worktree:audit`), unmerged branches.

Mark each ask `delivered` (cite PR number or sha), `partial`, `dropped` (no
trace), or `contradicted` (the delivered work violates it). List every
`partial`, `dropped`, and `contradicted` ask first. A `constraint` that a later
change broke is `contradicted` even if the original work was fine.

## Flag repeated corrections

Group `correction` asks by cause, not wording. A cause that the owner corrected
two or more times, in this window or in earlier reviews, is a repeat. Check
earlier reviews with `mise run learn:list`.

For each repeat, pick the highest deterministic tier that can enforce it, using
the 5-tier ladder in `post-task-learn` section 2 (`hk_pkl`, `mise_doctor`,
`agy_hook`, `skill`, `rule`). A repeat with `occurrences >= 2` never stops at
`skill` or `rule`; escalate to tiers 1-3. Record it through `post-task-learn`:

1. Run `mise run learn:list` and look for an existing proposal on the same
   cause. Reuse its `--dedup-key` in `mise run learn:propose` so `occurrences`
   increments and auto-escalation fires. A new cause gets a new key.
2. Run `mise run learn:propose` with `--tier`, `--retention-class`, and
   provenance (`--transcript-step` or `--plan-error-ref`).
3. Run `mise run learn:record-review` for the review. Use the full flag set in
   `post-task-learn` section 3 (it needs `--plan-key` and `--plan-sha256`).
   Use `--outcome no_new_proposals --survivor-count 0` when no repeat survived.

Other improvement categories (navigation pointers, missing automated checks,
reviewer rules, token-expensive tool calls, steering text that changes nothing)
count as findings only when the window shows a concrete failure they would
have prevented. Check existing skills and checks first and reuse them.

## Write the retro

Write `.planning/<PLAN_ID>/retro.md` (git-ignored). With no active plan, run
`learn:propose` only (no `record-review`, which needs a plan key) and put the
coverage table in your report. Use these sections:

- `## Window`: sessions, dates, machines searched, and any route that failed.
- `## Coverage`: one row per ask: type, ask, status, evidence.
- `## Repeated corrections`: cause, count, tier chosen, proposal id.
- `## Retro findings`: kept findings, most severe first.

Report the retro path and the ledger ids you created.

## Boundaries

- One retro per window. Per-task lessons belong to `post-task-learn`.
- Never include secrets, private hostnames, or absolute home paths in the retro
  or in a proposal.
- Ask the owner any decision through the question tool, recommended option first.
