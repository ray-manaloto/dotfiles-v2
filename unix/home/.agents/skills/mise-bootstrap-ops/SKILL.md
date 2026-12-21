---
name: mise-bootstrap-ops
description: >-
  Use when authoring or debugging Dockerfiles, Tart macOS VM provisioning, or
  mise bootstrap configurations (accounts, dotfiles, lockfiles, packslip
  verification, and macOS LaunchAgents), the Option A `--from`/`--config-dir`
  bootstrap flow, Tailscale SSH and tailscaled, and `[dotfiles]` guest sync
  (`--force-dotfiles`, `MISE_TRUSTED_CONFIG_PATHS`) in dotfiles-v2.
metadata:
  upstream-kind: original
---

# `mise` Bootstrap Operations & Verified Checklists

## 1. Linux Container Account & Phase 1a Ordering

- Run `container-prune-ubuntu` before `container` creates `dev (1000:1000)`
  (`mise` applies `Present` accounts before `Absent` accounts).
- Omit `[bootstrap.groups.<user>]` on Ubuntu when removing a user whose
  primary group matches its username (`USERGROUPS_ENAB yes` in `/etc/login.defs`
  deletes the eponymous group during `userdel --remove`, causing `mise`'s
  pre-planned `groupdel` to exit `6`).
- Export `HOME=/tmp/phase1-home`, `XDG_*`, and `MISE_*` **before** the first
  `mise` invocation (even `mise --version`) in `root` Phase 1a so the container
  user's `$HOME` is never pre-created owned by `root:root` before
  `useradd --create-home`.

## 2. Option A (`--from --from-dir --config-dir`) & Lockfile Safety

- Anchor `dotfiles.root = "{{ config_source | canonicalize | dirname }}/../.."`.
- Use `line` (never `block`) for `position = "prepend"` dotfile edits (`mise`
  rejects `position = "prepend"` on `block`).
