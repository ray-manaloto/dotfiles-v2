# PR checklist

Status: adopted 2026-12-08. Applies to every plan in a `wt/*` worktree.

## Decision

Hybrid enforcement, four layers:

1. **Plan file working surface.** Every `.planning/<PLAN_ID>/task_plan.md`
   carries a PR checklist section copied from `templates/pr-checklist.md`.
   The agent maintains it as work proceeds; it is the single visible list
   of what "done" means for the change.
2. **Schema check at ship time.** `tasks/py/pr_checklist.py` (`mise run
   checklist:pr`) validates the section against the template and the
   `schemas/pr_checklist.schema.json` report schema. The shipping local
   gate runs it `--strict` whenever a `PLAN_ID` is pinned, so an incomplete
   checklist never earns a gates receipt.
3. **Required-workflow PR-body check (future).** The PR body carries the
   same block between `<!-- pr-checklist:start/end -->` markers
   (`--write-pr-block`). A future `pr-policy` workflow should fail a PR
   whose body block is missing or still `pending`. That workflow is not
   built yet; until it exists, layer 2 plus reviewer eyes carry this.
4. **Calibration loop.** The worktree sentinel (`docs/worktree-sentinel.md`)
   flags plans whose checklist went stale mid-flight, and missed steps
   feed `post-task-learn` proposals like any other review finding.

## The template

`templates/pr-checklist.md` seeds 52 items in seven phases, from the OPEN
owner requirements mined 2026-12-08/09 plus the convention-only protocol
steps (independent read-only extraction of the shipping protocol):

| Phase | Items |
|---|---|
| Pre-work | 10 |
| Work | 10 |
| Pre-ship | 5 |
| Ship | 2 |
| Merge-land | 1 |
| Post | 5 |
| Continuous | 19 |

Continuous items apply per trigger, not per PR: mark them `n-a` with the
reason (no trigger fired) when they do not apply to this change.

## Item format

One item per line under a `### Phase` heading:

```text
- [ ] `PW4` Delegate all execution work to a subagent or subagent team — status: pending; evidence: ; reason:
```

- `status` is authoritative; the checkbox is display sugar (`x` for
  `done`/`n-a` in emitted PR blocks).
- `done` needs ref-style evidence: a `key:value` ref such as
  `file:.planning/<PLAN_ID>/reviews/stage1.md`, a `.planning/...` path, a
  `PR #n`, a 40-hex sha, or a command with its target. Prose ("looks good")
  is refused.
- `n-a` needs a non-empty `reason`.
- The section is delimited by the `pr-checklist` markers, or (fallback) a
  `## PR checklist` heading up to the next level-2 heading.

## Validator

```bash
mise run checklist:pr --plan .planning/<PLAN_ID>/task_plan.md [--strict] [--json]
mise run checklist:pr --plan .planning/<PLAN_ID>/task_plan.md --write-pr-block
```

Exit 0 valid, 2 validation errors, 1 unreadable plan/template. Errors:
missing checklist section, missing phase heading, missing template id,
duplicate id, id under the wrong phase, id not in the template, invalid
status, `done` without ref-style evidence, `n-a` without a reason, and
(under `--strict`) any `pending` item. The default (non-strict) run is for
in-flight plans: `pending` is allowed there.

### Local gate integration

Plans are git-ignored, so no `hk` step can see them; the enforcement point
is `tasks/py/local_gate_receipt.py`, which runs the validator `--strict`
whenever a `PLAN_ID` is pinned (worktree `mise.local.toml`, else the
environment) — both before issuing a new receipt and before reusing one.
A pinned `PLAN_ID` with a missing plan file also refuses. With no pin
(main checkout), nothing is enforced.

## PR body block

`--write-pr-block` emits the marked block from the plan with template phase
order preserved, but only for a valid plan: an incomplete plan exits 2 and
emits nothing, so a PR body can never silently carry a partial block.
Paste it into the PR body (or let the ship body file carry it); the block
round-trips: a plan holding only the emitted block validates identically.
`PROTO<n>` ids follow the 2026-12-08 protocol-step numbering and are never
renumbered; new convention-only steps append new ids with provenance.

## How to add a checklist item

1. Add the line to `templates/pr-checklist.md` under its phase (new ids are
   refused by the validator until they exist in the template).
2. Copy it into in-flight plans that need it.
3. Land it in the same PR as any validator change.

## Known limits

- The checklist proves the plan *claims* each step with evidence-shaped
  refs; it cannot prove the evidence is true. That stays with Stage 1/2
  receipts and review.
- The future `pr-policy` workflow (layer 3) is documented, not built.
- Plans created before this adoption have no checklist section; their
  first gated ship after a `PLAN_ID` pin will refuse until the section is
  copied in. That refusal is the migration mechanism.
