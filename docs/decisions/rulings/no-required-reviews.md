---
type: Owner Ruling
title: No required reviews for commits or PRs
description: Owner ruling 2026-11-17 - no Codex (or other) review is required for commits or pull requests in any repo; supersedes the same day's one-review-per-PR rule.
verified:
  by: human:owner
  at: 2026-11-17
sources:
  - chief-of-staff session 880b1d6c, AskUserQuestion answer "Remove all required reviews" (2026-11-17)
  - owner to cpp-standard-lead: "i thought we removed that - tell chief-of-staff to remove that rule everywhere"
---

> **Replaced in dotfiles-v2:** by D11 (independent Stage 1 review), D230 and D237 (review before a push).

- No commit and no pull request needs a Codex review or a PANE-APPROVE fingerprint. Supersedes "every commit needs pane approval" (a misreading) and the one-review-per-PR rule shipped in dotfiles #752, kb #66/#67 and cpp-core #24.
- hk checks and CI stay. A lead may still ask Codex to review a risky change by choice.
- Removal PRs: dotfiles and repotools (dotfiles-lead), kb ship.py (free-models-lead), cpp-core AGENTS.md and ship:merge (on cpp-core's restart; see its lane Resume block). cpp-standard had no gate.
