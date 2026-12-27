---
type: Ruling
title: "All mise tools are user/global"
status: active
---

> **Replaced in dotfiles-v2:** the exception for repositories that keep their own `[tools]` list, by D205 (no exception for project tools).

Owner, 2026-11-11: every mise tool is declared at user/global scope, in the dotfiles global mise config (`unix/home/.config/mise/config.toml`), not in a project's `mise.toml` `[tools]`. Changes go through dotfiles-lead: [tool-and-global-changes-via-dotfiles-lead](tool-and-global-changes-via-dotfiles-lead.md).

Each lead lists its repos' project-level mise tool pins and sends them to dotfiles-lead (t2c5), which moves them to the global config in a PR. A lead removes its project pins only after that PR lands.

Open question for dotfiles-lead to raise with the owner: the exceptions, such as CI images that have no user config, or a repo that needs a different version than the global one.

## Exceptions, owner ruling 2026-11-11 (via dotfiles-lead, AskUserQuestion)

1. **CI/Docker images keep their own pinned tool lists, with a drift check.** Covers glaze `.github/workflows/orchestra-gen.yml` (inline mise_toml), hft `tools/toolchain/mise.toml` (Linux toolchain image) and the PC runner `omarchy/runner/Dockerfile`. A check fails when a listed version differs from the dotfiles global config. dotfiles-lead builds the check as a shared task; each repo wires it in.
2. **hft's lock check follows the image list.** hft keeps a repo `mise.lock` only for the image's tools; `tools/toolchain/check.py` is unchanged. Mac dev tools come from the global config and its lock.
3. **Repos that run CI keep a minimal `[tools]` list** for their jobs (gha-slot warm reads it unchanged), with the same drift check as point 1. Example: cpp-utilities.
4. **freellmapi: delete the clone** `~/dev/tmp/free-models/work/freellmapi` (unused); no exception.

Everything else moves to the global config: dotfiles-lead's PR adds jactionlint 2.4.0, aqua:owenlamont/ryl 0.28.0, pipx:check-jsonschema 0.38.2 and aqua:jackchuka/mdschema 0.15.7. Leads remove their dev-only pins after that PR lands.
