# Platform Acceleration, Multi-Agent Throughput & EGM Review (2026-12-07)

> **Executive Structure (Post-EGM Option 1):**
> Honor **D108** (`Freeze, keep CI green` until `mise run ready:table` is 100% green) and **D109** (`WIP <= 3` critical-path PRs). Execute **Track 1** first so `proj-*`, `ctr-pc`, `vm`, `mac`, and finally `ctr-mac` reach full C++26 readiness (`D39` + `D45`). Execute **Track 2** (thin high-ROI accelerators) immediately after `ready:table` turns green. Preserve **Track 3 (Deferred Platform & Tooling Backlog)** with every verified EGM codebase blocker so zero multi-source research is lost.

---

## EGM Review Citation & Provenance Index

- **Review harness fingerprint (`harness_rev`):** `9626760e` (`agy 1.5.25`, `egm@0.2.0 digest f7f984d33bc8`)
- **6-Goldfish parallel review roles:**
  - `egm-implementation-readiness` — Implementation Readiness Lead
  - `egm-inventive-catalyst` — TRIZ Inventive Catalyst
  - `egm-design` — Hostile Design Critic
  - `egm-comprehension` — Naive Reader Comprehension Auditor
  - `egm-zoom-out` — Skeptical Zoom-Out Architect
  - `egm-codebase-details` — Pedantic Codebase Auditor
- **Primary research anchors preserved here:**
  - Tooling & QMD audit (`mise` backends/tools, `@tobilu/qmd v2.9.0`, `mcporter@0.17.2`, `Tailscale-App-Capabilities`, `ollama-hub` Flash Attention warmup behavior)
  - Native Mac C++26 compiler verification (`arm64-apple-darwin27.2.0`)
  - Live `mise run ready:table` baseline (`1/9` targets ready (`pc` host), `17` red cells; all 4 active `proj-*` guests already green on `(b) doctor` and `(d) reach`) and `plugin-load-health` (exit `0`)
  - Centralized KB + QMD optimization intake queued to `knowledge-base-v2` via `@vercel/board` (`kb-requests` thread `23`) and `agent-send`

---

## Track 1 — Active Critical Path to `mise run ready:table` Green (`D107–D118`, `WIP <= 3`)

Current baseline (`2026-12-07` live `ready:table`): `1/9` targets ready (`pc` host), `17` red cells. All 4 active `proj-*` guests (`proj-cpp-core`, `proj-shipkit`, `proj-knowledge-base-v2`, `proj-skills`) are **already green on `(b) doctor` and `(d) reach`**.

1. **Preserve Research & Queue KB-v2 Intake (docs/handoff only, 0 code churn):**
   - Session Brain artifact (`platform_acceleration_plan.md`).
   - This tracked repo research ledger (`docs/research/2026-12-07-platform-acceleration-and-egm-review.md` + `ROADMAP.md` backlog pointer) via a docs-only PR.
   - Centralized KB + QMD optimization packet queued to `knowledge-base-v2-claude` (`t4dn`) via `agent-send` and `@vercel/board` `kb-requests` (never mutate `knowledge-base-v2` directly from `dotfiles-v2`).
2. **Land Open Clean Critical-Path PRs (L1 / L3 unblocks):**
   - **PR `#652` (`wt/guest-ship-route`, G32-0):** Turns `(c) ship` green on all 5 Linux containers (`ctr-pc`, `proj-cpp-core`, `proj-shipkit`, `proj-knowledge-base-v2`, `proj-skills`). *Live state checked 2026-12-07:* `t4fr` has local uncommitted fixes for OpenAI `F1 [high]` (`tasks/doctor/guest-ship-route:132` raw origin URL leak) + OpenAI budget trimming, paused on individual quota. Finish/ship that fix cleanly before merging.
   - **PR `#607` (`wt/vm-rc`):** Turns `vm (d) reach` green (`f603f2559299`, OpenAI clean, 0 unresolved threads; `pr:finish --dry-run` verified with `--ack-comments 7463430693` and `reviews.jsonl` `--plan-error-ref`).
   - **PR `#658` (`wt/learn-tasks-sanctioned-venv`):** Clean 8 checks; address 1 unresolved Graphify P2 thread (`tests/test_learn_tasks_sanctioned_venv.py:550` needs isolated `HOME` where `~/.config/mise` does not exist), paused when `t4fx` hit quota.
   - **Worktree `wt/agy-launcher-and-stage1-parity` (`t4fy`):** Local branch still at `61b97d20` (uncommitted edits, PR not yet pushed before quota).
