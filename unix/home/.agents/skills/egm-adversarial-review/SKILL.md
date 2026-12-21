---
name: egm-adversarial-review
description: Run cost-optimized, fresh-context Elephant-Goldfish Model (EGM) adversarial reviews across Claude Code, OpenAI Codex, Antigravity, and OpenCode (D141) with mandatory harness_rev fingerprinting and multi-source research gates.
metadata:
  upstream-kind: wrapper
  upstream: google/elephant-goldfish-model
  upstream-justification: Wrapper around the EGM marketplace plugin (egm@egm); the plugin install stays in reviewer-plugins.json.
  upstream-reviewed: 2026-12-08
---

# EGM Adversarial Review (Cross-Harness Tuned Protocol)

Execute isolated, read-only adversarial reviews based on `google/elephant-goldfish-model` (always-latest, never pinned; the installed version is stamped at run time) with strict model/effort cost controls and reproducible `harness_rev` stamping.

## 1. Stamp Every Report With `harness_rev`

Prepend this metadata header to every EGM review report so Ring 0–3 re-reviews remain bounded and selective:

- `harness_rev`: short git SHA of `unix/home/{.agents,.claude,.codex,.gemini,.config/opencode,.config/mise/assets}` + active CLI version (`claude --version`, `codex --version`, `agy --version`, or `opencode --version`) + `egm_rev` (the installed EGM plugin version plus its source revision, read at run time: `claude plugin list --json` entry `egm@egm` with its `gitCommitSha` from `installed_plugins.json` in the Claude plugins directory, `codex plugin list --json` entry `egm@egm`, or `agy plugin list --json` entry `egm`; for OpenCode `2.4.5+` while V2 plugin support `#644` is open, record the content SHA-256 digest of `~/.agents/skills/egm-adversarial-review/SKILL.md`; when no source sha is exposed, append a content digest of the installed plugin directory, since reviewer code can change without a version bump; never a hard-coded sha).
- **Selective re-review triggers (do NOT blanket re-run):** Re-run an LLM adversarial review only when **(a)** the model family or effort routing changes, **(b)** a sandbox, isolation, or tool-access boundary changes, or **(c)** core `AGENTS.md` / EGM rubric standards change materially. Routine tweaks are verified by deterministic `hk`, `mise doctor project`, and behavioral checks.

## 2. Tiered Model / Effort Routing (Spare Flagship Quotas)

Use the cost-tiered reviewers by default and keep synthesis in the lead session. Reserve the Codex deep profile for an explicitly requested deep review.

### Claude Code (`2.1.332+`, lead on `opus` / `medium`, no advisor)

The advisor is retired (`docs/harness-config.md`, Choosing a model). When flagship verification is explicitly required on a final review gate, run one extra read-only critic with explicit `model: fable` after `mise run env:quota --harness claude --json` shows headroom in its `Weekly · Fable` window (a missing window means no confirmed headroom). All 8 critic personas use plugin-pinned `tools: [Read, Grep, Glob]`:

| Agent Type | Tier | Explicit `model` / `effort` |
|---|---|---|
| `egm:egm-design`, `egm:egm-inventive-catalyst` | Critic | `opus` / `medium` |
| `egm:egm-codebase-details`, `egm:egm-implementation-readiness`, `egm:egm-zoom-out` | Goldfish | `sonnet` / `medium` |
| `egm:egm-comprehension`, `egm:egm-structural` | Goldfish | `haiku` / `medium` |
| `egm:egm-style` | Goldfish | `haiku` / `low` |
| `egm:egm-synthesizer` | Lead only | Do not spawn in read-only audits; lead synthesizes |

### OpenAI Codex (`0.172.0+`, parent launched with `--profile review`)

Codex installs EGM natively (`codex plugin marketplace add google/elephant-goldfish-model`, `codex plugin add egm@egm`, declared in `reviewer-plugins.json`), but that plugin ships skills only (upstream `docs/harnesses.md`: Codex agents "Not shipped"), so the eight `egm-*` role TOMLs under the mise `assets/codex/agents/` directory stay managed here. Launch read-only review sessions with `codex --profile review` (`sandbox_mode = "read-only"`, `approval_policy = "never"`) because Codex role projection ignores `sandbox_mode` and `mcp_servers` inside `~/.codex/agents/*.toml`. Spawn tracked `egm-*` roles using **V2 `fork_turns: "none"`** (V2 rejects V1 `fork_context: false`):

