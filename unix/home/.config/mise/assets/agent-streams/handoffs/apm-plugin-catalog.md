# Handoff: apm as the one plugin, skill and MCP installer (stream `apm-plugin-catalog`)

Written 2026-12-19 by the dotfiles-v2 Claude lead. Every claim was true then and may have moved on, so check live
state (apm release, open PRs, issues) before acting on it.

## Goal

Make microsoft/apm install every marketplace plugin, skill and MCP server for Claude, Codex, Antigravity (agy) and
OpenCode, and run it from a `mise bootstrap` lifecycle step. Add zero unit tests: prove it with live checks
(doctor checks, hk steps, hk pre-commit and pre-push hooks) and red/green runs.

## Owner rulings (verbatim, 2026-12-19)

- "apm should be able to implement everything we need / it should be able to do all of this as a mise bootstrap
  lifecycle event w zero unit tests"
- Isolation: "agy should do all its work on a pc container so all its changes are isolated".
- If apm writes Claude settings directly and takes over `~/.agents/skills`: "apm owns them; amend both rules
  (Recommended)". This amends "plugins only through the `claude plugin` CLI" and mise `[skills]` ownership of
  `~/.agents/skills`. Record the amendment as a new row in `docs/decisions/decisions-log.md`.
- Pinning: "Pin in apm.yml, lock per machine (Recommended)". dotfiles-v2 owns `~/.apm/apm.yml` with exact tags or
  commits. Each machine keeps its own lock. A doctor check compares each machine's resolved commits.
- Where apm can't produce a real plugin for a harness: "Native CLI where apm falls short". Use `codex plugin` or
  agy's native plugin install for those plugins, and apm for everything else.
- Earlier rulings that still apply:
  - D33 amended: "Amend: pin all, hourly upgrade PRs (Recommended)".
  - Version-tracked plugins (for example pwf) and latest-commit plugins (for example egm): "we have to support both".
  - Minimum release age: "No wait (Recommended)".
  - Fleet agents only: "Only our fleet-agents (Recommended)".
  - Partial plugins: "Leave them out there (Recommended)".
  - Undeclared agy plugins: "Remove them (Recommended)".
  - Hook bumps: "Lead's review is enough".
  - Plugin data: "Copy once at cutover (Recommended)".
  - Host skills: "Adopt wanted ones, remove rest (Recommended)".
- Every plugin or skill must be checked for availability on each harness. If one can't be installed on a harness,
  bring it to the owner with the reason.

## Steps

1. **End state first.** Write a table: every plugin, skill and MCP server (rows) by Claude, Codex, agy and OpenCode
   (columns). Each cell gives the expected result (native plugin, apm split form, native-CLI plugin, or not
   available plus the reason). Today's declared sets are in `unix/home/.config/mise/assets/claude/` and in the Codex,
   agy and OpenCode assets under `unix/home/.config/mise/assets/`. The research reports are in the lead's scratch
   area; the lead will pass the paths on request.
2. **Offline sources.** Queue apm's repo and docs (latest release and main) to the knowledge-base lead, so
   OpenWiki, qmd and graphify can map them. Use the global hybrid protocol, and never edit knowledge-base-v2
   yourself. Read source and binary symbols where the docs are silent.
3. **Prior art.** Find projects that already use apm and start from them: mizchi/chezmoi-dotfiles `dot_apm/apm.yml`,
   microsoft/apm-sample-package, jdx/mise `registry/apm.toml`, jdx/mise#16892, and the mise "packslip resources:
   skills" docs. Search GitHub code for `apm.yml` with `-g` or user-scope use.
4. **Re-probe apm on the latest release.** Run it in a throwaway pc container, never on a live machine. The apm
   1.0.0 probe found the problems below; record which ones still hold:
   - (a) the user lockfile records absolute paths;
   - (b) it conflicts with skills that mise already manages;
   - (c) pwf hooks are refused except on Claude;
   - (d) no native Codex or agy plugin is produced;
   - (e) Claude plugins written to settings.json don't show in `claude plugin list`;
   - (f) `apm update` moved a commit pin backwards. Commit pins must never go through `apm update`;
   - (g) `apm approve` is interactive.
   Check the open apm issues: 1.1.0 milestone #5955, #7148, #5952/#6743, #3428; Backlog #3094/#3920.
5. **Implement.**
   - Add `~/.apm/apm.yml` as a dotfiles asset.
   - Add a mise bootstrap lifecycle step that runs `apm install -g` non-interactively.
   - Use native-CLI installs only where step 4 shows apm falls short.
   - Remove undeclared agy plugins.
   - Copy plugin data at cutover.
   - Hourly pin bumps go through the mise upgrade-PR workflow (#1062).
6. **Checks (no unit tests).**
   - Add a doctor check and an hk step that run `apm doctor` and `apm audit --ci`. `apm doctor` has no JSON output,
     so use its exit code.
   - Compare each harness's own listing with the end-state table: `claude plugin list --json`,
     `codex plugin list`, agy's plugin list, and the OpenCode config.
   - Compare resolved commits across machines.
   - Run these checks in `mise doctor project`, the hk pre-commit hook and the hk pre-push hook.
7. **Trust.** After the Codex hooks change, run `mise run codex:hook-trust --repair` and confirm the
   `codex-hook-trust` doctor check passes.
8. **Reviews before READY.**
   - The Claude `/code-review` with the repo's REVIEW.md. If the REVIEW.md or `/eval-builder` work is unfinished,
     finish it first.
   - Codex's native code review at model astra, effort `persistent`.
   - The usual Stage 1 and Stage 2 from `task-agent-brief`.
9. **Ship.** Ship to READY with `pr:ship` and stop. The lead merges.

## Rules

Run all work inside the pc `dotfiles-v2` container (the guest checkout, with a `worktree:new` worktree created inside
the guest). Never edit, probe or install on the Mac host. Live proofs that need Mac host state are handed to the lead.
The Mac worktree the launcher opened is only the launch anchor: make no edits there, ship from the guest worktree with
`pr:ship`, and name both worktrees in your report so the lead can land them.

Follow `task-agent-brief`. Work only in that guest worktree. Never push except through `pr:ship`. The repository is
public: commit no secrets, private hostnames or home paths. Ask the owner only what research can't settle, using
the harness question tool.

## Suggested skills

task-agent-brief, research-sweep, last30days:last30days (fall back to the browser if credits run out), find-docs,
mise, hk-configure, hk-debug, verification-altitude, agentsview-finding-history, herdr-core.
