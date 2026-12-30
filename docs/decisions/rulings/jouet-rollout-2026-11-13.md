---
type: Owner Ruling
title: "jouet rollout (2026-11-13)"
description: "jouet hooks: Claude global now, cpp-standard as pilot project, OpenCode set up for cpp-core too; dotfiles-lead does it."
tags: [ruling, jouet, agents]
status: active
---

Owner, 2026-11-13, answering the questions on research/JOUET-PROPOSAL-2026-11-13.md:

- **Rollout:** "global now / cpp-standard is the pilot project". `jouet setup claude --global` plus jouet-init in cpp-standard.
- **Harnesses:** Claude only, "but have cpp-core which is in opencode also get setup w it / it is running a free smaller model, so i want to see if jouet can help improve those models from making mistakes". `jouet setup` has no OpenCode harness, so dotfiles-lead researches the route (agents-md skill text or an OpenCode plugin).
- **Who:** dotfiles-lead (sole installer).
- Not now: Codex, Gemini, `--deny-unused`, `--compact-window`.
