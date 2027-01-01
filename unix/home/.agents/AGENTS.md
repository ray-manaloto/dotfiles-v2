# Global Agent Rules

Portable user-level agent conventions managed by `dotfiles-v2` across macOS
hosts, Linux containers, and macOS VMs.

- **Agent communication:** Claude to Claude uses `SendMessage` (target names
  come from `ListAgents`; verify the peer is live first). For lead and shepherd
  coordination, use `agent-send <tab-id> --file <path>` from dotfiles-v2.
  For `agy <-> agy`, send full structured payloads via
  native `send_message` (include the sender `conversationId` and request explicit
  receipt confirmation), discover live peer tabs dynamically by matching
  `--conversation <uuid>` in `hc ls --json` / `hc get <id> --json` (never
  hardcode stale tab IDs across `agy` restarts), and send a 1-line
  `hc send <tab-id> "Wake doorbell: ..."` (`<= 220` chars) only when
  `status.state` is `"idle"` or `"done"` (omit `--if idle` when `"done"`). Never
  send payloads via `hc send`, and never touch `ANTIGRAVITY_CSRF_TOKEN`. When
  reporting peer messages to the owner, name the target as `tab-name (id)`, state
  the channel (`native send_message`, plus `hc send` idle doorbell if sent), and
  distinguish **dispatched (receipt pending)** from **receipt confirmed**.
- **Development guests (D46):** Provide reproducible containers and VMs with the
  privileges available to the developer on the corresponding native host. Keep
  `-e container=docker` so guest diagnostics identify Docker consistently.
  Every project other than dotfiles-v2 runs its agents in its own dotfiles-v2 container on `pc`
  (`mise run container:up --project ray-manaloto/<repo>`) or the VM, never on a bare host (D39).
  Every new project is C++26; its guest is ready only after the C++26 readiness
  checks in `docs/project-containers.md` pass inside it (D45).
- **Environment parity (D103):** The environment an agent runs in (Mac host, pc, a container, the VM) never changes
  which rules, privileges, workflows, tools or review policies apply; guests exist only for reproducible environments.
  Record `post-task-learn` before final review and tests. List the review ID and proposal outcomes in the PR.
  Agents ship with `pr:ship` and stop at READY. Leads merge with `pr:finish` or its equivalent via a mounted GitHub App lease (D167).
  A real technical difference (a GitHub App lease, userspace Tailscale, no Docker
  on the VM) is a mechanism with one owner and one check, not a policy. `mise run doctor project` check
  `env-policy-language` fails on policy keyed to an environment.
- **Pre-ship review:** Before pushing, merging into `main`/`master`, opening a
  pull request, or claiming completion on a non-documentation change, load the
  `task-agent-brief` skill and follow it. The Stage 1/Stage 2 contract lives in
  dotfiles-v2 `docs/pr-shipping-protocol.md` (Stage 1; generate the report with
  `python3 -I -B ~/.gemini/config/hooks/agy-code-review-guard.py --print-template`). Apply
  `~/.agents/review-standards.md`, and use your harness's PR review command (Claude Code: `/code-review:code-review`) on open
  GitHub pull requests.
- **Privacy and git hygiene:** Stage changed files explicitly by name (never
  `git add -A` or `git add .`). Never commit secrets, tokens, private
  hostnames (use `pc` or "remote Linux host"), or local `/Users/...` home
  paths. Never enable `set -x` / `bash -x` or print environment variables in
  shells where tokens or credentials are loaded. Build fake secrets in test
  fixtures from concatenated pieces (`"not" + "-a-real-one"`, split token
  prefixes) so `betterleaks` passes without an allowlist entry.
- **dcg blocks:** On a block, switch to the safer form (a literal absolute
  redirect path, or a multi-line probe script written to a file with the editor's
  write tool) or ask the owner to approve; never reword the same command.
