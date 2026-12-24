# dotfiles-v2

Clean-room `mise`-managed dotfiles, multi-environment container/VM harnesses,
and C++26 workstation setup. Global rules in `unix/home/.agents/AGENTS.md` apply
here; this file holds only what is specific to this repo and not already
enforced by an `hk` step or a `mise` doctor check.

- **Layout:** Never put code or Dockerfiles under `docs/`.
- **Vocabulary:** `GLOSSARY.md` defines C++-ready target, ready table, lock-step sync, held target and the other shared terms.
- **Tool scope:** User/global tools and skills live in
  `unix/home/.config/mise/config.toml`; root `mise.toml` stays tool-free. A tool
  absent from `mise registry` uses an explicit backend and never blocks adoption.
- **Development guest privileges (D46):** Build the Linux containers and Tart VM
  for native-equivalent low-level C++ work. Verify the tools as the developer
  would use them on the corresponding host.
- **Day-1 3 environments:** `pc` (`ssh://pc`, `ubuntu:26.10` `amd64`), `mac`
  (`docker --context desktop-linux`, `ubuntu:26.10` `arm64`), and `vm` (Tart
  `dotfiles-v2-macos` `arm64`). Multi-target builds and
  diagnostics (`mise run container:up --target all`,
  `mise run env:doctor --target all`, `mise run env:inventory --target all`)
  must run `mac` and `pc` (and `vm` where applicable) concurrently whenever
  possible with per-target log buffering and fail-closed exit aggregation.
- **`mise bootstrap` Option A, Tailscale SSH and `[dotfiles]` guest sync:** load the `mise-bootstrap-ops` skill (`unix/home/.agents/skills/mise-bootstrap-ops/SKILL.md`, sections 10-12) before changing Dockerfiles, `mise bootstrap`, `mise` configuration (`[dotfiles]`, `conf.d` fragments, the standalone `mise` install), Tailscale or guest sync.
- **Parallel worktrees & `planning-with-files`:** Create isolated task
  worktrees with `mise run worktree:new <slug>` (remove with `worktree:rm`;
  classify stale ones with read-only `worktree:audit`, whose `--prune-merged`
  removes only clean `wt/*` worktrees merged into `origin/main` whose `PLAN_ID`
  has a `post-task-learn` review (every other merged branch is report-only:
  deletion needs owner approval; `--base` is rejected with it)).
  Each worktree pins its own `PLAN_ID` inside git-ignored `mise.local.toml` and
  stores git-ignored plan files under `.planning/<PLAN_ID>/` inheriting root
  `.mode` (`autonomous`). `agy-pwf-guard.py` (`PreToolUse`; agy natively, plus
  Claude and Codex via `--harness` in their `dcg-hooks.json` fragments) enforces
  an active, issue-linked plan in a linked worktree before editing repo files in
  `.mode`-adopted repositories: resolution is the pinned `PLAN_ID`
  (`mise.local.toml` or env), else `.planning/.active_plan`, else the sole plan;
  with no resolvable active plan the edit is refused (machine proof: the guard
  `--self-check` `claude_codex_harness_modes_enforced` case and
  `tests/test_worktree_issue_pwf.py`). The guard sees edit-tool calls only;
  shell-mediated writes are dcg-gated, not PWF-guarded.
  The main checkout never pins a `PLAN_ID` (warn-only doctor
  `main-checkout-plan-pin` flags it).
  `ROADMAP.md` stays the sole-writer tracked milestone index on `main`.
- **Port ledger:** Check `docs/port-ledger.json` (`mise run ports:check`)
  before building anything ported from a sunset repo; update it in the same PR.
- **Scheduled maintenance:** `maintenance:daily` applies `host:prune`, `host:lock-reap` and 90-day
  agentsview retention once a day, preferring `DOTFILES_MAINTENANCE_HOUR` (default 04:00 local;
  hourly triggers on Mac/VM pitchfork and the pc timer; it runs when the last success is 20h+ old and
  before the latest slot, so a missed slot catches up), records each run, and the doctor rows
  `maintenance-last-run` and `mise-cache-writable` fail on a failed, stale or blocked run; the Mac `host:reclaim`
  schedule passes `--enforce-cap` so the BuildKit cap runs at >=85% disk under the
  `docker-build` lock (`docs/fleet-registry.md`).
- **Agent communication:** Queue all OpenWiki / `knowledge-base-v2` addition
  requests to `knowledge-base-lead-agy` via the global hybrid protocol; never
  mutate `knowledge-base-v2` directly from `dotfiles-v2`. For multi-harness
  async collaboration across `pc`, `mac`, `vm`, and Mac host, use the
  `pc`-hosted `@vercel/board` (the only board host: `hub:up` in the
  `ray-manaloto/pc-hub` checkout runs it, `hub:sync-clients` points every client at it). Keep canonical repo skills
  under `unix/home/.agents/skills/` (discovered natively by `agy`, `codex`,
  `opencode`, `zcode`, and Hermes `external_dirs`; no `~/.gemini/config/skills`
  or `~/.zcode/skills` mirrors) and the shared rules in
  `unix/home/.agents/AGENTS.md` (rendered per harness into
  `~/.gemini/config/AGENTS.md`, `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`,
  `~/.zcode/AGENTS.md`, OpenCode `instructions`, and a `~/.hermes/SOUL.md`
  block). Install the official `agentsview-finding-history` skill via
  `agentsview skills install --harness agents`, and mirror
  `mise skills sync --global --prune` (`aube`, `communique`, `flint`, `fnox`,
  `hk-configure`, `hk-debug`, `mbx`, `mise`, `packslip`, `pitchfork`) into Claude's
  skills directory via `bootstrap:skills`. Keep `usage` shared, omit mirrors that
  shadow Claude built-ins, and keep short names also provided by namespaced plugins.
