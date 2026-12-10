# dotfiles-v2 Roadmap

- [ ] **Milestone (C++-ready targets, 2026-12-06; D107-D118):** Every target is
  C++-ready, shown by one command-produced ready table (`mise run ready:table`,
  item S1), not a hand-kept list. Targets: `mac`, `pc`, `vm`, `ctr-pc`, every
  `proj-*` container, and `ctr-mac`, whose hold is lifted last.
  - **Definition of done:** a target is C++-ready when all four hold:
    - (a) the D45 C++26 readiness checks pass (the non-C++ repos `proj-skills`
      and `proj-knowledge-base-v2` are exempt from (a));
    - (b) `mise doctor project` and `claude-permission-drift` are green;
    - (c) an agent there ships its own PR through `dotfiles-sanctioned pr:ship`;
    - (d) other agents can message it.
  - **Critical path, three lanes:**
    - L1 ship (moves (b) and (c)):
      - [ ] 1. #567 G32-1 harness-config drift (owner action pending).
      - [ ] 2. G32-0 guest-ship-route, plus the D102/D105/D106 rows.
      - [ ] 3. Ship proof: one real PR from each guest through the launcher.
    - L2 measure (the scoreboard, process and (a)):
      - [ ] 1. S1 `ready:table`: (a) to (d) per target from real probes, with a
        doctor row that fails on any red.
      - [ ] 2. G44: stop rule in `pr:finish`, D-id gate, missing-D-id doctor row (D100).
      - [ ] 3. D45 receipts: `cpp:guest-accept` in each C++ guest (`ctr-pc`,
        `proj-cpp-core`, `proj-shipkit`), plus the VM C++26 readiness definition and run.
    - L3 reach (moves (b) and (d)):
      - [ ] 1. `container:rc` rebuilt from scratch (replaces #547), plus G39
        known_hosts/TTY.
      - [ ] 2. Harness parity triage results: #431/#433 and `wt/guest-harness-trust`.
      - [ ] 3. Relaunch guest agents with remote control (the knowledge-base lead first).
    - [ ] End: lift the `ctr-mac` hold, sync, then confirm the full table green.
  - **Side lanes:**
    - Keep CI green: the shepherd's ci-warnings follow-up; Renovate PRs red
      because of pin parity (#575, #582, #514) go in one bulk PR only if main's
      checks need them.
    - Already READY, merge without new rounds: #566 and #551 (image build health
      and triggers).
    - Triage (one agent, read-only first): stale PRs #440, #430, #431, #433,
      #315; the 22 unpushed worktrees (each folds into the plan or gets a git
      bundle and is closed or parked); the cpp-core bulk Renovate PR.
    - Housekeeping: fast-forward main and rerun `sync:all`; `GLOSSARY.md`.
  - **Backlog (frozen until the table is green):** G26c (hermetic apt, D101), G42
    (Tailscale RC, D99), G30, G37, G41 test reduction, #464, #466, #572 lows,
    #568, #576, #569 probe, sibling Renovate (except the cpp-core bulk PR), the
    `/learn` backlog, #546, and the #362-#395 tracking set.
    - **Deferred Track 2/3 research ledger (2026-12-07):** See
      [docs/research/2026-12-07-platform-acceleration-and-egm-review.md](docs/research/2026-12-07-platform-acceleration-and-egm-review.md)
      for post-green accelerators (Track 2), EGM-verified deferred backlog
      prerequisites (Track 3), and native Mac C++26 compiler usage.
  - **Operating rules:**
    - Freeze, but keep CI green: work that moves no row waits in the backlog;
      anything that turns main's checks red is fixed immediately.
    - WIP admission is resource-based, not an agent count (D137, amending
      D109): a new mutating piece starts only when `mise run host:wip-admission`
      says ADMIT — 1-minute load at most 2x cores, Linux PSI cpu <90% and
      memory <25%, macOS memory-pressure level <4 with at least 8% idle+nice
      CPU, disk below the fleet fail threshold (the same `gate:slot` pressure
      signals, one source of truth in `tasks/py/wip_admission.py`). HOLD names
      every tripped threshold; read-only research fans out uncapped, and the
      keep-CI-green lane is exempt so red main is fixed immediately.
    - Stop rule: 2 review rounds per PR; after that only critical and high
      findings get commits. Bot and AI reviews are advisory and a depleted service
      never blocks (G44 enforces this in `pr:finish`).
    - Planned work only: the shepherd ticks against this plan; nothing starts
      outside it.
    - Owner queue: one list, sent to the owner only when it changes. Open items:
      an owner-typed line so #567 ships, and a claude.ai login inside each guest
      once `container:rc` is ready (a human-only step).
    - Home: this milestone on `main`, mirrored to a private page.
