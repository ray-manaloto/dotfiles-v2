# Handoff: hk step `sensitive-output-relay` + `safe_tail()` (no raw stderr of config/secret commands in task output)

unblocks: none (owner priority)

Date: 2026-12-06. From: lead. To: shepherd. Priority: P1 (secret-exposure class).
Design, facts and red case: ~/dev/tmp/lead-2026-11-30/retro-2026-12-06-stderr-relay.md ("Candidates" 1-4).

## Owner request (verbatim)

"focus on why #567's drift check relayed raw mise stderr that could leak resolved config values and three review rounds missed it, and turn it into an hk or doctor check that flags subprocess stderr relayed into task output"

## Do

1. Research first: how the repo's AST lints work (tasks/py/swallowed_lookup_lint.py and its hk wiring), whether an hk builtin or an existing
   tool (semgrep rules, ruff plugin) already covers taint-to-output, and betterleaks/PRIVATE_PATTERNS redaction APIs.
2. Build `safe_tail(proc)` in dotfiles_py (exit code, line count, redacted tail) with unit tests (fake secrets built from pieces).
3. Build the hk step: Python AST plus bash patterns; the sensitive-command list lives in one asset file (schema'd); an inline waiver needs a reason.
   An hk step test (known-bad case) per the owner's coverage answer. Red first: #567's pre-fix harness_config_drift.py:195.
4. One line in ~/.agents/review-standards.md:48 (source unix/home/.agents/review-standards.md).
5. Fix what the lint flags in batches. Leave harmless relays alone.
Coordinate with #567: its F4 fix should adopt safe_tail once it lands; not blocking #567's own fix.
Gates via gate:pc; pr:ship to READY; the lead merges.
