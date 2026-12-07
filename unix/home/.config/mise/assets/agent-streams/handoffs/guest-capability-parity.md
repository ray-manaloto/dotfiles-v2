# Handoff: guest-capability-parity (why guests keep lacking host capabilities; manifest plus doctor check design)

unblocks: none

## Current state

- Read-only research, finished and stopped on the lead's instruction. No worktree, branch, PR or repo edit exists. No background agent, task or browser tab of mine is left (my X tab was closed; tab 660037401, the GitHub App permissions page, is not mine and was left alone).
- Full report: ~/dev/tmp/lead-2026-11-30/research-guest-capability-parity.md (root cause with file:line, prior art, the manifest, doctor check and hk step design, the guest inventory, immediate gap closers).
- Probe scripts and raw per-target outputs (names, modes and HTTP codes only, no secrets): /private/tmp/claude-501/s/996800666208/scratchpad/ (probe.sh, probe2.sh, probe3.sh, run-probes.sh, run-vm.sh, out/*.txt). The scratchpad can be cleared by a reboot; the report holds the conclusions.

## Findings so far

- Parity does not hold by construction: no single manifest. Capabilities are declared in about ten places (fnox/agents.toml:46-126 seven copy-pasted lease tables; secrets-write:10-18 header comment; tasks/container/up:713-716, 816, 978-984 mounts; tasks/hub/sync-clients:15 hard-coded `dotfiles-v2`; tasks/py/tailnet_policy.py:29 grant; the IDENTITY constant in tasks/doctor/guest-identity-env:14-17; ROADMAP.md:116 for private-patterns; nothing for pinact; docs/project-containers.md:339-357 parity table with `harness-parity` unlanded).
- The guest checks are one-capability probes written after incidents, are `os = "macos"` and on-demand, and nothing checks the inverse (a host capability needs a guest route).
- Public repos mask lease gaps: on private knowledge-base-v2 the guest lease gets 403 on issues and actions/runs; the four public-repo guests get 200.
- Delivered but divergent, undetected: three Claude hook events missing in every guest (PreSkillShellCommand, PostToolUseFailure, SubagentStart); plugins 22 vs 28; skills 33 vs 55; settings differ between proj-cpp-core, proj-knowledge-base-v2 and the VM; MCP set is browse only vs browse plus openwiki; mcpOAuth is stubs only.
- Missing with no route: private-patterns.txt, board and agentsview env for the four proj-* guests, QMD (ssh pc fails; grant is tcp:443 only and a test denies :22), the pinact token.
- Other: VCPKG_ROOT unset in proj-knowledge-base-v2 and the VM; no agy login in proj-skills.
- Prior art: Dev Containers metadata merge and `devcontainer.metadata` label; declarative `secrets` (recommended only, spec issues #198, #216, #430, #515); Hermes-agent nix/checks.nix shared option set plus by-design exception list; home-manager assertions and NMT; GitHub App token-mint `permissions` response and the manifest flow; Tailscale grants `tests` block.

## Routes

| Route | Status | Detail |
|---|---|---|
| local | ran | git grep of checks, docs, tasks, ROADMAP, decisions log |
| history (agentsview) | ran | 4 queries, 21-day window; nothing contradicting |
| openwiki | ran | 0 results; no workspaces for the repo |
| ctx7 | ran, degraded | monthly quota reached; fell back to webclaw and `gh api` reads of devcontainers/spec docs |
| exa | ran | 4 queries |
| firecrawl/webclaw | ran | webclaw only; JS-heavy pages returned little. `firecrawl` CLI not run. |
| last30days | ran, degraded | Reddit 0 results and ScrapeCreators HTTP 402; 4 sources active (arXiv, GitHub, HN, X) |
| browse MCP fallback | ran partly | HN Algolia (0 hits), old.reddit search page (loaded, not parsed), GitHub issue search (9 hits in devcontainers/spec), X search (loaded, signed in). Discord: pending, not visited. |
| github | ran | `gh search` and `gh api`; issues devcontainers/spec#216, #430, #515; hermes-agent checks.nix |
| dcg | one block | `core.filesystem:redirect-truncate-dynamic-path` on a `> $VAR/file` redirect; switched to a literal script file, not reworded |

## Not verified

- Lease freshness (gh-token age) and the lock-fd deadlock were not probed.
- Which mise tools differ (90 vs 86) was counted, not named.
- The 13 host-only settings keys were not reviewed one by one for D86 or UI exemptions.
- Why the guest settings lack three hook events (stale sync, filtering, or renderer) is not diagnosed.
- Host `claude auth status` under `env -i` is meaningless (login is in the Keychain); not used as evidence.

## Current spec (rewritten 2026-12-06 from the original steps plus 4 lead scope adds; one spec, three PRs in this order)

### PR 1: guest:probe (first, ahead of any manifest work)

- `mise run guest:probe [--guest <name>|--all] [--capability <id>]` plus doctor row `guest-capabilities`. Spec: candidate 1 in retro-2026-12-06-lead-verify-layer.md.
- Capabilities at launch: gh-issues-read, plus `pr-ship-preflight` and `pr-land-preflight` below.
- `pr-ship-preflight`: inside each guest, under its lease, run `mise run pr:ship --preflight` (needs shipkit `pr ship --preflight`, tracked in ray-manaloto/shipkit#23) on a clean throwaway wt/ branch. No push. Until shipkit ships it, probe `gh api user` vs the git-identity fallback directly and mark it "interim". Red today: KB guest gets HTTP 403 on /user, unless the g32 guest-ship-route identity fix has merged.
- `pr-land-preflight`: run unix/home/.local/bin/shipkit-land-gh under shipkit's exact helper env allowlist (`shipkit pr land --print-helper-env` once shipped; interim list HOME LOGNAME MISE_ENV PATH PLAN_ID PWD XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME container, marked "interim"); `repo view --json name` must exit 0. Red today in every container.
- A guest is "ship-ready" when pr-ship-preflight and pr-land-preflight both pass; container:up reports it.
- One Stage 2 line in docs/pr-shipping-protocol.md: a change to a guest capability cites guest:probe output.
- Red first for gh-issues-read: proj-knowledge-base-v2 returns 403 on main, unless guest-resource-provisioning merged; then show red with a lease table that omits issues in a scratch config.
- The shipkit-land-gh contract unit test belongs to g32 guest-ship-route, not here.

### PR 2: github-app-permissions-as-code (standalone stream, after guest-resource-provisioning merges)

- assets/github-app-permissions.json (entry = name, level, decision_id); doctor online row `github-app-permissions` (live App + installation == file); offline half (lease keys subset of file). Shares the declared set with guest-lease-permissions.
- The decisions-log row for the current 8 permissions comes first (owner verbatim quotes are in retro-2026-12-06-app-permission-scope.md).

### PR 3: capability manifest (after PR 1 and 2)

1. Quick wins, each its own small PR: give tasks/hub/sync-clients a per-guest argument; merge wt/guest-firstrun-zero-touch (guest-mcp-auth). (The lease-table issues/actions read additions already shipped via guest-resource-provisioning.)
2. schemas/agent_capabilities.schema.json and unix/home/.config/mise/assets/agent-capabilities.json, generated model next to ready_table_schema.py.
3. tasks/py/agent_capability_parity.py and tasks/doctor/agent-capability-parity, registered in mise/doctor/mise.toml, tests/test_agent_capability_parity.py, fixture canary under tests/fixtures/doctor-canaries/agent-capability-parity/, live canary and `--selftest`.
4. hk step `agent-capability-routes` in hk.pkl next to `env-policy-language`.
5. Fold `harness-parity` (G32 lead notes 1, 2, 4, 5) into the same manifest; wire the doctor check into ready:table cell (b), warn-only first through `doctor_mode`.
6. Stage 1 `verification_altitude` line from section 3.4 of the report, then `pr:ship` and stop.

### Leftover research steps (any time, before PR 3)

- Close the Discord gap of the last30days fallback via the browse MCP (Claude Code, devcontainers, Tailscale servers; "devcontainer credentials parity"); record visits or inaccessible sites in `Research checked:`.
- Run the `firecrawl` CLI (fnox research proxy) on the GitHub App manifest-registration and Codespaces repository-permissions pages so the route is marked ran.
