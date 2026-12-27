---
type: Ruling
title: "Machine-to-machine traffic goes over Tailscale only"
description: "Mac, the PC and any later machine talk over the tailnet; the LAN is a closed break-glass path."
tags: [ruling, network, ssh, tailscale]
status: active
---

**Owner ruling, 2026-11-11 about 11:30, given to windows-desktop-lead (t2cv) through AskUserQuestion.**

All traffic between the owner's machines (the Mac, the pc PC, and any machine added later) goes over
Tailscale. The LAN is only a break-glass path. It stays closed and is opened by hand, at the machine itself, when
Tailscale is down.

The reasons, the rollout table and two later owner-approved additions: [left out of this public copy].

## For every lane

- **Reach a machine by name.** Use `ssh pc`, never a LAN IP. Those names go over the tailnet, and nothing changes on your side.
- **Don't open LAN ports.** Never open a LAN port or add a LAN firewall allow rule between the machines. Use only `pc-lan` for break-glass, and only when the owner says Tailscale is down.
