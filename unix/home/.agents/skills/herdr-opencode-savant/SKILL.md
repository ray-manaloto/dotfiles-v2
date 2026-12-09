---
name: herdr-opencode-savant
description: >-
  Use when running temporary advisory dual-pass reviews (D136) via a standing
  read-only OpenCode SubQ Savant 1.4 Free [max] Herdr tab (`--agent plan`):
  Pass 1 `@egm-adversarial-review` on PR plans and Pass 2 plain-prompt pre-push code review
  before GHA CI/CD, with automatic fail-open skip on retirement or rate limits.
metadata:
  upstream-kind: original
---

# Temporary OpenCode SubQ Savant 1.4 Free Review (`D136`)

Advisory, fail-open dual-pass review while `opencode/subq-savant-1.4-free` stays available on OpenCode's `$0` free tier (modeled on free GHA bots per `D3` and `D24`; never blocks pushes or merges).

## Guardrails

1. **Always fail open (`D3`, `D24`):** Check availability with `scripts/launch.py probe` first. Skip without blocking if:
   - `opencode/subq-savant-1.4-free` is absent from `opencode models` (`probe` exits `2`),
   - OpenCode hits `"Free usage limit reached"` or HTTP 429, or
   - a Savant pass exceeds a **15-minute** timeout.
   Log any skip reason in the separate scratch file `.planning/<PLAN_ID>/reviews/savant-verdicts.md` (never directly in `stage1.md`; see Stage 1 prose bullet below).

2. **Model ID vs `#max` variant:** `opencode models` prints bare `opencode/subq-savant-1.4-free`, whereas `opencode mini` selects `[max]` effort via `--model opencode/subq-savant-1.4-free#max`. Always probe the bare ID and launch with `#max`.

