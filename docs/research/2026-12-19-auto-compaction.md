# Auto-compaction research: history, current docs, our setup, and recommendations

Date: 2026-12-19. Read-only research: no repo edits, no settings changes, no pushes.
Installed versions: Claude Code 2.1.353, codex-cli 0.179.0, opencode v2.6.4, agy 1.6.1.

## Addendum: owner rulings 2026-12-19 and what shipped

Owner answers to section 7 (verbatim):

- Build: "Yes: plugin update + rulings hook (Recommended)"
- Codex: "Built-in default + compact_prompt"
- Subagents: "Default window + a warning report (Recommended)"
- opencode: "Leave the opencode default (Recommended)"
- Codex follow-up, after the source check below: "Re-inject after compaction (Recommended)"

These supersede parts of sections 6 and 7 below:

- **Codex.** The per-model `model_auto_compact_token_limit` values in section 6 were not applied.
  Codex keeps its built-in threshold, and `compact_prompt` in `assets/codex/config-common.toml`
  repeats the Codex default prompt plus the compact-rulings instructions. Source check
  (codex `rust-v0.179.0`): `compact_prompt` is read only by local compaction (`core/src/compact.rs`).
  The built-in OpenAI provider defaults to `RemoteCompactionSupport::V2`
  (`model-provider/src/capabilities.rs`), and the remote path (`core/src/compact_remote_v2*.rs`)
  never reads it. So on our provider the key is inert until Codex sends it remotely; it stays for
  local compaction.
- **Codex re-inject.** A second SessionStart group in `assets/codex/learn-hooks.json` (matcher
  `compact`) runs the mod's script with `--codex-session-start`. Codex queues that source after every
  compaction install, remote V2 included (`core/src/session/mod.rs`), and runs it before the next
  model request (`core/src/hook_runtime.rs`). The hook answers with
  `hookSpecificOutput.additionalContext` (`hooks/schema/generated/session-start.command.output.schema.json`),
  capped at 8,000 bytes because Codex spills context past 2,500 tokens to a file
  (`hooks/src/output_spill.rs`; 4 bytes a token in `utils/string/src/truncate.rs`). It re-injects only what is on disk (checkout, branch, active plan
  and open request lines); rulings that lived only in the conversation survive only if the remote
  summary kept them. Codex skips compact SessionStart hooks in subagent threads.
- **#810 check.** Built as doctor check `compaction-d149`. It does not fail on missing Codex
  profile values; it fails on any `model_auto_compact_token_limit`.
- **Claude.** The PreCompact hook ships as the `compact-rulings` mod
  (`unix/home/.local/share/claude-mods/compact-rulings`). Doctor check `compact-rulings-mod`
  covers it.
- **Subagents.** No frontmatter window and no blocking. Warn-only doctor check
  `subagent-compaction-report` lists subagent transcripts that compacted or passed 400K in the
  last 7 days.