- **Hooks & checks:** Add a doctor check to its topic file `mise/conf.d/doctor-<topic>.toml`
  (never root `mise.toml`; a user-global check goes in
  `unix/home/.config/mise/conf.d/doctor-<topic>.toml`, never its `config.toml`; a name defined twice is silently overridden, so the
  `doctor-check-names-unique` check fails on it). Always invoke `#USAGE` file tasks inside `[doctor.checks]`
  via `mise ... run <task>` rather than direct script paths so `mise` parses
  flags. In `hk.pkl`, pair `Builtins.mise` + `Builtins.mise_config_dir` for all
  mise configs and exclude them from `tombi-format` while keeping
  `tombi lint --error-on-warnings`. Record `/learn` reviews and proposals in
  `agy_learn` (`mise run learn:heal --check`).
- **Harnesses & container scripts:** Install AI CLIs (`claude`, `codex`, `agy`,
  `opencode`) via native installers only (`[tasks.bootstrap]`, never `mise`).
  Use native `mise` commands (`mise install`/`upgrade`/`prune`), Arch B
  `[secrets.fnox]` (`profile = "infra"` in root `mise.toml`), and Codex
  `[shell_environment_policy]` (`inherit = "all"`). Redirect `</dev/null` on
  interactive/agent CLIs inside `bash -s` / `docker exec -i` / `tart exec -i`
  heredocs, and avoid creating the container user home directory or `/opt/mise`
  subtrees as `root` before `dev (1000:1000)` exists.
- **Shipping:** Ship through `~/.local/bin/dotfiles-sanctioned pr:ship` per `docs/pr-shipping-protocol.md`
  and load the `task-agent-brief` skill for the review and receipt steps. The
  `review-receipts`, `betterleaks-commits` and `private-paths-outgoing` pre-push
  steps gate the push.
- **Land merged work without asking:** The task agent records the
  `post-task-learn` review for the worktree's `PLAN_ID` at READY before stopping.
  The lead finishes the PR with `~/.local/bin/dotfiles-sanctioned --slot pr:finish`
  (D205): it merges, checks that review, fast-forwards the main checkout, and
  removes the worktree and its `wt/*` branch (see `docs/shipping/pr-finish.md`).
  Run `mise run pr:land` from the worktree only for recovery, when a PR merged
  but did not land. Automatic watcher landing is off pending #1270. Never ask
  the owner whether to clean up a merged worktree; if the landing refuses, fix
  the cause it names (only the owner may approve `--skip-learn-check`).
- **Subagents (D205):** Changes go to an agent tab with its own worktree.
  Subagents only read, research or review.

## Code Review Rules

- Review the diff from the merge base. Report only what the patch introduces, exposes or worsens.
- Each finding names a supported trigger and a concrete consequence. Leave style, cleanup and speculation out.
- Look first for: identity or ownership guessed by heuristic; state changed before a step that can fail; a check that
  fails open; a secret or private path printed or logged; behaviour that differs between environments.
- Only P0 and P1 block.

<!-- OPENWIKI:START -->

## OpenWiki

This repository has a generated `openwiki/` evidence index. It is optional just-in-time context, not required startup reading.

- Do not enumerate, preload, or search wikis at task start. Use retrieval when the user asks for it, when unfamiliar architecture or dependency behavior materially affects the task, or when source inspection leaves an important uncertainty. Stop once the question is grounded.
- When those conditions apply and OpenWiki retrieval tools are available, use `openwiki_search` for just-in-time context and `openwiki_read` for the relevant complete sections. If search returns `workspace_required`, ask which listed workspace to use and retry with its ID.
- Use `openwiki_list_workspaces` or `openwiki_list_wikis` when workspace membership itself needs to be discovered.
- If the retrieval tools are unavailable, read `openwiki/quickstart.md` and follow its links to the relevant pages.
- Treat source code and tests as authoritative. A brief's unknowns and review items are verification gaps, not automatic requirements.
- Prefer the narrowest quiet validation that proves the changed behavior. Preserve complete failure output.

Use the repository's documented maintenance process to refresh generated pages after source changes. Check its configuration and completed runs before relying on automatic updates. Do not hand-edit generated OpenWiki pages unless explicitly asked; prefer updating source code/docs and letting OpenWiki regenerate.

<!-- OPENWIKI:END -->