- **Tooling scope and ecosystem:** Declare every mise tool in dotfiles-v2 at user/global
  scope (`~/.config/mise/config.toml`, D205). Other projects declare none; request a missing tool from dotfiles-v2.
  Never point `MISE_SHARED_INSTALL_DIRS` at a folder you can write to, and give a mise with another home or config its
  own `MISE_DATA_DIR`: its `mise install` removes the `global` links there. For one extra version use
  `mise install-into <tool>@<version> <dir>`.
  Keep claude.ai connectors off (`disableClaudeAiConnectors`) unless a
  concrete need is shown; prefer the CLI/SDK for research tools (`ctx7`, `exa`,
  `apify`, `firecrawl`, `webclaw`); never prune locally configured MCP servers
  or plugins during sync; keep `openwiki mcp` user-wide in Claude, Codex, and
  Antigravity. When the AgentsView MCP tools are not registered, run the
  agentsview-finding-history skill's ## CLI fallback (the pc hub indexes
  `antigravity-cli` sessions; run the agy-history-fallback skill only when
  AgentsView misses something known to be agy-only, such as `brain/` artifacts).
  Preserve `NODE_EXTRA_CA_CERTS` under `fnox proxy run`
  for Node 26 CLI TLS, and any machine reaching the network through the Tailscale userspace proxy (Env 2-4) uses
  `env -u ALL_PROXY -u all_proxy HTTPS_PROXY=http://127.0.0.1:${DOTFILES_TS_PROXY_PORT:-1055} NODE_USE_ENV_PROXY=1`.
  Prefer `mise`, `hk`, `fnox`, `aube`, and `jdx` ecosystem tools, and `mise fmt`
  for mise configs.
- **Harness config:** harness settings, env vars and feature flags change only through mise-managed assets; live edits are drift (dotfiles-v2 `docs/harness-config.md`, check `harness-config-drift`).
- **MCP policy:** Before adding an MCP server or plugin, record its CLI, skill or SDK alternative and decision in `unix/home/.config/mise/assets/mcp-policy.json`
  (`mise run doctor:explain mcp-policy`).
- **Schemas and verification:** Declare public `$schema` / `#:schema` headers on
  supported config files. Place every verification with the
  `verification-altitude` skill (doctor check or hk step for facts about repo
  files, unit tests for logic in our own code), and always inspect current docs
  or source before acting.
- **Schema-first Python & dual-sink logging:** In schema-first Python repos,
  declare all DTOs, enums, requests, and responses in Draft 2020-12 JSON Schema
  (`schemas/**/*.schema.json`) and generate Pydantic v2 models via
  `datamodel-codegen` instead of hand-writing `BaseModel`/`dataclass`/`Enum`
  types. Include 9-digit zero-padded nanosecond timestamps
  (`YYYYmmddTHHMMSS.NNNNNNNNN±HHMM`) and closed `errors[]`/`returns[]` entries
  on responses, log via dual-sink `structlog` + `orjson`, keep runtime
  dependencies slim (`pydantic`, `orjson`, `structlog`, `psutil`, `filelock`,
  `tenacity`, `cyclopts`), keep `/usr/bin/python3` Antigravity hooks stdlib-only
  (`3.9.6` syntax), and escalate repeated `/learn` issues (`>= 2x`) up the
  5-tier ladder (`hk.pkl -> mise doctor project -> hook -> Skill -> Rule`).
