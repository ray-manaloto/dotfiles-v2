---
type: Owner Ruling
title: cpp-standard takes over dotfiles (planned migration)
description: Owner ruling 2026-11-17, relayed by cpp-standard-lead - dotfiles migrates into cpp-standard in planned steps; new machine-setup changes land in cpp-standard; dotfiles keeps applying on the Mac until the switch, then is archived.
sources:
  - cpp-standard-lead message to chief-of-staff, 2026-11-17 (owner ruling in its tab)
---

> **Replaced in dotfiles-v2:** by D39, D97 and D205 (environments, harness settings and tools live in dotfiles-v2; cpp-standard is archived).

Steps (extending cpp-standard's machine-bootstrap-migration.md, cs:D139/cs:D141):

1. Inventory dotfiles' tracked files: move / keep elsewhere / drop (read-only).
2. The Mac's global config ([dotfiles] entries, tailnet SSH file, agent rules) into cpp-standard as a `mac` env: `mise -E mac bootstrap --from <cpp-standard repo>`.
3. The python tools (repotools, workflowtools, doctors).
4. Archive dotfiles (owner action).
Until the switch, dotfiles stays the one that applies on the Mac; dotfiles-lead finishes in-flight work and hands the rest to cpp-standard-lead. Related: macos-development-environment is sunset (plugins uninstalled, checkout in ~/dev/archive.noindex, GitHub archive by the owner).
