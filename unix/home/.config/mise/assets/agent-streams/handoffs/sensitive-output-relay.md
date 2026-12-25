# Handoff: hk step `sensitive-output-relay` + `safe_tail()` (no raw stderr of config/secret commands in task output)

unblocks: none (owner priority)

Date: 2026-12-06. From: lead. To: shepherd. Priority: P1 (secret-exposure class).
Design, facts and red case (inline; the retro this came from is not in the repository):

- Fact: `harness_config_drift.py` raised `DriftError(f"`mise dot status --json` exited {rc}: {stderr[:300]}")`. Truncation is not redaction, so a check that promises key-only output could print resolved values. Only the advisory OpenAI review caught it, after three review rounds missed it.
- The pattern is common: about 268 lines in `tasks/py` and `mise/lib` interpolate `.stderr` or `.stdout` into messages.
- Candidate 1: hk step `sensitive-output-relay` (AST, reuse the swallowed_lookup_lint pattern). It flags any message, print, raise or log that interpolates `.stderr` or `.stdout` (or a `2>&1` capture in bash) of any subprocess (a `gh api` stderr relay counts). The declared sensitive commands get the stricter rule: no inline waiver, only the redaction helper. Sensitive commands are those whose argv starts with (`mise dot`, `mise env`, `mise config`, `mise set`, `fnox`, `doppler`, `gh auth`, `env`, `printenv`, `security`, `op`; the list lives in one asset file). Allowed only through a shared redaction helper or an inline waiver with a reason.
- Candidate 2: a shared `safe_tail(proc)` helper (exit code, a line count, and redacted text) that every relay uses.
- Candidate 3: one line in the reviewer standards: stderr or stdout of a command that resolves config, env or secrets is never relayed raw; use `safe_tail`.
- Candidate 4: sweep the existing relays in batches, sensitive-command ones first; no blanket rewrite of harmless relays.
- Red first: the pre-fix `harness_config_drift.py` relay line fails the new step.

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
Gates via `gate:slot` and `pr:ship-gates` per task-agent-brief step 4; pr:ship to READY; the lead merges.