3. **Fix Mac `(b) doctor` (`roster-state-drift`) & Prune Merged Worktrees (`D117`):**
   - Reconcile stale rows in `~/.local/state/dotfiles-v2/agent-streams/roster.md` (`guest-tool-state`, `shipkit-release-flock-fix`, `reship-without-session`, `guest-firstrun-zero-touch`, `guest-ship-route`) until `mise doctor project` reports `0 failed`.
   - Record missing `post-task-learn` reviews (`wt/guest-harness-trust`, `wt/host-equivalent-guests`, `wt/modularize-b-gate-51672e92`, `wt/stacked-pr-shipping-upper`), then run `mise run worktree:audit --prune-merged` (never `--skip-learn-check`).
4. **Fix Verified `post-task-learn.py` Sanctioned-Command Blind Spot:**
   - Extend `TASK_CMD_RE` in `unix/home/.gemini/config/hooks/post-task-learn.py:30-35` (which already includes `worktree:rm`) to match `dotfiles-sanctioned [--slot] pr:ship|pr:reship|agents:launch|proof:publish|release:tag` (excluding `--dry-run`/`--help`), `mise run pr:ship|pr:reship|worktree:new` (sanctioned-legacy-ok; hook-matching regex), and `git merge(?!-)` so read-only `git merge-base`/`merge-tree` do not false-trigger (intentionally leaving `pr:finish` and `pr:land` excluded because both already enforce `post-task-learn`), with regression tests.
5. **Remaining L1–L3 Critical-Path Closure (`ROADMAP.md:14-29`):**
   - **L1.1 (`harness-config-drift` follow-up for `#567` deferred review threads after `f091c87f`)** & **L3.2 (`#431` / `#433` / `wt/guest-harness-trust` + `G32-3` `harness-parity`)**.
   - **L3.1 / L3.3 (`container:rc` rebuilt + `G39` + human TTY `claude auth login` / `claude mcp login` per guest)**.
   - **L2.2 (`G44` stop rule + D-id gate in `tasks/py/pr_finish.py` + `missing-d-id` doctor check + canary + backfill `D99-D102`/`D105-D106` in `docs/decisions/decisions-log.md`, plus `docs/decisions/owner-directives.md` where verbatim owner quotes exist, per `tasks/py/decisions_log_check.py`)**.
   - **L2.3 + L1.3 (`D45` C++26 receipts & guest ship proof):** Bring up any remaining C++26 repos into `proj-*` containers on `pc`, run `ready:table --refresh` (`mac`, `vm`, `ctr-pc`, `proj-cpp-core`, `proj-shipkit`, etc.), define `vm` C++26 readiness (`L2-4`), prove 1 real PR shipped per guest via `dotfiles-sanctioned pr:ship`, remove `ctr-mac` `ALWAYS_HELD` (`tasks/py/ready_table.py:50-52`) and add `ctr-mac` to `SMOKE_TARGETS` (`tasks/py/ready_table.py:63-67`), sync and verify `mise run ready:table` 100% green (`0` red cells), and then flip `unix/home/.config/mise/assets/ready-table-policy.json` `"doctor_mode": "fail"`.

---

## Track 2 — Post-Green Thin High-ROI Accelerators (Execute Strictly After `ready:table` Green)

