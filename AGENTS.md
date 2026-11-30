# dotfiles-v2

Clean-room `mise`-managed dotfiles, multi-environment container/VM harnesses,
and C++26 workstation setup.

- **Layout:** Dockerfiles under `docker/`, managed home files and `mise`
  configuration (`unix/home/.config/mise/{config*.toml,assets/,tasks/,mise.lock}`)
  under `unix/home/`, orchestration tasks under `tasks/`, and live
  cross-environment diagnostics under `mise/doctor/`. Never put code or
  Dockerfiles under `docs/`.
- **Tool scope:** Root `mise.toml` stays tool-free (`no-project-tools` doctor
  check). User/global tools and skills live in
  `unix/home/.config/mise/config.toml` and `unix/home/.config/mise/mise.lock`.
  When a tool has a `mise registry` entry, `[tools]` MUST use its canonical
  short name (`hk`, not `packslip:github.com/jdx/hk`) so upstream can switch
  backends; tools absent from the registry use an explicit backend
  (`pipx:<pkg>`, `github:<owner>/<repo>`, `npm:<pkg>`) and never block adoption
  (enforced by `hk` `config-hygiene` and `mise doctor project`).
- **Day-1 3 environments:** `pc` (`ssh://pc`, `ubuntu:26.10` `amd64`), `mac`
  (`docker --context desktop-linux`, `ubuntu:26.10` `arm64`), and `vm` (Tart
  `dotfiles-v2-macos` `arm64`). Always run containers with `-e container=docker`
  and never `--privileged`. Never touch `cs-guest`. Multi-target builds and
  diagnostics (`mise run container:up --target all`,
  `mise run env:doctor --target all`, `mise run env:inventory --target all`)
  must run `mac` and `pc` (and `vm` where applicable) concurrently whenever
  possible with per-target log buffering and fail-closed exit aggregation.
- **Option A `mise bootstrap` architecture:**
  - `docker/ubuntu/Dockerfile` copies `mise 2026.11.15` from digest-pinned
    multi-arch `ghcr.io/jdx/mise:2026.11.15@sha256:ef583bc6f3a78e5b07902ffcd3920592163fd2e93a704b4e3ed6bc8753bc8948`
    (official `mise` Docker cookbook pattern), then runs a 2-phase
    `mise bootstrap` with BuildKit `apt` / `downloads-cas` (`download_cache = true`,
    `10GiB`) caches and optional `acu-trial` `ubuntu-cache` (`DOTFILES_APT_CACHE`,
    auto-probed on `pc:3142` via `/healthz`). `tasks/vm/up` installs `mise 2026.11.15`
    on macOS via pinned `packslip v1.11.5` (`packslip install --pin ps1_nlhmwtfeufglxv5myvwvronk7a`,
    retiring the `v1.11.4` `#346` workaround fixed by `PR #347`).
  - Phase 1a (`root`) runs `container-prune-ubuntu` (removes stock `ubuntu`
    1000:1000) then `container,linux` (creates `dev` 1000:1000, installs pinned
    `apt` packages, creates directories and `/etc/profile.d/*` files). Phase 1b
    (`dev`) installs locked `[tools]` (including `tailscale = "1.104.7"` with
    `os = ["linux"]`) and runs `[tasks.bootstrap]` (`bootstrap:claude`,
    `bootstrap:opencode`).
  - Container sync (`container:up` / `container:sync`) and Tart VM
    (`vm:up` / `vm:sync`) run Option A
    `mise bootstrap --from <repo> --from-dir <checkout> --config-dir unix/home/.config/mise`,
    linking `~/.config/mise` directly to `<checkout>/unix/home/.config/mise`.
- **Tailscale SSH & VM boundaries:** Pin Tailscale `>= 1.104.4` (Tailworm
  `TS-2026-014` forwarding fix). Containers run non-root
  `tailscaled --tun=userspace-networking` (`--init`, state dir `0700`) via
  `mise`'s Linux `aqua:tailscale/tailscale` shim and accept SSH only as `dev`.
  Source `/etc/profile.d/{dotfiles-v2-env,agent-secrets}.sh` at line 1 of
  `~/.bashrc` (via prepended `line` dotfile edit above Ubuntu's interactive
  guard) so non-login Tailscale SSH (`SSH_SOURCE_BASHRC`) matches login shells
  without duplicating `PATH` entries. The Tart `vm` pours open-source
  `brew:tailscale` via `mise` and runs non-root `tailscaled --tun=userspace-networking`
  as `[bootstrap.macos.launchd.agents.tailscaled]` (`dev.mise.tailscaled` in
  `gui/$(id -u)` with socket `~/.local/state/tailscale/tailscaled.sock`); it
  cannot run Docker (`kern.hv_support=0`).
