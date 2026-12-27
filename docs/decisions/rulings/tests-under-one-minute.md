---
type: Owner Ruling
title: "Dotfiles tests run in under 1 minute"
description: "`mise run test` in dotfiles must run in under 1 minute locally"
tags: [ruling]
status: stable
sources:
  - resource: ~/dev/tmp/fix-herdr/recovery-review/recommendations.md
  - resource: ~/dev/tmp/fix-herdr/recovery-review/test-speed-plan.md
generated:
  by: claude-sonnet-5-5/agent
  at: "2026-11-08T20:00:00+00:00"
---

On 2026-11-08 the owner ruled: `mise run test` in dotfiles must run in under 1 minute locally. This is priority 1, alone.

**Why:** Slow tests stall every change. Suspected causes: low-value tests, no parallelism, old practices. A repo split is on the table if the repo became too complicated.

**How to apply:** Measure per root, parallelise (pytest-xdist), prune low-value tests, then run only affected roots. See lanes/dotfiles-test-speed.md.
