---
type: Owner Ruling
title: "Claude-to-Claude messages use native SendMessage; hc for everything else"
status: active
---

Owner, 2026-11-12: Claude sessions message each other with Claude Code's native cross-session messaging (SendMessage to a ListAgents name; reply to the from= address; notify_when_idle instead of polling). hc stays for launching tabs (herdr-app tab.new), reading screens (hc read), answering dialogs, and for OpenCode and Codex tabs (cpp-core / 1, Codex reviewers), which native messaging cannot reach. Reason: hc send types into prompt boxes (ghost text, dialogs, shell foregrounds). Tested 2026-11-12 with herdr-ledger-lead: delivered as a normal message, no approval prompt, reply worked.

Session names (ListAgents) for the leads: chief-of-staff, dotfiles-lead, hft-lead, windows-desktop-lead, glaze-fix-lead, free-models-lead, herdr-ledger-lead, ysk-mod-16 (tab ysk-mod-v2), code-modernization-38 (tab code-mod), glaze-spike-orchestra-44 (tab glaze-gen-brainstorm). Run ListAgents to confirm; names can change on restart.
