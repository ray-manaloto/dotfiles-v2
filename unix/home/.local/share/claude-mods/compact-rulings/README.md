# compact-rulings

A Claude Code mod with one native PreCompact hook (refs #711; owner ruling 2026-12-19,
"Yes: plugin update + rulings hook (Recommended)").

Claude Code uses a PreCompact hook's plain stdout as instructions for the compaction summary
(exit 0, at most 10,000 characters; `systemMessage` is discarded). `hooks/precompact_rulings.py`
prints:

1. fixed instructions: keep every owner ruling and owner answer verbatim with its date, option
   label and D-id or issue; mark inferences as inferred; keep the active `PLAN_ID`, PRs, shas and
   worktree paths in flight; keep pending owner questions and "verify later" items;
2. for a subagent compaction, its `agent_type` and `agent_id`;
3. the session's checkout and branch, and when a plan resolves (the `mise.local.toml` `[env]`
   pin, else `PLAN_ID` env, else `.planning/.active_plan`, else the sole plan; the agy-pwf-guard
   order) the plan path and its open request lines verbatim (`- [ ]` lines and the
   `## Open requests` section).

The same script is also Codex's re-inject hook (owner ruling 2026-12-19, "Re-inject after
compaction (Recommended)"). A second SessionStart group in `assets/codex/learn-hooks.json` runs it
with matcher `compact` and `--codex-session-start`. It prints `hookSpecificOutput.additionalContext`
JSON with a re-injection header plus the item 3 block, at most 8,000 bytes, and `{}` for any other
source. Codex compacts OpenAI sessions remotely and ignores `compact_prompt` there.

It is stdlib-only Python 3.9 and exits 0 on every path, so it never blocks compaction.
The fixed instructions are repeated in Codex's `compact_prompt`
(`assets/codex/config-common.toml`); doctor check `compaction-d149` keeps the two in step, and
`compact-rulings-mod` checks this folder, the Codex hook and their deployment.

dotfiles-v2 deploys it to `~/.local/share/claude-mods/compact-rulings` through the
`claude-mods` dotfile group and loads it on every target with `CLAUDE_CODE_PLUGIN_DIRS`
(`assets/claude/env-common.json.tera`). Try it with
`claude --plugin-dir <this folder>` and `/compact`, or run the hook directly:
`echo '{"cwd": "'"$PWD"'"}' | python3 -I -B hooks/precompact_rulings.py`.
