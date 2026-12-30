# Handoff: reship-without-session

unblocks: [vm/reach]
Goal: a worktree whose head is already gated and reviewed reaches READY without an agent session, a gate lane or a roster PR. New work can't launch while such a worktree waits. Source: retro-2026-12-06-reship-ordering.md.
Scope:

1. `dotfiles-sanctioned pr:reship <worktree>`:
   - Preconditions: the Stage 1 and Stage 2 receipts and the local-gate receipt are all at HEAD; HEAD contains the open PR's head (fast-forward only); the tree is clean.
   - Then it runs pr:ship's push and READY path, with no gate rerun.
   - On any missing precondition it exits 2 and names each one.
   - It allows only `wt/*` branches with an open PR or a pinned PLAN_ID.
   - Add the managed Claude allow rule in the same PR (D129 form).
2. agents:launch: when a `finished-unshipped` worktree older than 1 h exists, refuse a new slug with exit 2 and list those worktrees. `--reason "<text>"` overrides and is logged to the launch log. This depends on the worktree-audit-classify finished-unshipped row; if that row hasn't landed, build the shared helper here and have that stream reuse it.
3. Derived roster state:
   - A helper computes each stream's state (launched, staged, queued, finished-unshipped, none) from worktree facts.
   - The doctor row `roster-state-drift` fails when a typed state contradicts it.
   - ready-table-blocker-owners reuses the same helper.
Red first, from today's facts:

- (1) dotfiles-v2-vm-rc at 779cfb4b, with gates and receipts at HEAD and PR head ac8faf21, is re-shippable;
- (2) launching any staged slug is refused while vm-rc, container-trash and pc-timer-health are unshipped;
- (3) roster "HOLD; needs gates" against a gate receipt at HEAD is drift.
Rules: merge main, never rebase; gates via `gate:slot` and `pr:ship-gates` per task-agent-brief step 4; pr:ship to READY; the lead merges. Touches the launcher (#616 code) and pr_ship: serialise with held-reship-visibility.