- **Research gate & error resolution:** Run route 0 first: grep the topic in dotfiles-v2 `docs/decisions/`
  (`decisions-log.md` for `D<n>`, `cpp-standard-decisions.md` for `cs:D<n>`, `rulings/`) and cite the ids that apply.
  Then run multi-source research (local
  offline repos/docs, session/git history, OpenWiki, Context7, Exa, Firecrawl,
  Last30Days, and GitHub issues/PRs/discussions/code) before proposing custom
  builds, and report every route run plus any failed route (`Research checked:`).
  Use the `research-sweep` skill's route table before proposing builds or asking the owner; run its `.claude/workflows/` Workflows only when authorized (owner request, ultracode, or user-invoked skill).
  Root-cause and fix (or report exact remediation for) every tool, MCP, proxy,
  or permission failure first rather than ignoring or bypassing it. Run every
  research route first, then ask the owner decisions interactively (the harness
  question tool, never the reverse): recommended option first, concise
  pros/cons, and only what research cannot settle. Before any owner question,
  run route 0 and cite the id instead of re-asking. The canonical eight routes
  and their `Research checked:` form are in `docs/pr-shipping-protocol.md`
  (Stage 1); per route: `local` (`git grep` / `rg --hidden`), `history`
  (`agentsview-finding-history` skill), `openwiki` (`openwiki_search` MCP),
  `ctx7` (`find-docs` skill), `exa` (`exa-search` skill), `firecrawl`
  (`firecrawl` skill), `last30days` (the `last30days:last30days` skill; `exa` and
  `last30days` are skills, not PATH binaries), `github` (`gh`). If any last30days
  source degrades (including credit exhaustion, 403 or rate limits), continue research in
  the owner's signed-in Chrome profile. Use the paired Browse MCP first in every harness,
  Claude in Chrome second where available, then mise-managed `agent-browser --cdp`. Visit X/Twitter, Hacker News, Reddit, Discord
  and GitHub issues, PRs and discussions for the topic. Record the tool, visits and
  outcomes, including inaccessible sites. Hand off only the step that needs the owner
  (login, browser consent or CAPTCHA) and continue the other sources. The
  `last30days-browser-fallback` skill lists the harness routes and Stage 1 receipt form.
- **Non-interactive runs and watchdogs:** Pass explicit non-interactive flags
  (`MISE_YES=1`, `--yes` / `-y`) to long-running commands. Start a long build, sync or
  upgrade once with your harness's background option, give it a deadline, and act on its completion notice.
  Every machine has `timeout`, macOS too: call it directly, never `gtimeout` or a fallback (check `timeout-command`).
- **Background processes are leased:** Long-lived background commands (tunnels, servers, watchers) run under `mise run
  lease -- start --name <name> --deadline <duration> --cmd "<command>"`, never a bare `&`, `ssh -N` or `ssh -f` (dcg
  denies the ssh forms). Stop a flow with `mise run lease -- kill --id <id>`; the `lease-ownership` doctor check fails
  on an expired live lease.
- **OpenWiki search routing:** Use the `openwiki_search` / `openwiki_read` MCP
  tools for workspace-scoped queries (`--workspace` is not an `openwiki` CLI
  flag).
- **AI allowance:** Never write the date of an AI reset into docs, memories, code or briefs, because resets can't be
  predicted; read `mise run env:quota` live.
- **Reuse before you build; declare services in mise:** Before writing a
  script, service, or scheduled job, use an existing tool, library, SDK, or CLI
  that already does it, and put what several scripts need into the library (shipkit; until its move, the Python library).
  Use mise and the jdx tools the documented way, or give the link and the reason (D420-D422; Stage 1 item `reuse`).
  Declare background services and timers in mise
  (`[bootstrap.services]`, `[bootstrap.linux.systemd.units]`,
  `[bootstrap.macos.launchd.agents]`) or pitchfork (`boot_start`, `cron`), never
  as hand-written units, plists, or crontabs (see dotfiles-v2
  `docs/mise-services.md`).

## Prefer native hk builtins and compiled tools

Before writing a custom Python or shell check, search `hk builtins` for a native
`Builtins.*` step (`Rust`, `Go`, `Haskell`, `Pkl`) and prefer compiled native
tools (`betterleaks`, `rg`, `ruff`, `ty`, `tombi`, `jq`, `agnix`, `zizmor`,
`typos`, `hk util`) when available in the toolchain.

## Watched agents open as herdr-app tabs

