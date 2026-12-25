# Handoff: reship-batch (one agent, sequential) (shepherd, 2026-12-06; lead ruling "reship-batch accepted")

Priority: finishable-now work ranks above goal-ranked streams (queue order is in queue.json). One agent works these one after another, each its own PR, never in parallel:

1. #607 vm:rc (wt/vm-rc, MERGEABLE). 2. #608 container:trash (wt/container-trash, MERGEABLE; then pc purge 17GB is the lead's step). 3. #595 pc-timer-health (wt/pc-timer-health) with worktree receipt-input-hash (wt/receipt-input-hash). 4. pc-update-resume (wt/pc-update-resume, no PR yet; the standalone Linux suite passed at 622396bc before the head moved). 5. #433 sync-harness-parity (wt/sync-harness-parity) and 6. #440 freshness-gate (wt/freshness-gate; 22 commits, last "test(doctor-canaries)...").
Why: the Mac pr:ship hold on 1-4 expired when sanctioned-shim-shrink #610 merged (22872388). #433 and #440 are CLEAN and updated today but have no READY report and no live owner (lead, seen).
Per item: merge origin/main (never rebase); check receipts, Stage 1/2 and bot threads at the CURRENT head (#433: last OpenAI advisory was for b62a6915, head is bd5e4fb0, so it is stale); follow task-agent-brief step 4 for the full suite via slotted `pr:ship-gates`; pr:ship to READY or report exactly what is missing; then the next item. Never merge: the lead merges. Hold before gates until the shepherd releases a lane (max 3). Note: wt/freshness-gate and several of these branches are local-only per worktree:audit (commits not on a remote): push only through pr:ship, never by hand.
Report to dotfiles-v2-4f after each item: PR number, head SHA, or the missing items.

## Update 2026-12-06 evening (lead rulings; supersedes the order above for items 1-3)

Order: #607, #608, #595, then the rest. A re-ship of answered findings goes ahead of every unstarted stream. A re-ship whose gates already passed at that HEAD needs no gate lane: push through pr:ship and wait for CI.

- #607 vm-rc: fix d7cb31cf (ps -ww; exit 2 only for a parsed no-login status) is merged into the worktree at 779cfb4b. Stage 1 and Stage 2 are re-recorded and gates passed. It only needs the re-ship.
- #608 container-trash: fix ac989e83 (mount boundary, private-dir fstat, FIFO handling, validated dry-run) is merged into the worktree at 7c29e3e7. It needs gates, then the re-ship.
- #595 pc-timer-health: fix 42c9406f (schedule-aware timer) is merged into the worktree at 3505473e, but the pushed PR head is still 24cfe385 and the thread reply "Fixed in 42c9406f" cites a sha not on the PR. Push first (re-ship), then confirm the reply is true; if the push cannot happen at once, post a correcting reply.
- While a re-ship is held, the PR is marked draft with a status comment (the shepherd does this).
