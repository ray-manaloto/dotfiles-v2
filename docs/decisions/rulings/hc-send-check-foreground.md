---
type: Owner Ruling
title: "Check the foreground before hc send"
description: "Before `hc send`, confirm with `hc get <t> --json` that the foreground program is the agent, not a shell"
tags: [ruling]
status: stable
sources:
  - resource: auto-memory hc-send-check-foreground.md
generated:
  by: claude-sonnet-5-5/agent
  at: "2026-11-08T20:00:00+00:00"
verified:
  - by: human:owner
    at: "2026-11-08T20:00:00+00:00"
---

On 2026-11-07 the owner ruled: Before `hc send`, confirm with `hc get <t> --json` that the foreground program is the agent, not a shell. The `agent` field in `hc ls` can be stale.

**Why:** A notice was typed into zsh and a backticked command in it ran.

**How to apply:** Filter recipients by live foreground; avoid backticks and angle brackets in sent text.
