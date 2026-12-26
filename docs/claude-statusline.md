# Claude Code status line and subagent cap

Every host (Mac, Tart VM, the `ctr-mac` / `ctr-pc` containers, `proj-*` guests and pc) gets
the same Claude Code status line and a host-specific concurrent subagent cap from mise-managed
`~/.claude/settings.json` fragments (D86).

## What draws it

- `~/.claude/statusline.sh` (the `statusLine` command, owned by `assets/claude/settings-common.json`)
  draws the Claude row: repo, branch, model, context, rate limits, cost. It also keeps the
  rate-limit cache that `agent-tab-health` reads (`tests/test_statusline_usage.py`).
- The `where-line` Claude Code mod (`unix/home/.local/share/claude-mods/where-line`, deployed by
  the `claude-mods` dotfile group and loaded through `CLAUDE_CODE_PLUGIN_DIRS`) hooks the
  `StatusLine` render site and adds a powerline row under that output:
  host role (`mac`, `vm`, `pc`, `ctr-mac`, `ctr-pc`, `proj-<repo>`) with a host/container/VM
  icon, Tailscale node, IP and tailnet (MagicDNS suffix), the git checkout's absolute path (the worktree's own path in a linked worktree), `PLAN_ID`, and load with
  free memory. The mod also re-flows a Claude row wider than the terminal at statusline.sh's
  ` │ ` separators. Everything stays within the rows the render site allows (at most five): the
  where-segments wrap onto further rows while rows are spare, and whole trailing rows are left
  out when they are not; a Claude row whose wrap would not fit is passed on unchanged. Widths
  are counted in terminal cells (wide characters take two), a Claude line the terminal still
  wraps counts every row it takes, and a segment wider than a whole row (a long path) keeps its
  tail behind a leading `…`.
- The mod reads `~/.local/bin/claude-where` at session start and every 30 seconds, never per
  render. The helper caches Tailscale answers for 60 seconds (`CLAUDE_WHERE_TS_TTL`) and the
  resolved `tailscale` binary, since a mise shim costs about 150 ms against about 10 ms for the
  real binary. On a Claude Code without the `StatusLine` render site, or without the helper,
  only `statusline.sh` shows.
- The arrows and icons are Nerd Font glyphs. Set `CLAUDE_WHERE_STYLE=flat` in a terminal
  without one.

## Subagent cap

`CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS` caps subagents per Claude session (upstream default 20,
no documented maximum). `assets/claude/env-common.json.tera` is its only owner: 16 on the Mac
host (macOS without the `vm` mise env), 20 everywhere else. Subagents run inside the parent
`claude` process, so the cost is quota and 529 bursts on wide fan-outs more than memory. Each
herdr tab is its own session with its own cap, and Mac tabs are admitted by resource headroom (the
gate_slot host signals), never a tab count
([agent streams](agent-streams.md#admission-utilization-bound-with-a-safety-floor)).
Tabs on the pc `hc` machine run their `claude` processes on pc, not on the Mac.

## Rollout

Claude Code picks up `settings.json` edits in a running session, but `env` values such as the cap
and `CLAUDE_CODE_PLUGIN_DIRS` (which mods load) are read when a session starts. After `mise dot apply`
(on guests, the next `container:sync` / `vm:sync`), restart open Claude sessions before judging the
new cap or the where-line row.

## Checks

`mise doctor project` runs `claude-where-line`: one fragment owns each of the cap,
`CLAUDE_CODE_PLUGIN_DIRS` and `statusLine`; the mod is complete; live, every
`CLAUDE_CODE_PLUGIN_DIRS` entry is a mod and the cap matches the host. Test the mod with
`claude plugin test unix/home/.local/share/claude-mods/where-line` and the helper with
`tests/test_claude_where.py`. The hk step `claude-mods` validates, type-checks and
tests the mods when one of their files changes. A commit that only deletes files does not start it, and
CI has no `claude`, so there it prints `NOT CHECKED`. The hk step `bun-lint` lints the mods, also in CI.
