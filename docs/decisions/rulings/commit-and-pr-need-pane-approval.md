---
type: Owner Ruling
title: "Commits and PRs need reviewer-pane approval"
description: "Every commit needs the pinned reviewer pane's PANE-APPROVE line for the repotools fingerprint; PRs open only via `repotools pr-create` after the same "
tags: [ruling]
status: stable
sources:
  - resource: ~/.config/agents/AGENTS.md
generated:
  by: claude-sonnet-5-5/agent
  at: "2026-11-08T20:00:00+00:00"
---

> **Replaced in dotfiles-v2:** by D11 and D230 (Stage 1 review and the review before a push); [no-required-reviews.md](no-required-reviews.md) had already dropped it.

On 2026-11-08 the owner ruled: Every commit needs the pinned reviewer pane's PANE-APPROVE line for the repotools fingerprint; PRs open only via `repotools pr-create` after the same approval.

**Why:** Cross-review by a different model family that never sees the author's transcript.

**How to apply:** Summary of AGENTS.md; see it for commands. Claude writes, Codex reviews.
