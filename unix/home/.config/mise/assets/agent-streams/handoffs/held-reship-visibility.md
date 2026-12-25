# Handoff: held-reship-visibility

unblocks: [vm/reach]
Goal: a PR whose fixes sit unpushed in its worktree can't be merged at the stale head, can't be replied to as "fixed", and shows as held on GitHub. Source: retro-2026-12-06-held-reships.md.
Scope:

1. pr:finish (tasks/py/pr_finish.py): refuse when the worktree has commits not on the PR head. Name the count and the oldest commit's age.
2. gh:reply (tasks/py/gh_reply.py): every hex token (7-40 chars) in the body that resolves to a local commit must be an ancestor of the PR's remote headRefOid. Otherwise refuse, exit 2: "<sha> is not on PR #N yet; push, then reply".
3. Held PRs: docs/pr-shipping-protocol.md gets one step. When a READY PR's branch gets a local commit that can't be pushed now, run `gh pr ready --undo` and post one status comment. pr:ship marks it ready again. roster-check gets a `held-not-draft` row: an open non-draft PR whose worktree HEAD is ahead of the PR head.
Red first, from today's real state:

- (1) a worktree one commit ahead of its PR head;
- (2) #595's reply body citing 42c9406f against head 24cfe385;
- (3) #607 non-draft with 779cfb4b local and ac8faf21 pushed.
Rules: merge main, never rebase; gates via `gate:slot` and `pr:ship-gates` per task-agent-brief step 4; pr:ship to READY; the lead merges. pr_finish.py: serialise with ready-means-finishable and land-refusal-visibility.