- Pass `MISE_LOCKED=1` in guest bootstraps and pre-lock package `provenance`
  tables in global `mise.lock` (`config.toml`'s sibling lockfile) so guest
  `bootstrap` runs never dirty symlinked mirror checkouts (`/workspace` /
  `~/dev/dotfiles-v2`).
- Run `chmod 0644 /tmp/phase1b/mise.lock` after `COPY` in Docker (`mise lock`
  writes `0600` mode).
- Remove any non-symlink `~/.config/mise` before Option A `--config-dir`
  linking, and source profile env scripts at line 1 of `~/.bashrc` above
  Ubuntu's interactive guard for non-login Tailscale SSH parity.

## 3. Binary Verification (signed `mise self-update` & Digest-Pinned Docker)

- Copy digest-pinned `ghcr.io/jdx/mise` (version and digest in
  `docker/ubuntu/Dockerfile`) in Docker. Hosts (pc, VM, Mac) reach the floor
  (`min_version` of the global config) with `host:mise-install`: jdx's `mise.run`
  (`MISE_INSTALL_PATH=/usr/local/bin/mise MISE_VERSION=v<floor>`, SHA256-checked)
  for a first install, then `sudo -H mise self-update <floor> --yes --no-plugins`,
  which checks the release signature; it never downgrades.
- `[hooks] postinstall` runs `bootstrap:skills` and `host:harden-bins` (`chmod a-w`
  on compiled Mach-O/ELF binaries inside `$MISE_DATA_DIR/installs` while leaving
  parent directories `0755` for `mise` upgrades/pruning), paired with
  `dcg` (`~/.config/dcg/{config.toml,packs/mise-protect.yaml}`) across harnesses.
- Root `mise.toml` declares `[secrets.fnox] profile = "infra"` so infra tasks
  (`container:up`, `vm:up` with `#MISE secrets=["TAILSCALE_API_KEY"]`) resolve
  secrets natively; headless Linux/VM use `config.headless.toml` without Keychain.
- Keep claude.ai connectors off unless needed and prefer CLI/SDK for research tools (CLI-first skills: `find-docs`, `exa-search`,
  `firecrawl`, `apify-ultimate-scraper`, `toolchain-update-review`, plus the
  official `agentsview-finding-history` installed by `bootstrap:skills` via
  `agentsview skills install --harness agents --force`),
  preserve `NODE_EXTRA_CA_CERTS` under `fnox proxy run` for Node 26 CLIs, and on
  any machine reaching the network through the Tailscale userspace proxy (Env 2-4) uses `env -u ALL_PROXY -u all_proxy HTTPS_PROXY=http://127.0.0.1:${DOTFILES_TS_PROXY_PORT:-1055} NODE_USE_ENV_PROXY=1`.

## 4. Non-Root macOS LaunchAgents

- Prefer `"brew:<formula>"` + `[bootstrap.macos.launchd.agents.<name>]` over
  `brew services` or `sudo`.
- LaunchAgents run outside login shells without `mise` `PATH`; use absolute
  paths, `gui/$(id -u)` domain checks, and `~/.local/state/tailscale/tailscaled.sock`.

## 5. Multi-Environment Checks, Worktree Sync & Headless Harnesses

- Use stdlib `python3` instead of `jq` inside minimal Ubuntu container checks
  (`pc`, `mac` omit `jq`).
- Place explanatory comments on a separate line above bare `# hadolint
  ignore=<RULE>` lines (`hadolint` parses every token after `=` as a rule ID).
- After running `mise run host:sync-gemini` from a task worktree, re-run
  `mise -C <main-repo> run host:sync-gemini` after merging to `main` so
  pre-push `host-gemini-sync` sees symlinks pointing at `main`.
- Keep container secret files (such as `ZCODE_CREDENTIAL_SECRET_FILE`) out of
  Docker image layers via `MISE_CONFIG_DIR != "/tmp/phase1b"` runtime guards
  on persistent named volumes (`~/.zcode`).
- For headless `zcode-app-cli`, invoke `zcode login --oauth --no-browser`
  without a positional `zai` arg (`classifyZaiOAuthInvocation`) and pass
  `--prompt=...` rather than `-p --model ...`.
- Place toolchain/config verification with the `verification-altitude` skill
  (`mise doctor project` and `hk check` for facts about repo files).

## 6. Global Skills Sync, Lockfiles & Tailscale PacketFilter

- Keep `~/.claude/skills` a real directory (remove any symlink first) and
  assert `claude_dir.resolve() != agents_dir.resolve()` inside `bootstrap:skills`
  before `mise skills sync --global --prune` so `../../.agents/skills/<name>`
  links never self-loop.
- Run `MISE_CONFIG_DIR="$PWD" mise lock --global && chmod 0644 mise.lock` inside
  the managed `.config/mise/` directory so `linux-x64`, `linux-arm64`, and `macos-arm64`
  remain locked (`mise skills sync --global` cannot be combined with `--dir`).
- Explicit relative `source` paths in `[dotfiles]` resolve from `config.toml`'s
  directory (`.config/mise/`), while omitted `source` resolves under
  `dotfiles.root`.
- Anchor root ignores (`/.agents/`, `/.claude/`) in `.gitignore` so managed
  `.agents/` skill directories stay trackable.
- When `tailscale ping` succeeds (`1ms`) while `curl --proxy http://127.0.0.1:${DOTFILES_TS_PROXY_PORT:-1055}`
  or `tailscale nc` times out, inspect `tailscale debug netmap | jq '.PacketFilter'`
  on both peers for `tag:dev-env` ACL rules.

## 7. Phase 10-11 Lessons: System mise, Login Parity & Shim-Mode Doctor

- **No packslip for the mise binary (#1044):** hosts install mise with jdx's `mise.run`
  and move it with `sudo -H mise self-update <floor>` (`host:mise-install`). A
  `packslip install ... --system --force` records one command link per package, so a
  second install with another `--bin-dir` (even a scratch prefix) moves the live
  `/usr/local/bin/mise` link away. Never probe an installer on a live machine; use a
  throwaway pc container with every `XDG_*` pointed at scratch.
- **Ubuntu container login vs non-login parity:** `config.container.toml`
  appends `. /etc/profile.d/dotfiles-v2-env.sh && . /etc/profile.d/agent-secrets.sh`
  to `~/.profile` (`position = "append"`) alongside prepending at line 1 of
  `~/.bashrc` above Ubuntu's interactive guard (and `/etc/bash.bashrc`), so login
  and non-login shells resolve identical `MISE_*`, `PATH`, and secrets.
- **Tart VM `MISE_ENV=vm`, `~/.zprofile`, and `brew:tailscale` LaunchAgent:**
  `assets/vm/vm-env.sh` exports `MISE_ENV=vm` and prepends Homebrew,
  `/usr/local/bin`, `~/.local/bin`, `~/.opencode/bin`, and
  `~/.local/share/mise/shims` in deterministic order. `config.vm.toml` appends
  `vm-env.sh` to `~/.zprofile` and `~/.bash_profile` (`position = "append"` so
  it stays ahead of `/etc/zprofile`'s `path_helper`), prepends it to `~/.zshrc`
  and `~/.bashrc`, `zsh/.zprofile` (symlinked to `~/.config/zsh/.zprofile`) sources
  `vm-env.sh` when readable, and `brew:tailscale` runs non-root under `dev.mise.tailscaled`
  LaunchAgent (`~/.local/state/tailscale/tailscaled.sock`).
- **Shim-mode `mise doctor project` (`mise-doctor-clean`) PATH normalization:**
  When `mise doctor` runs inside a shim-mode `mise` task (`MISE_SHELL` and
  `__MISE_DIFF` unset while `shims` is on `PATH`), `_normalize_path_for_mise_doctor`
  in `tasks/py/doctor_checks.py` strips `*/git-core` (`GIT_EXEC_PATH`) plus
  `mise`-injected `installs/`, `command-wrappers/bin`, and repo `.venv/bin`
  prefixes so `mise -C ~ doctor --json` sees real shell PATH ordering without
  masking genuine misconfigurations (`~/.local/bin` or `/opt/homebrew/bin` ahead
  of `shims`).
- **Parallel multi-target builds & BuildKit SBOM/provenance:**
  `tasks/container/up --target all` and `tasks/env/doctor --target all` run
  `mac`, `pc` (and `vm` for doctor) concurrently with per-target log files and
  fail-closed status aggregation; `container:up` passes
  `docker buildx build --load --sbom=true --provenance=mode=max --metadata-file`
  to persist BuildKit provenance and SBOM attestation metadata atomically under
  `$XDG_STATE_HOME/dotfiles-v2/inventory/buildx-<target>.metadata.json`.

## 8. `[dotfiles]` JSON/TOML Merge Fragments

- **Arrays replace, objects merge:** a `"<file>/<frag>" = { source, merge = true }`
  fragment deep-merges objects but replaces any array it declares. A fragment
  that sets `hooks.UserPromptSubmit` drops every live entry in that array, so
  carry each existing entry (for example the user-only skill hint) in the fragment.

- **`permissions` on a fragment applies only when it creates the file:** an
  existing target (agy writes a 0-byte, `0644` `mcp_config.json` on first
  sign-in) keeps its mode. Add a whole-file permissions-only entry next to the
  fragment to tighten it on every apply:

  ```toml
  "~/.gemini/config/mcp_config.json/openwiki" = { source = "assets/gemini/mcp_config-openwiki.json", merge = true, permissions = "0600" }
  "~/.gemini/config/mcp_config.json" = { permissions = "0600" }
  ```

- **Probe merges in a scratch `HOME` first:** point `HOME`, `MISE_CONFIG_DIR`,
  `MISE_GLOBAL_CONFIG_FILE` and `MISE_TRUSTED_CONFIG_PATHS` at a temp dir and
  run `mise dot apply` from a neutral cwd (a repo's untrusted `mise.local.toml`
  otherwise fails the run), then inspect the merged file and its mode.

## 9. Project-Guest Bring-Up: Builds, Floor Loop & Harness Auth

- **One pc build at a time.** `container:up --target pc` orchestrates from the Mac but builds on
  pc; prove the location before trusting a log tail — the pc Docker host shows the BuildKit
  executor (`runc … buildkit`) and the new image timestamp, the Mac shows neither. Two parallel
  `container:up` builds serialize on the `sharing=locked` apt cache mounts and halve each other's
  egress: keep one job, queue the next recreate behind it. Done when exactly one BuildKit RUN
  executor is alive on pc and the running build's log advances.
- **The mise-floor loop (ctr-pc crash-loop signature):** red is `docker ps` showing
  `Restarting (1)` with logs repeating `mise version X is required, but you are using Y`. The
  loop is that pair plus `min_version` in the bind checkout's `config.toml`/`mise.toml` — every
  element load-bearing: stale Dec-dated container, newer bind checkout, floor above the image's
  mise. Fix in order, never by editing the floor down: `mise run pc:sync --sha <pin>` (host-verify
  green), then recreate the one container (`mise run container:up --target pc --ref main`, single
  job). Done when the container stays `Up`, `docker exec <guest> mise --version` meets the floor,
  and `ready:table`'s ctr-pc cell is green. Hypotheses that fail differently: a broken bind
  checkout fails at a different first error after recreate; a missing lease fails at the
  agent-secrets stage — read the first new error before re-trying.
- **Bring a project guest up in pin order:** prefer the immutable pin:
  `container:sync --project ray-manaloto/<repo> --ref main --sha <pin>` in place (never the bare
  `container:sync --sha`, which defaults to the dotfiles-v2 container), or an immutable named ref.
  `container:up --ref main` only when the local checkout's HEAD equals the fetched `origin/main`
  commit (`tasks/container/up` refuses a ref whose commit differs from local HEAD; `pc:sync --sha`
  moves only the remote checkout), otherwise verify and acknowledge the new commit first. Then
  `container:guest-smoke --dry-run`, then the
  `container:auth` flows, then live `container:guest-smoke`, then `doctor:guest-mcp-auth` and
  `ready:table`. Done when guest-smoke prints READY for the selected harnesses and
  guest-mcp-auth passes for `proj-<repo>`. Pin every sync to a stated sha and re-ack the lead
  before syncing past a merge you did not target; a guest left on an unnamed `main` tip proves
  nothing about which config its harnesses were smoke-tested against.
- **Auth matrix, automated first:** lease mounts cover `gh`/git, the Claude inference token, the
  agy seed, and the leak-gate patterns (only when none/seed-changed; see `docs/secrets.md`).
  Owner-browser once per guest, persisted on guest volumes: Codex device-auth, ZCode OAuth
  (`env:zcode-login --project`), Claude MCP `coderabbit` + `graphify`, OpenCode `graphify`.
  Relay those four through `container:auth --flow …`; each flow verifies its own stored login.
  The Claude Remote Control full login is a separate human step printed by `container:rc`
  (already-present check: `env -u CLAUDE_CODE_OAUTH_TOKEN ~/.local/bin/claude auth status`),
  not a `container:auth` flow. `guest-mcp-auth` is the receipt only for the Claude MCP servers
  (its probe reads Claude `mcpOAuth` entries); a flow that started but never finished leaves a
  stub it keeps red — that red is the receipt, not noise. Codex, ZCode and OpenCode receipts
  are each flow's own verification, with live `container:guest-smoke` as the separate safeguard. hermes is explicitly guest-excluded today (Mac-host git install only; no
  guest volume, bootstrap registration, or Nous login yet — the `guest-harness-tasks` doctor check
  pins the exclusion in docs): inside a guest `env:smoke` reports SKIP_MISSING, select the other
  five harnesses for acceptance, and treat hermes as excluded-by-design, never as a pass.
- **Peer coordination for opencode sessions is native, not terminal:** message a live OpenCode
  peer via `opencode api POST /api/session/<id>/prompt` (`delivery: queue` while it works), and
  read its receipt the same way. Terminal sends (hc/herdr-app) stay for watched non-OpenCode
  agents and shells. Dispatched ≠ received: hold recreates and syncs until the queued receipt
  confirms no lock, no in-flight sync, and the target ref.

## 10. Option A `mise bootstrap` Architecture (moved from root `AGENTS.md`)

- `docker/ubuntu/Dockerfile` copies `mise` from the digest-pinned multi-arch
  `ghcr.io/jdx/mise` image on its first `FROM` line (official `mise` Docker
  cookbook pattern; it must be at or above the floor, `min_version` in `mise.toml`
  and the global config, which the `mise-version-parity` doctor check enforces), then runs a 2-phase `mise bootstrap` with BuildKit `apt` /
  `downloads-cas` (`download_cache = true`, `10GiB`) caches and optional
  `acu-trial` `ubuntu-cache` (`DOTFILES_APT_CACHE`, auto-probed on `pc:3142`
  via `/healthz`). `pc:up` and `vm:up` pipe `host:mise-install` to their machine with
  the floor, and it installs or moves forward to that `mise` (`mise-version-parity`
  fails if a caller carries its own pin).
- Phase 1a (`root`) runs `container-prune-ubuntu` (removes stock `ubuntu`
  1000:1000) then `container,linux` (creates `dev` 1000:1000, installs pinned
  `apt` packages, creates directories and `/etc/profile.d/*` files). Phase 1b
  (`dev`) installs locked `[tools]` (including container Tailscale from the
  stable channel via the `http:tailscale` alias) and runs
  `[tasks.bootstrap]` (`bootstrap:claude`, `bootstrap:opencode`).
- Container sync (`container:up` / `container:sync`) and Tart VM (`vm:up` /
  `vm:sync`) run Option A
  `mise bootstrap --from <repo> --from-dir <checkout> --config-dir <config-dir>`,
  linking `~/.config/mise` directly to `<checkout>/<config-dir>`. Here
  `<config-dir>` is the repo's mise config directory: `unix/home` followed by
  `/.config/mise`.

## 11. Tailscale SSH & VM Boundaries (moved from root `AGENTS.md`)

- Pin Tailscale `>= 1.104.4` (Tailworm `TS-2026-014` forwarding fix).
  Containers run non-root `tailscaled --tun=userspace-networking` (`--init`,
  state dir `0700`) via the `http:tailscale` alias and the stable-channel
  tarballs configured in `config.container.toml` (versions listed from the
  channel's `?mode=json` index, bumped by the `mise upgrade` `tools` group);
  accept SSH only as `dev`.
- Source `/etc/profile.d/{dotfiles-v2-env,agent-secrets}.sh` at line 1 of
  `~/.bashrc` (via prepended `line` dotfile edit above Ubuntu's interactive
  guard) so non-login Tailscale SSH (`SSH_SOURCE_BASHRC`) matches login shells
  without duplicating `PATH` entries.
- The Tart `vm` pours open-source `brew:tailscale` via `mise` and runs
  non-root `tailscaled --tun=userspace-networking` as
  `[bootstrap.macos.launchd.agents.tailscaled]` (`dev.mise.tailscaled` in
  `gui/$(id -u)` with socket `~/.local/state/tailscale/tailscaled.sock`); it
  cannot run Docker (`kern.hv_support=0`).

## 12. `mise` `[dotfiles]` & Guest Sync Pitfalls (moved from root `AGENTS.md`)

- Always anchor `dotfiles.root` in `<config-dir>/config.toml` via
  symlink-resolving Tera syntax (`"{{ config_source | canonicalize | dirname }}/../.."`),
  pass `--force-dotfiles` on sync, use `line` (never `block`) for
  `position = "prepend"`, remove any non-symlink `~/.config/mise` before
  Option A `--config-dir` linking, and ensure `tart exec` guest scripts trust
  repo configs (`MISE_TRUSTED_CONFIG_PATHS`).
- Use `conf.d/<topic>/mise.toml` folder fragments (not single-file
  `conf.d/*.toml`) for additive `[task_config].includes`. Flat
  `conf.d/doctor-<topic>.toml` files carry only `[doctor.checks.*]` tables (global
  and project dirs both load them; probed when this rule was written).
- Use only standalone `mise` at the root-owned `/usr/local/bin/mise`
  everywhere (digest-pinned `ghcr.io/jdx/mise` in images; `host:mise-install`,
  run directly on the Mac and by `pc:up` and `vm:up`) instead of Homebrew `mise` or a
  user-scope `~/.local/bin/mise` (doctor check `mise-sanctioned-path`); uninstall any base-image Homebrew `mise`
  formula (`brew uninstall --force mise`) so `/opt/homebrew/bin/mise` stays
  absent.

## 13. Docker Desktop on the Mac host (D171)

- **Converge with the task, never by hand:** `mise run docker:desktop-converge` (logic in
  `lib/docker_desktop.py`). In one window it updates Docker Desktop when `docker desktop update --check-only`
  reports a release, applies the declared `~/.docker/daemon.json` (`assets/docker/desktop-daemon-gc.json`, merged by
  `config.macos.toml`) with `mise dot apply`, and runs `docker desktop restart` only when the engine's
  `buildx inspect` GC rules differ. Never hand-edit `daemon.json` or restart Desktop outside it.
- **It defers, never kills:** it prints `DEFERRED` and exits 0 (75 with `--strict`) while a lock-step sync holds
  `runner.lock`, a build holds `docker-build.lock`, a running container has a live exec or SSH session, or a running
  container has restart policy `no`. `--check` reports the update check, drift and blockers and changes nothing.
- **Where it runs:** `maintenance:daily` calls it on every fleet host, and it skips off the Mac host. It is
  not a `[tasks.bootstrap]` dependency: the image build copies only the bootstrap tasks it runs. The doctor rows `mac-docker-gc-policy` (file and engine) and `mac-docker-desktop-update` (warns on a
  release) report what is left.
