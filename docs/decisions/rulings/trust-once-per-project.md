---
type: Owner Ruling
title: Trust a project once for every coding agent; its worktrees just work
description: Trust is granted once per project for all coding agents (Claude Code, Codex, others), and every git worktree or branch spawned from it must work with no prompt.
generated:
  by: claude-opus-5-5/agent
  at: 2026-11-08T22:00:00+00:00
verified:
  by: human:owner
  at: 2026-11-08
sources:
  - coordinator session, owner answer 2026-11-08 during the mod rollout
  - https://github.com/ray-manaloto/dotfiles/issues/587
---

> **Replaced in dotfiles-v2:** restated and widened by D37 (also containers, the VM and pc).

"Trust should only be done once for all coding agents per project; any git worktrees/branches spawned from that should always just work; we are trying to make our workflow as autonomous as possible."

How to apply: until #587 lands, an agent that hits a trust dialog in a worktree of an already-trusted project may accept it without asking. #587 (trust at /work setup, covering worktrees for Claude Code and Codex) carries this ruling and goes into the queue after the test-speed lane.
