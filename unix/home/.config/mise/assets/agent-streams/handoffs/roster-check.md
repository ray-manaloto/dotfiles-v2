# Handoff: structured roster + `shepherd:roster-check` (flag stalled owner-priority and held streams)

unblocks: none

Date: 2026-12-06. From: lead. To: shepherd. Priority: P1. It protects the owner's priorities from being displaced by recency.
Design, facts and red case: ~/dev/tmp/lead-2026-11-30/retro-2026-12-06-held-owner-priority.md ("The check").

## Owner request (verbatim)

"focus on why decisions-findable, my stated top concern, sat on HOLD and dropped out of the queue without anyone flagging it, and turn it into a shepherd roster check that flags held owner-priority streams"

## Do

1. A schema for the roster (dotfiles-v2 schemas/, Draft 2020-12). Convert the live roster to the structured file; the markdown roster becomes a rendered view.
2. `mise run shepherd:roster-check --file <roster>` with checks (a) to (d) from the retro. Unit tests with fixtures; red first on today's
   converted roster (decisions-findable as of roster :18/:32).
3. The shepherd brief: run it every tick, and send red lines to the lead with their evidence.
4. Owner priorities: mark `owner_priority` only from verbatim owner text (quote ref required). Today: decisions-findable ("top concern").
Interim, until this ships: at every tick the shepherd re-reads all held rows and owner-priority rows by hand, and never publishes an order ending in "the rest".
Gates via `gate:slot` and `pr:ship-gates` per task-agent-brief step 4; pr:ship to READY; the lead merges.

## v7 addition (lead 18:1x)

- Each stream row gains a `clears` field listing the ready:table cells it clears (from retro-2026-12-06-cpp-ready-blockers.md section C map).
- roster-check flags a published order where a stream with non-empty `clears` sits behind a stream with empty `clears` and no recorded reason. Known recorded exceptions: decisions-findable (owner) and sensitive-output-relay (secret exposure).
- v8: flag sessionless queued streams older than H hours (with N queued) as red.
- v8.1: red when 3 or more queued streams have had no session for 2 hours or more.
- v8.6 (lead 18:2x): roster-check `owners` rule: every red ready:table cell must appear in some queued or running stream `clears`, else red.

## Scope adds (lead, 2026-12-06 18:50)

(a) A pending pc recreate older than 6h WARNs and names the blocking session (currently 13h31m, 1 exec session).
(b) Red-first fixture for #609's sessionless-PR state (open PR, conflicting, no session holds its worktree).

## Scope add (lead, 2026-12-06 ~19:05; retro-2026-12-06-staged-unlaunched.md)

(c) `staged-unlaunched`: WARN when a STAGED stream (worktree and prompt ready, waiting on the owner's typed line) waits > 30 min while a gate lane is free; FAIL past 2 h. Name the slug, its owner-launch-inbox line and the age. Red-first: a fixture 40 min old with a free lane.
(d) Owner launch inbox: one file, ~/dev/tmp/lead-2026-11-30/owner-launch-inbox.md, holds every pending launch line (numbered, subshell form, slug, staging time). The shepherd removes a line once its session shows in hc ls. A WARN sends one PushNotification (count and path), at most hourly. After agents-launch-herdr B2 merges, (c) flags shepherd-side launch misses and the inbox retires.

Scope add (lead, 2026-12-06 evening): add a lead-verify-age row counting only finishable READY PRs (the OpenAI advisory and every bot thread answered): over 1 h WARN, over 3 h URGENT, a SendMessage to the lead. Also a held-not-draft row: a held re-ship whose PR is not draft.
