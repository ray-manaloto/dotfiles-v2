---
type: Owner Ruling
title: "100% coverage stays, met smarter"
description: "Keep 100% line and branch coverage, checked when that package's Python changes, and meet it smarter: (1) delete or simplify an unreached line before t"
tags: [ruling]
status: stable
sources:
  - resource: ~/dev/tmp/fix-herdr/recovery-review/recommendations.md
  - resource: ~/dev/tmp/fix-herdr/recovery-review/test-speed-plan.md
generated:
  by: claude-sonnet-5-5/agent
  at: "2026-11-08T20:00:00+00:00"
---

On 2026-11-08 the owner ruled: Keep 100% line and branch coverage, checked when that package's Python changes, and meet it smarter: (1) delete or simplify an unreached line before testing it; (2) every test names the real breakage it catches; (3) a short reviewed exclusion list for untestable lines.

**Why:** The owner doubts some tests' value ("process more than anything useful").

**How to apply:** Reviewer rejects tests that do not name a breakage. The rules go into AGENTS.md in PR 2g.
