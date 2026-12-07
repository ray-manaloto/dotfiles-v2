# Handoff: lead-agent-guard hook (new stream, not started)

unblocks: none

Source: ~/dev/tmp/lead-2026-11-30/retro-2026-12-06-lead-subagents.md (owner: "turn it into a hook or hk check that blocks the Agent tool in the lead session").

## Scope

Fixes 1-4 of the retro: PreToolUse hook `lead-agent-guard` (matcher `Agent`) + `shepherd:takeover`/`shepherd:release` mise tasks writing/clearing `$XDG_STATE_HOME/dotfiles-v2/shepherd-owns-work`; doctor row; hk registration step; warn-only Stop hook showing running subagents and lead-parented pr:ship/gate:slot processes.
Model it on the existing `heredoc-script-hint` hook (mise.toml:623-632, unix/home/.gemini/config/hooks/heredoc-script-hint.py, registered for Claude via unix/home/.config/mise/assets/claude/assets/claude/dcg-hooks.json). Verify the hook payload actually carries the session name (or use CLAUDE_CODE_SESSION_NAME) on Claude Code 2.1.337 before relying on it; the shepherd session (`dotfiles-v2-4f`) must stay allowed.

## Order

Touches assets/claude/dcg-hooks.json + hooks (not hk.pkl beyond one registration step); shepherd decides placement relative to sanctioned-shim-shrink and research-dcg-guards (both touch hk.pkl).

## Steps

`mise run worktree:new lead-agent-guard`; load task-agent-brief, verification-altitude, plugin-dev:hook-development. Red-first unit tests; doctor + hk proofs; hold before gates until the shepherd releases a slot; Stage 1/2; pr:ship; report PR + sha to the shepherd.

## Suggested skills

task-agent-brief, verification-altitude, plugin-dev:hook-development, update-config
