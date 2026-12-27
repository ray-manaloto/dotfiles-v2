---
type: Ruling
title: "Don't wait for a depleted subscription or service"
status: active
---

> **Replaced in dotfiles-v2:** the pane-approval method, by D11 and D230. Not waiting for a depleted service stands (D3).

Owner, 2026-11-11 ~10:55, relayed by windows-desktop-lead (t2cv): if Codex or any other subscription or service is out of tokens, don't wait for it. Move forward with a Claude-only solution where needed. This applies to every lead and every child.

How it applies to commits (windows-desktop's method):

- A read-only Claude fallback reviewer ([review-fallback-when-depleted](review-fallback-when-depleted.md)) gives `PANE-APPROVE` on the exact `repotools` fingerprint, and the commit message says that the fallback reviewer approved it.
- Where a repo hook requires the Codex pane (dotfiles commit-msg `pane-approval`), skip only that one step with `HK_SKIP_STEPS=pane-approval`. Every other hook still runs, including the pre-push privacy scan.

Owner confirmed (2026-11-11 ~11:2x): yes, skip only the `pane-approval` step. The Claude fallback reviewer runs as a **subagent of the committing session** (read-only: Read, Grep and Glob, given only the diff and the fingerprint), **not as a new herdr tab or pane**. This saves tokens. A herdr reviewer pane is only for Codex.

## python-review step (dotfiles), owner 2026-11-11 ~11:45 via dotfiles-lead (two AskUserQuestion answers)

A dotfiles commit that touches python/ also meets the pre-commit step `python-review`, which needs a Codex `review:python` stamp. While Codex is out, the Claude fallback reviewer also checks the staged python/ files against CODING_STANDARDS.md (the brief review:python gives Codex), the commit message says so, and the commit runs with `HK_SKIP_STEPS=pane-approval,python-review`. Every other step still runs.

## PRs (dotfiles), owner 2026-11-11 ~12:10 via dotfiles-lead (AskUserQuestion)

While Codex is out, a dotfiles PR opens with `gh pr create --title ... --body-file ...` after the Claude fallback subagent approves the exact title and body (leak and session-link check). The push runs the pre-push privacy scan first. The body says the fallback reviewer approved it. Claude's settings ask the owner before each `gh pr` write.
