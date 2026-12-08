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
3. **Read-only (`--agent plan`) & privacy:** `plan` denies `edit: *` (except OpenCode's internal plan folder), while shell stays active so it can inspect diffs and run checks. Prompts must explicitly forbid editing repository files or mutating git (`checkout`/`switch`/`commit`/`push`), and callers verify `git status --short` afterwards. Never include secrets, tokens, private hostnames, or local home-directory paths (free-tier requests are non-training but retained for misuse review).
4. **OpenCode `mini` Herdr semantics:**
   - Launch uses `opencode mini --model opencode/subq-savant-1.4-free#max --agent plan` (in `hc ls --json`, `agent` is `"zsh"` and `status` is `null`), so **never** use `hc send --if idle` or wait on OSC 7501 status with `hc wait <tab>`.
   - Complete turns cleanly per caller harness: on targets that accept `hc send` (`agy`, `codex`), instruct Savant to run `hc send <caller-tab> "savant-done: ..."`. On **Claude Code** callers (`$HC_TERMINAL_ID` running `claude`), **never** inject `hc send` or `agent-send` text into the Claude tab (focused subagent views swallow text per `task-agent-brief`); omit the `hc send` instruction from the prompt and poll `hc read "$SAVANT_TAB"` / `opencode session export <session-id>` instead. Because OpenCode executes `hc send` before printing its final summary, always wait until the `esc interrupt` indicator clears in `hc read "$SAVANT_TAB"` before reading findings.
5. **EGM discovery (`google/elephant-goldfish-model#644`, `discussions/269`):** OpenCode V2 (`2.4.5+`) has an open upstream PR for plugin/hook support (`#644`); until it lands, OpenCode natively discovers `~/.agents/skills/egm-adversarial-review/SKILL.md`, and `scripts/launch.py` verifies that file is present (`egm_skill_present: true`).

## Setup & Standing Tab (`review-savant`)

Reuse one standing `review-savant` tab in the repository root and reset context with `/new` before each pass to conserve daily free requests:

```sh
python3 ~/.agents/skills/herdr-opencode-savant/scripts/launch.py probe
ENSURE_OUT="$(python3 ~/.agents/skills/herdr-opencode-savant/scripts/launch.py ensure --folder <repo-root>)"
SAVANT_TAB="$(printf '%s\n' "$ENSURE_OUT" | jq -re '.terminal')"
```

- `probe` exits `0` when listed (`available: true`), `2` when retired/unavailable (fail open). Always capture `ensure` output before extracting `.terminal` (`jq -re '.terminal'`) so exit `1`/`2` fails open cleanly instead of assigning `"null"`.
- `ensure` reuses a live `review-savant` tab in the same `--folder` only after verifying `foreground.argv` runs `opencode mini --model opencode/subq-savant-1.4-free#max --agent plan` (refuses exit `1` if `hc get` fails, cwd mismatches in the same space, or the tab runs another mode such as `Build`), or opens one via `herdr-app do tab.new --focus false` (falling back to detached `hc run --bg --no-parent --outlive-parent --json`).
- Always address the returned `$SAVANT_TAB` terminal ID (`t...`): `herdr-app tab.new` sets the tab title (`where`), leaving terminal `.name` unset (`null`), so `hc send review-savant` fails.

## Dual-Pass PR Protocol

Reset before every dispatch: send `hc send "$SAVANT_TAB" "/new"` and verify `new session` via `hc read --lines 15 "$SAVANT_TAB"`.

### Pass 1 — Plan `@egm-adversarial-review` (every PR plan)

Keep paths relative to `<repo-root>` (`../<worktree-dir>`) so local home-directory paths never enter free-tier prompts. For `agy`/`codex` callers, include the `<caller-tab>` callback below; omit the `hc send` sentence for Claude Code callers and poll `hc read "$SAVANT_TAB"` instead:

```sh
hc send "$SAVANT_TAB" "Load ~/.agents/skills/egm-adversarial-review/SKILL.md and run a read-only @egm-adversarial-review on the execution plan at ../<worktree-dir>/.planning/<PLAN_ID>/task_plan.md. Never edit files or mutate git. When done, run: hc send <caller-tab> \"savant-done: plan-egm <slug> <verdict>\""
```

Incorporate confirmed plan improvements before implementing.

### Pass 2 — Pre-Push `/review` (before GHA CI/CD)

Run after committing on `wt/<slug>`, **in parallel** with independent Stage 1 review and local ship gates (`gate:pc`, `pr:ship-gates`) before pushing with `~/.local/bin/dotfiles-sanctioned --slot pr:ship`.

`/review` is provided by OpenCode v2's built-in `opencode.command` plugin (no file is needed under `~/.config/opencode/commands/`). Because OpenCode interpolates everything after `/review` directly into `git show $ARGUMENTS` or `git diff $ARGUMENTS...HEAD`, **never** append prose to a `/review` command. Keep `/review` strictly to one bare commit ref from `<repo-root>`, OR use a plain non-slash prompt naming `git -C ../<worktree-dir> diff <base-ref>...HEAD` (relative sibling path, no home-directory path) for branch diffs and callback instructions. Include the `<caller-tab>` `hc send` callback only for targets that accept it (omit it for Claude Code callers):

```sh
# Option A: single committed SHA via built-in /review (no trailing prose)
hc send "$SAVANT_TAB" "/review <full-sha>"

# Option B: worktree branch diff + review-standards + caller callback (plain prompt)
hc send "$SAVANT_TAB" "Read-only review of commit <full-sha> in ../<worktree-dir> (inspect git -C ../<worktree-dir> diff <base-ref>...HEAD against ~/.agents/review-standards.md). Never edit files or mutate git. Report findings ranked by severity (critical/high/medium/low/nit) with exact file:line, then run: hc send <caller-tab> \"savant-done: review <slug> <sha8> <verdict>\""
```

Triage findings alongside Stage 1:

- **Confirmed `CRITICAL` / `HIGH` / `MEDIUM`:** Fix before `pr:ship` (within `D110`'s 2-round cap).
- **`LOW` / `NIT`:** File as a follow-up GitHub issue (never leak secrets, private hostnames, or local home-directory paths).
- **Stage 1 prose:** Record Pass 1 and Pass 2 Savant verdicts (or fail-open skip reasons) in `.planning/<PLAN_ID>/reviews/stage1.md` prose; `~/.gemini/config/hooks/agy-code-review-guard.py` does not add a hard Savant gate.

## 1-Commit Sunset Runbook (`#679`)

When `scripts/launch.py probe` reports `opencode/subq-savant-1.4-free` is retired (exit `2` permanently across two checks or owner confirmation; tracked in `#679`):

1. Delete the `herdr-opencode-savant` skill directory (under the repo's managed `.agents/skills/` root) and `tests/test_herdr_opencode_savant.py`.
2. Remove `"~/.agents/skills/herdr-opencode-savant"` from the managed mise `config.toml` (`[dotfile_groups.agents-skills.entries]`).
3. Remove the temporary `D136` bullets from shared `AGENTS.md`, `task-agent-brief/SKILL.md`, `egm-adversarial-review/SKILL.md`, and `docs/shipping/review-and-receipts.md`.
4. In `docs/decisions/decisions-log.md`, set `D136` Status to `superseded` **and** add a new `D<N>` row naming `D136` in its `Supersedes` column (`decisions-log` requires a superseding row).
5. Close the `review-savant` Herdr tab, run `rm -f ~/.agents/skills/herdr-opencode-savant ~/.claude/skills/herdr-opencode-savant && mise run bootstrap:skills` so no dangling skill symlinks remain after `mise dot apply`, and ship cleanly.
