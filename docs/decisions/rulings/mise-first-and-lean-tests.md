---
type: Owner Ruling
title: mise/jdx-first solutions, /openwiki navigation, latest pins, lean tests
description: Owner rulings of 2026-11-17 for every project - mise/jdx features before other tools (no chezmoi), /openwiki to navigate wikis, latest stable pinned versions, and checks/hooks instead of unnecessary unit tests.
verified:
  by: human:owner
  at: 2026-11-17
sources:
  - chief-of-staff session 880b1d6c, owner message 2026-11-17 (run-skill-generator request)
---

1. **mise/jdx first.** Our projects are mise/jdx projects first. Use mise's own features before any other tool: mise dotfiles (`mise dot`), mise bootstrap, mise environment variables, mise variables (`[vars]`), mise templating, and other mise features (tasks, hooks, lockfile, `mise skills`, daemons via pitchfork). No chezmoi.
2. **Navigate wikis with /openwiki.** Use the openwiki skill (openwiki_search, openwiki_read) to find answers in our wikis before reading sources or the web.
3. **Latest stable pins.** mise-managed tools stay on their latest stable version, pinned (version plus lock).
4. **Lean tests.** Don't add unit tests that a mise/hk doctor check, an hk pre-commit or post-commit hook, or a mise task check can do. The owner has asked for this repeatedly: the slow test suite delays every feature reaching remote main.
5. **Find before building.** Before any custom code, search for existing solutions (repos, Omarchy contributors' dotfiles, vendor features), see wiki/research/2026-11-17-omarchy-dotfiles-prior-art.md.
