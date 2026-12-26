---
type: Owner Ruling
title: Remote Control stays on for every lead
description: Every lead keeps phone access through Remote Control; a workflow may toggle it off and on only when the re-enable is stable and verified, and research must test the RC-keeping option first.
verified:
  by: human:owner
  at: 2026-11-19
sources:
  - chief-of-staff session 880b1d6c, owner answer 2026-11-16 to the roll-restart retro question ("Record it (Recommended)")
  - owner, 2026-11-16: "i dont want to lose phone access to the leads, so i dont want to disable remote control"
  - >-
    owner, 2026-11-19, in the queued-restart grill (roadmap-grill t33b), relayed to chief-of-staff: "it is ok to disable/enable it as part of a workflow as long as it is stable and verified to be re-enabled"; the 2026-11-16 "even briefly" wording was a misunderstanding
---

Every lead session keeps Remote Control on, so the owner can reach it from the phone.

Amended 2026-11-19: a workflow step may turn Remote Control off and back on (for example the queued-restart mod: RC off, `/restart`, RC on) only when the re-enable is stable and verified by a check after the step. A step that cannot prove Remote Control came back is a failure to report, not a success. No plan or setting change may leave Remote Control off.

A research brief that touches session restarts or launch flags must test the option that keeps Remote Control first, and report it before offering any option that drops it.

Known-good paths (tested 2026-11-16): an interactive session with `remoteControlAtStartup: true` reconnects after exit and `claude --resume`; a background session started with `claude --bg --remote-control <name>` shows on the phone and kept it through `claude respawn`. A stop and relaunch of a background session archives the old phone conversation and opens a new one.
