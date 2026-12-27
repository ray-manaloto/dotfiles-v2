---
type: Ruling
title: "The owner's 'merge #N' is the merge OK"
description: "When the owner tells a lead to merge a named PR, the lead merges it once after a SHA and checks guard, with no second question."
tags: [ruling, merge]
status: active
---

> **Replaced in dotfiles-v2:** by D103 and D167 (the lead merges a READY pull request with `pr:finish`).

Owner ruling (2026-11-09 ~20:1x, proposed by dotfiles-lead (t26j)):

- When the owner tells a lead "merge #N", or says #N is merged while GitHub still shows it OPEN, that sentence is
  the explicit OK. No second AskUserQuestion.
- The lead then runs the merge once: `gh pr merge N --merge --match-head-commit <sha>`, only after checking that the
  PR head equals the reviewer-approved (PANE-APPROVE) commit and that the checks pass. If either fails, it stops and
  tells the owner why.
- Only the PR the owner named. Never infer a merge from other wording.
- dotfiles drops `Bash(gh pr merge *)` from its `.claude/settings.json` ask list through a reviewed PR
  (dotfiles-lead). PR create, edit, comment and review, and issue writes, stay on ask.
- After a merge, fast-forward main as usual.
