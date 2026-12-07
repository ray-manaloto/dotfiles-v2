# Handoff: put today's retro findings in the agy-learn ledger so recurrence escalates mechanically

unblocks: none

Date: 2026-12-06. From: lead. To: shepherd. Priority: P3 (bookkeeping; no repo code).

## Why

- Today produced 12 retro files (~/dev/tmp/lead-2026-11-30/retro-2026-12-06-*.md). Their proposals went into handoffs and
  memory only. The repo's own mechanism, the agy-learn ledger (`mise run learn:propose`, `learn:heal`), never saw them,
  so its occurrences >= 2 → deterministic-tier auto-escalation can't fire.
- Several findings are already repeats (verify-the-observable-layer x4, guest-capability gaps x3, isolated-HOME x2).

## Do

1. For each retro file, run `mise run learn:propose` once per surviving proposal, with --tier, --retention-class and
   provenance pointing at the retro file (path:line). Reuse an existing proposal id when the finding repeats
   (`mise run learn:list` first), so occurrences increment instead of duplicating.
2. Then run `mise run learn:heal --check --json` and report the auto-escalated items.
3. Link each proposal to the stream that implements it (handoff name) where one exists.
Done when every retro file's candidates are either in the ledger or marked "covered by <stream>".
