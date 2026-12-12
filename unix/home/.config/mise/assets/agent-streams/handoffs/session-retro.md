# Handoff: Wave `session-retro` Template Stream (D129, D131)

Template parameters passed by `dotfiles-sanctioned agents:launch session-retro`:

- `WINDOW`: git commit range, PR window, or `latest` (default `latest`).
- `MERGES_SINCE_RETRO`: merged PR count since the prior retro (default `5`).

## Goal

Run an evidence-backed retrospective over the requested `WINDOW` (`MERGES_SINCE_RETRO` landings), bridge every kept finding into the `agy-learn` ledger, and close any escalated/actionable fix through the D131 PR-gated loop.

## Steps

1. Run `mise run learn:apply --detect-shipped` and `mise run learn:heal --check --json` to establish current ledger state.
2. Inspect session transcripts (`agentsview` / `agy-history-fallback`), recent merged commits in `WINDOW`, and `~/dev/tmp/` wave notes for repeated mistakes, friction, or deterministic enforcement gaps.
3. For every kept `retro-skill` / `run-skill` finding:
   - Check `mise run learn:list` and reuse existing `--dedup-key` values so `occurrences` increment cleanly.
   - Record via `mise run learn:propose` with `--tier`, `--retention-class`, and exact `path:line` provenance (never leave standalone `retro-*.md` files unlinked from `agy-learn`).
4. If the retro implements deterministic Tier 1–3 fixes or skill updates directly in this `wt/session-retro` branch:
   - Honor D131 exception gates: ask the owner interactively only before weakening safety guardrails, changing permissions/secrets, deleting an active workflow skill (`unused_30d`), or contradicting an active `D-id`.
   - Condense any superseded prose in `SKILL.md`, `rules/*.md`, or `AGENTS.md` in the same commit.
   - Pass `mise run gate:pc`, `MISE_YES=1 mise run gate:slot -- mise run pr:ship-gates </dev/null`, independent read-only Stage 1 review + `--record`, Stage 2 `--verify`, and ship with `MISE_YES=1 ~/.local/bin/dotfiles-sanctioned --slot pr:ship </dev/null`.
5. Stop at READY (do not merge) and report proposal IDs, ledger state, and any PR number + head SHA to the live shepherd per `AGENTS.md`.
