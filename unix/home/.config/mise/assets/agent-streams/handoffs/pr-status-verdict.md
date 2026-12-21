# Handoff: pr-status-verdict

Goal: one read-only command gives the true state of an open PR. It joins GitHub with the local worktree and handoff, so nobody classifies a PR from mergeStateStatus again. Source: retro-2026-12-06-lead-misread.md.
Scope:

1. `dotfiles-sanctioned pr:status <n>`, read-only. Its only argument is the PR number. It finds the worktree from headRefName (`git worktree list --porcelain`) and needs no ledger arguments. It prints:
   - PR head vs local HEAD (ahead/behind, oldest unpushed commit age);
   - Stage 1, Stage 2 and gate receipts at local HEAD;
   - OpenAI advisory head vs PR head (stale or current) and its findings;
   - every bot review thread and issue comment with its full reply chain, each sha cited in a reply marked on-PR or local-only;
   - the handoff's first "Current state" bullet, when a handoff is found.

   It ends with exactly one verdict line: `verdict: finishable | reship-needed | agent-fix-needed | waiting-ci`, with the reasons. Exit 0 only for finishable.

2. `pr:finish --dry-run` uses the same function. It reports every would-refuse at once and no longer stops on ledger arguments (--plan-error-ref and reason length). A real run still demands them.

3. Lint (an hk step over the shepherd brief and tick scripts): `mergeStateStatus` or `CLEAN` may not be used as a readiness test, and "READY" must cite a pr:status verdict.

4. The managed Claude allow rule for pr:status (read-only) goes in the same PR (D129 form).
Red first, from today's real state:

- #607: PR ac8faf21, local 779cfb4b, so `reship-needed`.
- #595: stale advisory at 9f979b4f, and reply "Fixed in 42c9406f" is local-only, so `reship-needed`.
- a READY PR whose head matches the worktree HEAD, with receipts and answered threads at that head: `finishable` (build a fixture; do not depend on a live PR).
Rules: merge main, never rebase; gates via `gate:slot` and `pr:ship-gates` per task-agent-brief step 4; pr:ship to READY; the lead merges. Serialise with held-reship-visibility and ready-means-finishable (all touch pr_finish.py). Build the shared helper once.
