---
type: Ruling
title: "knowledge-base-v2 changes go through PRs"
description: "No direct pushes to main in knowledge-base-v2; use branches, repotools pr-create and the owner's merge sentence."
tags: [ruling, git]
status: superseded
superseded_by: knowledge-base-v2-auto-merge.md
---

Owner, 2026-11-11 ~14:40 (chief-of-staff AskUserQuestion). free-models-lead (t2d5) had pushed 9572825 and 0cf73a1 straight to knowledge-base-v2 main, after fallback reviews but with no PR.

- From now on, knowledge-base-v2 works like every other lane: a branch, `repotools pr-create` (fallback review while Codex is out), and the owner's "merge #N". There are no direct pushes to main.
- The two commits already pushed stay; there's no revert.

Note: the direct pushes rested on an owner answer of 2026-11-10 ("Keep it, push after review"). It was kept only in free-models-lead's memory, never in a ruling file. This ruling supersedes it. free-models-lead's memory now records PRs-only. The calibration run waits for the top-level brainstorm (owner's choice, 2026-11-11).

**Superseded 2026-11-12 for merges** by [knowledge-base-v2-auto-merge](knowledge-base-v2-auto-merge.md). The no-direct-push and PRs-only parts still hold; only the owner's "merge #N" step was replaced.
