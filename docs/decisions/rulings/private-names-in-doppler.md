---
type: Owner Ruling
title: "Private names live in Doppler, never in tracked text"
status: active
---

Owner, 2026-11-12 (via dotfiles-lead t2c5): any name we do not want public (machine names, hostnames, LAN addresses, tailnet names, account or org names, private project names) is stored in Doppler and never written into a tracked file, commit message, PR, issue or comment. Files that need such a value become templates that read it at apply time. Public text names only a role, e.g. "the PC". New values go in with `mise run secret:set NAME` (value piped, never an argument), never `fnox set`. A dedicated fnox profile for these values is being designed by dotfiles-lead; its name and how-to follow.

## Log

- 2026-11-12 12:0x: relayed by chief-of-staff (t2fw) to every lead, each to relay to its workers.

## Owner clarification 2026-11-12 (~17:00)

The goal is forward-looking only: store sensitive and configurable values in Doppler and keep new tracked text free of them. The rest: [left out of this public copy].
