---
type: Owner Ruling
title: "One lane at a time"
description: "Run one lane at a time"
tags: [ruling]
status: stable
sources:
  - resource: ~/dev/tmp/fix-herdr/recovery-review/recommendations.md
generated:
  by: claude-sonnet-5-5/agent
  at: "2026-11-08T20:00:00+00:00"
---

> **Replaced in dotfiles-v2:** by D152 (admission follows measured load, not a count).

On 2026-11-08 the owner ruled: Run one lane at a time. Everything else in dotfiles pauses until the priority lane (test speed) is done.

**Why:** The diagnosed root problem was too many things running in parallel without progress.

**How to apply:** Do not start a second dotfiles lane or tab while the test-speed lane is open. Park new ideas in decisions-queue.md.

> **2026-11-13, owner:** superseded **for cpp-standard only** by [cpp-standard-level-1-2026-11-13](cpp-standard-level-1-2026-11-13.md). Still in force for every other project ([cpp-standard-isolated-2026-11-13](cpp-standard-isolated-2026-11-13.md)).
