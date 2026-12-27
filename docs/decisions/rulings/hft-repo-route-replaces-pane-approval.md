---
type: Owner Ruling
title: "hft-challenges-prototype: Codex review before merge replaces per-commit pane approval"
description: "In hft-challenges-prototype only, commits need no PANE-APPROVE; each branch gets local checks plus a Codex adversarial review before it merges (D-08)"
tags: [ruling, review, commit, repo-exception]
status: stable
verified:
  by: owner (AskUserQuestion via chief of staff)
  at: "2026-11-09T23:5x-06:00"
scope: hft-challenges-prototype
sources:
  - resource: auto-memory repo-route-replaces-pane-approval.md
  - resource: ~/dev/github/ray-manaloto/hft-challenges-prototype/docs/workflow/cross-review.md
  - resource: ~/dev/tmp/fix-herdr/wiki/lanes/hft.md (D-08)
generated:
  by: claude-opus-5-5/agent (ysk-mod lane, t27q)
  at: "2026-11-10T05:00:00+00:00"
---

> **Replaced in dotfiles-v2:** by D104 (one review and merge policy for every repository).

On 2026-11-07, in the hft workspace session, the owner chose "Repo route: Codex before merge". This is a repo exception to the global rule in [[commit-and-pr-need-pane-approval]].

**Scope:** the hft-challenges-prototype repository only. Every other repo keeps the global per-commit rule.

**The rule there:**

- Commits do not need the pinned reviewer pane's `PANE-APPROVE <fingerprint>`.
- Each branch runs local checks (`ci:local`, plus the Docker Linux build for C++).
- Each branch gets a Codex adversarial review before it merges (D-08), as the repo's `docs/workflow/cross-review.md` describes.
- While Codex is depleted, [[review-fallback-when-depleted]] applies to that pre-merge review.

**Why:** that repo merges by D-08 because it has no GitHub Actions minutes. Its workflow docs never required per-commit pane approval, and no hook enforces it there.

**Verified:** the owner confirmed on 2026-11-09 (~23:55 CST, via the chief of staff) that this exception still holds after the 2026-11-08 restatement of the global rule.
