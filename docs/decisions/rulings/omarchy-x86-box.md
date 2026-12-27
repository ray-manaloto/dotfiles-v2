---
type: Owner Ruling
title: "Omarchy x86 box: shared by every project on this Mac, and a hardened self-hosted runner"
description: "Once Omarchy is set up on the pc, every project gets access to it, and it becomes a GitHub self-hosted runner for all repos, hardened for public ones."
tags: [ruling]
status: stable
sources:
  - resource: owner messages 2026-11-08 ~21:05 local (coordinator session ba38a095)
generated:
  by: claude-opus-5-5/agent
  at: "2026-11-09T03:10:00+00:00"
---

2026-11-08: "once omarchy is setup any project on this mac should have access to the omarchy box / we will also set it up as a github self hosted runner for all projects to use". Scope chosen: "All repos, hardened".

**How to apply:**

- Owner of the setup: windows-desktop lead (session bcd160f2, "Connecting to pc remotely"). Other leads ask it for status.
- Access from the Mac: one documented way for every project (e.g. an SSH host alias plus a mise task that runs a command or a build there); no per-project ad-hoc setups.
- Runner, hardened because dotfiles and the glaze fork are public: public repos run on it only for push / workflow_dispatch / schedule by the owner, never `pull_request` from forks ("require approval for all outside collaborators"); jobs run in ephemeral containers or VMs; a dedicated runner user with no access to the owner's keys or home; labels such as `self-hosted, linux, x64, omarchy`.
- Registering the runner, org/repo settings and workflow changes are owner gates (config and public text) for each lead.

**Amended 2026-11-08 ~21:20 local (windows-desktop lead, checked against GitHub docs and `gh api`):**

- Runner groups are org-only, and extra groups need the GitHub Team plan; ray-manaloto is on Free and personal-account repos can
  only use repo-level runners. So "runner groups by visibility" is replaced by: one org runner whose default group stays
  private-only, plus a separate runner instance and OS user per public repo that needs the box (dotfiles, glaze) at repo
  level, unless the owner upgrades to Team (owner gate).
- Setting name: "Require approval for all external contributors" (the first-time-contributor options can be bypassed by
  one merged typo fix). No workflow on these labels may use `pull_request_target` or `workflow_run` with fork code.
  Approving a fork PR runs its code on the box. Jobs are ephemeral and get no shared Docker socket or shared dirs.
- GitHub still recommends private-only runners; the owner's "all repos, hardened" ruling accepts that risk.
- Owner gates: `gh auth refresh -s admin:org`, Team plan or not, per-repo settings and workflow changes. The
  windows-desktop lead asks them when Omarchy is up (a day or more away as of 2026-11-08).
