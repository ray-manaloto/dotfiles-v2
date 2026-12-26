---
type: Owner Ruling
title: "knowledge-base-v2: the lead merges its own PRs once every gate passes"
description: "In knowledge-base-v2 only, free-models-lead merges its own PRs with ship.py merge, also on a fallback review, and lists fallback-reviewed merges to the owner."
tags: [ruling, git]
status: active
supersedes: knowledge-base-v2-prs-only.md (merge step only)
---

> **Replaced in dotfiles-v2:** by D103 and D104 (agents stop at READY, the lead merges, in every repository).

Owner, 2026-11-12, AskUserQuestion answers in free-models-lead's session (19ba2c19):

- 22:24Z "Auto-merge this repo (Recommended)".
- 22:44Z "Merge, flag fallback (Recommended)": auto-merge goes ahead when the Claude fallback reviewer approved instead of Codex.

Recorded in the repo's AGENTS.md by PR #19, merged 2026-11-12 23:13Z.

- Still PRs only: no direct pushes to main. Each change goes on a branch through `repotools pr-create`.
- `python3 prototype/ship.py merge --pr N --title T --body-file F` merges only when every gate passes (see AGENTS.md); otherwise it refuses and leaves everything in place.
- A fallback-reviewed merge says so in its PR body, and the lead lists each one to the owner.
- Covers knowledge-base-v2 only. Every other repo still waits for the owner's "merge #N".