- **Parallel worktrees & `planning-with-files`:** Create isolated task
  worktrees with `mise run worktree:new <slug>` (remove with `worktree:rm`;
  classify stale ones with read-only `worktree:audit`, whose `--prune-merged`
  removes only clean `wt/*` worktrees merged into `origin/main` whose `PLAN_ID`
  has a `post-task-learn` review (every other merged branch is report-only:
  deletion needs owner approval; `--base` is rejected with it); doctor `worktree-stale` never fails and its
  warnings on unpushed branches older than 3 days show in `pr:land`,
  `doctor:matrix` and `doctor:explain worktree-stale`).
  Each worktree pins its own `PLAN_ID` inside git-ignored `mise.local.toml` and
  stores git-ignored plan files under `.planning/<PLAN_ID>/` inheriting root
  `.mode` (`autonomous`). `agy-pwf-guard.py` (`PreToolUse`) enforces an active
  `PLAN_ID` before editing repo files in `.mode`-adopted repositories.
  The main checkout never pins one; warn-only doctor `main-checkout-plan-pin` (shown by `doctor:matrix`) flags a main-checkout
  `PLAN_ID` whose plan is missing, over 2 days old or already landed. Doctor `reviewer-plugins` fails only on manifest drift or an
  unguarded Repowise; owner-only Claude `/mcp` sign-in is the warn-only `reviewer-plugins-auth`.
  `ROADMAP.md` stays the sole-writer tracked milestone index on `main`.
- **Agent communication:** For `agy <-> agy`, deliver full durable payloads via
  native `send_message` (include sender `conversationId` and request explicit
  receipt confirmation), discover the live peer tab dynamically with
  `hc ls --json` / `hc get <id> --json` matching `--conversation <uuid>`
  (never hardcode stale tab IDs across `agy` restarts), and send a 1-line
  `hc send <tab-id> "Wake doorbell: ..."` (`<= 220` chars) only when
  `status.state` is `"idle"` or `"done"` (omit `--if idle` when `"done"`). Never
  send payloads via `hc send`, and never touch `ANTIGRAVITY_CSRF_TOKEN`. Queue
  all OpenWiki / `knowledge-base-v2` addition requests to
  `knowledge-base-lead-agy` via this hybrid protocol; never mutate
  `knowledge-base-v2` directly from `dotfiles-v2`. For multi-harness async
  collaboration across `pc`, `mac`, `vm`, and Mac host (`claude`, `codex`,
  `agy`, `opencode`, `zcode`), use the `pc`-hosted `@vercel/board` (the only board host:
  `hub:up` runs it, `hub:sync-clients` points every client at it), keep claude.ai connectors off unless needed and
  prefer CLI/SDK for research tools across harnesses, keep `openwiki mcp`
  user-wide in Claude, Codex, and Antigravity, and keep canonical repo
  skills under `unix/home/.agents/skills/` (discovered natively by `agy`, `codex`,
  `opencode`, `zcode`, and Hermes `external_dirs`; no `~/.gemini/config/skills` or
  `~/.zcode/skills` mirrors) and the shared rules in `unix/home/.agents/AGENTS.md`
  (rendered per harness into `~/.gemini/config/AGENTS.md`, `~/.claude/CLAUDE.md`,
  `~/.codex/AGENTS.md`, `~/.zcode/AGENTS.md`, OpenCode `instructions`, and a
  `~/.hermes/SOUL.md` block), install the official `agentsview-finding-history`
  skill via `agentsview skills install --harness agents`,
  and mirror `mise skills sync --global --prune` (`aube`, `communique`, `flint`,
  `fnox`, `hk-configure`, `hk-debug`, `pitchfork`, `usage`) into `~/.claude/skills/`
  via `bootstrap:skills`. Pass `NODE_EXTRA_CA_CERTS` (with `fnox proxy run`) for
  Node 26 CLI TLS, and on Env 2-4 guests use `HTTPS_PROXY=http://127.0.0.1:1055 NODE_USE_ENV_PROXY=1`
  with `unset ALL_PROXY all_proxy` cleanly.
- **Schemas, hooks & verification:** Declare public `$schema` / `#:schema`
  headers on config files. Prefer `mise` / `jdx` ecosystem tools, native
  compiled `hk` builtins, `mise fmt` for mise configs, and `mise doctor project`
  plus `hk check --all` over unit tests for setup checks. Always invoke
  `#USAGE` file tasks inside `[doctor.checks]` via `mise ... run <task>` rather
  than direct script paths so `mise` parses flags. In `hk.pkl`, pair
  `Builtins.mise` + `Builtins.mise_config_dir` for all mise configs and exclude
  them from `tombi-format` while keeping `tombi lint --error-on-warnings`.
