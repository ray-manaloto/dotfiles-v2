---
type: Ruling
title: "Dotfiles lead is the only installer"
description: "Only the dotfiles lead session installs software on this Mac; other leads send install needs to it."
tags: [ruling]
status: stable
---

On 2026-11-08 the owner ruled (relayed by workspace-build-41 t23s, then confirmed in the dotfiles lead's AskUserQuestion): only one session installs software on this Mac, and that session is the dotfiles lead. Other leads and workers install nothing. They send each install need to the dotfiles lead.

**Why:** untracked installs drift from the dotfiles config. The same day, a half-done llvm/lld/lldb upgrade broke //home:test.

**How to apply:** the dotfiles lead asks the owner per install (recommendation first), then lands it in the dotfiles config (mise / brew pins, DL-595) instead of a bare install. First case, 2026-11-08: the hft ticket 38 Mac rows need robin-map and parallel-hashmap. Owner: no install now; tickets 42 and 31 own those rows.

- 2026-11-08 22:0x: glaze-fix lead t26h is building clang-p2996 at 562409c (owner-approved; //p2996:source and :build, 12 jobs, hours). It hands the install and verify steps to the dotfiles lead; current is f17c8d6c...-46684ffb79c9. It also did the llvm 23.1.4 -> 23.1.5 Homebrew upgrade earlier.
- 2026-11-08 22:56 CST: dotfiles lead installed clang-p2996 562409c (owner OK). Install-time verify and a second verify both passed; previous build f17c8d6c...-46684ffb79c9 kept.

## Heads-up before toolchain changes (2026-11-09)

hft-challenges-prototype-5c hard-codes `clang23_1_4` (mise conda:clangxx), `clangp2996_f17c8d6c` (via
`~/.local/share/p2996/current`) and `/opt/homebrew/opt/llvm/bin`. The 2026-11-08 22:56 p2996 install broke four
hft configure rows. Before any llvm, p2996 or conda:clangxx change, message hft-challenges-prototype-5c so it
can schedule its re-pin. This is a heads-up, not a gate. hft will later read versions from dotfiles `[vars]`.

**Keep the asdf-clang-p2996 path (2026-11-09):** do not remove `~/.local/share/mise/installs/asdf-clang-p2996/f17c8d6c…` yet.
hft still resolves p2996 through it: 13 gitignored CMakeUserValues.json files (including the workspace-build worktree, which is in use), ticket 18's setup doc, and the profile
catalogue. It can go after hft's re-pin item (a) lands and those 13 files are re-rendered. The hft lead will say when.

## freellmapi for free-models-lead (t26n) — 2026-11-09

The owner approved it, using mise's per-project versions. The clone `~/dev/tmp/free-models/work/freellmapi` (7f3fece) now has a
`mise.toml`: node 24.22.1 (already installed), HOST=127.0.0.1 and PORT=3001 (the server's default `::` binds every interface),
`[deps.npm] run = "npm ci"` and a `dev` task. The file is trusted with `mise trust`, and `mise deps install npm` added 836 packages.
npm blocked fsevents' install script (allowScripts), and better-sqlite3 loads. npm audit reports 37 vulns (4 critical); they were
not reviewed. Nothing global changed. Start it with `mise run dev` in that folder. The owner also approved deleting the leftovers
from t26n's earlier Docker run: container, image and volume.

- 2026-11-09: t26n deleted the Docker leftovers by name (container freellmapi-freellmapi-1, image
  ghcr.io/tashfeenahmed/freellmapi:latest, volume freellmapi_freellmapi-data) and checked they are gone. No prune.

## Exception: Docker Desktop recovery (owner, 2026-11-09)

The owner confirmed, through the chief of staff's AskUserQuestion, that any agent whose `docker version` can't reach the
engine (context desktop-linux) may run `docker desktop start`, without asking and without going through the dotfiles
lead. Amended the same day (owner chose "start-only"): no agent runs `docker desktop update` without the owner's OK,
because dotfiles pins Docker Desktop (4.97.0, while 4.98.0 was already installed by an unreviewed update; the pin bump
to 4.98.0 is queued with the Docker mise tasks). Starting Docker is the only exception to this ruling. The protocol is in
`leads/_common.md` (not imported) ("Docker Desktop down"); the dotfiles lead turns it into global mise tasks
(decisions-queue.md).

- 2026-11-09: installed github:microsoft/vcpkg-tool 2026-10-29 globally from the dotfiles config (#594, eec9590) on the owner's instruction; VCPKG_ROOT from mise [env]. The same digest was already in the installs folder from earlier work, so mise reused it. For glaze-fix-lead (t26h).

> **2026-11-13, owner:** superseded **for cpp-standard only** by [cpp-standard-level-1-2026-11-13](cpp-standard-level-1-2026-11-13.md). Still in force for every other project ([cpp-standard-isolated-2026-11-13](cpp-standard-isolated-2026-11-13.md)).
