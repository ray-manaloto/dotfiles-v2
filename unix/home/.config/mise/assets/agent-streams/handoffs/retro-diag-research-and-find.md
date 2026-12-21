# Handoff: retro, diag agent ran 1 of 8 research routes; whole-disk find came from the lead session

unblocks: none

Date: 2026-12-06. From: lead (dotfiles-v2-35). To: shepherd. Priority: P1. It's a guardrail; the same failures recur.

## Owner request (verbatim)

"/mattpocock-skills:retro focus on why the "Diagnose Mac load 350" agent ran only 1 of 8 research routes and why a whole-disk find came from the lead session, and turn it into a hook or hk check"
"have shepherd prioritize all of these"

## Method

Follow the retro skill's steps by reading its SKILL.md (plugin mattpocock-skills 1.3.2, engineering/retro) and
writing-for-agents. The slash command is user-only, so the agent follows the file instead of invoking it.

## Primary sources

- Lead session (`agentsview`, `history` route): `f3253b2f-8996-479f-8407-80dbba32b972` (`mac~f3253b2f-8996-479f-8407-80dbba32b972`; e.g. `2026-12-06T21:50:03.168Z` `SendUserMessage` citing pid `19886`, diag report `a914f6f7`, and `bfs / -name attest-plan.sh` pid `52827`)
- Its report: ~/dev/tmp/lead-2026-11-30/diag-mac-load-2026-12-06.md
- Related retros: retro-2026-12-06-research-dcg.md, retro-2026-12-06-lead-subagents.md, diag-mac-load-2026-12-06.md

## Facts already established

- The brief listed exa/firecrawl web search but not all 8 canonical routes or the browser fallback. The agent
  ran only the GitHub search API, said so, and its "Research checked" was not enforced anywhere.
  A research-only subagent result has no Stage 1 gate; pr:ship receipts only cover PRs.
- The whole-disk `bfs / -name attest-plan.sh -path *pwf*` (pid 52827) descended from claude pid 19886, which was
  `--resume f3253b2f-8996-479f-8407-80dbba32b972`, the lead session (query `agentsview session messages mac~f3253b2f-8996-479f-8407-80dbba32b972` and `agentsview session search "bfs /"`). Find which tool call or subagent issued it, and why.
  Likely an agent locating pwf's attest-plan.sh. The path is known; see memory reattest-after-plan-edit.

## Deliverables

1. A deterministic guard against filesystem-root walks: a Claude PreToolUse Bash hook, or a dcg custom rule (repo-managed
   dcg config) that blocks `find /`, `bfs /`, `fd . /` and `rg ... /` with a root or $HOME search root. The message
   names the scoped alternative, e.g. `mise where`, a known path, or `~/dev`. Red first: show the current command allowed.
2. Research-route enforcement for non-PR research: decide between a SubagentStop/Stop hook and a `research:receipt` check that
   requires a `Research checked:` line naming all 8 routes, each ran, degraded with fallback, or failed with a reason,
   in any file written under ~/dev/tmp/**/research-*.md or diag-*.md. Reuse the research-sweep skill's route table
   and any existing checker (`git grep -n "Research checked"`).
3. Brief template fix: the lead and shepherd brief template (task-agent-brief or the shepherd launch prompt) embeds the
   8-route requirement. Remove the need to restate it.
Gates via `gate:slot` and `pr:ship-gates` per task-agent-brief step 4; pr:ship to READY; the lead merges.

## Scope add 2026-12-06 (lead)

- The git-shim research probe ran mise without an isolated HOME and repointed the global gh-stack and gh-actions-lock
  symlinks into its scratch dir. ship-gates caught it on sanctioned-shim-shrink. This is the 2nd occurrence (memory
  isolate-home-in-probes). Add a guard, e.g. a doctor row failing on any mise install/shim/symlink under ~/.local
  that resolves into /tmp, /private/tmp, $TMPDIR or a scratchpad.

## Scope addition 2026-12-06 (lead, via shepherd): probes without an isolated HOME

2nd occurrence (memory isolate-home-in-probes): the git-shim research probe ran mise with a scratch MISE_DATA_DIR and no isolated HOME, and the postinstall relinked the live gh extensions (gh-stack, gh-actions-lock) into the scratch dir; this blocked sanctioned-shim-shrink's ship-gates. Add a guard: (a) a hook/dcg rule or brief-template rule that probe/research agents running mise must set an isolated HOME, and (b) optionally a doctor row flagging global mise or gh-extension symlinks that resolve into a scratch/tmp dir. Verification altitude: facts about live symlinks = doctor row; the agent-command rule = hook.

- Briefs cited a task that is not on main (`mise run last30days:run`, only on the unmerged last30days branch d280858d).
  The brief template / research route table must name only commands present on origin/main. A check could resolve every
  `mise run <task>` in ~/dev/tmp/prompt-*.md and handoffs/*.md against `mise tasks` on main.

## Added (lead 18:4x, retro-2026-12-06-spotlight.md)

- The research check requires diag and research reports to carry a "Findings disposition" section (each finding: acted on / filed as a stream / proposal to owner / dropped with reason). This morning's diag-mac-load Spotlight item was silently dropped. Red first: a report without the section fails the check.

## Scope add (lead, 2026-12-06 ~19:00): two shell hangs seen today

1. Self-matching wait: the lead's background loop `while pgrep -f 'lockstep_sync.py runner' ...` matched its own zsh -c argv and never exited (task bs4vwh7d9, stopped by hand).
2. Stream into head: the diag agent's `pmset -g thermlog | head -8` hung for 4h44m (pid 58848, stopped by the lead).
Check: a PreToolUse Bash hook (dcg-style, warn first) flags (a) `pgrep -f <pat>` or `pkill -f <pat>` inside a loop condition where <pat> also appears in the command itself (suggest the `[p]attern` form or a pidfile/receipt wait), and (b) a known never-exiting streamer (`pmset -g thermlog`, `log stream`, `tail -f`, `top` without -l, `fs_usage`) piped into `head` with no timeout. Red-first: both commands above as fixtures.

## Review amendments (queue PR review, 2026-12-06)

1. Evidence references: read the full lead session `f3253b2f-8996-479f-8407-80dbba32b972` (`mac~f3253b2f-8996-479f-8407-80dbba32b972`) and its diag subagent transcript through `agentsview` (`history` route). That session's `2026-12-06T21:50:03.168Z` summary states: `The whole-disk find came from this lead session (claude pid 19886, resuming this conversation's id). In practice it was one of my subagents from before the shepherd took over`, while the diag subagent ran only one of the eight research routes. Pinpoint the exact pre-handoff tool call or subagent invocation inside `agentsview` and quote a sanitized extract in the retro file you write.
2. Research check: when a last30days source degrades, a report that records it as "failed" with a reason is not enough. The browser fallback (the `last30days-browser-fallback` skill) is required and its visits and outcome are recorded in the report; the new check fails a report with a failed last30days source and no browser entry.