- **Schema-first Python, dual-sink logging & `agy-learn`:** Declare all Python
  DTOs, enums, requests, and responses in Draft 2020-12 `schemas/**/*.schema.json`
  and generate Pydantic v2 models via `mise run py:codegen` (`datamodel-codegen`,
  enforced by `schema_first_ast.py` and `schema_contract_check.py`). Keep
  `pyproject.toml` runtime dependencies slim (`pydantic`, `orjson`, `structlog`,
  `psutil`, `filelock`, `tenacity`, `cyclopts`), emit 9-digit zero-padded
  nanosecond timestamps (`YYYYmmddTHHMMSS.NNNNNNNNN±HHMM`) + closed
  `errors[]`/`returns[]` lists on responses, and log via `dotfiles_py.logging`
  dual-sink `structlog` + `orjson` (no raw `print()` or bare `logging.getLogger`).
  Keep Antigravity hooks under `unix/home/.gemini/config/hooks/*.py` stdlib-only
  and `/usr/bin/python3` (`3.9.6`) compatible (`timezone.utc`, tuple `except`).
  Record `/learn` reviews/proposals in `agy_learn` (`mise run learn:heal --check`,
  5-tier ladder `hk.pkl -> mise doctor project -> Antigravity hook -> Skill -> Rule`).
- **`mise` `[dotfiles]` & guest sync pitfalls:** Always anchor `dotfiles.root`
  in `unix/home/.config/mise/config.toml` via symlink-resolving Tera syntax
  (`"{{ config_source | canonicalize | dirname }}/../.."`), pass
  `--force-dotfiles` on sync, use `line` (never `block`) for
  `position = "prepend"`, remove any non-symlink `~/.config/mise` before
  Option A `--config-dir` linking, and ensure `tart exec` guest scripts trust
  repo configs (`MISE_TRUSTED_CONFIG_PATHS`). Use `conf.d/<topic>/mise.toml`
  folder fragments (not single-file `conf.d/*.toml`) for additive
  `[task_config].includes`. Use only pinned standalone `mise` (`/usr/local/bin/mise`
  on VM/containers via digest-pinned `ghcr.io/jdx/mise` or `packslip install`,
  `~/.local/bin/mise` on host) instead of Homebrew `mise`; uninstall any
  base-image Homebrew `mise` formula (`brew uninstall --force mise`) so
  `/opt/homebrew/bin/mise` stays absent.
- **Harnesses & container scripts:** Install AI CLIs (`claude`, `codex`, `agy`,
  `opencode`) via native installers only (`[tasks.bootstrap]`, blocked with
  `mise` in `disable_tools` & `auto_install_disable_tools`). Never mutate
  `~/.local/share/mise/installs` or `/opt/mise/installs` directly (`postinstall`
  runs `host:harden-bins` to mark compiled binaries `0555`/`a-w`, and `dcg`
  enforces `custom.mise_protect` across Claude/Codex/AGY); use native `mise`
  commands (`mise install`/`upgrade`/`prune`), Arch B `[secrets.fnox]` (`profile = "infra"`
  in root `mise.toml` and scoped `fnox -c ~/.config/fnox/<profile>.toml -P <profile> --no-defaults proxy run`
  / `opencode-paid`), and Codex `[shell_environment_policy]` (`inherit = "all"`). Omit `--bare` when
  authenticating Claude with `CLAUDE_CODE_OAUTH_TOKEN`, redirect `</dev/null`
  on interactive/agent CLIs inside `bash -s` / `docker exec -i` / `tart exec -i`
  heredocs, and avoid creating the container user home directory or `/opt/mise`
  subtrees as `root` before `dev (1000:1000)` exists. Run headless OpenCode checks with
  `opencode --standalone run --archived`, keep `"update": "disable"` per
  `https://opencode.ai/config.json`, and default free runs to zero-retention
  `opencode/deepseek-v4.1-flash-free`.
- **Research & interactive decisions:** Search prior history (Claude/Codex/AGY
  transcripts, Git history, AgentsView when running), OpenWiki (`~/.openwiki`
  and `~/dev/kb.noindex/`), Context7, Exa, Firecrawl, Last30Days, and GitHub
  before proposing architecture; verify claims against primary docs/source,
  report every tool run and failed route, root-cause and fix every
  tool/MCP/auth error first rather than dismissing it, and ask decisions
  interactively via `ask_question` (recommended option first with concise
  pros/cons).
- **Land merged work without asking:** After a PR merges, record the
  `post-task-learn` review for the worktree's `PLAN_ID`, then run
  `mise run pr:land` from that worktree (it verifies the merge, fast-forwards
  the main checkout, and removes the worktree and its `wt/*` branch; see
  `docs/pr-shipping-protocol.md`). Never ask the owner whether to clean up a
  merged worktree; if `pr:land` refuses, fix the cause it names (only the owner
  may approve `--skip-learn-check`).
- **Prototype workflow & privacy:** Direct push to `main` during prototyping,
  guarded locally by `hk check --all` (includes `betterleaks`) and
  `agy-code-review-guard.py` (run Stage 1 `/code-review:code-review` +
  `code-review-commons`, fix `CRITICAL`/`HIGH`/`MEDIUM` findings, record
  Stage 1 via `--record`, then run Stage 2 post-review behavioral verification
  via `--verify --run ... --proof ...` before non-doc `push` / `merge --ff-only`
  / `pr-create` or claiming completion; use `/code-review:pr-code-review` on open PRs). Stage files
  explicitly by name; never `git add -A` or `git add .`. Never commit secrets,
  tokens, private hostnames (use `pc` or "remote Linux host"), or local OS
  home directory paths.
