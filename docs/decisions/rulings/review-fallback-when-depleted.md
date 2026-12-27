---
type: Ruling
title: "Reviewer fallback while a harness subscription is depleted"
description: "When Codex (or another harness we depend on) is out of quota, a fresh read-only Claude subagent gives the PANE-APPROVE instead."
tags: [ruling, review, commit]
status: active
---

> **Replaced in dotfiles-v2:** by D11 and D230 (independent Stage 1 review; the AI with allowance left reviews before a push).

Owner ruling (2026-11-09 ~22:4x, relayed by glaze-fix-lead (t26h), settled with the chief of staff):

- Codex, Antigravity, OpenCode and other paid harnesses are a bonus, not required. When the reviewer's harness is
  depleted (Codex: 1% until Nov 13 23:14), the commit/PR gate is relaxed as below. When quota returns, go back to
  the Codex reviewer pane.
- Fallback reviewer: a **Claude subagent in the author's own session** (no new tab, to save tokens), with:
  - a fresh context: its prompt holds only the worktree path, "review the staged diff" (or the PR title/body
    file), the fingerprint from `repotools pane-fingerprint` / `pr-fingerprint`, and the repo's review rules. Never
    the author's reasoning, conclusions or "it's fine because".
  - truly read-only tools. Explore and Plan can still run shell commands, so don't rely on them. Write the staged
    diff to a file first (`git diff --staged > <scratchpad>/review.diff`) and give the path; use an agent type whose
    tools are only Read, Grep and Glob (e.g. `egm:egm-codebase-details` or `egm:egm-design`). Amended 2026-11-10 by
    the chief of staff after a side note showed Explore/Plan have Bash.
  - its last line `PANE-APPROVE <fingerprint>` or a list of findings. Findings are fixed and the subagent is run
    again (fresh), at most one more round unless the change is risky.
- Large reviews (over ~1,000 changed lines) still fan out per AGENTS.md.
- The author states in the commit message trailer or PR body that the fallback reviewer was used, and why.
- Global AGENTS.md ("Commit and pull-request approval", "Cross-review") and repotools, if needed, change through a
  dotfiles-lead (t26j) PR, itself reviewed under this fallback.

Trade-off accepted: same model family as the author, so it shares more blind spots than Codex; the subagent's
output lands in the author's transcript, so this catches mistakes, not a forger (same as the pane gate).
