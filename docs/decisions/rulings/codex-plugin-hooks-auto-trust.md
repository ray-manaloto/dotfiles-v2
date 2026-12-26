---
type: Ruling
title: "Codex plugin hooks: unattended updates and auto-trust"
status: active
---

> **Replaced in dotfiles-v2:** the hand-trust of repo hooks, by D18 and D37 (trusted once per project).

Owner, 2026-11-10: installed Codex plugins are trusted, and their updates may land unattended. Each marketplace stays on latest or on a stable tag, as the owner chose for it. This replaces the Oct 24 hand-trust rule (DL-556/557) for **plugin-sourced hooks of enabled plugins only**. User, project and repo-local hooks are still trusted by hand. A hook the owner disabled stays disabled.

Mechanism: trust goes through Codex's own app-server RPC (`hooks/list` + `config/batchWrite`), never through a hand-written or recomputed hash. dotfiles-lead builds it; brief in research/BRIEF-dotfiles-lead-codex-plugin-auto-trust.md.