- **planning-with-files.** The Codex marketplace pin moved to v3.34.2 in
  `assets/reviewer-plugins.json`. The installed copies move only after the changed hook code is
  approved at the owner-review gate: `mise run plugins:update` prints each changed plugin's hook
  diff and content hash and exits 3; after review, run
  `mise run plugins:update --plugin planning-with-files --approve <sha256>` with the reviewed hash
  (`--approve` requires `--plugin`). The owner approved both hashes ("Yes, approve both
  (Recommended)"); the lead runs the approve step after merge.

## TL;DR

- **The threshold research was done twice.**
  - After the 2026-12-06 request: D127, PR #609.
  - After the 2026-12-10 request: PR #770 (opencode), then #810, PR #850 and **D149 (active, 2026-12-12)**. D149 sets the built-in default window, no env pin, idle compaction on, and a status line showing both percentages.
- **What never landed is everything about *what survives* a compaction, plus two rulings:**
  1. No compaction instructions anywhere managed. They were proposed 2026-12-10 and never shipped.
  2. No managed PreCompact hook.
  3. The owner's **Codex ruling "Per-model profiles"** (2026-12-06, verbatim below) was never implemented or recorded. PR #770 instead wrote "Codex auto-compaction stays at its documented default" into `docs/harness-config.md`, with no decision behind it.
  4. The subagent window. The owner's answer on 2026-12-12 was "dont guess", asking for data. It is still undecided.
  5. #711's acceptance items: a pattern, controls, and a check that flags oversized context.
  6. The #810 doctor check was never built.
- **Telemetry since D149** (boundaries timestamped from 2026-12-12, dotfiles-v2): auto-compaction works.
  - Main sessions: 63 auto boundaries (median preTokens 367,682) and 4 manual.
  - Subagents: 58 auto boundaries (median 367,949, max 384,689).
  - Outlier: 5 main-session auto boundaries fired late, at 443K to 503K. All are in session `0200a131` on 2.1.347, on 2026-12-15. Unexplained.
- **The planning-with-files PreCompact hook is a no-op in the installed version (observed).**
  - Enabled 3.33.0 prints `{"systemMessage": ...}`, which Claude Code discards for PreCompact.
  - Cached 3.34.2 prints plain stdout ("In the summary, preserve the current goal, latest corrections, ..."), which becomes summary instructions.
  - Fix: update the plugin; #809 tracks plugin lag.

## 1. History: owner requests, what was done, what is open

### Owner requests and answers (verbatim)

| Date (UTC) | Harness / session | Verbatim |
| --- | --- | --- |
| 2026-12-06 18:54 | Claude lead `mac~f3253b2f-8996-479f-8407-80dbba32b972` (question tool) | To "Codex auto-compacts at 150,000 tokens today (undeclared). You chose 400k for Claude. What about Codex?": "don't guess" |
| 2026-12-06 19:12 | same | To "Codex limits auto-compact to 90% of the active model's context window ... What should be declared in config-common.toml?": **"Per-model profiles"**. Options offered: "400000 global (Recommended)" / "Per-model profiles" / "Keep 150000" |
| 2026-12-06 23:41 | same | To "Autocompaction diagnosis ... Which fix?": "try harder than this research". Recorded verbatim in a lead handoff file in owner scratch (not committed): "there should be a way to set this via user/global settings.json configuration / don't guess / use all available research connectors/plugins/skills/tools/etc ... do all research first before /grilling ..." Also approved "Yes, post a redacted comment (Recommended)" on anthropics/claude-code#114268. **Done**: an owner-account comment is present (2 comments, open). |
| 2026-12-10 19:51 | opencode `mac~opencode:ses_d9e98def4ffeEzuWUoSy4x5Y6v` ord 108 | "...a subagent team should be used fan out and reduce context load and avoid compaction for each subagent" |
| 2026-12-10 21:45 | same, ord 299 | "have we been following the pr workflow to work on tasks/issues and have we properly been delegating work to agent/subagent teams to keep the main session context from compacting?" |
| 2026-12-10 23:47 | same, ord 486 | "have a subagent research team do full deep research and review latest documentation and features for claude model compaction (including subagents) / right now i dont see claude sessions autocompacting / - for example herder tab session egm-build-opt-review-fable / we need to update the user/global mise managed claude settings to use modern best practices on what the autocompaction limits should be per model and subagent execution / ... don't be lazy / don't guess / ... search all ai session history/telemetry, github issues, git branches/worktrees on previous research so we dont duplicate work / do all research first before /grill-me so you only ask me questions based on preference vs unknowns" |
| 2026-12-10 23:49 | same, ord 489 | "also have another subagent research team do the same analysis for codex user/global settings for autocompaction based on latest version and documentation" |
| 2026-12-12 22:32 | Claude `mac~0200a131-5d03-441b-b493-65a64c3c775c` ord 577 (question tool) | Window: "Built-in default, delete our pins (Recommended)". Status line: "Show both". Idle: "Back to the default: on (Recommended)". **Subagents** (question: "...The only way to give subagents a lower limit is a managed agent definition file per named agent ... What do you want?"): **"dont guess"** |
| 2026-12-19 20:47 | Claude coordinator `mac~5cef7e3b-e86b-471e-a3a7-e831ee57c573` | "also we need to add research on how to setup auto compaction / i requested that and i dont think it has been done / search session history/telemetry" |
| standing | issue #711 | "agent context should never compact; work must be split into smaller pieces instead" |

- There were no agy-session owner requests about compaction. The Codex ruling above was made in a Claude session.
- Other-repo prior art: in `ray-manaloto/claude-code-marketplace` (October; sessions `ce9c0b3d…`, `a86ca18e…`) the owner answered "Compact at 400K (Recommended)" and "Leads compact at 250K". That repo ships a working PreCompact hook plus `# Compact instructions` (section 5).

### What was done

| When | Artifact | Effect |
| --- | --- | --- |
| 2026-12-06/07 | D127, PR #609 (`690105b8b`, `795ae163b`) | Env pin 400000 plus `autoCompactWindow` 400000 (superseded) |
| 2026-12-10/11 | Research teams: Claude and Codex research directories in owner scratch (not committed); `.planning/2026-12-10-compaction-settings` | Eight-route research and synthesis. Codex synthesis §4 drafted per-model TOML (sol 400000, astra/luna 244800) that was never applied |
| 2026-12-11 | PR #770 (`bd8303571`, opencode) | `idleCompaction: false` (later reverted); subagent 200K convention doc; the Codex "documented default" line |
| 2026-12-12/13 | #810 (closed), PR #850, D149; `.planning/2026-12-12-claude-sonnet-autocompact` | Pins removed, idle back on, both-percentages status line, pre-dotfiles retire hook |
| Leftovers | Branch `wt/autocompact-research` (no commits beyond main); learn proposal `prop-46a9ae60c5e1` (pending: commit research reports to `docs/research/` because they "were lost across context compaction") | Research for both rounds lived only in owner scratch until this file |

### What is still open

1. **Codex "Per-model profiles"** (2026-12-06): not implemented and no D-id. `docs/harness-config.md:66` contradicts it.
2. **Subagent window**: owner answered "dont guess" (2026-12-12). The data is now in section 4.
3. **#711** (open): pattern, controls and oversized-context check all missing.
4. **Compaction instructions / PreCompact**: none managed for Claude or Codex. The planning-with-files PreCompact is a no-op at the installed 3.33.0.
5. **#810 doctor check** ("fails when any explicit window, `DISABLE_AUTO_COMPACT`, `DISABLE_COMPACT` or `idleCompaction: false` is present"): not built. No compaction check exists in any doctor conf.d.
6. **Late auto boundaries** (443K to 503K) in `0200a131` on 2.1.347: unexplained. The docs' "resumed conversations past 400K" case is a candidate (inferred).

## 2. Current Claude Code behaviour (docs fetched 2026-12-19)

- **Default threshold.** From [model-config](https://code.claude.com/docs/en/model-config.md): "Current models with a native 1M window compact near 400K tokens by default ... These models include the Fable models, Sonnet 5 and later, Haiku 5.5, and Opus 4.7 and later." On `auto` at 400K, compaction runs at about 367K; `/autocompact 1M` runs it at about 967K. The window goes above 400K when instructions exceed about 180K tokens, when a conversation resumes past 400K, for scheduled and cloud tasks, and on versions before v2.1.334.
- **[settings-reference](https://code.claude.com/docs/en/settings-reference.md):**
  - `autoCompactEnabled`: "`false`: Claude Code doesn't compact automatically".
  - `autoCompactWindow`: "Set how full the context window gets before Claude Code compacts automatically." Default unset.
  - `modelSettings.<model>.autoCompactWindow` (saved by `/autocompact`) beats the top-level key, and `CLAUDE_CODE_AUTO_COMPACT_WINDOW` beats both.
  - `idleCompaction`: default on.
- **[env-vars](https://code.claude.com/docs/en/env-vars.md):**
  - `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`: "Set the percentage (1-100) of the auto-compact window at which auto-compaction triggers ... **On native 1M models outside cloud sessions, it makes the default window 1M.** Applies to both main conversations and subagents". So setting it *raises* our default to 1M.
  - `CLAUDE_CODE_AUTO_COMPACT_WINDOW`: "a token count of `100000` or more."
  - `DISABLE_AUTO_COMPACT`: "disable automatic compaction, along with idle compaction."
  - `DISABLE_COMPACT`: "disable all compaction, including `/compact`."
  - `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS`: default 200000.
- **[sub-agents](https://code.claude.com/docs/en/sub-agents.md):** frontmatter `autoCompactWindow`: "Lower the auto-compact window for this subagent to a token count of `100000` or more. Requires Claude Code v2.1.296 or later". With the env var set, "the subagent uses the lowest of the `autoCompactWindow` value, the model's context window, and the window the variable sets."
- **[costs](https://code.claude.com/docs/en/costs.md):** "`/compact Focus on code samples and API usage` tells Claude what to preserve during summarization. You can also customize compaction behavior in your CLAUDE.md file at the root of your project: `# Compact instructions` / When you are using compact, please focus on test output and code changes". This is documented for a project-root CLAUDE.md. A user-global CLAUDE.md or a root `AGENTS.md` (dotfiles-v2 has no root CLAUDE.md) is **unverified**.
- **[context-window](https://code.claude.com/docs/en/context-window.md):** "Project-root CLAUDE.md and unscoped rules | Re-injected from disk". Also: "SessionStart hooks that match the `compact` source | Run, and their output is added to the compacted context".
- **[hooks](https://code.claude.com/docs/en/hooks.md):**
  - PreCompact: "When a PreCompact hook exits 0 and doesn't block, Claude Code uses its stdout as instructions for the compaction summary. Keep that stdout under 10,000 characters per hook."
  - "Claude Code discards a PreCompact hook's `systemMessage` and `continue` fields."
  - "Exit with code 2 to block compaction ... If compaction was triggered proactively before the context limit, Claude Code skips it ... If compaction was triggered to recover from a context-limit error ... the current request fails."
  - Matcher `auto` also covers idle compaction. PostCompact gets `compact_summary` and has "no decision control".
- **Context editing.** Not documented for Claude Code. Costs only mentions "clearing old tool results from context" as a cache-rebuild cause.
- **[statusline](https://code.claude.com/docs/en/statusline.md):** "`used_percentage` is `total_input_tokens` as a percentage of your auto-compact window ... To track usage against the model's full context window, calculate `total_input_tokens * 100 / context_window_size`." `exceeds_200k_tokens` is "a fixed threshold regardless of actual context window size". Our `unix/home/.claude/statusline.sh` renders `86% to compact · 36% of 1.0M ⚠200k`:
  - The first figure is `used_percentage` toward the ~400K window, so about 14% remains before the ~367K trigger.
  - The second is the full-window share.
  - `⚠200k` is `exceeds_200k_tokens`.
- **Mods.** The 2.1.353 binary has a `session.compact` mod hook. #95328 reports a bug in it, and 2.1.347 fixed "messages that a compaction hook removed came back on resume". Mods can also ship native hooks through `hooks/hooks.json`, as our `where-line` mod does.

### Changelog 2.1.300 to 2.1.352

Source: [CHANGELOG](https://raw.githubusercontent.com/anthropics/claude-code/main/CHANGELOG.md). The full 159-line extract stayed in owner scratch.

- 2.1.302: "Added an `Idle compaction` row to `/config`"
- 2.1.304: "`CLAUDE_CODE_AUTO_COMPACT_WINDOW=200k` silently setting a 100K window" fixed; "Changed compaction to send Claude the skill list again afterwards"
- 2.1.311: "`DISABLE_COMPACT` in settings files ... can only turn compaction off, not back on"
- 2.1.314: "a PreCompact hook with very large output making compaction fail or repeat; each hook's output is now cut at 10,000 characters"
- 2.1.323: "Fixed `PreCompact`, `PostCompact` and post-compaction `SessionStart` hooks not receiving `agent_id` and `agent_type` when a subagent compacts"
- 2.1.334: "Changed auto-compact's per-model auto setting to near 400K on most current 1M models, `-p` and SDK runs too"; "Added an Auto-compact window row to `/config`"
- 2.1.336: "Fixed the status line's `used_percentage` and `remaining_percentage` to count against the auto-compact window"
- 2.1.341: "`/compact`, auto-compact and `/rewind` now write the summary directly, without a draft first"
- 2.1.347: "Fixed Claude being told to carry on with its last task and ask you nothing after `/compact`"; "Fixed `SessionStart` hooks that append to `CLAUDE_ENV_FILE` adding the same lines at every resume and compaction"
- 2.1.349: "Fixed Claude replacing a long conversation with a summary on your return after you had turned idle compaction off"; "Fixed subagents losing a very large starting prompt to auto-compaction, and a `/login` to another account resetting a 400K auto-compact window to 1M"
- 2.1.352: "Fixed server-managed `autoCompactWindow` being ignored..."; "Fixed very long sessions' transcripts growing by gigabytes ... because every compaction saved another list of all tool calls"

## 3. What we declare today

| Harness | Managed source | Live |
| --- | --- | --- |
| Claude | `assets/claude/settings-common.json:458` has `autoCompactEnabled: true`. No window, env pin or `idleCompaction` (D149). No `hooks.PreCompact`. `assets/claude/learn-hooks.json` SessionStart matcher `^(startup\|resume\|clear\|compact\|fork)$` | Same; `modelSettings.*.autoCompactWindow` all null. planning-with-files **3.33.0** enabled: PreCompact is a no-op (`systemMessage`); SessionStart `startup\|resume\|clear\|compact` re-injects the plan. 3.34.2 is cached but not active |
| Codex | `assets/codex/config-common.toml` and `profiles/*`: no `model_auto_compact_token_limit` or `compact_prompt`. `learn-hooks.json` SessionStart matches `compact` | Live Codex `config.toml`: no compaction keys (the 150000 drift is gone). Hook trust recorded for planning-with-files `pre_compact` |
| opencode | `unix/home/.config/opencode/opencode.json:80` `"compaction": {"background": false}` (since `5f0a2d350`, 2026-11-22) | v2.6.4. A valid key per the [compaction guide](https://opencode.ai/docs/compaction) (default `true`; `false` stops pre-writing summaries). Threshold default `buffer` "15%", so ~850K on a 1M window per the docs. An X post claiming v2.6.0 compacts Claude at ~367K is unverified |
| agy | none | Binary strings only (`autoCompactOverrideLimit`, `compactionThreshold`). No documented user setting or PreCompact hook found |

PreCompact output of planning-with-files, observed in scratch with a `task_plan.md`:

- 3.33.0: `{"systemMessage":"[planning-with-files] PreCompact: context compaction is about to occur. ..."}`. Discarded per the hooks docs.
- 3.34.2: plain text, "[planning-with-files] PreCompact: In the summary, preserve the current goal, latest corrections, active phase, verified progress, blockers and next action. ...". This is used as summary instructions.

## 4. Telemetry

Local Claude Code project transcripts, boundaries timestamped from 2026-12-12 (a `probe2.py` scratch probe, now the `subagent-compaction-report` doctor check; aggregates only):

| Project | Kind | Trigger | n | preTokens min / median / max |
| --- | --- | --- | --- | --- |
| dotfiles-v2 | main | auto | 63 | 267,285 / 367,682 / 502,698 |
| dotfiles-v2 | main | manual | 4 | 211,576 / 427,418 / 477,586 |
| dotfiles-v2 | subagent | auto | 58 | 362,906 / 367,949 / 384,689 |
| herdr worktrees | main | auto / manual | 8 / 4 | median 367,909 / 303,948 |
| other worktree | main | auto | 3 | ~368,578 |

- Auto boundaries over 400K: 5, all in `0200a131` on 2.1.347, 2026-12-15 (443,771 to 502,698).
- Owner manual `/compact` in lead sessions since 2026-12-13: 8 (sessions `0200a131…`, `95752e15…`).
- Subagents reach and compact at the default ~367K. 58 subagent compactions in a week is the measured #711 signal.

Upstream issues seen this pass (anthropics/claude-code, updated 2026-12-18/19):

- #113413 "auto-compact default cut from ~1M to ~400K" (open)
- #108789 "Idle compaction lost in 83% of long pauses" (open)
- #118720 "/goal + auto-compact deadlock" (open)
- #99860 "Auto-compaction runs without user consent and degrades quality of long sessions" (open)
- #118570 "A fork resumed with SendMessage loses its inherited parent history after the parent compacts" (open)
- #108089 (closed; fixed 2.1.349)

## 5. External practice

- **Anthropic.**
  - Costs: `/compact <focus>` plus `# Compact instructions`; `/clear` between unrelated tasks.
  - Context-window: "Compact with a focus: run `/compact` with instructions ... before starting a long new task."
- **Common pattern: PreCompact plus SessionStart `compact` re-injection.**
  - [automater.ai](https://automater.ai/intel/claude-code-precompact-hook-reinject-context/) (2026-11-26): put fixed rules in root CLAUDE.md; "Progress that changes hourly ... PreCompact save plus SessionStart compact inject"; "A state file that nobody updates is worse than none".
  - [klio.dev](https://klio.dev/blog/claude-code-auto-compact) (2026-12-08): "Compact at task boundaries ... if the next task is related, `/compact`; if it isn't, `/clear`".
  - Also [parallelcode.app](https://parallelcode.app/blog/claude-code-compaction-task-context-hook/) and [leftoffai](https://leftoffai.com/guides/claude-code-compaction-keep-your-place/).
- **Community, last 30 days, browser fallback** (titles only):
  - X: [@Nexiqqqq](https://x.com/Nexiqqqq/status/2133593164891947331), [@chillhours_](https://x.com/chillhours_/status/2133593489892061310) ("/autocompact 1M gives you the whole thing back"), [@Adham__Khaled__](https://x.com/Adham__Khaled__/status/2133951831831150950).
  - Reddit r/ClaudeAI: "I built a small CLI so Claude Code stops forgetting my rules after /compact" (12-19), "Measured what /compact actually gives back..." (12-17), "What survives compaction is the summary, not the session." (12-15).
  - Reddit r/ClaudeCode: "Stepping away for 5 minutes is quietly eating 12% of your 5-hour Claude Code limit" (12-19).
- **Our prior art:** the `ray-manaloto/claude-code-marketplace` repository.
  - `.claude/settings.json` PreCompact prints `Open requests (task_plan ## Open requests, D166; keep every line verbatim):` plus the open `- [ ]` lines of `.planning/$PLAN_ID/task_plan.md`, as plain stdout.
  - CLAUDE.md `# Compact instructions`: "Carry the task_plan `## Open requests` section into the summary under Pending Tasks: every open `- [ ] R-n · D… · #N · ...` line verbatim".
- **Codex.**
  - [config-reference](https://developers.openai.com/codex/config-reference): `model_auto_compact_token_limit`: "Token threshold that triggers automatic history compaction (unset uses model defaults)". Also `model_auto_compact_token_limit_scope`, `compact_prompt` ("Inline override for the history compaction prompt") and `experimental_compact_prompt_file`.
  - [hooks](https://developers.openai.com/codex/hooks): PreCompact "Plain text on `stdout` is ignored". SessionStart `compact` runs "before the next model request", including mid-turn.
  - The 2026-12-10 synthesis (0.176 source): the effective trigger is `min(limit, window*9/10)`; a value can only lower it.
- **opencode** ([compaction](https://opencode.ai/docs/compaction)): `auto` (true), `background` (true), `keep.tokens` (15000), `buffer` ("15%", at least 16k); `agents.compaction.model`.

## 6. Recommended setup (exact keys)

Superseded where the addendum above differs (Codex thresholds, the Codex summary path, the #810
check). Kept as the research record.

Principle: D149's thresholds stay. The work is making compactions lossless for owner rulings (#711), plus carrying out the two pending rulings.

### Claude Code: lead sessions

1. **Threshold: unchanged (D149).**
   - No `autoCompactWindow`, `CLAUDE_CODE_AUTO_COMPACT_WINDOW` or `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`; the last would raise the window to 1M.
2. **Update planning-with-files to 3.34.2** with the `claude plugin` CLI (tracked by #809). This turns its PreCompact into real summary instructions.
3. **Owner-ruling preservation hook, mod first** (per the "automation: mod first" rule).
   - Package it as a Claude mod beside `where-line`: `unix/home/.local/share/claude-mods/compact-rulings/hooks/hooks.json`.

   - Fall back to `hooks.PreCompact` in `assets/claude/settings-common.json` only if mods can't carry it. Hook entry:

     ```json
     {"PreCompact": [{"hooks": [{"type": "command", "timeout": 10,
       "command": "python3 -I -B \"$HOME/.config/mise/assets/hooks/precompact-rulings.py\""}]}]}
     ```

   - Plain stdout only, under 10,000 characters, always exit 0. It prints the fixed text below, then, when a plan resolves (`PLAN_ID`, `.planning/.active_plan`, sole plan), the plan path, `PLAN_ID` and every open `- [ ]` / owner-ruling line verbatim (the claude-code-marketplace shape).

     ```text
     Compaction instructions (dotfiles-v2 harness):
     - Copy every owner ruling and owner request verbatim, in quotes, with its date and D-id or issue number; never paraphrase or merge them.
     - Keep the active PLAN_ID, plan file paths, open PR numbers with their state, and worktree slugs.
     - Keep each pending owner question and each "verify later" item as an open item.
     - Mark inferences as inferred; never upgrade them to rulings.
     - Drop raw tool output, search results and superseded hypotheses.
     ```

4. **Re-injection: already present.** `learn-hooks.json` SessionStart `compact` and the planning-with-files SessionStart.
5. **Habit (already the owner's):** `/compact <focus>` at task boundaries; `/clear` for unrelated work.

### Claude Code: task agents

1. **Threshold: default.** Frontmatter `autoCompactWindow` can only lower it (more compactions), against #711.
2. **The same mod hook applies** (user-level). It gets `agent_id`/`agent_type` (2.1.323), so subagent summaries can be tagged.
3. **#711 check:** a warn-only report (doctor or `maintenance:daily`) built on `probe2.py`. It lists sessions and subagents that auto-compacted, with preTokens and version, and flags any auto boundary above 400K. This is the "check that flags oversized context".
4. **Optional strict mode** (owner question 2): a PreCompact `"matcher": "auto"` that exits 2 only when `agent_id` is set.

### Codex: carry out the 2026-12-06 ruling "Per-model profiles"

This is not re-asked. Owner question 1 covers only whether D149's "built-in default" choice should now replace it.

- `assets/codex/profiles/astra.config.toml`: `model_auto_compact_token_limit = 244800`
- `assets/codex/profiles/luna.config.toml`: `model_auto_compact_token_limit = 244800`
- sol / review / egm-deep profiles: `model_auto_compact_token_limit = 400000`
- The 2026-12-10 synthesis put the 400000 base in `config-common.toml`. Verify against 0.179.0 before writing.
- Correct `docs/harness-config.md:66` and record a D-id.
- Summary steering: `compact_prompt = """<same fixed text>"""` in `config-common.toml`. Codex ignores PreCompact plain stdout.
- Re-injection: keep the SessionStart `compact` matcher.

### opencode

- `compaction.background: false` is valid. It trades slower automatic compaction for not paying for unused pre-written summaries. Keep it unless the owner prefers speed.
- `buffer` default ("15%", so ~850K on 1M windows) differs from Claude's ~367K. Leave it unless parity is wanted (owner question 3).

### agy

- No documented knob. Record "none" and re-check at each upgrade.

### Shared

- Build the #810 doctor check: fail on an explicit Claude window, `DISABLE_AUTO_COMPACT`, `DISABLE_COMPACT` or `idleCompaction: false` (managed or live); fail when the Codex profiles lack the ruled values.
- Commit this report to `docs/research/` (`prop-46a9ae60c5e1`).

## 7. Owner questions (preference only; D149 and the 12-06 Codex ruling are not re-asked)

1. **Codex threshold: keep the 12-06 ruling or align with D149's built-in-default choice?**
   - **Carry out "Per-model profiles" (Recommended).** Pros: it is the owner's recorded answer; it gives headroom against Codex trigger bugs and an explicit astra/luna cap. Cons: three profile keys to maintain.
   - **Built-in default, like D149.** Pros: one philosophy across harnesses; nothing to maintain. Cons: reverses a verbatim ruling; sol compacts at 90% of 500K.
2. **Subagent compaction (the 12-12 answer was "dont guess"; data: 58 subagent auto-compactions in 7 days at ~367K).**
   - **Default window, bound task size, plus the warn-only report (Recommended).** Pros: no new keys, measurable, and long subagents still survive. Cons: subagents still compact.
   - **Block subagent auto-compaction (PreCompact exit 2 when `agent_id` is set).** Pros: literal #711. Cons: an over-long subagent turn fails at the context limit.
   - **200K frontmatter on named agents.** Pros: caps runaway workers. Cons: more compactions, not fewer, and it reaches named agents only.
3. **opencode threshold parity.**
   - **Leave opencode's default (Recommended).** Pros: upstream default. Cons: compacts much later (~850K) than Claude.
   - **`"buffer": "60%"` (~400K on 1M).** Pros: same economics as Claude. Cons: more compactions on free models.

## Research checked

- **local: used.** `git grep` over assets, `unix/home/.agents`, `unix/home/.claude`, docs and decisions-log (D127, D149); `git log -S/--grep`; branches and `.planning`; live Claude and Codex configs; plugin hook source, run in scratch for 3.33.0 and 3.34.2; agy and Claude binary strings; the claude-code-marketplace repo; `probe.py` / `probe2.py` telemetry; `learn:list`.
- **history: used.** agentsview CLI with `--server` (pc hub): message searches, `--tool AskUserQuestion` result searches (100 hits), and reads of 10 messages across 6 sessions. The opencode question tool was not separately searched.
- **openwiki: no-hit.** `openwiki_search` returned `[]`.
- **ctx7: failed.** "Monthly quota reached. You'll receive 20 bonus API requests tomorrow."; replaced by direct webclaw fetches.
- **exa: used.** One `/search` via the fnox research proxy; 8 results.
- **firecrawl: used (webclaw).** code.claude.com costs, context-window, sub-agents, env-vars, hooks and model-config; Codex config-reference and hooks; opencode config and compaction. A claude-code-guide subagent also fetched settings-reference, statusline, memory, commands and the CHANGELOG.
- **last30days: degraded.** v4.10.0 quick, with plan: 3 off-topic Reddit items; Web "Keyless web search unavailable"; YouTube "yt-dlp ... Requested format is not available"; X, HN and GitHub 0.
  - Browser fallback via the paired Browse MCP (owner Chrome): HN Algolia (no relevant story), old.reddit r/ClaudeAI and r/ClaudeCode (12 + 12 titles), X live search (5 posts). Tabs closed.
  - Not visited: Discord, GitHub Discussions.
- **github: used, GET only.** `gh issue/pr list --search compact` on dotfiles-v2; #711 and #810 bodies; anthropics/claude-code compaction issues updated since 2026-12-10; `gh issue view 114268` (comments).
