# Handoff: pr-land-archive-reviews

`<scratch>` below means the lead scratch directory `~/dev/tmp` on the Mac host.

Source: `<scratch>/lead-2026-11-30/retro-2026-12-06-617-merge-gates.md` (candidate 5).
Owner approval 2026-12-06 (verbatim): "yes, hand candidates 1 (print-only), 2, 3, 4, 5 and 7 to the shepherd as handoffs queued after queue PR 2".
unblocks: none directly. After #617 landed, the Stage 1 round-5 review the merge relied on could no longer be read.

Facts checked: pr:land removes the worktree and its git-ignored `.planning/`; nothing under `tasks/py` archives `.planning/*/reviews/`; `pr_ship_receipts.py` only points at them; the guard receipt in the worktree gitdir goes too.

Do:

1. **Before removal, pr:land copies `.planning/<PLAN_ID>/reviews/`** (plus the guard receipt, if present) to `$XDG_STATE_HOME/dotfiles/landed/<PLAN_ID>/`.
   - A copy failure refuses the land with the path; it never deletes the source first.
   - No secrets live there today; keep it that way (copy only `reviews/` and the receipt, not the whole `.planning/` tree).
2. **Red-first unit test** for the copy-then-remove order and the refusal on copy failure, next to the existing pr:land tests.
3. **One line in `docs/pr-shipping-protocol.md`** naming where landed reviews live.

Serialise after pr-finish-error-refs merges (shared pr:finish and pr:land doc). Ship to READY with pr:ship and stop. The lead merges.
