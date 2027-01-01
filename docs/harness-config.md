# Harness config: where each setting is rendered from

Harness settings, env vars and feature flags change only through mise-managed assets; a live
edit is drift (D97). `mise dot apply` renders every entry below on each target. The
fail-closed `harness-config-drift` doctor check (`mise run doctor:explain harness-config-drift`)
walks the governed live files and fails on any key that nothing here renders.

## Claude Code

| Live file | Rendered from | Targets |
| --- | --- | --- |
| `~/.claude/settings.json` | `assets/claude/{dcg-hooks,learn-hooks,repeat-error-hooks,prompt-hooks,settings-common,ui-common}.json`, `assets/claude/env-common.json.tera` (merge entries in `conf.d/dotfiles.toml`) | every target |
| `~/.claude/settings.json` | `assets/claude/hooks-preskill.json` (`macos-host` group in `config.macos.toml`) | Mac host only <!-- env-policy: ok PreSkillShellCommand opens a blocking startup dialog before Claude Code 2.1.332, a version gate (a mechanism) until the guests reach that version -->|
| `~/.claude/settings.json` | `assets/claude/{ui-mac,settings-mac}.json` (`macos-host` group in `config.macos.toml`) | Mac host only; terminal and notification UI keys only <!-- env-policy: ok Mac GUI terminal UI keys, the UI parity class in docs/project-containers.md (a mechanism) -->|
| `~/.claude/settings.json` `enabledPlugins`, `extraKnownMarketplaces` | `assets/reviewer-plugins.json` through `claude plugin` (`mise run bootstrap:reviewer-plugins`); `assets/apm/live/apm.yml` through `apm install -g` (`mise run bootstrap:apm`, doctor check `apm-plugins`) for plugins that no other installer writes | every target |
| `~/.claude.json` `mcpServers` (guests: `~/.claude/.claude.json`, because the image sets `CLAUDE_CONFIG_DIR=/home/dev/.claude`) | `assets/claude/mcp-browse.json`, `assets/claude/mcp-claude.json` | every target |
| `~/.claude.json` Global config keys (guests: `~/.claude/.claude.json`) | `assets/claude/global-config-common.json`; `assets/claude/global-config-mac.json` (IDE and AgentsView UI keys only) | every target; Mac host only <!-- env-policy: ok Mac GUI IDE and app UI keys, the UI parity class in docs/project-containers.md (a mechanism) -->|
| `~/.claude.json` `hasCompletedOnboarding` (guests: `~/.claude/.claude.json`) | `assets/claude/onboarding.json` | every target |
| `~/.claude/CLAUDE.md`, `statusline.sh`, `subagent-statusline.sh` | `unix/home/.claude/` (symlinks) | every target |
| Mods (`CLAUDE_CODE_PLUGIN_DIRS`) | `unix/home/.local/share/claude-mods/` (`claude-mods` group) | per `env-common.json.tera` |

### Hooks skip the mise shims