- [x] **Step 0:** Bare repo (`ray-manaloto/dotfiles-v2`), `mise 2026.11.12` (historical; the current pin lives in `docker/ubuntu/Dockerfile`),
  `hk-config`, `renovate-config`, clean `AGENTS.md`, `unix/home/` root.
- [x] **Step 1:** Bare Ubuntu 26.10 container (`docker/ubuntu/Dockerfile`,
  pinned `ca-certificates`, `curl`, `git`, `mise v2026.11.12` (historical, see Step 0), non-privileged,
  `-e container=docker`) + `container:up` / `container:sync` on `pc`.
- [x] **Step 1.5:** Mac `agy` context bloat cleanup and checkpoint (redundant
  plugins disabled, duplicate plugin folder removed, 47 redundant skills cleaned
  from `~/.agents/skills/` and `~/.claude/skills/`).
- [x] **Step 1.6:** Day-1 foundation overhaul across all 3 live environments
  (`pc` Ubuntu 26.10 `amd64`, Mac Docker Desktop Ubuntu 26.10 `arm64`, Mac Tart
  `dotfiles-v2-macos` `arm64`): tool-free root `mise.toml`, global tools in
  `unix/home/.config/mise/`, public config schemas, 100% native compiled `hk.pkl`
  with `mise fmt`, worktree `planning-with-files`, and live `env:doctor`.
- [x] **Step 1.7:** Direct Tailscale SSH (`tag:dev-env`) across all 3 live
  environments (`dotfiles-v2-pc`, `dotfiles-v2-mac`, `dotfiles-v2-vm`),
  non-root userspace `tailscaled` in Ubuntu containers, Homebrew `tailscaled`
  in Tart VM, `mise run env:ssh`, and live Tailscale SSH checks in `env:doctor`.
- [ ] **Step 2:** Subscriptions-only AI harnesses added and live-verified across
  all 3 environments (`pc`, `mac`, `vm`) before C++ compilers:
  - [x] 2.1 Claude Code (`agent-secrets` OAuth token mount)
  - [x] 2.2 OpenCode (free zero-retention model)
  - [x] 2.3 ZCode (`npm:zcode-app-cli`)
  - [x] 2.4 Antigravity CLI (`agy`, `Orchestrator (Neon)` default; `agy-rc-guard`
    and quota-gated `env:smoke` landed; container/VM `bootstrap:agy` shipped on
    `main` at `1520cbb`, PR `#201` merge `65e69be`)
  - [x] 2.5 Codex (`--device-auth`) + `ray-manaloto/skills` + `[dotfile_groups]`
    (`dotfile_groups`, 6-harness `bootstrap:skills`, and `env:smoke` landed;
    container/VM `bootstrap:codex` + persistent `<name>-codex` volume shipped on
    `main` at `990c99f`, PR `#54` merge `eaada54`)
- [ ] **Step 3:** Declarative C++26 core (`mise.ubuntu.toml`: pinned latest
  GCC 16, Clang 23, `lld`/`lldb`/`libc++`, `gdb`, `valgrind`, `cppcheck`,
  `cmake`, `ninja`, `vcpkg`, `gcovr`) + C++26 smoke test, followed by optional
  extras (`clang-p2996`, IWYU, CUDA/NVPTX). Seed it from the sunset
  `cpp-standard` (`mise.ubuntu.toml` and the 83-item checklist in
  `docs/standard/ubuntu.md`) and land everything here; `cpp-standard` takes no
  new work.
- [ ] **Follow-up (`cpp-standard` sunset, 2026-11-27):** stop its scheduled
  workflows, save uncommitted worktree changes, move `repotools` and the `pc`
  runner launcher's source of truth here, re-home the `clang-p2996` build and
  the FIX encoder, then archive it and the legacy `dotfiles`.
- [ ] **Step 4:** Tighten GitHub ruleset and CI gates after Step 2 and Step 3
  pass cold-build verification.
- [ ] **Follow-up (Host Homebrew -> `mise` audit):** Migrate clean prebuilt
  Mac host leaves (`mas` -> `aqua:mas-cli/mas`, `ruby` -> `core:ruby`, `viu`
  -> `github:atanunq/viu`, `dockerfilegraph` ->
  `github:patrickhoefler/dockerfilegraph`) to global `mise` config while keeping
  native C++/system libraries and Casks in Homebrew.
- [x] **Follow-up (`packslip v1.11.5`):** Switched `tasks/vm/up` back to
  `packslip install --pin ps1_nlhmwtfeufglxv5myvwvronk7a` once `jdx/packslip`
  `v1.11.5` (PR `#347`, fixing `#346`) released (`#13`).
