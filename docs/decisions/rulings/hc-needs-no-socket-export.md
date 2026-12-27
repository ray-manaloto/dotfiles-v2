---
type: Owner Ruling
title: Call hc plainly; no HC_SOCKET export or sandbox wrapper
description: Since the 2026-11-08 cutover the core is on the default socket, so hc needs no HC_SOCKET export and no sandbox-exec wrapper.
generated:
  by: claude-opus-5-5/agent
  at: 2026-11-08T21:00:00+00:00
verified:
  by: human:owner
  at: 2026-11-08
sources:
  - coordinator session, owner question 2026-11-08 ("why do we need this export?")
---

Call `hc ...` directly. The herdr-core core runs on the default socket (`~/.local/state/herdr-core/default/default.sock`) since the cutover, and herdr tabs also set `HC_SOCKET` themselves. The `export HC_SOCKET=...` prefix and the `sandbox-exec ... hc` wrapper were cutover-era safeguards and are now noise.
