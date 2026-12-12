# Handoff: pr-finish-coderabbit-status

`<scratch>` below means the lead scratch directory `~/dev/tmp` on the Mac host.

Source: `<scratch>/lead-2026-11-30/retro-2026-12-06-617-merge-gates.md` (candidates 1 print-only, 2, 4).
Owner approval 2026-12-06 (verbatim): "yes, hand candidates 1 (print-only), 2, 3, 4, 5 and 7 to the shepherd as handoffs queued after queue PR 2".
Policy: D3 stands. CodeRabbit is best effort: missing, skipped, rate-limited, or walkthrough-only CodeRabbit output never delays or blocks a merge (and item 1's coverage line is print-only). Only an actionable CodeRabbit finding comment stays pending in `bot_comment_gate` until replied to or explicitly acknowledged (`--ack-comments`), matching `ready-means-finishable.md`.
unblocks: none directly. It stops the lead from acking a rate-limit notice as a finding and puts review coverage on screen.

Do:

1. **Coverage line in pr:finish** (`tasks/py/pr_finish.py`). Print only; it never changes the exit code.
   - Form: `CodeRabbit: last review <sha> (<kind>); merge sha <sha>: reviewed | rate limited (reset <time>) | absent`.
   - Source: the CodeRabbit check-run on the merge sha plus its latest completed review.
   - Red-first unit test in `tests/test_pr_finish*.py` with a rate-limited check-run fixture (#617's a8baff25 shape: neutral, "Review rate limited").
2. **Rate-limit notice needs no ack** (`pending_bot_comments`, pr_finish.py around line 463).
   - Skip a CodeRabbit issue comment when its sole non-template content is the `rate limited by coderabbit.ai` block OR when a rate-limited summary/walkthrough/merge-risk comment contains no actionable findings (D3: CodeRabbit is best effort). Only actionable findings keep a comment pending.
   - Red-first tests: rate-limit-only body skipped; rate-limit plus summary/walkthrough body with no actionable findings also skipped; comment carrying an actionable finding still pending.
3. **Override reasons cite a check.**
   - One rule in `unix/home/.agents/review-standards.md`: an `--allow-openai-findings` reason names the command whose output justifies it (for example "status --porcelain on <worktree> empty"), not the author's intent.
   - One line saying the same in the pr:finish doc (find it with `git grep -l allow-openai-findings docs`).

Queue PR 2 (#619) is merged. This is the first of the pr_finish.py streams; pr-finish-error-refs and plan-errors-parser follow it. Ship to READY with pr:ship and stop. The lead merges.
