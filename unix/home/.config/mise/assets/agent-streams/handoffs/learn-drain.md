# Handoff: `learn-drain` Template Stream (D129, D146)

Template parameters passed by `dotfiles-sanctioned agents:launch learn-drain`:

- `MODE`: `escalation` (focus `occurrences >= 2` repeats), `backlog`, or `all` (default `escalation`).
- `PROPOSAL_IDS`: targeted proposal ID(s) or `auto` (default `auto`).
- `ISSUE`: linked GitHub issue digits or `none` (default `none`).

## Goal

Drain escalated and pending `agy-learn` proposals into clean, tested, deterministic repository improvements through the D146 PR-gated loop.

## Steps

1. Run `mise run learn:apply --detect-shipped` and `mise run learn:heal --check --json`.
2. Select target proposals based on `MODE` and `PROPOSAL_IDS`:
   - `escalation`: prioritize active proposals with `occurrences >= 2` and auto-escalated tiers (`hk_pkl`, `mise_doctor`, `agy_hook`).
   - `backlog` / `all`: batch related proposals into a coherent PR scope; mark duplicates or already-implemented proposals as `superseded` / `shipped` with commit evidence.
3. Honor D146 exception gates: proceed autonomously on PR-gated improvements, and stop to ask the owner interactively only before weakening a safety guardrail, changing permissions or secrets, deleting an active workflow skill (`unused_30d`), or contradicting an active `D-id`.
4. Enforce `verification-altitude` and same-PR supersession trimming:
   - Facts about repo files belong in `hk.pkl` or `mise doctor project` (with `tests/fixtures/doctor-canaries/<name>/`); logic belongs in `tests/test_*.py`.
   - When adding a Tier 1–3 deterministic check that replaces prose in `SKILL.md`, `rules/*.md`, or `AGENTS.md`, condense or remove the superseded prose in the same commit.
5. Pass `mise run gate:pc`, `MISE_YES=1 mise run gate:slot -- mise run pr:ship-gates </dev/null`, independent read-only Stage 1 review + `--record`, Stage 2 `--verify`, and ship with `MISE_YES=1 ~/.local/bin/dotfiles-sanctioned --slot pr:ship </dev/null`.
6. Stop at READY (do not merge) and report the PR number, head SHA, and drained proposal IDs to the live shepherd per `AGENTS.md`.
