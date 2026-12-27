---
type: Ruling
title: "One secrets pattern for harnesses, MCP servers and CLI tools"
status: active
---

Owner, 2026-11-11, after research in `research/secrets-2026-11-11/` (SYNTHESIS.md):

- **Store:** Doppler is the only store, read through a read-only, config-scoped, expiring service token that is age-encrypted in fnox with `env=false`. Only dotfiles-lead's `secret:set` path writes, using a separate write token that agents never get.
- **One fnox profile per consumer**, injected with `fnox exec -P <profile> --no-defaults -- <cmd>`:
  - harnesses: `agent-claude`, `agent-codex`, `agent-opencode`, `agent-gemini`;
  - MCP servers: `mcp-<name>`;
  - CLI tools: `cli-<name>`.
  Shared groups such as `free-models` are stacked into a profile by inheritance.
- **Launch:** mise `[wrappers]` for every harness and wrapped CLI tool. MCP server `command`s run through `fnox exec -P mcp-<name>`. OpenCode uses `{env:VAR}`, never `{file:}`.
- **Enforcement:**
  - Claude PreToolUse guard hooks block secret-shaped content in Edit and Write, and bare `export KEY=`.
  - betterleaks runs in hk.
  - A doctor/hk check fails on: plaintext key files (`~/.secrets`, `.env`, fnox backups), a literal key in any config, a wrapped binary that isn't first on PATH, or a key read outside its profile.
- **Cleanup:** [left out of this public copy].
- The `fnox proxy --sandbox` pilot is not chosen for now.

Builder: dotfiles-lead (t2c5), test-first, through its normal PR flow.