- [x] **Follow-up (Phase 0 local `vercel/board` + `jdx` skills prototype):**
  Packaged `npm:@vercel/board` (`0.54.1`), `pitchfork`, `aube`, `communique`,
  and `usage` in repo config (`147cba6`), synced `jdx` + `vercel-board` skills,
  and verified `pitchfork`-supervised local board on MacBook/containers/VM
  (global Option A host cutover + `0.55.0` tracked in `#9`; always-on `pc`
  orchestration in `#11`).
- [ ] **Follow-up (`knowledge-base-v2` container readiness):** Evaluate running
  `knowledge-base-v2` inside `dotfiles-v2` containers (`jq` in container toolset,
  `:ro` `~/.config/agents/private-patterns.txt` mount, persistent `kb.noindex` /
  `pins.json` mounts, and `fnox` proxy forwarding).
- [x] **Follow-up (Clean-room `herdr_roll` & post-review verification gate):**
  Shipped clean-room 6-harness rolling-restart engine (`herdr_roll`, `e73ce7b`,
  `5b5513a`), `repotools trust` worktree wiring, and ordered 2-stage
  post-review verification gate (`2eb3410`).
- [x] **Follow-up (Herdr rolling restarts & issue-mapped PWF workflow):**
  - [x] [#4](https://github.com/ray-manaloto/dotfiles-v2/issues/4) Cut over
    global `roll:*` `mise` tasks and Herdr skills from legacy `dotfiles` to
    `dotfiles-v2` (`PLAN_ID` / worktree slug: `herdr-roll-global-cutover`;
    resolved via `#9` on `main` at `0c24382`).
  - [x] [#5](https://github.com/ray-manaloto/dotfiles-v2/issues/5) Fix
    `OpenCodeAdapter` session-ID resolution for `opencode --standalone` tabs
    without `-s` (`PLAN_ID` / worktree slug: `herdr-roll-opencode-sid`;
    shipped on `main` at `3be8af`).
  - [x] [#7](https://github.com/ray-manaloto/dotfiles-v2/issues/7) Live
    `--apply` verification across `claude`, `hermes`, `zcode`, and full
    reboot/wave flows (`PLAN_ID` / worktree slug: `herdr-roll-live-verify`;
    completed in `62f57c6` / `aaa5c4d`).
  - [x] [#8](https://github.com/ray-manaloto/dotfiles-v2/issues/8) Add
    nanosecond-timestamped verification evidence, process `lstart`/hook-load
    proof to `roll:verify`, and dialog triage docs (`PLAN_ID` / worktree slug:
    `herdr-roll-verify-proof`; shipped on `main` at `3be8af`).
  - [x] [#6](https://github.com/ray-manaloto/dotfiles-v2/issues/6) Enforce
    GitHub issue -> PWF `PLAN_ID` -> git worktree mapping and nanosecond
    verification evidence (`PLAN_ID` / worktree slug: `worktree-issue-pwf-map`;
    shipped on `main` at `0c24382`).
- [ ] **Follow-up (Open GitHub PR & credit-backed coding-agent runners):**
  - [ ] [PR #1](https://github.com/ray-manaloto/dotfiles-v2/pull/1) Add manual
    OpenAI PR review (`automation/manual-openai-pr-review`).
  - [x] [#2](https://github.com/ray-manaloto/dotfiles-v2/issues/2) Add an OpenAI
    Responses coding-agent profile using linked API credits (bounded
    `mise run api:code` profile, `docs/responses-coding-profile.md`; shipped on
    `main` at `e32a280`).
  - [ ] [#3](https://github.com/ray-manaloto/dotfiles-v2/issues/3) Add a
    self-run Claude coding agent using linked API credits. **Shipped:**
    fail-closed, read-only `mise run api:review` `claude -p` runner on the
    `api-credit` fnox profile (`4270119`, PR `#31`). **Withdrawn (owner
    decision D8, [#171](https://github.com/ray-manaloto/dotfiles-v2/issues/171)):**
    the credit-funded write-capable Claude coding mode is dropped, since "use API
    credits whenever possible" no longer applies and agent work runs on subscriptions.
    `api:review` stays available only for runs the owner approves one at a time.
  - [ ] [#213](https://github.com/ray-manaloto/dotfiles-v2/issues/213) Owner
    decision D10 (refines D8): standing monthly API-credit caps per pool, staged.
    Read-only or advisory runs under a pool's cap, logged and stoppable, need no
    per-run approval. Write-capable coding stays on subscriptions. **Shipped:**
    coverage rules in `docs/api-credits.md` (`ec6eb34`, PR `#214`);
    [#139](https://github.com/ray-manaloto/dotfiles-v2/issues/139) per-pool ledger,
    monthly caps (`assets/api/caps.toml`), `api:run`, `api:spend` and `api:stop`.
    **Remaining:** Anthropic Batch; then OpenAI Decisions triage and a Responses
    autofix generator; then a capped Gemini key.
- [ ] **Follow-up (Option A cutover, `@vercel/board@0.55.0`, schema-first
  Python & self-healing `/learn`):**
  - [x] [#9](https://github.com/ray-manaloto/dotfiles-v2/issues/9) Execute
    zero-debt Option A Mac host cutover (6 active repos) and upgrade
    `@vercel/board` to `0.55.0` (`PLAN_ID` / worktree slug:
    `option-a-cutover-and-board-055`; also resolves `#4`; shipped on `main` at
    `0c24382`).
  - [x] [#10](https://github.com/ray-manaloto/dotfiles-v2/issues/10) Adopt
    aggregated `pyproject.toml` + `[deps.uv]`, schema-first
    `datamodel-codegen`, dual-sink `structlog`, and strict `hk`/doctor
    prevention gates (`PLAN_ID` / worktree slug: `py-schema-deps-and-gates`;
    shipped on `main` at `0c24382`).
  - [x] [#12](https://github.com/ray-manaloto/dotfiles-v2/issues/12) Build
    self-optimizing/self-healing `agy-learn` ledger, fix 7 Antigravity hook
    bugs, and apply Proposal 8 (`PLAN_ID` / worktree slug:
    `self-healing-agy-learn`; shipped on `main` at `3be8af`).
  - [ ] [#11](https://github.com/ray-manaloto/dotfiles-v2/issues/11) Host
    `@vercel/board` always-on on remote Linux host (`pc`) and adopt
    `templates/swarm` + `factory` orchestration (`PLAN_ID` / worktree slug:
    `vercel-board-pc-orchestration`; `@vercel/board@0.57.0` now live behind
    `pc` Caddy/Tailscale and synced across `host`/`pc`/`mac`/`vm` in
    `806d74c`–`5d6b945`; `pc` is the sole board host (`hub:up` runs it,
    `hub:sync-clients` points every client at it, `board:status` shows which
    board an environment uses); the old loopback-only `board:up` fallback
    task was removed). **Remaining:**
    `templates/swarm`/`factory` board channel conventions (`ops/kb-queue`,
    `work/*`) and tailnet ACL cleanup.
- [ ] **Follow-up (Deep Audit, Full `mise`/`jdx` & Dependency Upgrades, Hardened Tier 1–3 Health Gates):**
  - [x] [#13](https://github.com/ray-manaloto/dotfiles-v2/issues/13) Upgrade
    `mise` (`2026.11.13`), `packslip` (`1.11.5`), `hk` (`2.14.0`), all outdated
    global tools & `uv` deps, add `webclaw` (`0.7.4`) & `@vercel/board`
    (`0.56.1`), and canonicalize `mise registry` names (`PLAN_ID` / worktree
    slug: `jdx-and-deps-upgrades`).
  - [x] [#14](https://github.com/ray-manaloto/dotfiles-v2/issues/14) Fix
    `opencode`/`vb`/`fnox` wrappers, `.dockerignore` secret leak,
    `config.local.toml -> fnox`, `[dotfiles]` `main_checkout`, `bootstrap:skills`,
    and Mac host cleanup (`PLAN_ID` / worktree slug: `cli-wrappers-and-dotfiles`).
  - [x] [#15](https://github.com/ray-manaloto/dotfiles-v2/issues/15) Enforce
    Tier 1–3 zero-warning/zero-error health gates and fix `post-task-learn`
    double-trigger (`PLAN_ID` / worktree slug: `strict-gates-and-learn-hook`).
  - [ ] [#16](https://github.com/ray-manaloto/dotfiles-v2/issues/16) Migrate
    active sibling repos (`cpp-core`, `renovate-config`) off project-level
    `[tools]` and `hk 2.12.0` (separate follow-up tracking issue).
- [x] **Follow-up (Phase 12: `agy-learn` enforcement, `roll:self` / `agy`
  `1.5.16` / staging prune, BuildKit SBOM, native `env:inventory`, and
  zero-opt-out `mise registry`):**
  - [x] [#17](https://github.com/ray-manaloto/dotfiles-v2/issues/17) Enforce
    canonical `plan_key`, anti-rubber-stamp `no_new_proposals`/`PROPOSED`/
    `APPLIED` gates, legacy `hook_drift` warnings, and `Errors Encountered`
    row-count cross-check in `agy-pwf-guard.py` (`PLAN_ID` / worktree slug:
    `agy-learn-anti-rubber-stamp`; shipped on `main` at `f531e5e`).
  - [x] [#18](https://github.com/ray-manaloto/dotfiles-v2/issues/18) Refresh live
    status before `skipped-busy`, raise `roll:self` `--busy-wait` default to
    `90s`, support `agy 1.5.16` `-r`/`--resume`, and share stdlib fail-closed
    `mise_staging_prune` across `host:prune` and `host-hygiene` (`PLAN_ID` /
    worktree slug: `roll-self-agy-resume-and-staging-prune`; shipped on `main`
    at `2d0405c`).
  - [x] [#19](https://github.com/ray-manaloto/dotfiles-v2/issues/19) Parallelize
    `container:up --target all` and `env:doctor --target all`, emit BuildKit
    `--sbom=true --provenance=mode=max` metadata, document Phase 10-11 ops in
    `mise-bootstrap-ops/SKILL.md`, and ship schema-first `env:inventory` +
    sanitized `inventory/latest.{host,pc,mac,vm}.json` (`PLAN_ID` / worktree
    slug: `parallel-containers-and-native-inventory`; shipped on `main` at
    `1d413d2` and `2b4e4a5`).
  - [x] [#20](https://github.com/ray-manaloto/dotfiles-v2/issues/20) Remove
    `DOCUMENTED_BACKEND_OPTOUTS` and `#` bypass, enforce canonical
    `mise registry` short names across all `config*.toml`, switch `oxfmt` to
    `0.80.0` (`npm:oxfmt`/`aube`), add `syft` `1.57.2`, and support canonical
    `npm:` entries in `check_mise_lock_integrity` (`PLAN_ID` / worktree slug:
    `mise-registry-canonical`; shipped on `main` at `23794f3`).
- [x] **Follow-up (Phase 13 Wave 1A & 1B: core `mise`, 6-harness skills,
  Arch B `fnox`, CLI-first research skills, hardened hooks/CI):**
  - [x] [#21](https://github.com/ray-manaloto/dotfiles-v2/issues/21) Wave 1A:
    core `mise 2026.11.14`, strict `tombi` schema, `[dotfile_groups]`,
    universal `zsh`, 6-harness `bootstrap:skills`, `[shell_alias]`, `Herdr.app`
    cask, `upgrade.auto_prune`, `dotfiles-catalog`, `yt-dlp`, `1h` soak, Arch B
    scoped `fnox`, `dcg`+`0555` hardening, CLI-first research skills, and `deps:audit`
    (shipped on `main` at `2daba55`, `1e2a3ca`, `278efcc`, `5c5212e`).
  - [x] [#22](https://github.com/ray-manaloto/dotfiles-v2/issues/22) Wave 1B:
    `/learn` & hook shell-unwrapping hardening, Claude/Codex `/learn` hooks,
    `codex:hook-trust` / `codex:plugin-update`, smart wrappers + `agy-rc-guard`,
    `herdr_roll` closed-space fix, `env:enter`, and
    `.github/workflows/{ci,health}.yml` (shipped on `main` at `fb0e5c6`,
    `fb9065b`, `b1387b9`, `dac18ce`).
- [ ] **Follow-up (Phase 13 Wave 2A/2B & Track 4: `pc` Hub, Stats UI, `pc`
  Option A, `env:quota`, multi-project containers):**
  - [ ] [#23](https://github.com/ray-manaloto/dotfiles-v2/issues/23) Wave 2A:
    **Shipped:** always-on `pc` Hub (`Caddy`, `Beszel 0.21.2` + Permanent
    Universal Token + `3/3` host agents + 20 containers, `@vercel/board@0.56.1`
    synced across `host`/`pc`/`mac`/`vm`, `AgentsView Hub` w/ `11G` Mac archive
    & `NO_LOCAL_DAEMON`, `SearXNG`+`Valkey`, `qmd 2.9.0` w/ `43,029` indexed KB
    files via `knowledge-base-v2` `PR #160`/`#161`, CLI-only static
    `codebase-memory-mcp 0.12.1`; `806d74c`–`5d6b945`), plus the `pc` Option A
    cutover (`config.pc.toml` + `pc:up`/`pc:sync`/`pc:doctor`, `728eff1`) with
    Doppler-backed `pc` secrets instead of an age key (`e8d9ff9`, `da73225`), and
    `hub:up` wiring the Mac AgentsView pull from the `hub:mac-pull-key` alias
    (`335f352`, PR `#216`).
    **Remaining:** `ops/kb-queue` / `work/*` board channels (with `#11`).
  - [ ] [#24](https://github.com/ray-manaloto/dotfiles-v2/issues/24) Wave 2B:
    **Shipped:** dynamic quota-gated `env:smoke --skill-check`, Track 4 UI/TUI
    (`bottom`, `env:top`, `env:stats`, native GPUI `env-stats` Herdr mod,
    `herdr:realtime-stats`, `<25ms` `agy-statusline`, dead Codex `[otel]`
    cleanup; `278efcc`, `6e88e27`–`0fbb33b`), standalone `env:quota` with
    quota-gated `env:doctor` smoke prompts (`87fbe0a`), and container/VM
    `bootstrap:codex` with a persistent `<name>-codex` volume next to the
    existing per-harness volumes (`990c99f`, PR `#54`), and container/VM
    `bootstrap:agy` through agy's native installer (`1520cbb`, PR `#201`), and
    host-minted guest secrets: the fnox `agents` profile with per-repo GitHub App
    leases replaces `agent-secrets`, and every guest seeds the agy login
    (`83e92fd`, PR `#215`; `docs/secrets.md`).
    **Remaining:** multi-project `pc` containers (`kb-v2-pc`, `cpp-core-pc`).
- [ ] **Follow-up (GitHub Actions AI PR reviewers & upstream trackers):**
  - [ ] [#25](https://github.com/ray-manaloto/dotfiles-v2/issues/25) Claude
    GitHub Actions PR code review setup (`PR #1` & sibling repos).
  - [ ] [#26](https://github.com/ray-manaloto/dotfiles-v2/issues/26) Codex
    GitHub Actions PR code review setup (`PR #1` & sibling repos).
  - [ ] [#27](https://github.com/ray-manaloto/dotfiles-v2/issues/27) Upstream
    tracker: Codex `app-server-daemon` env isolation, ephemeral `fnox` CA
    lifecycle & plugin hook trust.
  - [ ] [#28](https://github.com/ray-manaloto/dotfiles-v2/issues/28) Upstream
    tracker: Antigravity CLI (`agy`) Remote Control macOS bugs.
- [ ] **Backlog (2026-11-30 lead tracker):** one line per slug; each runs in its
  own `wt/<slug>` worktree with a `planning-with-files` plan. At most 3 task
  agents run at once; the rest wait here.
  - [ ] `codex-marketplace-pin` (PR `#322`): commit-pin hook-bearing Codex
    marketplaces so upstream commits stop re-prompting hook approval.
  - [ ] `load-flaky-wallclock` (PR `#326`): load-aware wall-clock gates.
  - [ ] `host-dns-check` (PR `#325`): warn-only `host-dns` doctor check.
  - [ ] `vm-packslip-token`: authenticated packslip GitHub calls in
    provisioning (anonymous 60/h limit broke `vm:up`).
  - [ ] `shipkit-resolve`: resolve `shipkit` through `mise`, not a stale `PATH`.
  - [ ] `update-intel-watch`: zero-LLM watched-issue states plus a warn-only
    stale-workaround check (tracks packslip-cdn-verify, jdx/mise#16283).
  - [ ] `stacked-pr-shipping`: stacked bases through `pr:ship` and `pr:finish`
    (after `shipkit-resolve`; both edit the PR tasks).
  - [ ] `test-diet`: drop unit tests that only re-prove a doctor or `hk` check
    (the pc-hub OTel fixtures now live in `ray-manaloto/pc-hub`).
  - [ ] `pc-systemd-units`: `pc:apply-system` applies allowlisted systemd units.
  - [ ] `decisions-check-hardening`: validate decisions-log rows (after `#314`).
  - [ ] Decision rows in `#314`: at most 3 concurrent task agents; pc runner
    image builds declined (Image Build stays hosted).
  - [x] `mise` bump: shipped as `2026.12.0` (not `2026.11.17`) in the
    `wt/mise-2026-12-0` PR, with the upstream CDN checksum fix
    (jdx/mise#16283); the retry wrapper stays for packslip verification
    failures only (watched issue `packslip-cdn-verify`).
  - [ ] `llvm-23-tarball`: install LLVM 23 from the checksum-pinned official
    release tarball (as the Dockerfile `clangd-extract` stage does) instead of
    apt.llvm.org `-23`, whose suite keeps only the newest build so exact pins
    expire in about a day (the daily `apt-bump` workflow is the stopgap).
  - [ ] `last30days` research rerun (script-file form).
  - [ ] Serial merge lane: `#304`, `#305`, `#314`, `gh-watch-run`,
    `pin-parity`, `mise-lock-drift`, `apt-snapshot` (needs the owner's
    `apt-bump` environment setup), `#318`, `#315`, `agentsview-0491`.
- [ ] **Backlog (2026-12-01 lead tracker: Codex takeover ship queue):** Codex
  ran out of weekly quota (resets Fri 2026-12-04 11:07 CST), and Claude agents
  took over its branches. Ship in dependency order; each step frees the next.
  - [ ] `herdr-check-load-flake` (PR `#399`): `gh-scopes` accepts `admin:org`,
    and the herdr checker timeout under load becomes inconclusive. It unblocks
    every push.
  - [ ] `gate-slot-tuning`: release the gate lane before the CI wait (a
    `#318` ship held a lane for 75 minutes).
  - [ ] C++ path, 3 lanes in parallel: `p2996-build-deps`,
    `toolchains-mise-pin`, `docker-perms-cuda`, `hk-215-bump`.
  - [ ] `review-router`: quota-routed review (`review:auto`: Codex, then agy,
    then Claude `/code-review:code-review`) and a review-quota mod.
  - [ ] `pr-workflow-endstate` (D32 Codex receipt, D34 merge queue): land
    only after its guard accepts `review-router` receipts, or every PR blocks
    until the Codex reset.
  - [ ] `simplify-checks` (3 stacked layers), `push-delete-guard`,
    `fleet-registry` and the herdr disk tab.
  - [ ] Orphans: `pr-premerge-main-guard`, `mise-lock-plan-doctor`,
    `pin-parity` (run `mise deps uv` after land), `pitchfork-status-probe`,
    `env-doctor-leaves`, `pc-fnox-default-profile`, `agentsview-0491`
    (land needs the owner after the pc embedding run), `#305`, `#315`.
  - [ ] Open review findings: `#318` (9 medium), `#398` (7 high).
  - [ ] `sec-runner`: self-hosted runner isolation; live rollout needs owner
    steps (runner group, slot resize, canary).
  - [ ] Pre-push doctor deadlock: the global pre-push hook runs main's doctor
    checks, so a broken check on main blocks the PR that fixes it (`#399`).
    Run the branch's own version of a check the branch changes (owner
    decision first).
  - [ ] `pr:ship` shows only the first line of a failed push; name the failing
    hk step.
  - [ ] Codex re-review backfill after the reset for PRs merged on Stage 1
    review only.
  - [ ] Lift the lockstep sync hold after the wave (pc stays held while the
    AgentsView embedding runs).
  - [ ] Clean up leaked Mac helper processes (fleet session). The paused Mac
    `clang-p2996` build is retired: both `arm64` tarballs match the published
    release, and its sources are bundled on `pc` (2026-12-02).
  - [ ] Delete the toolchain build volumes on pc after the toolchain archives
    publish (fleet registry now marks them persistent).
  - [ ] `vm-disk`: the `dotfiles-v2-macos` Tart VM disk is 82% full.
  - [ ] Owner decision: delete the superseded `review-pipeline-drift` branch.
- [ ] **Backlog (2026-12-03 lead tracker):**
  - [ ] `codex-auto-restart` (PR `#398`, in progress): `codex:restart-stale`
    restarts Codex sessions that hold a stale plugin-hook snapshot after a
    plugin update ("Hook failed: plugin contents changed"). It restarts at a
    turn-safe point via `hc send --if idle`, and runs after `codex:hook-trust
    --repair`, `codex:plugin-update` and post-merge.

  - [ ] `dcg-secret-path-anchor`: anchor the `custom.doppler_owner` rules
    (`secret-set-obfuscated` and its siblings) to the repo's `tasks/secret/`
    directory. Today they fire on any globbed path containing `secret/`, such
    as the `dotfiles-v2-telemetry-hop-secret` worktree, and on grouped paths
    containing `agent-secrets`. This has recurred at least 3 times, so it
    needs a `/learn` escalation. (`#467` fixed only the inline `bash -c 'set …'`
    form.) To reproduce (2026-12-03): a read-only
    `ls -t …/dotfiles-v2-telemetry-hop-secret/*.log` was blocked as
    `custom.doppler_owner:secret-set-obfuscated`. The rule should match only
    the repo's own `tasks/secret/` path, not any `*secret/*` glob.

  - [x] `pr-ship-docs-only-flaky`: `pr:ship`'s verdict on docs-only PRs
    depends on timing. Its required-check verdict comes from shipkit 0.1.2,
    which reads `skipped` required jobs inconsistently:
    - `#471` and `#475` went RED (`required … failed: Lint, Gates, and Tests;
      Bootstrap Convergence`) while GitHub reported them `MERGEABLE CLEAN`.
    - `#476` went READY.

    Shipkit `v0.1.3` verifies that the same run's `Changes` job succeeded
    with `docs_only=true` before accepting a skipped job on the allowlist.
    - [ ] shipkit: print skipped (docs-only) per accepted job (pr_ship.cpp:357)

  - [ ] `codex-brief-plan-format`: new Codex tabs repeatedly fail the
    `pwf-worktree-plan` pre-commit right after `worktree:new` (3 times). State
    the native `## Phases` / `### Phase N:` / `**Status:**` format and the
    `attest-plan.sh --target` step in `task-agent-brief`.

  - [ ] `guest-mise-floor`: when the `mise` `min_version` rises (`#468`), the
    running guests fail lockstep before bootstrap. Running containers and the
    VM need a sanctioned no-rebuild upgrade path, the digest-pinned packslip
    install that `tasks/pc/up` and `tasks/vm/up` use, inside `container:sync`
    and `vm:sync`, so no ad-hoc `dcg allow-once` is needed. The project
    containers (`proj-*`) are included.

  - [x] `proj-gh-shim-shadow`: the project containers on `pc` warn that the
    `gh` shim is shadowed by `~/.config/agent-secrets/bin/gh`. Cleared by
    `#469`: the lockstep sync after it reported all 5 targets ok.

  - [ ] `deps-bulk-resolver-timeout` (follow-up from `#479`, advisory F2,
    lead-accepted): bound the `deps:bulk` resolver timeout when a detached
    descendant holds stdout. A 0.5 s timeout returned only after 5.03 s.
    Terminate the managed process group, bound the final pipe drain, and close
    the local captured pipes.

  - [ ] `sec-runner-fixture-quoting` (follow-up from `#473`, advisory
    `7383761537`, owner-accepted). Two problems in the budget test fixture,
    neither in runtime code:
    - (low) The fixture puts its mock `systemctl` and `docker` paths into
      shell source unquoted, so the planned-cap replay fails under a spaced
      temp directory. To reproduce:
      `pytest --basetemp '/tmp/budget fixture' tests/test_pc_runner_budget.py::test_planned_memory_cap_projects_current_fleet_before_slice_deployment`.
    - (medium) The Linux fixture also runs the Bash-compatibility rewrite for
      associative arrays. It should run the native script on Linux and
      rewrite only on macOS's Bash 3.2. The native Linux replay passes 35/35.

  - [ ] `project-containers-followups` (from `#462`, accepted by the lead):
    - [ ] [#464](https://github.com/ray-manaloto/dotfiles-v2/issues/464)
      `tasks/cpp/ready`: pass the build configuration to both
      `cmake --build --config` and `ctest -C`, so multi-config generators find
      the test binaries (OpenAI advisory `7378564300` F2).
    - [ ] Document migrating a legacy-mount guest: back up the writable-layer
      state, verify its identity under the project lock, and retire it while
      keeping its named volumes (`docs/project-containers.md`; CodeRabbit
      `4783917378`).
    - [ ] `container:down`: when a volume-label check fails, print the volume
      name and the expected project label (CodeRabbit `4783917383`).
    - [ ] `container:up` help: say that confirming a backup cannot bypass the
      persistent-mount migration check (CodeRabbit `4783917396`).
    - [ ] `tests/test_container_up_preflight.py`: make the Docker stub require
      the requested inspect ID, and assert that a stale caller neither removes
      nor launches a guest (CodeRabbit `4783917423`).
    - [ ] `tests/test_container_up_preflight.py`: assert that each recorded
      preflight and launch uses the image for its own GPU flags (CodeRabbit
      `4783917431`).
    - [ ] Retire legacy non-owner bindings (OpenAI advisory `7385051986` F3).
      `agents:register` now accepts only `ray-manaloto/<repo>`, and its
      `--unregister` path applies the same check. So does
      `agents:secrets-write --unregister`. A guest registered earlier under
      another owner therefore can't be unregistered. Keep the owner
      restriction for new registrations. For removal, validate the stored
      binding's repository and accept it, so legacy bindings can be retired.
      Add a test that a legacy non-owner binding unregisters cleanly and a new
      non-owner registration is still refused.
- [ ] **Follow-up (#285 CI build health and Ubuntu-mirror canary, D88-D92):** Detect
  build slowdowns and snapshot degradation against a baseline.
  - [ ] PR 1: hosted `snapshot-canary.yml` (15-minute probe on amd64 and arm64,
    rolling tracking issue; `docs/ci-snapshot-canary.md`).
  - [ ] PR 2: per-run check in Image Build (`APT_SNAPSHOT_RATE` markers,
    `baseline.json`, generated Pydantic models).
  - [ ] PR 3: pc collector under pitchfork (`ci-health-data` branch, B2 hub
    metrics, Grafana alert, board notice).
  - [ ] PR 4: weekly trend step in `health.yml` (DuckDB query, job summary).
