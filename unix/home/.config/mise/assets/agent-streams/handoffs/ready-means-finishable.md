# ready-means-finishable

unblocks: none

Source: retro-2026-12-06-lead-session-1910.md, items 1 and 2.

1. pr:ship runs pr:finish's bot-comment gate before READY (tasks/py/pr_finish.py:464-510 `pending_bot_comments` / `bot_comment_gate`).
   Move the gate into a shared module that both tasks call.
2. The gate works per thread (GraphQL reviewThreads). A bot reply in a thread a human already answered isn't a new finding unless it carries
   a finding marker (graphify `graphify-finding:v1`, CodeRabbit actionable or severity markup). Summary or walkthrough issue comments with no
   actionable items auto-pass.
3. pr:finish reports every pre-merge refusal in one run, with the exact `--ack-comments` ids and whether `--allow-openai-findings` is required.
Red-first: fixtures from #567 (comments 4819444573, 4819445046, 4819558693, 7429649006, 7429656036) and #615 (7467426692). Today these
needed manual acks; after the change they must auto-pass, while a fresh graphify P2 with no reply still blocks.
Never weaken it: a genuinely unanswered finding still refuses.

## Review amendments (queue PR review, 2026-12-06)

1. An unmarked bot reply in a thread that has an earlier human answer is not treated as resolved just because it lacks a finding marker. Keep it as a potential finding (pending) unless there is independent evidence it is resolved; the gate keeps such a comment until a human replies to its own id.
2. Rate-limit comment that also carries walkthrough text: it auto-passes and never sits in `pending_bot_comments`, because CodeRabbit is best effort (D3). This covers rate-limit and walkthrough text only: an unanswered actionable CodeRabbit finding still refuses, per items 1 and 2 above. This replaces any "still pending" red-first case in `pr-finish-coderabbit-status.md`; whichever of the two streams lands second makes both handoffs, the policy line and the red-first test say the same thing.
