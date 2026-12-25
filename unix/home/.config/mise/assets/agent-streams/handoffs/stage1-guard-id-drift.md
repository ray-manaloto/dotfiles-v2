# Handoff: stage1-guard-id-drift

Goal: the Stage 1 review guard (unix/home/.gemini/config/hooks/agy-code-review-guard.py, `_check_findings_block` / `_files_binding_problem` / `_fix_binding_problem`) catches a reused finding id and back-filled fix SHAs. Its refusal must name the fix, so an agent never has to guess or rewrite history. Source: retro-2026-12-06-stage1-fixsha.md.

Scope:

1. Id drift: refuse a fixed finding whose file set (rename-aware) is disjoint from the same id's file set in an earlier round. The message tells the agent to use a new id.
2. Chronology: add an optional per-round `head` to the schema (40-hex). Cited fix SHAs must be ancestors of their round's head, and round heads must be ancestor-ordered. Warn when it is missing, the way verification_altitude did, then make it required.
3. Refusal hint: when a sha does not touch the files, append the branch commits that do (`git log <base>..<head> -- <files>`, short SHAs, at most 5).
4. A read-only `--check-report --head <sha> --review-report <file>` mode. It runs the same validation, writes nothing and exits 0 or 1. Point docs/pr-shipping-protocol.md Stage 1 at it.
5. docs/pr-shipping-protocol.md Stage 1, one line: a finding id names one defect for the whole report; a new problem gets a new id.

Red first: add the queue-1 report shape as a fixture in tests/test_agy_code_review_guard.py. Round 1 F1 cites queue.json, round 3 F1 cites docs/agent-streams.md, and round 1 F1 cites a later commit. Today it is refused only by accident (the files mismatch). After the fix it is refused by the id-drift rule and the chronology rule with their own messages, and the hint names the rename commit. The guard is stdlib-only at Python 3.9.6 syntax.
Rules: merge main, never rebase; gates via `gate:slot` and `pr:ship-gates` per task-agent-brief step 4; pr:ship to READY; the lead merges.