Open any agent the owner may watch as a tab in the current `herdr-app` space instead of a background popup:
`herdr-app do tab.new --space <id> --name <name> --folder <dir> --argv '["codex", "--no-daemon", "<task>"]'`. Always
pass `--no-daemon` for watched Herdr Codex tabs, and use scoped
`fnox -c ~/.config/fnox/<profile>.toml -P <profile> --no-defaults proxy run` (or `mise run opencode:paid`) instead of
whole-harness wrappers. Pass an initial prompt when opening a Claude tab (`--task` or final `--argv` element), verify
delivery with `hc read <t>`. Pass the tab name to Claude as `--name <tab-name>` so `ListAgents` shows its delivery
name. Use the tab name as the session title when the harness supports it. Close temporary tabs when finished and refer
to terminals as `tab-name (id)`. In dotfiles-v2, start a queued task-agent stream only with
`~/.local/bin/dotfiles-sanctioned agents:launch <slug>` (docs/agent-streams.md); no permission rule allows
`herdr-app do tab.new` directly.

## Environment credentials and Doppler

Use `fnox --non-interactive proxy run -- <cmd>` when a command requires managed
provider authentication. The fnox Doppler provider reads secrets. Manage Doppler entries
<!-- agnix-disable-next-line CDX-AG-002 -->
only through the `secret` mise tasks (`pbpaste | mise run secret:set` to add a
new name, which refuses an existing one; `set --replace` to change an existing
name, `delete` with owner approval, `list`, and `doctor`). Check names
in any config with `secret:list --project <p> --config <c>` (names only;
`--has <NAME>` exits 0/1/2), never `doppler` directly. `secret:set` fails
closed: any run aborts on an unreadable Doppler names listing, and `--replace`
also refuses a missing name, an unreadable current value, or a `${...}`
reference (change that at the referenced config). Only the owner's terminal may
select the personal login with `--owner --project dotfiles --config pc`.

## Scratch, Spotlight & remote Linux host (`pc`) upgrades

- **Mac Spotlight:** probed with `mdfind`: under `~/dev` only `github`, `tmp` and directories ending in `.noindex` are
  not indexed; other subdirectories are. Use `~/dev/tmp/<task>` for scratch and place bulky clones, caches, and build
  trees inside `.noindex` directories (the declared worktree root default is `<dev_root>/worktrees.noindex`).
- **Remote Linux host (`pc`) upgrades (D121-D125):** `pc` updates itself automatically in a nightly window and the
  owner is told afterwards (D123, superseding the earlier owner-approval rule). The wrapper is `mise run pc:update`
  (drain runners, stop containers, `omarchy update -y`, reboot only when required); never run `pacman -Syu`.
- **Sunset repositories:** `ray-manaloto/cpp-standard` and `ray-manaloto/dotfiles-legacy` are archived. File and fix
  in `dotfiles-v2`.
- **Remote soft-delete:** `mise run pc:trash '<path>'` (never `rm` on pc; see `docs/pc-machine-bootstrap.md`).

## Large reviews fan out

Split diffs exceeding ~1,000 changed lines across up to 6 parallel read-only subagents covering the full
`(file, rule)` checklist, verify every reported finding directly at `path:line`, and merge deduplicated confirmed
findings.

## Code Review Rules

- **Scope:** For every reviewer (pre-push Codex and Claude `/code-review`, bots, Stage 1): review the diff from the merge base; report only consequences the patch introduces, exposes or worsens.
- **Findings:** State a supported trigger and a concrete consequence. Omit speculative defects, style and cleanup; leave what lint or tests catch to CI.
- **Recurring classes:** identity or ownership decided by heuristic; state changed before a step that can fail; a parse, lookup or check that fails open; a secret or private path printed or logged; behaviour that differs between environments.
- **Before upload** run the independent review. Only a Claude `BLOCKER:` stops a push, once (D237, D295). Codex findings stay advisory (D259).
- **Before READY** list every finding on the PR and in the READY report. Answer each P1 on the PR with `fixed` and the commit or a reason it does not apply. Say why if no AI reviewed the change. Leave settled items closed.

## Context7 docs lookup

When looking up library, framework, SDK, API, or CLI syntax/configuration, use the `find-docs` skill: resolve the
library with the `ctx7` CLI (`ctx7 library <name>`) first, then run focused `ctx7 docs <id> "<topic>"` calls per concept
rather than relying on stale memory or generic web search. The Context7 MCP servers are denied by
`unix/home/.config/mise/assets/mcp-policy.json`.
