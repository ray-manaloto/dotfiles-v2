---
type: Owner Ruling
title: "Prefer modern native tools over Python re-implementations"
description: "Always prefer modern native tools (Rust, C++, C or Zig) and hk builtins for checks, over Python test code that re-implements them."
tags: [ruling]
status: stable
sources:
  - resource: ~/dev/tmp/fix-herdr/recovery-review/test-speed-plan.md
generated:
  by: claude-sonnet-5-5/agent
  at: "2026-11-08T20:00:00+00:00"
---

On 2026-11-08 the owner ruled: Always prefer modern native tools (Rust, C++, C or Zig) and hk builtins for checks, over Python test code that re-implements them.

**Why:** Core concern: tests were built that serve no real purpose.

**How to apply:** Inside each root PR 2: wire the hk builtin or native tool, delete the Python module and its tests, collapse defensive branches.
