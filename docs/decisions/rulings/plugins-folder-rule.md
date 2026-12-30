---
type: Owner Ruling
title: "Plugin changes need the owner's OK"
description: "No plugin or plugins-folder change without per-change owner OK; one ysk-mod store-file exception."
tags: [ruling]
status: stable
sources:
  - resource: ~/.config/agents/AGENTS.md
generated:
  by: claude-sonnet-5-5/agent
  at: "2026-11-08T20:00:00+00:00"
---

On 2026-11-08 the owner ruled: Never install, uninstall, update, enable, disable or switch the marketplace of a Claude Code plugin, nor change ~/.claude/plugins/**, enabledPlugins or extraKnownMarketplaces, by any route, without the owner's explicit OK for that change. One exception, approved by the owner on 2026-11-08 in the coordinator session: the you-should-know-forward mod may keep its own store file under ~/.claude/plugins/store/ (pruned after 30 days).

**Why:** Plugin state is the owner's home config.

**How to apply:** Reading is fine. When a change is needed, stop, state it, and queue it in decisions-queue.md.
