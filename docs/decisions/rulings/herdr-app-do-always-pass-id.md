---
type: Owner Ruling
title: "Always pass --id to herdr-app do"
description: "Never run a `herdr-app do` verb to learn its usage; read `herdr-app --skill`"
tags: [ruling]
status: stable
sources:
  - resource: auto-memory herdr-app-do-bare-acts-on-active.md
generated:
  by: claude-sonnet-5-5/agent
  at: "2026-11-08T20:00:00+00:00"
verified:
  - by: human:owner
    at: "2026-11-08T20:00:00+00:00"
---

On 2026-11-07 the owner ruled: Never run a `herdr-app do` verb to learn its usage; read `herdr-app --skill`. Always pass an explicit `--id` and check it against `herdr-app ls` before any close.

**Why:** A bare `tab.close` closed the active tab and killed a working session with 7 in-flight subagents.

**How to apply:** See playbooks/message-a-herdr-tab-safely.md.
