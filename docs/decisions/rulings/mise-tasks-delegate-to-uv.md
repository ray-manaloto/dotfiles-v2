---
type: Owner Ruling
title: "Every action is a mise task that delegates to uv"
description: "Every action is a mise task that delegates to uv"
tags: [ruling]
status: stable
sources:
  - resource: ~/dev/tmp/fix-herdr/recovery-review/recommendations.md
  - resource: ~/dev/tmp/fix-herdr/recovery-review/test-speed-plan.md
generated:
  by: claude-sonnet-5-5/agent
  at: "2026-11-08T20:00:00+00:00"
---

On 2026-11-08 the owner ruled: Every action is a mise task that delegates to uv. Track timings with mise 2026.11.3 `mise run --affected`, `mise tasks history`, `mise tasks log`.

**Why:** Uniform entry points, measurable timings, and affected-only runs.

**How to apply:** Add `sources` to each task so `--affected` can select it; recommend better approaches where they exist.
