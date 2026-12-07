# Stream prompts

One `<slug>.md` per queued stream in `../queue.json`. The prompt is public (this repository is public) and must name
its handoff, a committed repository file. `~/.local/bin/dotfiles-sanctioned agents:launch <slug>` reads both from
the pinned origin/main export, so a stream is queued only by a merged PR. See docs/agent-streams.md.