| Tracked Role (`~/.codex/agents/`) | Model / Effort |
|---|---|
| `egm-design`, `egm-inventive-catalyst` | the `codex.astra` role in the mise `data/models.json` (model and effort) |
| `egm-codebase-details`, `egm-implementation-readiness`, `egm-zoom-out` | `gpt-6.2-sol` / `medium` |
| `egm-comprehension`, `egm-structural`, `egm-style` | `gpt-6-luna` / `high` |

#### Deep Codex review (0.173.0+)

After syncing the managed dotfiles, launch `mise run codex:egm-deep` when the owner requests an all-Astra review, for example before accepting a high-impact design. Ask the lead to spawn each of the eight roles in the table above with the prefix `egm-deep-` in place of `egm-`, using `fork_turns: "none"` and omitting model and effort overrides. Give each child the artifact path and its own review question. The task checks the installed profile and rubrics before starting Codex and sets the Codex shell sandbox to read-only, approvals to never, and review routing at session precedence. Use this in a trusted checkout with the usual managed hooks, exec rules, and MCP services. Those integrations retain their host permissions. It supplies Astra/xhigh for the eight fresh children and nine thread slots including the Sol/medium lead. Eight independent flagship reviews at xhigh consume more quota and can take longer. Use `--profile review` for routine reviews.

### Antigravity CLI (`1.5.17+`)

Invoke read-only subagents (`egm-design`, `egm-inventive-catalyst`, `egm-codebase-details`, `egm-implementation-readiness`, `egm-zoom-out`, `egm-comprehension`, `egm-structural`, `egm-style`) with `Model: "pro"` for architecture/TRIZ/readiness, `"flash"` for structural/comprehension, and `"flash_lite"` for style passes. Keep `~/.gemini/config/plugins/egm/skills/egm-review/SKILL.md` under AGY's 24 KB skill cutoff (`agy-skill-cutoff.py`).

### OpenCode (`2.4.5+`, temporary `D141`)

Upstream OpenCode V2 EGM support is still open (`google/elephant-goldfish-model#644` and `discussions/269`), and the experimental upstream `adapters/opencode/` installer targets OpenCode `1.18.29` V1 only, so OpenCode `2.4.5+` loads `~/.agents/skills/egm-adversarial-review/SKILL.md` natively. Run via the ephemeral read-only `savant` subagent (`model: opencode/subq-savant-1.4-free#max` pinned in `~/.config/opencode/agents/savant.md`) through `opencode-savant-review`; shell is denied there, so shell-based research routes are the lead's job and Savant marks claims needing them `[U]`. Before dispatching, inspect the target plan locally for secrets, private hostnames, or local home-directory paths (fail open if unsafe to redact); afterwards, verify both clean `git status --short` and unchanged `git rev-parse HEAD` / `git show-ref` in `<repo-root>` and `../<worktree-dir>`.

## 3. Research & Verification Stack

Before ranking findings:

1. Cross-check primary files/source with exact `path:line` and tag every claim `[V]` (verified directly), `[S]` (single-reviewer claim), or `[U]` (runtime check still needed).
2. Run the repo's research routes as needed: `ctx7` CLI, `openwiki_search` (always pass `root` + explicit `workspace`), `exa-search` / `firecrawl` / `webclaw`, `agentsview session search --server ... --server-token-file ...`, `gh api`/`gh search`, and `last30days` (the `last30days:last30days` skill, not a PATH binary; agy uses the last30days-skill plugin).
3. Report every route checked and any failed/blocked route in `Research checked:`.
   For degraded last30days sources, follow `last30days-browser-fallback` and include the
   owner-profile browser tool, sites visited and outcomes.
4. Plugin load health: `mise run doctor:explain plugin-load-health` must show no unallowlisted plugin note. Claude's `egm@egm` `folder-shadowed-by-manifest` warning is the intentional, allowlisted upstream layout (google/elephant-goldfish-model#126); never edit the cached manifest to silence it.
5. Verify git working tree cleanliness (`git status --short`) before completing read-only audits.
