---
name: herdr-opencode-savant
description: >-
  Use when running temporary advisory dual-pass reviews (D136) via a standing
  read-only OpenCode SubQ Savant 1.4 Free [max] Herdr tab (`--agent plan`):
  Pass 1 `@egm-adversarial-review` on PR plans and Pass 2 `/review` pre-push
  before GHA CI/CD, with automatic fail-open skip on retirement or rate limits.
---

# Temporary OpenCode SubQ Savant 1.4 Free Review (`D136`)

Advisory, fail-open dual-pass review while `opencode/subq-savant-1.4-free` stays available on OpenCode's `$0` free tier (modeled on free GHA bots per `D3` and `D24`; never blocks pushes or merges).

## Guardrails

1. **Always fail open (`D3`, `D24`):** Check availability with `scripts/launch.py probe` first. Skip without blocking if:
   - `opencode/subq-savant-1.4-free` is absent from `opencode models` (`probe` exits `2`),
   - OpenCode hits `"Free usage limit reached"` or HTTP 429, or
   - a Savant pass exceeds a **15-minute** timeout.
   Log any skip reason in `.planning/<PLAN_ID>/reviews/stage1.md` prose.
2. **Model ID vs `#max` variant:** `opencode models` prints bare `opencode/subq-savant-1.4-free`, whereas `opencode mini` selects `[max]` effort via `--model opencode/subq-savant-1.4-free#max`. Always probe the bare ID and launch with `#max`.
3. **Read-only (`--agent plan`) & privacy:** `plan` denies `edit: *` (except OpenCode's internal plan folder), while shell stays active so it can inspect diffs and run checks. Prompts must explicitly forbid editing repository files or mutating git (`checkout`/`switch`/`commit`/`push`), and callers verify `git status --short` afterwards. Never include secrets, tokens, private hostnames, or local `/Users/...` home paths (free-tier requests are non-training but retained for misuse review).
4. **OpenCode `mini` Herdr semantics:**
   - Launch uses `opencode mini --model opencode/subq-savant-1.4-free#max --agent plan` (in `hc ls --json`, `agent` is `"zsh"` and `status` is `null`), so **never** use `hc send --if idle` or wait on OSC 7501 status with `hc wait <tab>`.
   - Complete turns via an explicit `hc send <caller-tab> "savant-done: ..."` instruction in the prompt. Because OpenCode executes `hc send` as a tool call before emitting its final summary, confirm the `esc interrupt` indicator has cleared in `hc read` (or inspect `opencode session export <session-id>`) before reading findings.
5. **EGM discovery (`google/elephant-goldfish-model#644`, `discussions/269`):** OpenCode V2 (`2.4.5+`) has an open upstream PR for plugin/hook support (`#644`); until it lands, OpenCode natively discovers `~/.agents/skills/egm-adversarial-review/SKILL.md`, and `scripts/launch.py` verifies that file is present (`egm_skill_present: true`).

## Setup & Standing Tab (`review-savant`)

Reuse one standing `review-savant` tab in the repository root and reset context with `/new` before each pass to conserve daily free requests:

```sh
python3 ~/.agents/skills/herdr-opencode-savant/scripts/launch.py probe
python3 ~/.agents/skills/herdr-opencode-savant/scripts/launch.py ensure --folder <repo-root>
```

- `probe` exits `0` when listed (`available: true`), `2` when retired/unavailable (fail open).
- `ensure` reuses a live `review-savant` tab only after verifying `foreground.argv` runs `opencode mini --model opencode/subq-savant-1.4-free#max --agent plan` (refuses exit `1` if a same-name tab runs another mode such as `Build`), or opens one via `herdr-app do tab.new --focus false` (falling back to `hc run --bg`).

## Dual-Pass PR Protocol

Reset before every dispatch: send `hc send review-savant "/new"` and verify `new session` via `hc read --lines 15 review-savant`.

### Pass 1 — Plan `@egm-adversarial-review` (every PR plan)

Skip only if the active plan already received a current-session EGM review. Otherwise inspect `hc read` after reset and dispatch:

```sh
hc send review-savant "Load ~/.agents/skills/egm-adversarial-review/SKILL.md and run a read-only @egm-adversarial-review on the execution plan at <abs-worktree>/.planning/<PLAN_ID>/task_plan.md. Never edit files or mutate git. When done, run: hc send $HC_TERMINAL_ID \"savant-done: plan-egm <slug> <verdict>\""
```

Incorporate confirmed plan improvements before implementing.

### Pass 2 — Pre-Push `/review` (before GHA CI/CD)

Run after committing on `wt/<slug>`, **in parallel** with independent Stage 1 review and local ship gates (`gate:pc`, `pr:ship-gates`) before pushing with `~/.local/bin/dotfiles-sanctioned --slot pr:ship`.

`/review` is provided by OpenCode v2's built-in `opencode.command` plugin (no file is needed under `~/.config/opencode/commands/`). Prefix with `/review <wt/slug>` so its built-in review instructions bind to the worktree diff against `origin/main`:

```sh
hc send review-savant "/review <wt/slug> — Read-only review of commit <full-sha> in <abs-worktree> (inspect git -C <abs-worktree> diff <base-ref>...HEAD against ~/.agents/review-standards.md). Never edit files or mutate git. Report findings ranked by severity (critical/high/medium/low/nit) with exact file:line, then run: hc send $HC_TERMINAL_ID \"savant-done: review <slug> <sha8> <verdict>\""
```

Triage findings alongside Stage 1:

- **Confirmed `CRITICAL` / `HIGH` / `MEDIUM`:** Fix before `pr:ship` (within `D110`'s 2-round cap).
- **`LOW` / `NIT`:** File as a follow-up GitHub issue (never leak secrets, private hostnames, or `/Users/...` paths).
- **Stage 1 prose:** Record Pass 1 and Pass 2 Savant verdicts (or fail-open skip reasons) in `.planning/<PLAN_ID>/reviews/stage1.md` prose; `~/.gemini/config/hooks/agy-code-review-guard.py` does not add a hard Savant gate.

## 1-Commit Sunset Runbook

When `scripts/launch.py probe` reports `opencode/subq-savant-1.4-free` is retired (exit `2` permanently):

1. Delete the `herdr-opencode-savant` skill directory (under the repo's managed `.agents/skills/` root) and `tests/test_herdr_opencode_savant.py`.
2. Remove `"~/.agents/skills/herdr-opencode-savant"` from the managed mise `config.toml` (`[dotfile_groups.agents-skills.entries]`).
3. Remove the temporary `D136` bullets from shared `AGENTS.md`, `task-agent-brief/SKILL.md`, `egm-adversarial-review/SKILL.md`, and `docs/shipping/review-and-receipts.md`.
4. In `docs/decisions/decisions-log.md`, set `D136` Status to `superseded` **and** add a new `D<N>` row naming `D136` in its `Supersedes` column (`decisions-log` requires a superseding row).
5. Close the `review-savant` Herdr tab and ship cleanly.
