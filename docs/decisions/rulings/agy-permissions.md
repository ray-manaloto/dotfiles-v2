---
type: Owner Ruling
title: agy workers' permission tiers
description: What agy (Antigravity CLI) workers may run without asking, must ask about, and may never run.
verified:
  by: human:owner
  at: 2026-11-19
sources:
  - owner, 2026-11-19 ~05:07Z, to chief-of-staff (session 880b1d6c): "yes, update agy's global settings so ty, hk check, pytest and typos run without asking; keep docker, ssh, gh and git push/commit as ask / it should have the same privileges as claude models/agents"
  - cpp-standard-lead's agy-claude-parity fix, 2026-11-19 ~17:00Z (the D-row and PR quote the line above)
---

> **Replaced in dotfiles-v2:** partly, by D93 (publish through `pr:ship`) and D185 (the `gh` asks go; for agy only after issue #1154).

- **Allow:** `hk check`, `ty`, `pytest`, `typos` (and their `uv run` / `mise exec --` forms), OpenWiki read tools.
- **Ask:** docker, ssh, scp, gh, git commit, git push, `repotools pr-create` / `pr-merge`.
- **Deny:** sudo, fnox get/exec/export/set, git stash, `git add -A` / `git add .`, `--no-verify`, `--admin`, a force push without lease.

"Same privileges as Claude agents" means these tiers, not freedom to commit, push or merge. Allowing agy to commit, push, use gh or merge by itself (the batch-A end-to-end trial) needs the owner's separate yes on the exact rules.

Shipped 2026-11-19 as cpp-standard #289 (ce6593a, decision cs:D178), which also allows reads, ruff, rumdl and `git add` by name, and puts heavy runs (`hk check --all`, `mise run check`/`ci`, `pytest -n`) under ask. Not yet tested live: whether agy matches rules by prefix or regex, and how the regex is anchored. `fnox proxy run` can't be allowed on its own, so it asks.