1. **Shared C++26 Container Speed & CI Image Reuse:**
   - Publish runnable CI-built GHCR multi-arch images from `.github/workflows/ci.yml:246-388` (today `push: false` exports only `dotfiles-v2-buildcache` layers) and pull them in `container:up` with local `buildx` as `--build` fallback.
   - Share `pc`'s `/build/sccache` (`SCCACHE_SERVER_UDS`) and `VCPKG_DEFAULT_BINARY_CACHE` across `pc` `proj-*` C++ guests (`D46` single trust domain).
2. **`pc` Hub Fixes + Zero-Churn Container/VM QMD Access:**
   - Fix `dev.mise.ollama-hub.service` on `pc` (`OLLAMA_FLASH_ATTENTION=0` test for Turing GTX 1660 SUPER Flash Attention `25s` warmup timeout; keep `ollama-hub.stamp` isolation at `tasks/hub/up:357-382` so `av-embed-*` streams aren't disrupted). Restores `agentsview` semantic search out of `hybrid_keyword` fallback.
   - Extend `tasks/hub/sync-clients` to sync client configs into **`proj-*` project containers** (`docs/project-containers.md:20` already mounts `proj-<repo>-board:/home/dev/.config/board`).
   - Add a 4-line `Authorization: Bearer*` branch to `docker/pc-hub/Caddyfile:70-80` `/qmd*` (and regenerate `docker/pc-hub/Caddyfile.b1` via `derive_b1_caddyfile`, updating `unix/home/.config/mise/lib/pc_hub/config.py:1098-1112`) — exact pattern already working for `/agentsview*` (`docker/pc-hub/Caddyfile:50-56`), giving tagged `tag:dev-env` containers/VM immediate QMD access without `G42` churn.
   - Pin `"npm:mcporter" = "0.17.2"` in `unix/home/.config/mise/config.toml` (`vb-proxy-wrapper.sh`-style `direct`-first `auto_route` wrapper to avoid VM `:1055` Node 26 PQ-TLS hangs + `shims.exclude` in 3 of the `unix/home/.config/mise/config*.toml` files) + adopt `tobi/qmd`'s official `skills/qmd/SKILL.md` (structured `intent:`/`lex:`/`vec:`/`hyde:` + line-numbered `get`/`multi_get`, listed in `[dotfile_groups.agents-skills.entries]`) + declarative `openwiki` MCP entries in Codex/OpenCode `[dotfiles]` assets (never run `openwiki integrations install` live, avoiding D97 drift & dirty symlinked `unix/home/.config/opencode/opencode.json`). Also fix `tasks/hub/up:237` `~/.local/bin/qmd` symlink shadowing mise shims.
3. **Retire Archived `jdx/jouet` (`isArchived: true`) -> Native `dcg 0.17.2` Pack:**
   - Migrate `unix/home/.config/jouet/rules/npm-{claude-code,codex,antigravity-cli,opencode}.toml` into `unix/home/.config/dcg/packs/dotfiles-v2.yaml` (`custom_paths` already set in `unix/home/.config/dcg/config.toml:16`) + register in `unix/home/.config/mise/config.toml` `[dotfiles]` + add `tests/fixtures/dcg-cases/dotfiles-v2.tsv` (`hk.pkl:412-424`).
   - Remove `jouet` cleanly across its coupled sites (`unix/home/.config/mise/config.toml:69,224`, `unix/home/.config/mise/mise.lock:1007-1028`, `unix/home/.config/mise/config.vm.toml:25`, `unix/home/.config/jouet/rules/npm-*.toml`, `mise.toml:296-300`, `hk.pkl:297-304,942`, `tests/fixtures/doctor-canaries/uncovered.txt:47`, `tasks/py/doctor_checks.py:1578-1624`, `unix/home/.config/mise/assets/claude/prompt-hooks.json`, `unix/home/.config/mise/assets/claude/repeat-error-hooks.json`, `tests/test_user_only_skill_hint.py:97-103`, `tests/test_repeat_mcp_error_guard.py:99-100`, `unix/home/.gemini/config/hooks/agy-code-review-guard.py:1610`) and clean orphaned `"PostToolUseFailure"` key in live `~/.claude/settings.json` (`harness-config-drift`).
4. **Eliminate the `O(N^2)` PR Pipeline Bottleneck:**
   - Bind Stage 1/2 review receipts to **branch diff hash (`git diff <merge-base>..HEAD`)** instead of raw commit `HEAD` SHA so clean `origin/main` merges don't invalidate reviewed code (`docs/shipping/pr-finish.md:43`).
   - Offload heavy `pr:ship-gates` (`160s` `pytest` + `doctor_checks`) to `pc` / CI `merge_group` (`unix/home/.config/mise/assets/agent-streams/handoffs/pr-ship-gates-host-routing.md`, keeping fast security/receipt checks in local `prePushSteps`).
   - Decouple `lockstep_sync` from every `pr:land` into batched `pitchfork` `sync-watch` windows (`15–30m` + explicit `sync:now`).

---

## Track 3 — Preserved Research & Deferred Backlog (EGM-Verified Prerequisites)

| Item | Original Proposal | Why Deferred / EGM Verified Blocker | Exact Prerequisites to Re-Open |
| --- | --- | --- | --- |
| **QMD on Mac + `pc` in `mise`** | Add `npm:@tobilu/qmd@2.9.0` to `unix/home/.config/mise/config.toml` `(os=macos)` + `unix/home/.config/mise/config.pc.toml` | `tasks/py/doctor_checks.py:272-328,429-440` `mise-lock-integrity` ignores `unix/home/.config/mise/mise.pc.lock` -> fails `Unreferenced npm lock directory`; D120 keeps compilers off `pc` host; upstream `tobi/qmd#733` & `#663/#927` still open | Fix `mise-lock-integrity` for overlay lockfiles, retire `tasks/hub/up:237` symlink, verify zero native build need on `pc`, watch `#733`/`#663` |
| **`vfox` + `gcloud` migration** | Enable `vfox` in `unix/home/.config/mise/config.toml:738` & `unix/home/.config/mise/config.container.toml:53`; migrate `http:gcloud` | `http:gcloud` already works (Google Cloud `components-2.json`); `tasks/py/doctor_checks.py:3841-3848` rejects qualified `"vfox:jdx/vfox-gcloud"` (must use short name `gcloud`); `OUTDATED_UNLISTED_HTTP_TOOLS` still needed for `http:tailscale` | Only if adopting an embedded `vfox` tool lacking `packslip`/`aqua`/`http`; mirror `enable_backends` in both files |
| **`http:gwscli`** | Replace 145L `unix/home/.config/mise/tasks/bootstrap/gwscli` | Upstream URL `https://dl.google.com/workspace-cli/<plat>/gwscli` is unversioned (fails `mise-outdated-coverage` & cache-busting); `bootstrap:gwscli` is intentionally opt-in | Revisit only if Google publishes versioned download URLs + manifest endpoint |
| **Tailscale RC `1.106.4` (`G42`/`D99`) + `--accept-app-caps`** | Upgrade Mac/VM/`pc`/containers + replace Caddy auth with `Tailscale-App-Capabilities` | Explicitly frozen in `ROADMAP.md:40-41`; `tasks/py/tailnet_policy.py:151-154` `_norm()` crashes on `dict`-in-`list`; `unix/home/.config/mise/lib/pc_hub/config.py:1513-1517` fails on Serve keys != `{"Proxy"}`; D46 `--network host` loopback can spoof Serve headers; `pc` restart drops SSH+Docker without D124 drain + LAN fallback | Unfreeze after `ready:table` green; fix `_norm()`, `_collect_serve`, loopback isolation (UDS or secret), `docker/pc-hub/Caddyfile.b1`, and upgrade `pc` via drained `pc:update` + LAN SSH fallback |
| **`WebSearch`/`search_web` KB-first `PreToolUse` guard** | ~60L cross-harness guard blocking unresearched web search | Claude `PreToolUse` is an array (`unix/home/.config/mise/assets/claude/dcg-hooks.json:3-24`, separate fragment overwrites DCG); `tasks/py/tailnet_policy.py` already blocks `ssh pc`; hard blocking breaks live `research-sweep` verification | Put inside `unix/home/.config/mise/assets/claude/dcg-hooks.json` (and AGY/Codex equivalents), Python `3.9.6` stdlib-only (`py39-compat`), non-blocking or 1-shot main-agent nudge |
| **Two-Tier Swarm, Board Templates & Host Brokers** | `@vercel/board 0.65.0` factory/swarm, `wt/shepherd-tools`, split `shepherd`, host brokers, AGY `/swarm` | `wt/shepherd-tools` superseded by `tasks/fleet/watch` + `tasks/gh/actions-audit` (and has 15 unresolved EGM findings); violates D26 (`WIP<=3`), `MAX_AGENT_TABS=5`, D129 (`agents:launch`); breaks hardcoded `dotfiles-v2-lead-claude` in `tasks/py/pr_land_handoff.py:202-209`; duplicates `gate:slot` + `tasks/py/event_source.py` | Pick ONE canonical queue (`vb` or `agent-streams`), fix `tasks/py/pr_land_handoff.py`, provision `proj-*` board tokens via `tasks/hub/sync-clients`, stay under D26/D129 caps |
| **`agy` Extra Plugins (+8)** | Add 8 plugins to `unix/home/.config/mise/assets/reviewer-plugins.json` | `unix/home/.config/mise/lib/reviewer_plugins.py:448-462` rejects `name@marketplace`; `pypi:repowise` lacks `linux/arm64` (`ctr-mac`) wheels; `unix/home/.config/mise/assets/reviewer-plugins.json:83-140` already has 18 `agy` plugins; risks repeating Step 1.5 skill bloat & 24KB cutoff | Evaluate 1-by-1 after `G32-3` (`unix/home/.config/mise/assets/harness-config.json`), use GitHub URLs or SHA-256 archives, record in `unix/home/.config/mise/assets/mcp-policy.json`, verify `ctr-mac` arch support |
| **Hybrid Statusline (`hudr` + C++26 `agent-where`)** | Pin `kryptic-sh/hudr` + create standalone `ray-manaloto/agent-where` repo/`proj-*` | Rewrites timer-cached 202L POSIX `claude-where` and adds a new ungreen `D45` repo before existing C++26 guests pass; breaks D86 (`statusline.sh` + `where-line`) & risks `~/.cache/usage-telemetry/agy-sessions/` + `~/.cache/claude-usage.json` | Only after `ready:table` green; prove benefit via `hyperfine`, fold into existing `shipkit` instead of a new repo, preserve D86 & telemetry caches |
| **Google AI Ultra 5x Offload** | `$35/$40` Gemini API reviewer + `wt/free-compute-offload` + `.agents/environment.json` | `tasks/api/run` `--pool google` already exists (`unix/home/.config/mise/assets/api/caps.toml:9` `google = 10.0` owner-only); `docs/api-credits.md:64-72` warns `modelProvider: "gemini"` breaks `agy` hooks (`#893/#1310`); `.agents/environment.json` needs Draft 2020-12 schema | Request owner cap increase if desired, extract scoped `fnox` `api-google.toml`, keep `agy` hooks off BYOK, add schema for `.agents/environment.json` |

---

## Native Mac Compilers — Verified Inventory (`arm64-apple-darwin27.2.0`)

- **LLVM / Clang 23 (`clang 23.1.5`):** `/opt/homebrew/opt/llvm/bin/clang++` (default `clang++` on `PATH` via `unix/home/.config/mise/config.macos.toml:19`; Apple `dsymutil` is ahead via `~/.config/mise/apple-bin/dsymutil -> /usr/bin/dsymutil` because Homebrew `dsymutil` crashes with `SIGILL` on `-g` builds). Call: `clang++ -std=c++26 ...`
- **GCC 16 (`Homebrew GCC 16.2.0`):** `/opt/homebrew/bin/g++-16` and `/opt/homebrew/bin/gcc-16`. **Trap:** bare `gcc`/`g++` on PATH resolve to `/usr/bin/g++` (Apple Clang 21.0.0) — always invoke **`g++-16`** / **`gcc-16`**. Call: `g++-16 -std=c++26 ...`
- **`clang-p2996` (Bloomberg C++26 Reflection `21.0.0git`, pin `21.20261103.0`):** Shadowed on default `PATH` by LLVM 23 so LLVM 23 owns `clang++`. Resolve via `bash tasks/cpp/reflection --print-cxx`, clear inherited SDK/include env vars, and link with Apple `ld` (`-fuse-ld=ld`, because `lld 21` cannot read macOS 27 `.tbd` files). Call: `env -u CPATH -u CPLUS_INCLUDE_PATH -u LIBRARY_PATH -u SDKROOT "$(bash tasks/cpp/reflection --print-cxx)" -std=c++26 -freflection-latest -fuse-ld=ld ...`. Verify with `mise run cpp:reflection` and `mise run cpp:smoke`.
- **Apple Clang (`21.0.0`, Xcode 2700 / SDK 27.2):** `/usr/bin/clang++` (or `xcrun clang++`).
- **Supporting tools on `PATH`:** `clangd`, `clang-tidy`, `clang-format`, `lldb`, `lldb-dap` (`23.1.5`), `cmake` (`4.5.1`), `ninja` (`1.13.2`), `vcpkg` (`2026-11-30`), `sccache` (`0.20.1`), `ld64.lld` (`mise` shim), plus `include-what-you-use` inside the `clang-p2996` install (`mold` is Linux-only).

---

## 2026-12-07 Addendum — 8-Goldfish EGM Audit & Locked Track 2 Blueprint (D131–D135)

- **Audit basis:** `harness_rev` `9626760e` (`agy 1.5.25`, `egm@0.2.0` digest `fdf9fa2c5a97`), 8 fresh read-only tiered Goldfish subagents (`egm-design`, `egm-codebase-details`, `egm-inventive-catalyst`, `egm-zoom-out`, `egm-implementation-readiness` on `pro`; `egm-comprehension`, `egm-structural` on `flash`; `egm-style` on `flash_lite`), cross-verified at `path:line`.
- **Wave 0 baseline update:** Live `ready:table` moved from `17` red cells (`1/9` ready on `pc`) to `16` red cells after `mac (b) doctor` turned green and PRs `#607` (`vm:rc`, `e218d15f`), `#658` (`learn` `.venv`, `151f2639`), and `#661` (`post-task-learn.py` sanctioned commands, `445fc583`) merged to `main`.

### Seven Verified `[CRITICAL]` / `[HIGH]` EGM Landmines

1. **CI fan-in contract, banned `actions/cache`, and digest-first GHCR publishing:**
   - `tasks/py/doctor_checks.py:2556-2561` bans `"actions/cache"` anywhere in `.github/workflows/ci.yml`.
   - `jdx/mise-action` `v5.5.0` uses `cache_save_post` (underscore, not hyphen) and should save on `main` only to avoid thrashing the 10 GiB Actions cache quota.
   - Exact check name `"Lint, Gates, and Tests"` is 4-way pinned across `.github/workflows/ci.yml:121`, `.shipkit.toml:3`, `tasks/pr/ship:36`, and GitHub rulesets — CI refactoring must keep `"Lint, Gates, and Tests"` as a stable fan-in aggregator job over parallel `Static Lint & hk`, `Doctor (--hermetic)` (extracting live-network `mise-lock-fresh` `310s` off the PR path), and sharded `Pytest`.
   - Enabling `push: true` directly on `image-build-export` risks exposing unscanned layers on a public GHCR package (`tasks/py/doctor_checks.py:2252`) and racing `amd64`/`arm64` tags — publish via push-by-digest -> `image-cache-leak-scan` -> `imagetools create` promote.
2. **Receipt separation (`patch_key` vs. `tree_sha`) and 32-entry shared eviction bug:**
   - `tasks/py/pr_ship_receipts.py:134-169` already recognizes disjoint clean `origin/main` merges (`_clean_main_merge`), whereas `unix/home/.gemini/config/hooks/agy-code-review-guard.py:95` caps a single shared store at `MAX_STORED_RECEIPTS = 32` across `46` worktrees (causing silent mutual eviction). Under `D133`, Stage 1 and OpenAI reviews reuse `patch_key` across disjoint clean `main` merges with per-worktree/per-branch receipts, while Stage 2 verification and CI stay bound strictly to exact merged `tree_sha`.
3. **`workflow_run` breakage in OpenAI PR review:**
   - `.github/openai-review/review.py:715-723` raises `ReviewError` on `workflow_run`, `tasks/py/pr_finish.py:581-639` ignores `workflow_run`, `tests/test_ci_changes.py:35-44` locks triggers to `pull_request_target` + `workflow_dispatch`, and filtering bots by login trips `metadata-gate-lint` (`hk.pkl:452-456`). Under `D133`, `pr:ship` auto-dispatches OpenAI review when marking READY instead of triggering `workflow_run`.
4. **Per-guest `sccache` socket and mount contract:**
   - `unix/home/.config/mise/config.container.toml:34-37` uses per-guest `SCCACHE_SERVER_UDS = "/tmp/sccache-dev.sock"` because `--network host` guests have separate mount namespaces, and `tasks/container/sccache-cache:27-63` rejects symlinks and nested mounts under `/build`. Keep per-guest UDS + `SCCACHE_BASEDIRS` (`v0.21.0`) unless that mount contract is explicitly reworked.
5. **TRIZ event-log inversion (`D134`) vs. `shfmt` in stripped hooks:**
   - Stripped hook `PATH=/usr/bin:/bin` (`tests/test_heredoc_script_hint.py:85`) lacks `shfmt`, truncated transcripts (`post-task-learn.py:511-526`) break AST parsers, and `shfmt` does not parse `zsh`. Under `D134`, `dotfiles-sanctioned` and `worktree:rm` emit structured JSONL events for `post-task-learn.py`, while pinned `shfmt --to-json` is reserved for repo-local POSIX CI linters.
6. **Branch collisions, Mac Darwin test coverage, `agentsview`, `dcg`, `hypothesis`, and doctor canaries:**
   - `wt/decisions-findable` collides with `D126`–`D130` on `main` and overlaps `docs/decisions/decisions-log.md` + `task-agent-brief/SKILL.md` with `wt/agy-launcher-and-stage1-parity` — serialize and renumber past `D135` in Track 2.
   - Keep fast Mac pre-merge `pytest` (fix `conftest.py` controller/tool-path caching and slow modules rather than dropping Darwin/Bash 3.2/Python 3.9 coverage on `pc`/Linux-only CI).
   - Under `D132`, verify `pc` hub parity, have owner delete accidental `35 GiB` Mac `~/.agentsview/sessions.db*` (`D13`), then harden `agentsview-wrapper.sh` (leading-flag parsing + remote/read-only subcommand allowlist) and `agentsview-pc-only` (`>1 MiB` local DB check).
   - Verify `dcg v0.18.1` live against `dcg:repro` + `dcg-packs` (`dcg doctor` inspects `~/.gemini/config/hooks.json`) before upgrading and deleting `jouet`.
   - Apply targeted `hypothesis` property tests to 4–5 pure state-machine/parser modules (`ready_table`, `stream_state`, `pr_ship_receipts`, `pr_finish`, `ci_changes`) with `.hypothesis/` in `.gitignore` and `settings(database=None, derandomize=True, max_examples=50)`.
   - Convert config/pin meta-tests via `test-diet` Batches 0–3 and self-synthesizing doctor canaries across all `85` entries in `tests/fixtures/doctor-canaries/uncovered.txt`.
7. **`@0xchromium` workflow high-ROI patterns:**
   - Explicit 6-line role contract (`NAME`/`OWNS`/`NEVER`/`HANDS TO`/`DONE MEANS`/`PROOF`), checker-reads-test-diff-first in Stage 1, prompt-cache prefix stability (no dynamic timestamps at prompt top), and monthly rule pruning.

### Locked Wave 0 -> Wave 1 Execution Sequence (`D131`–`D135`)

- **Wave 0 (`D108`/`D109`/`D111`/`D131`, strict until `ready:table` `9/9` green):** Finish `#652` (`wt/guest-ship-route`, clearing 5 Linux `(c) ship` cells), run `vm:rc` + `container:rc`, merge `#595` -> `wt/receipt-input-hash` (`2ec7e512`, clearing stale `(a) cpp` cells), fix real CI flakes (`tasks/py/mac_build_guard.py:136-170`, `tests/test_deps_bulk_cancel.py:35-48`, `tests/test_container_firstrun_probe.py:200-226,330`, `tests/test_agent_send.py::test_report_lists_stranded_and_undelivered`), prove 1 real guest PR per container, unhold `ctr-mac` last (`D111`), flip `ready-table-policy.json` `"doctor_mode": "fail"`, and verify `9/9` targets green.
- **Wave 1 / Track 2 (starts immediately once `ready:table` is `9/9` green):** (A) CI + `test-diet` Batches 0–3 (`conftest.py` cache, `#628`/`#620`/`#625`/`#638`, fan-in CI aggregator, `--hermetic` doctor, digest-gated GHCR push, targeted `hypothesis`, canary closure); (B) Workflow & receipt automation (`D133`/`D134` JSONL events, per-worktree receipts, `pr:ship` OpenAI auto-dispatch, `G44` stop-rule, batched `sync-watch`, renumbered `wt/decisions-findable`, `wt/agy-launcher-and-stage1-parity`); (C) `D132` Mac `agentsview` wrapper allowlist + `>1 MiB` guard, `dcg 0.18.1` (`jouet` retirement), `sccache 0.21.0`, `mise`/`agentsview`/`agnix`/`ty`/`@vercel/board`/`renovate` bumps, `pc` `ollama-hub` + `proj-*` `hub:sync-clients` + Caddy `/qmd*`, `D135` sibling sweep (`hk-config -> renovate-config -> skills -> shipkit #23 -> dotfiles-v2`, `kb-v2` via `@vercel/board` `kb-requests`), and `D117` stale worktree cleanup.

`Research checked:` `local` (repo workflows, hooks, doctor checks, `decisions-log.md` `D1`–`D130`, `ready:table`, `mise outdated --bump`, `tailscale version`, `~/.agentsview/debug.log`, macOS `/usr/bin/log`), `history` (`agentsview` `pc` hub `--fts`/`--hybrid` fallback + `agy-history-fallback` brain transcripts; semantic embeddings down on `pc` hub), `openwiki` + `qmd (pc)` (`wiki-mise`, `wiki-jdx-mise-action`, `wiki-hk`, `wiki-jdx-workflows`, `wiki-antigravity-docs`), `exa` (`shfmt --to-json`, `tree-sitter-bash`, `sccache` GHA), `github` (upstream releases `sccache v0.21.0` & `dcg v0.18.0`/`v0.18.1`, `dotfiles-v2` open PRs & CI logs, all 6 sibling repos), `last30days` (`v4.9.0` X local; Reddit `HTTP 403` / `HTTP 402` degraded), `browse` MCP Chrome fallback (`x.com/0xchromium/status/2126685503021805995`, X/Reddit/HN searches), **`ctx7` FAILED** (monthly quota reached), **`firecrawl` FAILED** (`HTTP 402` credits depleted; `webclaw search` missing `SERPER_API_KEY`).
