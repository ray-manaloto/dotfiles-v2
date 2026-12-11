# Harness config: where each setting is rendered from

Harness settings, env vars and feature flags change only through mise-managed assets; a live
edit is drift (D97). `mise dot apply` renders every entry below on each target. The
fail-closed `harness-config-drift` doctor check (`mise run doctor:explain harness-config-drift`)
walks the governed live files and fails on any key that nothing here renders.

## Claude Code

| Live file | Rendered from | Targets |
| --- | --- | --- |
| `~/.claude/settings.json` | `assets/claude/{dcg-hooks,learn-hooks,repeat-error-hooks,prompt-hooks,settings-common,ui-common}.json`, `assets/claude/env-common.json.tera` (merge entries in `config.toml`) | every target |
| `~/.claude/settings.json` | `assets/claude/hooks-preskill.json` (`macos-host` group in `config.macos.toml`) | Mac host only <!-- env-policy: ok PreSkillShellCommand opens a blocking startup dialog before Claude Code 2.1.332, a version gate (a mechanism) until the guests reach that version -->|
| `~/.claude/settings.json` | `assets/claude/{ui-mac,settings-mac}.json` (`macos-host` group in `config.macos.toml`) | Mac host only; terminal and notification UI keys only <!-- env-policy: ok Mac GUI terminal UI keys, the UI parity class in docs/project-containers.md (a mechanism) -->|
| `~/.claude/settings.json` `enabledPlugins`, `extraKnownMarketplaces` | `assets/reviewer-plugins.json` through `claude plugin` (`mise run bootstrap:reviewer-plugins`) | every target |
| `~/.claude.json` `mcpServers` (guests: `~/.claude/.claude.json`, because the image sets `CLAUDE_CONFIG_DIR=/home/dev/.claude`) | `assets/claude/mcp-browse.json`, `assets/claude/mcp-claude.json` | every target |
| `~/.claude.json` Global config keys (guests: `~/.claude/.claude.json`) | `assets/claude/global-config-common.json`; `assets/claude/global-config-mac.json` (IDE and AgentsView UI keys only) | every target; Mac host only <!-- env-policy: ok Mac GUI IDE and app UI keys, the UI parity class in docs/project-containers.md (a mechanism) -->|
| `~/.claude.json` `hasCompletedOnboarding` (guests: `~/.claude/.claude.json`) | `assets/claude/onboarding.json` | every target |
| `~/.claude/CLAUDE.md`, `statusline.sh`, `subagent-statusline.sh` | `unix/home/.claude/` (symlinks) | every target |
| Mods (`CLAUDE_CODE_PLUGIN_DIRS`) | `unix/home/.local/share/claude-mods/` (`claude-mods` group) | per `env-common.json.tera` |

### Claude Code compaction

