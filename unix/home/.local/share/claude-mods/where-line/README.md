# where-line

A Claude Code mod that adds powerline rows under the status line (and re-flows a too-wide
status line at its separators), showing where the
session runs: the host role (`mac`, `vm`, `pc`, `ctr-mac`, `ctr-pc`, `proj-<repo>`) with a
host, container or VM icon, the Tailscale node, IP and tailnet (MagicDNS suffix), the git
checkout's absolute path (a linked worktree's own path), the pinned `PLAN_ID`, and the load average with free memory.

The statusLine command (`~/.claude/statusline.sh`) keeps drawing the Claude row, and its
rate-limit cache for `agent-tab-health`, above these rows. The mod runs
`~/.local/bin/claude-where` at session start and every 30 seconds, never per render, and
draws from that cached answer. Without the helper, or on a Claude Code without the
`StatusLine` render site, only the statusLine command's output shows.

Set `CLAUDE_WHERE_STYLE=flat` to drop the Nerd Font glyphs (arrows and icons).

dotfiles-v2 deploys it to `~/.local/share/claude-mods/where-line` through the
`claude-mods` dotfile group and loads it with `CLAUDE_CODE_PLUGIN_DIRS`
(`assets/claude/env-common.json.tera`). Test with `claude plugin test <this folder>`.
