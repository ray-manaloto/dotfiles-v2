---
type: Ruling
title: "Who chief-of-staff is, and how to reach it"
description: "Since 2026-11-12 22:00 chief-of-staff runs interactively in herdr space chief-of-staff, tab chief-of-staff (t2fw), session 880b1d6c. Reach it by native SendMessage to chief-of-staff."
tags: [ruling, herdr, identity]
status: active
---

**Current (2026-11-12 ~22:00, owner chose "Resume it in a tab"):** the background session was stopped, and session 880b1d6c now runs interactively in space **chief-of-staff**, tab **chief-of-staff**, terminal **t2fw** (`claude --resume 880b1d6c --name chief-of-staff`). The owner's former separate session in t2fw (77da3565) is no longer running. Restart chief-of-staff like a lead: /exit in that tab, then `claude --resume chief-of-staff "/herdr-startup rolling"`. Never `claude respawn`. Its HC_TERMINAL_ID is now correct. Other sessions still message it only by SendMessage to `chief-of-staff`; services write state files.

History below.

Recorded 2026-11-12 ~22:05, after disk-watch (dotfiles #648) chose its alert target by the herdr label "chief-of-staff / chief-of-staff". That label was on t2fw, the owner's interactive session, which held the owner's unsent "merge #648" draft.

- **chief-of-staff** is the Claude Code background (daemon) session `880b1d6c`, named `chief-of-staff`. It has **no herdr tab**. Restart: `claude respawn 880b1d6c`. Open it: `claude attach chief-of-staff`.
- **t2fw** is the owner's own interactive Claude session (77da3565). Its tab and space were renamed from "chief-of-staff" to **"owner"** on 2026-11-12 ~22:00.
- **Reach chief-of-staff only by native `SendMessage` to `chief-of-staff`.** Never `hc send` to t2fw, and never find chief-of-staff by a herdr `where` label.
- A service that cannot call SendMessage (launchd, pitchfork) writes a state file that the chief-of-staff check-in reads. disk-watch uses `~/.local/state/dotfiles/disk-watch/alert.json`.
- Older lane and history lines that say "chief-of-staff t2fw" or "owner direction via t2fw" are dated history. The owner typed in t2fw; it was never the coordinator's own address after 2026-11-12.
- `hc send` from chief-of-staff carries `HC_TERMINAL_ID=t2fw` only because the daemon has no terminal of its own. A Codex or OpenCode tab that replies with `hc send` reaches the owner's tab, so ask them to reply in their own screen or a file instead.