Every start through a mise shim reads all config files and resolves the whole tool list. On pc that is 0.2 to
0.5 s instead of about 20 ms, and one Claude Bash call started about nine shims (#1606). So:

- The managed Python hooks run `/usr/bin/python3 -I -B`, as Antigravity's do. They are written for Python 3.9, the
  version on macOS.
- The dcg hooks, both Claude status lines and `agy-dcg-guard.py` start `dcg` and `jq` through
  `~/.local/share/mise/installs/<tool>/global`, and fall back to the shim when the link is missing. mise documents this
  link as [a fixed path to the global version](https://mise.jdx.dev/ide-integration.html#global-version-link). It moves
  in one step on every install or upgrade, so a running session uses the new version at its next hook.
- `TE_PYTHON` and `PWF_TRUSTED_PYTHON` in `env-common.json.tera` give the tokeneconomizer and planning-with-files
  plugins the same link for python.
- Codex reads `~/.codex/.env` at start and hands it to its hooks. mise keeps one block there with `TE_PYTHON`, and leaves
  the rest of the file alone. Codex sets each name in that file even when its environment already has one, so this
  value also replaces the `TE_PYTHON=python3` of the guest launcher. planning-with-files names `python3` itself in its
  Codex hooks, so those still use the shim, except where Codex was started through `mise exec`.
- The `agentsview`, `vb` and `board` wrappers in `~/.local/bin` run the tool through the same link. mise drops the link
  while the selected version is not installed, for example when its download failed or another tool was installed first.
  The wrappers then run mise's `latest` link, the newest installed version, and say so on stderr.
- A `mise install` that reads another config removes these links from every installs folder it may write to: its own
  `MISE_DATA_DIR`, and each folder in `MISE_SHARED_INSTALL_DIRS` (jdx/mise#18086, #1918). Every rollout checks and
  repairs them; `mise -C ~ install` does so by hand.
- mise makes and moves the `global` link after the `postinstall` hook. So `agentsview` first asks `mise which` when the link
  is missing, which `bootstrap:skills` needs on a first install, and right after an agentsview update `bootstrap:skills`
  still writes the previous version's skill text; `mise run bootstrap:skills` refreshes it.
- A shim also passes mise's `[env]` on. The only value a managed Claude hook needs from it is `DOTFILES_SCRATCH_ROOT`
  (`gh-flag-guard`), so the same file sets it.
- The dcg hooks start dcg once and treat every exit code except 0 and 2 as a broken dcg, which blocks the command.

The image keeps the shims first on `PATH` for ordinary shells. These timings come from a project on pc
that pins another Python version and sets one `[env]` value.

| Way to start `python3` | Time | Project pin and `[env]` | After a tool update (#921) |
| --- | --- | --- | --- |
| shims first on `PATH` (today, kept for shells) | 235 ms | both apply | next call |
| `/usr/bin/python3` (Python hooks) | 22 ms | not needed by a hook | system package |
| `installs/<tool>/global` (dcg, jq) | 23 ms | not needed by a hook | next call |
| `global` folders first on `PATH` | 27 ms | both ignored, in shells too | next call |
| `mise bin-paths` first on `PATH` | 30 ms | both ignored, in shells too | stale until the agent restarts |
| `mise env --json` or `mise x` per command | 251 to 335 ms | both apply | next call |

mise's own [Claude Code hook](https://mise.jdx.dev/agents/shells.html#claude-code) loads a project's tools through
`CLAUDE_ENV_FILE`. Claude Code reads that file before Bash commands only, so it does not reach hooks.

The doctor check `hooks-skip-shims` runs the PreToolUse and pre-skill hooks, `agy-dcg-guard.py` and both status lines,
and fails when any of them starts mise, whichever folder led there. The other hooks (SessionStart, Stop,
UserPromptSubmit, PostToolUse) are checked by their text only, because running them has side effects.
Remove the links and the check when a shim start on pc costs under 20 ms, or when a harness can load `mise env` for its
hooks.

### When the dcg hook itself fails

Claude Code runs the command anyway when a PreToolUse hook cannot start, exits with a code other than 0 and 2, or reaches
its timeout, unless the hook sets [`onFailure: "block"`](https://code.claude.com/docs/en/hooks) (2.1.295 or later). The dcg
hook sets it (#817), so a dcg that hangs for 10 s blocks the command instead of letting it through. The matcher names
`Monitor` besides `Bash`, so dcg gets the Monitor call's own input. The check `claude-dcg-fails-closed` holds both.

dcg's own limit is separate: when its verdict takes longer than 1000 ms, dcg answers with a refusal (#1784).

If the hook blocks everything:

- With dcg missing or crashing, the session can still run a plain `mise install`, `mise doctor` or
  `mise self-update <version> --yes`.
- When the hook cannot start, or dcg hangs until the timeout, no command of the session gets through. Repair it from
  an ordinary terminal (`mise dot apply` for the hook,
  `mise install --force github:Dicklesworthstone/destructive_command_guard` for a bad dcg), or start one session
  without hooks:
  `claude --settings '{"disableAllHooks": true}'`. That session has no guard, so use it for the repair only.

### Claude Code compaction

Compaction runs on Claude Code's own defaults (D149): no `CLAUDE_CODE_AUTO_COMPACT_WINDOW` env pin, no
`autoCompactWindow` key (top-level or in `modelSettings`), no `idleCompaction` key, and no per-agent window
in subagent definitions. The documented default is `auto`, "an auto-compact window that Anthropic tunes per
model", and a live `modelSettings.<model>.autoCompactWindow` of `"auto"` (what `/autocompact auto` and the
`/config` row save) is that same default, so `compaction-d149` accepts it and fails only on a size; on current models with a native 1M window it is 400K, so a session compacts near 400K tokens
(about 367K measured here), or later in some cases
(<https://code.claude.com/docs/en/model-config.md#context-window-and-auto-compaction>). Idle compaction is
on by default (<https://code.claude.com/docs/en/settings-reference#idlecompaction>). The env variable would
beat `/autocompact`, `--autocompact` and the settings key, so pinning it hides the per-session choice; a
host that still carries an old pin has it removed by the `pre-dotfiles` hook in
`unix/home/.config/mise/conf.d/dotfiles.toml` (the env pin and `idleCompaction: false` whatever the value, a top-level window only at 200000, 400000 or 500000, and pinned per-model windows only in the run that removes the env pin, which overrode them, so it fires once per host; `modelSettings` is otherwise never touched), because a merge fragment never deletes a live key (see Retiring a key
below).

The status line (`unix/home/.claude/statusline.sh`) shows both figures with the token count, for example
`85% to compact · 34% of 1.0M · 340k`. Per
<https://code.claude.com/docs/en/statusline#context-window-fields>, `used_percentage` is
`total_input_tokens` as a percentage of the auto-compact window (Claude Code v2.1.336 and later), so it is
the figure toward compaction; the percentage of the model window is `total_input_tokens * 100 /
context_window_size`. The payload does not expose the trigger token count, so the script takes the
documented `used_percentage` as given.

### Choosing a model

`assets/claude/settings-common.json` sets the defaults (D161), and the `claude-model-routing` doctor check enforces them:

- `model: opus`, at `medium` effort. Each model's level lives in `modelSettings` (Opus, Sonnet and Fable at
  `medium`). Claude Code ignores a top-level `effortLevel` in user settings for the 5.x models
  (<https://code.claude.com/docs/en/settings-reference#effortlevel>), so the fragment sets none.
- Subagents default to Opus through `env.CLAUDE_CODE_SUBAGENT_MODEL=opus`. `CLAUDE_CODE_SUBAGENT_MODEL_FORCE` stays
  unset, so an agent definition's own `model:` still wins. Examples are `fleet-agents:scout` on Haiku and the
  per-stage models pinned in `.claude/workflows/*.js`.
- Stage 1 reviews run on Opus at `high` effort (`mise run review:stage1` defaults to `--effort high`).
- Raise effort per task with `/effort high` or `xhigh`, or `ultrathink` for one turn, before switching models.

Use Fable only for a named hard task, such as an architecture plan, a large refactor or a PR stuck after repeated
attempts. Check first that `mise run env:quota --harness claude --json` shows headroom in its `Weekly · Fable` window:
Fable may use at most half of the weekly limit and draws it down faster. The reading does not always include that
window; when it is missing, treat Fable headroom as unconfirmed and stay on Opus (the shared `Weekly` figure says
nothing about the Fable share). Then pick Fable explicitly:

- for a whole session, with `/model fable`;
- for a consult, with a read-only subagent spawned with `model: fable`;
- for a Fable Stage 1 pass, with an Agent-tool reviewer spawned with `model: fable` and `effort: high` (without it,
  `CLAUDE_CODE_SUBAGENT_EFFORT=medium` applies). `review:stage1` does not offer `fable`, because `claude -p` bills
  Fable to usage credits without asking.

The advisor is retired (the docs say it turns off on 2027-01-05), so never use `/advisor` or `advisorModel` for a
consult. The `pre-dotfiles` hook in `unix/home/.config/mise/conf.d/dotfiles.toml` removes the old managed `advisorModel: fable`
and top-level `effortLevel: medium` from the live file (see Retiring a key below).

Forks (`CLAUDE_CODE_FORK_SUBAGENT=1`) and the built-in Plan subagent inherit the lead's model and ignore
`CLAUDE_CODE_SUBAGENT_MODEL`, so in a Fable session they spend Fable too.

A `/model` or `/effort` pick is saved to the live file. `claude-model-routing` does not hold the live `model` or
`modelSettings` to these defaults, but `harness-config-drift` reports the `settings-common` entry as `not-applied`
until the next `mise dot apply`, which restores the defaults.

## Other harnesses

The drift check governs Claude and OpenCode; G32-4 adds the remaining files to `assets/harness-config.json`.

| Harness | Live file | Rendered from |
| --- | --- | --- |
| Codex | `~/.codex/config.toml`, `hooks.json`, profiles, agents, rules | `assets/codex/**` (merge and copy entries in `conf.d/dotfiles.toml` and `config.container.toml`) |
| agy | `~/.gemini/antigravity-cli/settings.json`, `~/.gemini/config/{mcp_config.json,hooks.json,AGENTS.md}` | `assets/gemini/**` (its `permissions` rendered from the Claude rules by `mise run agy:permissions`, checked by `agy-permissions-parity`), `unix/home/.gemini/config/` |
| OpenCode | `~/.config/opencode/{opencode.json,AGENTS.md}` | `unix/home/.config/mise/assets/opencode/common.json` (merge), `unix/home/.config/opencode/AGENTS.md` |
| Hermes | `~/.hermes/config.yaml`, `~/.hermes/SOUL.md` | `assets/hermes/mcp-browse.yaml`, the `SOUL.md` block in `conf.d/dotfiles.toml` |
| zcode | `~/.zcode/AGENTS.md` | `assets/agents/zcode-AGENTS.md.tera` |

The Codex common merge sets `approval_policy = "never"` and `sandbox_mode = "danger-full-access"`
on every target (D153). Unprofiled commands can write without a prompt or filesystem sandbox.
Only `prepush`, `review` and `egm-deep` override these defaults with read-only access and no approvals.
Use `codex --profile astra-persistent` to opt into persistent effort with the managed Astra model.
Check that `$CODEX_HOME/astra-persistent.config.toml` exists first (the default home is `~/.codex`).
Codex silently ignores a missing profile.
Interactive `codex:egm-deep` keeps `-c model_reasoning_effort=medium` so that accepting
project trust during startup cannot change the review effort. Only `codex exec`
accepts `--effort medium`, which the task uses in batch mode.
`codex-managed-config` checks the profiles. After applying the merge, the `codex-doctor` row of `native-health` compares
the effective approval and filesystem settings in `sandbox.helpers` with these two values.
`codex-unmanaged-keys` reports undeclared top-level scalar and array names, excluding tables.
It also checks that the common merge and the installed file disable the ten remote plugins
selected in [#971](https://github.com/ray-manaloto/dotfiles-v2/issues/971).
It audits the file mise manages even when a command uses a temporary `CODEX_HOME`.
Run it after applying the merge, since a missing file fails the check. Remove each temporary
exception when its disposition is settled in [#970](https://github.com/ray-manaloto/dotfiles-v2/issues/970).

In containers, `assets/codex/config-container.toml` sets `tui.animations = false` so waiting sessions
spend less CPU time redrawing the working indicator. The common merge leaves this setting alone.

Compaction (owner rulings 2026-12-19; D149 for Claude; research in
`docs/research/2026-12-19-auto-compaction.md`):

- Claude keeps its built-in window: no `autoCompactWindow`, `CLAUDE_CODE_AUTO_COMPACT_WINDOW`,
  `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`, `DISABLE_AUTO_COMPACT`, `DISABLE_COMPACT` or
  `idleCompaction: false`. The `compact-rulings` mod
  (`unix/home/.local/share/claude-mods/compact-rulings`, loaded through `CLAUDE_CODE_PLUGIN_DIRS`)
  adds a PreCompact hook whose plain stdout tells the summary to keep owner rulings verbatim, the
  active plan's open request lines, and PRs, shas and worktrees in flight. Subagents keep the
  default window too; the warn-only `subagent-compaction-report` lists those that compacted or
  passed 400K in the last 7 days so oversized tasks get split (#711).
- Codex keeps its built-in per-model threshold ("Built-in default + compact_prompt"): no
  `model_auto_compact_token_limit` is managed (<https://developers.openai.com/codex/config-reference>:
  "unset uses model defaults"). `compact_prompt` in `assets/codex/config-common.toml` repeats the
  Codex default prompt plus the same instructions. Codex 0.179.0 uses it only for local
  compaction; the built-in OpenAI provider compacts remotely and does not send it, so it stays for
  local compaction only. After every compaction ("Re-inject after compaction"), a second
  SessionStart group in `assets/codex/learn-hooks.json` (matcher `compact`, after the learn group,
  because a merge fragment replaces any array it declares) runs the mod's script with
  `--codex-session-start`. It adds the checkout, branch, active plan path and open
  request lines as `hookSpecificOutput.additionalContext` (at most 8,000 bytes, under Codex's
  2,500-token spill limit) before the next model request. It can only re-inject what is on disk: a
  ruling that lived only in the conversation survives a Codex compaction only if the remote
  summary kept it, so the text points the model at `docs/decisions/decisions-log.md` and the plan.
  Codex skips compact SessionStart hooks in subagent threads. `codex:hook-trust --repair` trusts
  the hook like the dcg and learn hooks.
- opencode keeps its default `buffer` ("Leave the opencode default").
- The `compaction-d149` doctor check fails on any of the Claude keys above (managed or live), on a
  managed or live Codex `model_auto_compact_token_limit`, and on a `compact_prompt` that lost a
  line of the mod's instructions; `compact-rulings-mod` checks the mod, the Codex re-inject hook
  (declaration, JSON output) and their deployment.

OpenCode plugins are declared in opencode.json's v2 `plugins` array (for example
`graphify-opencode@1.1.1`) and mirrored in `assets/reviewer-plugins.json`;
opencode installs the npm package at first session start. The Graphify MCP the
plugin adds signs in per host or guest with `opencode mcp auth graphify` (an
owner browser step, like the Claude guest MCP logins). On the full Mac-host
path the `reviewer-plugins` doctor check also probes `opencode plugin list`, so
a declared-but-not-loaded plugin fails instead of passing on the JSON string
alone; guests and CI keep the declaration check.

Codex clones a whole marketplace repository unless `codex.sparse` in `assets/reviewer-plugins.json` names
the folders it needs. At every start Codex downloads a marketplace again until one download finishes within its
fixed 30 s limit, so a big repository needs an entry (#1403). Name the catalog folder and the plugin's folder, or
only the catalog folder when the catalog gives a URL for the plugin (`last30days-skill`).
Leave a plugin whole when it is the repository root (`planning-with-files`), links outside its folder
(`tokeneconomizer`) or runs files from outside it (`skillopt`). The sync replaces a clone whose folders differ and,
for a commit-pinned marketplace, installs its plugins again, so that the hook approval step after it sees the pinned
version. The `reviewer-plugins` doctor check fails on different folders, and when a plugin's folder moved upstream,
where Codex keeps the old plugin version without a warning. It does not see a moved catalog folder: Codex then keeps
the old clone and warns at every start.

For a commit-pinned marketplace, both also look at what is installed, not only at the marketplace (#1916). The
installed copy must carry an install receipt (`.codex-marketplace-install.json`) with the pinned commit. Codex writes
that file only into the root of a clone that it has upgraded itself, so a plugin in a subfolder has none; such a copy
must have the same files as the clone, and the clone must be at the pin. Not covered is a plugin that the pinned
catalog takes from another repository, because the pin says nothing about it; none is declared. If a copy or clone
doesn't match, the check fails and names both commits or the first differing file, and every sync installs the plugin
again until it matches.

The `session-takeover` plugin is not an npm package: `bootstrap:session-takeover`
copies the opencode-utils-owned `packages/typescript/src/plugin/session-takeover/*.ts`
into `~/.config/opencode/plugins/session-takeover/`, which OpenCode discovers
automatically (the global plugins directory uses the same discovery layout as a
project `.opencode/plugins/`: direct files and immediate plugin directories), so
no `opencode.json` entry is needed. Its `takeover_enumerate`/`takeover_census`
tools spawn `agentsview`, so a host without `agentsview` on `PATH` still deploys
the plugin but the tools fail at call time (the bootstrap warns, never fails).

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
`fnox check --all --strict` first (bounded by `OPENCODE_PAID_VERIFY_TIMEOUT`, default 60s, a timeout
exits 124) and never prints values.

The paid server is the pitchfork daemon `[daemons.opencode]` in
`unix/home/.config/pitchfork/config.toml`: standalone `opencode serve` (upstream's supervised shape;
clients kill and replace a `serve --service` that an external supervisor owns,
anomalyco/opencode #65544, #54267) running under `fnox proxy run` so proxy-rule provider keys reach
the daemon, listening on `127.0.0.1:49375` with a `ready_http` check on `/api/info` and
`boot_start = true`. The daemon creates the shared client password in the 0600
`${XDG_STATE_HOME:-~/.local/state}/dotfiles-v2/opencode-launch/server-password` file
(`OPENCODE_PASSWORD` is read by `opencode serve` and by `opencode --server` clients).
`unix/home/.config/pitchfork/opencode-password.sh` validates it before the daemon reads it
(a regular file, never a symlink, owned by the daemon user, mode 0600; anything else refuses
to start) and creates it atomically when missing. The pitchfork
supervisor runs at login on the Mac host and VM as a launchd job (`docs/mise-services.md`). pc has no launchd job, <!-- env-policy: ok only config.macos.toml declares the launchd job, a mechanism -->
but pitchfork's `supervisor.auto_start` starts an unmanaged supervisor there on the first pitchfork call; `opencode:paid`
still treats pc as having no supervisor and uses the CLI-managed background service.

Without `--restart` the task opens the TUI: when the supervised server answers it connects as a
client (`opencode --server http://127.0.0.1:49375`, password from the file, no fnox wrapper — the
daemon holds the proxy); otherwise it execs `fnox ... proxy run -- opencode --standalone` for the
foreground TUI as before.

With `--restart` it drains
fail-closed (refuses while either server reports running sessions, and when
`opencode api get /api/session/active` cannot be read or has an unexpected shape; only a server that
is not running counts as idle — positively stopped means no registration file
(`${XDG_STATE_HOME:-~/.local/state}/opencode/service.json`) or a registered pid that no longer
exists, because `service status` prints `stopped` for a registered-but-unhealthy server too, and a
live registered pid with no URL is unknown and refuses; the drain itself is bounded
(5s discovery plus a 5s probe per server, plus the bounded TERM/KILL grace), and a timeout is an
unknown state that refuses), confirms (unless `--yes`), then under a kernel `flock`
(`flock_exec.py`; held across the final drain re-check, the restart, verification and the ledger
record, and released by the kernel on any exit, so a dead holder can never leave a stale lock;
a second invocation refuses exit 2 while the lock is held) recaptures the baseline pid and refuses
if it changed during confirmation, re-checks
the drain immediately before the restart, and then either:

- on a host where the pitchfork supervisor runs: stops the CLI-managed service first if it is still
  running (the same drain and confirmation cover it; two servers must never compete for clients),
  then restarts the supervised daemon with `pitchfork restart opencode` (bounded);
- otherwise: restarts the background service with `fnox exec -- opencode service restart` (no
  `--standalone`).

Both then poll `/api/info` for a new
pid (each probe is bounded by the one remaining `OPENCODE_PAID_VERIFY_TIMEOUT` deadline for this
poll — spent once, with no second poll budget — and a probe that ignores SIGTERM at the deadline is
SIGKILLed after a short grace; the restart command itself gets its own full
`OPENCODE_PAID_VERIFY_TIMEOUT` budget before this poll starts (TERM the process group — same-group
descendants go with it, a setsid-detached daemon survives — grace, KILL, reap) and
a timeout records `restart-timeout` and exits 124 instead of holding the lock forever,
so the worst case is roughly one budget for the restart plus one for the poll, after the
already-bounded check) and checks that pid carries `MUSE_API_KEY` (presence
via `/proc/<pid>/environ` on Linux, else `ps eww` with the argv prefix stripped, never printed;
when argv is empty or cannot be located in the `ps eww` output verification fails closed rather
than scanning the whole output, which could match an argv token; under supervision the key is
fnox's proxy placeholder, so the check proves the daemon inherited the proxy environment, which is
all a process env can show). The drain is best-effort,
not a guarantee: OpenCode has no server-side drain or pause-new-sessions operation (the
documented API operation list keeps session creation available throughout and has no
drain/quiesce operation — the only pause route pauses automations — and `opencode service`
offers only start/restart/status/stop/get/set/unset), so a client that starts a session in the
milliseconds between the final drain check and the daemon stop can still be interrupted. The
confirmation prompt and the immediate re-drain minimize that window but cannot eliminate it,
the restart invocation follows the final drain with nothing intervening but the exit-code
capture (on the supervised path the still-running CLI-managed service is stopped before that
final drain), and operators must not start new sessions during a restart. Every completed attempt at a restart appends one JSON object to
`${XDG_STATE_HOME:-~/.local/state}/dotfiles-v2/opencode-launch/launches.jsonl` (`ts`, `action`,
`profile`, `env_mode` (`exec` for the background service, `proxy` for the supervised daemon),
`pid_before`, `pid_after`, `muse_key`, `info_ok`, `result`; `result` is `ok`,
`restart-failed`, `restart-timeout`, `info-unavailable`, `pid-unchanged` or `muse-key-missing`); a failed ledger write
only warns, and an interrupt (SIGINT/SIGTERM) during the restart exits 130/143 without a ledger
entry — the daemon may already be stopped or half-started then, and the next invocation
recaptures its baseline under the lock; the interrupt is handled once the running probe finishes
or its bound expires (at most one probe budget: `timeout` isolates itself in its own process
group, so a terminal Ctrl-C may not reach it), never unbounded. Probes are gated on `opencode service status` (the registered URL) because
`opencode api` starts a stopped service: a positively stopped service (no registration, or a
registered pid that no longer exists) counts as idle without an
`api` probe, `--dry-run` exits before any probe, and cancelling the confirmation cannot autostart
one. The pre-restart pid probe is likewise skipped when no service is registered, and a registered
service whose pre-restart `/api/info` gives no baseline pid — before the prompt or on the
post-confirmation recapture — refuses before any restart (an empty baseline is accepted only
for a positively stopped service, and the supervised daemon gets the same rule: a running
daemon with no readable `/api/info` refuses).

OpenCode's Meta provider (`providers.meta`) uses the native v2 provider shape
(<https://opencode.ai/docs/providers#custom>): `package =
@opencode/ai/providers/openai-compatible/responses`, `env = ["MUSE_API_KEY"]`, and
`settings.baseURL = "https://api.meta.ai/v1"` with `settings.apiKey = "{env:MUSE_API_KEY}"`.
Each model (`muse-spark-1.3`, `muse-wonder-1.0`) declares native `capabilities` (input/output
media, reasoning) and `settings` (`reasoningEffort`, `reasoningSummary`, `include`) instead of
the legacy `npm`/`options`/`reasoning`/`modalities` fields, which v2 silently drops under
`providers`. The key value comes from OpenCode's environment (Doppler-managed), never from the file.

The Experiential Labs provider (`providers.experiential`) uses the same native v2 shape for its
OpenAI-compatible gateway: `package = @opencode/ai/providers/openai-compatible/responses`,
`env = ["EXPERIENTIAL_API_KEY"]`, and `settings.baseURL = "https://api.experientiallabs.ai/v1"`
with `settings.apiKey = "{env:EXPERIENTIAL_API_KEY}"`. The free Astra offer ended.
Its [`disabled` setting](https://opencode.ai/docs/models/) keeps it out of the catalog on new and existing
installations. The merge still owns the model's old fields (see [Retiring a key](#retiring-a-key)).
The `experiential-model-available` check verifies the disable flag and the single proxy rule.
The key stays proxy-only
like `NVIDIA_API_KEY`: a `[proxy]` rule injects the authorization header for
`api.experientiallabs.ai`, so it is never exported into every fnox exec child. The
`env`/`apiKey` reference is OpenCode's provider contract, not an fnox injection promise: fnox
keeps the secret at `env = false`, and the proxy rule supplies the header at request time.

## Restoring Herdr agent tabs

Use `hc` 0.1.23 or newer and a kept terminal. After sync, run `mise run bootstrap:herdr-core` on each target
and check `hc --version`. Native update keeps live processes. A terminal opened on an older core needs a
planned handoff before the hooks can register a command. Leave working tabs alone. Check Codex hook trust
after applying the managed files.

For a new project Codex tab on pc, keep the usual name, space label and start options. Launch with
`hc run --on pc --keep --no-parent --outlive-parent --bg -- herdr-resume docker proj-example /build/research codex --no-daemon`.
The helper runs the client in a kept guest terminal as `dev` and attaches through `docker exec -it`.
The pc record names the original container ID and guest tab. The conversation stays in the guest.
Recovery only attaches to that guest tab. Guest Herdr reuses its live process or resumes its saved conversation
after a stop. If the guest starts later, the pc tab waits. A replacement container needs a new launch.

For Claude, Codex and Antigravity, the guest runs [`mise exec --no-deps`](https://mise.jdx.dev/cli/exec.html)
once in the launch directory when starting a client or resuming a stopped conversation. Hooks inherit the
checkout's tool directories and project settings. TokenEconomizer defaults to `TE_PYTHON=python3` there,
which skips its interpreter probe. An explicit setting still wins, except in Codex, which takes the value from
`~/.codex/.env` (see "Hooks skip the mise shims"). Reattaching to a live client keeps
its existing environment. Start a fresh client to pick up changed tool versions or a different checkout.
Before the launch the guest checks the configuration with `mise config ls`. If that check fails or the
guest still has the older recovery hook, Herdr warns and starts the original command with all its
options. It never starts a second client in response to an exit from the first.

Closing just the pc tab can leave the guest agent and a viewer running. Exit the agent inside the guest
to end the session. Before handing off an older raw Docker launch, check for a surviving agent in the guest.
Never start a second copy of a running conversation.

Run `mise run doctor:explain herdr-agent-resume` on each target. It names local tab addresses and tools
without a usable stored command, including an unprotected guest behind an attachment. Check both ends
of a project tab. The first successful `bootstrap:herdr-core` version check marks rollout on that target.
An uncovered tab started earlier gets a `NOTE` until its handoff. Later starts and unknown start times
fail the check. An attachment always requires a protected guest. Never paste the terminal registry
into a report. It holds private signing data.
A saved conversation is required. Herdr suppresses repeated recovery if a restored terminal is lost
again within ten seconds.

The [MIT source](https://github.com/mikhailsal/herdr-agent-resume/tree/24e4f61164304ac7c3f08c4e80615a64810a2269)
and the adapted files are identified in `unix/home/.gemini/config/hooks/LICENSE.herdr-resume`.
The hook keeps the launch directory and supported options and omits the opening prompt. If any option
or config override cannot be replayed safely, it skips registration. Keep such tabs for manual handoff.
Codex restores the thread's own model and effort, so the hook leaves both out, along with a profile that
sets nothing else. It skips a missing profile and one that mixes them with other settings.
For the supervised OpenCode server, recovery uses the global `opencode:paid --session <id>` task.
It fails if that server is unavailable. The hook never saves arbitrary server URLs or credentials.
Remove each integration when the client reports an equivalent OSC 7577 command on both start and resume.

| Client | Native behavior needed to retire the hook |
| --- | --- |
| Claude Code | Resume the saved transcript with the same project, name, permission mode and Remote Control choice. |
| Codex | Resume the same thread with `--no-daemon`, the selected model and reasoning effort even under full access. |
| Antigravity | Restore the conversation ID, model and mode, including a resumed conversation before its next prompt. |
| OpenCode | Update the selected root session when switching tabs and keep `--standalone` when used. |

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
  A live `skillOverrides` key outside the managed set and the legacy `source-command-memory-index-curation-skill-*` pattern fails as `unowned`: a toggle made in the Claude `/skills` UI is drift, so declare it in `settings-common.json` instead.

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

### Repowise server and hooks are off

No project has a Repowise index. Without one the hooks do nothing, and of the MCP tools only `get_change_risk` gives an
answer, from git. On pc 71 server copies held 8.9 GB of memory (#1634). So the server is off on every host, and the CLI,
the plugins and their skills stay. To review a change, run `repowise health check <base>..<head>`; it needs no index.

| Harness | Server | Hooks |
| --- | --- | --- |
| Claude | `deniedMcpServers` in `settings-common.json` | `shims.exclude` hides `repowise-augment` and `repowise-rewrite`; the plugin's hooks run only when they are on `PATH` |
| Codex | `[plugins."codex@repowise".mcp_servers.repowise]` in `config-common.toml` | `[hooks.state."codex@repowise:..."]` rows with `enabled = false` in the same file |
| OpenCode | `disabled` in `common.json` | none |

Limits:

- `shims.exclude` removes only the shim. A Claude session started from a shell with `mise activate`, or by `mise x` or
  `mise run`, has the tool's own folder on `PATH`, so its hooks still run.
- The Codex rows name a hook by its position in the plugin's `hooks.json`. When the plugin's pin changes, compare them:
  a new hook has no row, so it runs, or fails where only the shims are on `PATH`.
- Claude's deny list has no exception per project.

`mcp-policy.json` records the decision. The `mcp-policy` check fails when a live Codex or OpenCode config declares the
server again, and `mcp-server-memory` fails when all copies of one MCP server together hold more than 4 GB. After you
index a repo with `mise run repowise:init`, change the places in the table together.