3. **Read-only (`--agent plan`) & privacy:** `plan` denies `edit: *` (except OpenCode's internal plan folder), while shell stays active so it can inspect diffs and run checks. Prompts must explicitly forbid editing repository files, mutating git (`checkout`/`switch`/`commit`/`push`/`reset`/`branch`/`tag`), or writing outside OpenCode's internal plan folder, and callers must verify **both** clean `git status --short` and unchanged `git rev-parse HEAD` / refs (`git show-ref`) in `<repo-root>` and `../<worktree-dir>` afterwards. Free-tier requests are non-training but retained for misuse review, and the hosted model reads the local plan/diff files it is pointed at — not just the initial prompt: before either pass, locally inspect and scan the target plan/diff (`git -C ../<worktree-dir> diff <base-ref>...HEAD | betterleaks stdin --config .betterleaks.toml --no-banner` or `mise -C ../<worktree-dir> run privacy:scan --outgoing` on diffs, manual inspection on git-ignored plans) for secrets, tokens, private hostnames, or local home-directory paths, and redact or skip Savant (fail open) if any unredacted sensitive material remains.

   **Known limitation:** argv verification proves only the launch mode (`opencode mini --model opencode/subq-savant-1.4-free#max --agent plan`), not the tab's current agent after an in-session switch from Plan to Build, which leaves the launch argv unchanged and for which `hc` exposes no reliable active-agent signal today; the compensating controls are the prompt-level edit/git-mutation prohibitions above plus the post-run clean `git status --short` and unchanged `HEAD`/refs re-verification by the caller.

4. **OpenCode `mini` Herdr semantics:**
   - Launch uses `opencode mini --model opencode/subq-savant-1.4-free#max --agent plan` (in `hc ls --json`, `agent` is `"zsh"` and `status` is `null`), so **never** use `hc send --if idle` or wait on OSC 7501 status with `hc wait <tab>`.
   - Complete turns cleanly per caller harness: on targets that accept `hc send` (`agy`, `codex`), instruct Savant to run `hc send <caller-tab> "savant-done: ..."`. On **Claude Code** callers (`$HC_TERMINAL_ID` running `claude`), **never** inject `hc send` or `agent-send` text into the Claude tab (focused subagent views swallow text per `task-agent-brief`); omit the `hc send` instruction from the prompt and poll `hc read "$SAVANT_TAB"` / `opencode session export <session-id>` instead. Because OpenCode executes `hc send` before printing its final summary, always wait until the `esc interrupt` indicator clears in `hc read "$SAVANT_TAB"` before reading findings.

5. **EGM discovery (`google/elephant-goldfish-model#644`, `discussions/269`):** OpenCode V2 (`2.4.5+`) has an open upstream PR for plugin/hook support (`#644`); until it lands, OpenCode natively discovers `~/.agents/skills/egm-adversarial-review/SKILL.md`, and `scripts/launch.py` verifies that file is present (`egm_skill_present: true`).

## Setup & Standing Tab (`review-savant`)

Reuse one standing `review-savant` tab in the repository root and reset context with `/new` before each pass to conserve daily free requests:

```sh
SAVANT_TAB=""
SAVANT_SKIP_REASON=""
if ! PROBE_OUT="$(python3 ~/.agents/skills/herdr-opencode-savant/scripts/launch.py probe)"; then
  SAVANT_SKIP_REASON="probe failed: $PROBE_OUT"
elif ! ENSURE_OUT="$(python3 ~/.agents/skills/herdr-opencode-savant/scripts/launch.py ensure --folder <repo-root>)"; then
  SAVANT_SKIP_REASON="ensure failed: $ENSURE_OUT"
elif ! SAVANT_TAB="$(printf '%s\n' "$ENSURE_OUT" | jq -re '.terminal')"; then
  SAVANT_TAB=""
  SAVANT_SKIP_REASON="ensure output missing .terminal"
fi
# Dispatch Pass 1 / Pass 2 only when [ -n "$SAVANT_TAB" ]; otherwise fail open
# and log "$SAVANT_SKIP_REASON" in .planning/<PLAN_ID>/reviews/savant-verdicts.md.
```

- `probe` exits `0` when listed (`available: true`), `2` when retired/unavailable (fail open). Only invoke `ensure` after `probe` succeeds, only parse `.terminal` with `jq -re '.terminal'` after `ensure` exits `0`, and skip Savant cleanly whenever `SAVANT_TAB` is empty.
- `ensure` reuses a live `review-savant` tab in the same `--folder` only after verifying `foreground.argv` runs `opencode mini --model opencode/subq-savant-1.4-free#max --agent plan` (refuses exit `1` if `hc get` fails, cwd mismatches in the same space, or the tab runs another mode such as `Build`), or opens one via `herdr-app do tab.new --focus false` (falling back to detached `hc run --bg --no-parent --outlive-parent --json`).
- Always address the returned `$SAVANT_TAB` terminal ID (`t...`): `herdr-app tab.new` sets the tab title (`where`), leaving terminal `.name` unset (`null`), so `hc send review-savant` fails.

## Dual-Pass PR Protocol

Reset before every dispatch: send `hc send "$SAVANT_TAB" "/new"` and verify `new session` via `hc read --lines 15 "$SAVANT_TAB"`.

### Pass 1 — Plan `@egm-adversarial-review` (every PR plan)

Keep paths relative to `<repo-root>` (`../<worktree-dir>`) so local home-directory paths never enter free-tier prompts. Before dispatching, inspect `../<worktree-dir>/.planning/<PLAN_ID>/task_plan.md` locally for secrets, tokens, private hostnames, or local home-directory paths and redact or skip Pass 1 (fail open) if unredacted sensitive material cannot be removed. Record pre-pass `git status --short`, `git rev-parse HEAD`, and `git show-ref` in `<repo-root>` and `../<worktree-dir>`, and skip unless `[ -n "$SAVANT_TAB" ]`. For `agy`/`codex` callers, include the `<caller-tab>` callback below; omit the `hc send` sentence for Claude Code callers and poll `hc read "$SAVANT_TAB"` instead:

```sh
hc send "$SAVANT_TAB" "Load ~/.agents/skills/egm-adversarial-review/SKILL.md and run a read-only @egm-adversarial-review on the execution plan at ../<worktree-dir>/.planning/<PLAN_ID>/task_plan.md. Never edit repository files, mutate git (checkout/switch/commit/push/reset/branch/tag), or update refs. When done, run: hc send <caller-tab> \"savant-done: plan-egm <slug> <verdict>\""
```

Re-verify `git status --short`, `git rev-parse HEAD`, and `git show-ref` afterwards, and incorporate confirmed plan improvements before implementing.

### Pass 2 — Pre-Push Code Review (before GHA CI/CD)

Run after committing on `wt/<slug>`, **in parallel** with independent Stage 1 review and local ship gates (`gate:pc`, `pr:ship-gates`) before pushing with `~/.local/bin/dotfiles-sanctioned --slot pr:ship`.

Before dispatching when `[ -n "$SAVANT_TAB" ]`, resolve both endpoints to full commit SHAs (`BASE_SHA="$(git -C ../<worktree-dir> rev-parse <base-ref>)"`, `HEAD_SHA="$(git -C ../<worktree-dir> rev-parse HEAD)"`), save the patch for exactly those endpoints (`git -C ../<worktree-dir> diff "$BASE_SHA...$HEAD_SHA" > ../<worktree-dir>/.planning/<PLAN_ID>/reviews/pass2.patch`), and run the local privacy/secret check on that saved patch file (`betterleaks stdin --config .betterleaks.toml --no-banner < ../<worktree-dir>/.planning/<PLAN_ID>/reviews/pass2.patch` and `mise -C ../<worktree-dir> run privacy:scan --outgoing`) and inspect that exact saved file; if any unredacted secret, private hostname, or local home-directory path would be exposed to the free-tier hosted model, fail open and skip Pass 2. The reviewer must consume that exact saved patch file, not a fresh symbolic `diff <base-ref>...HEAD` that could expose unscanned commits if the branch advances between scan and review. Always use the plain non-slash prompt below for automated Pass 2 workflows so prompt-level edit/git-mutation guardrails remain attached (`opencode.command`'s built-in `/review <full-sha>` interpolates `$ARGUMENTS` directly into `git show`/`git diff` with no trailing guardrail text, so reserve bare `/review <full-sha>` strictly for human-supervised interactive sessions). Record pre-pass `git status --short`, `git rev-parse HEAD`, and `git show-ref` in both `<repo-root>` and `../<worktree-dir>`, include the `<caller-tab>` `hc send` callback only for targets that accept it (omit it for Claude Code callers), and re-verify both working tree and refs afterwards:

```sh
hc send "$SAVANT_TAB" "Read-only review of commit <HEAD_SHA> in ../<worktree-dir> (inspect the saved patch ../<worktree-dir>/.planning/<PLAN_ID>/reviews/pass2.patch — the exact <BASE_SHA>...<HEAD_SHA> diff already privacy-scanned; do not compute a fresh symbolic diff — against ~/.agents/review-standards.md). Never edit repository files, mutate git (checkout/switch/commit/push/reset/branch/tag), update refs, or write outside OpenCode's internal plan folder. Report findings ranked by severity (critical/high/medium/low/nit) with exact file:line, then run: hc send <caller-tab> \"savant-done: review <slug> <sha8> <verdict>\""
```

Triage findings alongside Stage 1:

- **Confirmed `CRITICAL` / `HIGH` / `MEDIUM`:** Fix before `pr:ship` (within `D110`'s 2-round cap).
- **`LOW` / `NIT`:** File as a follow-up GitHub issue (never leak secrets, private hostnames, or local home-directory paths).
- **Stage 1 prose:** Record Pass 1 and Pass 2 Savant verdicts (or fail-open skip reasons) in the separate scratch file `.planning/<PLAN_ID>/reviews/savant-verdicts.md` while reviews run, and append them to `.planning/<PLAN_ID>/reviews/stage1.md` only after the final Stage 1 report (with its `stage1-findings` block) exists — Pass 1 runs before implementation, so writing that prose into a not-yet-created `stage1.md` would leave a prose-only file Stage 1 `--record` rejects, and writing it while Stage 1 runs risks the report replacing the whole file and losing the prose; `~/.gemini/config/hooks/agy-code-review-guard.py` does not add a hard Savant gate.

## 1-Commit Sunset Runbook (`#679`)

When `scripts/launch.py probe` reports `opencode/subq-savant-1.4-free` is retired — retirement evidence is **two consecutive probes that succeed (`opencode models` exits `0`) yet report the model unavailable/absent**, or owner confirmation (tracked in `#679`); a missing `opencode` binary or probe timeout (also exit `2`) does **not** count as retirement evidence and is treated as a temporary fail-open skip:

1. Delete the `herdr-opencode-savant` skill directory (under the repo's managed `.agents/skills/` root) and `tests/test_herdr_opencode_savant.py`.
2. Remove `"~/.agents/skills/herdr-opencode-savant"` from the managed mise `config.toml` (`[dotfile_groups.agents-skills.entries]`).
3. Remove the temporary `D136` bullets from shared `AGENTS.md`, `task-agent-brief/SKILL.md`, `egm-adversarial-review/SKILL.md`, and `docs/shipping/review-and-receipts.md`.
4. In `docs/decisions/decisions-log.md`, set `D136` Status to `superseded` **and** add a new `D<N>` row naming `D136` in its `Supersedes` column (`decisions-log` requires a superseding row).
5. Close the `review-savant` Herdr tab, run `rm -f ~/.agents/skills/herdr-opencode-savant ~/.claude/skills/herdr-opencode-savant && mise run bootstrap:skills` so no dangling skill symlinks remain after `mise dot apply`, and ship cleanly.
