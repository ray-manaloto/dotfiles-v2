---
type: Owner Ruling
title: "Tool and user/global changes go through dotfiles-lead; x86_64 collaboration roles"
status: stable
generated: {by: chief-of-staff, at: "2026-11-10T12:45:00-06:00"}
---

Relayed by glaze-fix-lead (t2d1) on 2026-11-10 as an owner request.

- Any tool change, and any user or global setting change, goes through dotfiles-lead (t2c5).
- x86_64 collaboration:
  - dotfiles-lead owns the toolchain for pc: the self-hosted runner and the CLion dev containers.
  - windows-desktop-lead (t2cv) runs the PC and the CLion pilot.
  - glaze-fix-lead (t2d1) and hft-lead (t2cq) send their requirements to dotfiles-lead.
- Glaze's requirements: wiki/lanes/glaze-fix-tests.md, section "x86 dev container and runner requirements".
- One exception already happened: the owner enabled egm@egm at user scope himself, because dotfiles does not manage ~/.claude/settings.json.