Autocompaction stays on as a safety net at the D127 400K window, and idle compaction is off:
`assets/claude/settings-common.json` sets `idleCompaction: false` (Boolean, default `true`;
<https://code.claude.com/docs/en/settings-reference#idlecompaction>) because idle auto-compaction
discarded context while a session sat idle (anthropics/claude-code#114902).

Prescribed bounded read-only subagents (research and review seats that write findings to a file)
set `autoCompactWindow: 200000` in their frontmatter. The field (v2.1.296+, minimum `100000`)
only lowers the window: the subagent uses the lowest of the frontmatter value, its model's
context window and `CLAUDE_CODE_AUTO_COMPACT_WINDOW` (400K here), so a worker compacts well
below the main thread's ~367K trigger
(<https://code.claude.com/docs/en/sub-agents#auto-compaction>). Keep `inherit`
(omit the field) for skill-dependent or long-document-writing agents, which re-read reference
material after each compaction (anthropics/claude-code#113237); #97733 measures 250-300K as the
cost-efficient band. The field is inert when the session itself runs as the agent (`--agent`) or
on a 200K-window model. No agent definitions are managed here yet; this is the convention for
the agents we add.

## Other harnesses

The drift check governs Claude first; G32-4 adds these files to `assets/harness-config.json`.

| Harness | Live file | Rendered from |
| --- | --- | --- |
| Codex | `~/.codex/config.toml`, `hooks.json`, profiles, agents, rules | `assets/codex/**` (merge and copy entries in `config.toml`) |
| agy | `~/.gemini/antigravity-cli/settings.json`, `~/.gemini/config/{mcp_config.json,hooks.json,AGENTS.md}` | `assets/gemini/**`, `unix/home/.gemini/config/` |
| OpenCode | `~/.config/opencode/{opencode.json,AGENTS.md}` | `unix/home/.config/opencode/` |
| Hermes | `~/.hermes/config.yaml`, `~/.hermes/SOUL.md` | `assets/hermes/mcp-browse.yaml`, the `SOUL.md` block in `config.toml` |
| zcode | `~/.zcode/AGENTS.md` | `assets/agents/zcode-AGENTS.md.tera` |

Codex auto-compaction stays at its documented default: no `model_auto_compact_token_limit` is
managed (<https://developers.openai.com/codex/config-reference>: "unset uses model defaults").

OpenCode plugins are declared in opencode.json's v2 `plugins` array (for example
`graphify-opencode@1.1.1`) and mirrored in `assets/reviewer-plugins.json`;
opencode installs the npm package at first session start. The Graphify MCP the
plugin adds signs in per host or guest with `opencode mcp auth graphify` (an
owner browser step, like the Claude guest MCP logins). On the full Mac-host
path the `reviewer-plugins` doctor check also probes `opencode plugin list`, so
a declared-but-not-loaded plugin fails instead of passing on the JSON string
alone; guests and CI keep the declaration check.

OpenCode web search is declared in `opencode.json` as `websearch.provider = "random"`, the only
multi-provider mode (<https://opencode.ai/docs/websearch>): OpenCode keeps a randomly selected
provider until it fails, then switches to another available provider, while a provider pinned by
id never fails over. A provider is available only when its key is in OpenCode's environment
(`EXA_API_KEY`, `FIRECRAWL_API_KEY`, `PARALLEL_API_KEY`, `TAVILY_API_KEY`, `TINYFISH_API_KEY`;
TinyFish's is optional), and no key is committed here.

Key delivery is not wired yet: `shared.toml` declares Exa and Firecrawl with `env = false`, no
proxy rule covers a websearch provider from the paid profile, and the other three names appear
nowhere. Until the keys reach OpenCode (Doppler names plus fnox proxy rules per provider domain),
`random` has little to rotate across. Limits
(<https://opencode.ai/docs/websearch#limits>): a rate-limited provider waits `Retry-After`
(60 s default), a used-up quota or provider error waits 15 minutes, and when every provider is
cooling down the search fails immediately with the last provider's error. An HTTP 402 is the last
attempted provider's error, not proof that every provider is out of quota: check the other
providers' cooldown causes before adding or rotating a key, and do not pin a provider to dodge it.
The session's remembered provider is not config, and a restart clears it.

### OpenCode paid launches

`mise run opencode:paid [--restart] [--yes] [--dry-run] [--profile <name>]` is the launch path for the
paid `opencode-paid` fnox profile (`unix/home/.config/mise/tasks/opencode/paid`). It always runs
`fnox check --all --strict` first (bounded by the same `OPENCODE_PAID_VERIFY_TIMEOUT` budget as
below, a timeout exits 124) and never prints values. Without `--restart` it execs
`fnox ... proxy run -- opencode --standalone` for the foreground TUI. With `--restart` it drains
fail-closed (refuses while the server reports running sessions, and when
`opencode api get /api/session/active` cannot be read or has an unexpected shape; only a server that
is not running counts as idle — positively stopped means no registration file
(`${XDG_STATE_HOME:-~/.local/state}/opencode/service.json`) or a registered pid that no longer
exists, because `service status` prints `stopped` for a registered-but-unhealthy server too, and a
live registered pid with no URL is unknown and refuses; the drain probe itself is bounded by a 5s
budget, discovery included (plus the bounded TERM/KILL grace), and a timeout is an unknown state
that refuses), confirms (unless `--yes`), then under an atomic `restart.lock` mkdir in the state
dir (held across the final drain re-check, the restart, verification and the ledger record; a
live holder refuses exit 2 naming manual lock removal as recovery, a dead holder pid is
reclaimed under an atomic reclaim guard) recaptures the baseline pid and refuses if it changed
during confirmation, re-checks
the drain immediately before the restart, restarts the background service with
`fnox exec -- opencode service restart` (no `--standalone`), then polls `/api/info` for a new
pid (discovery and each probe share the one remaining `OPENCODE_PAID_VERIFY_TIMEOUT`, default
60s, deadline for this poll — spent once, with no second poll budget — and a probe that ignores
SIGTERM at the deadline is SIGKILLed after a short grace; the restart command itself gets its
own full `OPENCODE_PAID_VERIFY_TIMEOUT` budget before this poll starts (TERM the whole
descendant tree — `fnox exec` spawns its command rather than exec-ing — grace, KILL, reap) and
a timeout records `restart-timeout` and exits 124 instead of holding the restart lock forever,
so the worst case is roughly one budget for the restart plus one for the poll, after the
already-bounded check) and checks that pid carries `MUSE_API_KEY` (presence
via `/proc/<pid>/environ` on Linux, else `ps eww` with the argv prefix stripped, never printed;
when argv is empty or cannot be located in the `ps eww` output verification fails closed rather
than scanning the whole output, which could match an argv token). The drain is best-effort,
not a guarantee: OpenCode has no server-side drain or pause-new-sessions operation (the
documented API operation list keeps session creation available throughout and has no
drain/quiesce operation — the only pause route pauses automations — and `opencode service`
offers only start/restart/status/stop/get/set/unset), so a client that starts a session in the
milliseconds between the final drain check and the daemon stop can still be interrupted. The
confirmation prompt and the immediate re-drain minimize that window but cannot eliminate it,
the restart invocation follows the final drain with nothing intervening but the exit-code
capture, and operators must not start new sessions during a restart. A restart injects env-mode secrets only: `fnox exec` cannot deliver the
proxy-rule provider keys, so those need the background service itself supervised under
`fnox proxy run` (pitchfork/launchd). Every completed attempt at a restart appends one JSON object to
`${XDG_STATE_HOME:-~/.local/state}/dotfiles-v2/opencode-launch/launches.jsonl` (`ts`, `action`,
`profile`, `env_mode`, `pid_before`, `pid_after`, `muse_key`, `info_ok`, `result`; `result` is `ok`,
`restart-failed`, `restart-timeout`, `info-unavailable`, `pid-unchanged` or `muse-key-missing`); a failed ledger write
only warns, and an interrupt (SIGINT/SIGTERM) during the restart exits 130/143 without a ledger
entry — the daemon may already be stopped or half-started then, and the next invocation
recaptures its baseline under the lock. Probes are gated on `opencode service status` (the registered URL) because
`opencode api` starts a stopped service: a positively stopped service (no registration, or a
registered pid that no longer exists) counts as idle without an
`api` probe, `--dry-run` exits before any probe, and cancelling the confirmation cannot autostart
one. The pre-restart pid probe is likewise skipped when no service is registered, and a registered
service whose pre-restart `/api/info` gives no baseline pid — before the prompt or on the
post-confirmation recapture — refuses before any restart (an empty baseline is accepted only
for a positively stopped service).

OpenCode's Meta provider (`providers.meta`) uses the native v2 provider shape
(<https://opencode.ai/docs/providers#custom>): `package =
@opencode/ai/providers/openai-compatible/responses`, `env = ["MUSE_API_KEY"]`, and
`settings.baseURL = "https://api.meta.ai/v1"` with `settings.apiKey = "{env:MUSE_API_KEY}"`.
Each model (`muse-spark-1.3`, `muse-wonder-1.0`) declares native `capabilities` (input/output
media, reasoning) and `settings` (`reasoningEffort`, `reasoningSummary`, `include`) instead of
the legacy `npm`/`options`/`reasoning`/`modalities` fields, which v2 silently drops under
`providers`. The key value comes from OpenCode's environment (Doppler-managed), never from the file.

## What the check accepts

`assets/harness-config.json` (schema `schemas/harness_config.schema.json`) lists:

- `targets`: each governed file. `govern: "all"` covers every key; a list covers only those
  top-level keys. `~/.claude.json` governs the documented Global config keys
  (code.claude.com/docs/en/settings-reference.md#global-config-settings), `mcpServers`, and the
  settings keys Claude still reads from it as a fallback; the rest of that file is state Claude
  writes for itself. `shadowed_by` accepts a fallback copy while `~/.claude/settings.json`
  renders the key, because the settings file wins.
- `allowlist`: key paths the harness writes itself, each with a cited reason.
- `deferred`: key paths a named stacked G32 layer brings under management. They print as `WARN` lines naming the layer, and that layer removes the entry.

Findings name the key path, never the value:

- `unowned`: render the key from a fragment and `mise dot apply`, or allowlist it with a reason.
- `not-applied`: a fragment `mise dot status` does not report `applied`; run `mise dot apply`.
- `value`: a marketplace whose source differs from `reviewer-plugins.json`.
- `source`: the fragments resolve outside the checkout the check runs from.

The check skips in CI and under `DOTFILES_DOCTOR_SCOPE=repo` (pre-push), like the other
live-host checks.

## Retiring a key

A `merge = true` entry owns only the keys in its source and never removes a key you delete from
it (<https://github.com/jdx/mise/blob/main/docs/dotfiles/edits.md#merge>). Deleting a key from a
fragment therefore leaves it live and the drift check turns red. Set the key to its off value in
the fragment instead, or remove it from the live file through a managed step.
