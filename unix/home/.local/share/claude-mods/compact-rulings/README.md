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
3. the session's checkout and branch, and when a plan resolves (`PLAN_ID` env, the
   `mise.local.toml` pin, `.planning/.active_plan`, or the sole plan) the plan path and its open
   request lines verbatim (`- [ ]` lines and the `## Open requests` section).

It is stdlib-only Python 3.9 and exits 0 on every path, so it never blocks compaction.
The fixed instructions are repeated in Codex's `compact_prompt`
(`assets/codex/config-common.toml`); doctor check `compaction-d149` keeps the two in step, and
`compact-rulings-mod` checks this folder and its deployment.

dotfiles-v2 deploys it to `~/.local/share/claude-mods/compact-rulings` through the
`claude-mods` dotfile group and loads it on every target with `CLAUDE_CODE_PLUGIN_DIRS`
(`assets/claude/env-common.json.tera`). Try it with
`claude --plugin-dir <this folder>` and `/compact`, or run the hook directly:
`echo '{"cwd": "'"$PWD"'"}' | python3 -I -B hooks/precompact_rulings.py`.
