---
type: Owner Ruling
title: "Never wait on free review bots"
description: "Do not wait for CodeRabbit, Repowise or similar free review services before merging, and do not offer that as a merge option."
tags: [ruling]
status: stable
sources:
  - resource: auto-memory no-wait-free-review-bots.md
generated:
  by: claude-sonnet-5-5/agent
  at: "2026-11-08T20:00:00+00:00"
verified:
  - by: human:owner
    at: "2026-11-08T20:00:00+00:00"
---

On 2026-11-08 the owner ruled: Do not wait for CodeRabbit, Repowise or similar free review services before merging, and do not offer that as a merge option.

**Why:** They are free, the owner will never pay for them, and their reviews are only a bonus.

**How to apply:** With the required approvals (reviewer pane PANE-APPROVE, gates), treat pending bot checks as non-blocking; mention in one line at most.
