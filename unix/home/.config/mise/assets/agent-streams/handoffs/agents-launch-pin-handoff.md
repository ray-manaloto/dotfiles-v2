# Handoff: agents-launch-pin-handoff

`<scratch>` below means the lead scratch directory `~/dev/tmp` on the Mac host.

Source: `<scratch>/lead-2026-11-30/retro-2026-12-06-617-merge-gates.md` (candidate 3); OpenAI finding F1 on #617 at `docs/agent-streams.md:37`.
Owner approval 2026-12-06 (verbatim): "yes, hand candidates 1 (print-only), 2, 3, 4, 5 and 7 to the shepherd as handoffs queued after queue PR 2".
unblocks: none directly. Moves handoff pinning from a manual doc step into the launcher.

Context: queue PR 2 already adds a doc precheck for F1 (a dirty handoff path is overwritten by `git checkout <main HEAD> -- <handoff>`). This stream is the altitude fix on top of it, not a replacement.

Do:

1. **`agents:launch --pin-handoff <slug>`** (`unix/home/.config/mise/lib/agents_launch.py`, near `session_config_refusals`, d3eb0556).
   - Refuse with the path when `git -C <worktree> status --porcelain -- <handoff>` is non-empty.
   - Otherwise check the handoff out from the main checkout's HEAD and commit it path-limited: `git -C <worktree> commit -m "chore: add stream handoff" -- <handoff>`.
   - Red-first unit tests in `tests/test_agents_launch.py`: clean path pins and commits; staged, unstaged and untracked edits each refuse.
2. **Shrink `docs/agent-streams.md:37`** (the manual checkout plus commit step) to the one command, keeping queue PR 2's precheck wording only if the launcher can be bypassed.

Queue PR 2 (#619) is merged, so the doc is current; run after agents-close (same doc). Ship to READY with pr:ship and stop. The lead merges.
