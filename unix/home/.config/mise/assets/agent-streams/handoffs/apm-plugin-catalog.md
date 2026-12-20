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
- Source review: "it must do a full and thorough review of apm and its actual source code / no guessing / it should
  be able to fully understand how it works since it has access to the source code".
- If apm writes Claude settings directly and takes over `~/.agents/skills`: "apm owns them; amend both rules
  (Recommended)". This amends "plugins only through the `claude plugin` CLI" and mise `[skills]` ownership of
  `~/.agents/skills`. Record the amendment as a new row in `docs/decisions/decisions-log.md`.
- Pinning: "Pin in apm.yml, lock per machine (Recommended)". Each machine keeps its own lock. A doctor check compares
  each machine's resolved commits. Where the pins live is set by the catalog ruling below.
- Catalog: "skills repo, one semver tag (Recommended)". `ray-manaloto/skills` holds the full `apm.yml` with exact
  commits and gets a semver release on each green CI run. dotfiles-v2's `~/.apm/apm.yml` pins only
  `ray-manaloto/skills#vX.Y.Z`. The hourly mise upgrade PR moves that tag.
- MCP: "apm owns MCP entries (Recommended)". MCP declarations move out of the rendered Codex, OpenCode and agy
  templates into the apm catalog. Additions still need an `mcp-policy.json` entry, checked by a doctor row.
- Cutover: "Switch, then delete after a green sync (Recommended)". apm becomes the installer.
  `bootstrap:reviewer-plugins` and mise `[skills]` stay disabled but present until one green lock-step sync on every
  environment. A follow-up PR then deletes them.
- Scope: "Every machine via sync (Recommended)". The work is developed and proven inside the pc container. After
  merge, the lock-step sync runs the apm bootstrap step on the Mac host, pc, the VM and every container.
- Child pins: "Small script on apm outdated JSON (Recommended)". The skills repo's hourly CI reads
  `apm outdated --format json`. Version-tracked plugins move to the newest release tag; latest-commit plugins move to
  the branch tip. It opens a PR, which auto-merges when no hook files changed. Never run `apm update` on commit pins.
- Semver: "Copy hk-config's semantic-release (Recommended)". Pin bumps are `fix:` (patch), a new plugin is `feat:`
  (minor), a removal is a breaking change (major).
- Rollout: "Containers, then pc and VM, then Mac host (Recommended)". On the first sync after merge, the Mac host is
  held (`sync:hold`) while the others run apm and the lead checks each harness listing against the end-state table.
  Then the hold lifts and the Mac runs it, with the lead doing the live proof.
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
   agy and OpenCode assets under `unix/home/.config/mise/assets/`, including the MCP servers rendered into the Codex,
   OpenCode and agy templates. The research reports are in the lead's scratch area; the lead will pass the paths on
   request.

2. **Offline sources.** Queue apm's repo and docs (latest release and main) to the knowledge-base lead, so
   OpenWiki, qmd and graphify can map them. Use the global hybrid protocol, and never edit knowledge-base-v2
   yourself. Read source and binary symbols where the docs are silent.

   2b. **Read apm's source before any probe.** Clone apm at the latest release tag inside the container. Read the
   install, lock, marketplace, target-adapter, hook-routing and update code paths. Every probe conclusion in step 4
   cites `file:line` in apm's source; no guessing.

3. **Prior art.** Find projects that already use apm and start from them: mizchi/chezmoi-dotfiles `dot_apm/apm.yml`,
   microsoft/apm-sample-package, jdx/mise `registry/apm.toml`, jdx/mise#16892, and the mise "packslip resources:
   skills" docs. Search GitHub code for `apm.yml` with `-g` or user-scope use.

4. **Re-probe apm on the latest release.** Run it in a throwaway pc container, never on a live machine. The apm
   1.0.0 probe found the problems below; record which ones still hold, each with the `file:line` from step 2b that
   explains it:
   - (a) the user lockfile records absolute paths;
   - (b) it conflicts with skills that mise already manages;
   - (c) pwf hooks are refused except on Claude;
   - (d) no native Codex or agy plugin is produced;
   - (e) Claude plugins written to settings.json don't show in `claude plugin list`;
   - (f) `apm update` moved a commit pin backwards. Commit pins must never go through `apm update`;
   - (g) `apm approve` is interactive.
   Check the open apm issues: 1.1.0 milestone #5955, #7148, #5952/#6743, #3428; Backlog #3094/#3920.

5. **Implement.**
   - Catalog: the full `apm.yml` (plugins, skills and MCP servers, exact commits) lives in `ray-manaloto/skills`,
     released as a semver tag on each green CI run. Make those changes through that repo's own lead or PR flow; never
     commit to it from dotfiles-v2. Write the skills-repo change as a handoff file and send it to the dotfiles-v2
     lead with your report flow; the lead routes it to the skills repo. Order: the skills PR merges and releases its
     first tag before this PR goes READY, and this PR pins that real tag. Until then, prove the install inside the pc
     container against a commit pin of the skills PR branch.
   - Skills repo releases: copy hk-config's semantic-release setup (via mise). A pin bump is `fix:` (patch), a new
     plugin is `feat:` (minor), a removal is a breaking change (major).
   - Skills repo child pins: a small hourly CI script reads `apm outdated --format json`, moves version-tracked
     plugins to the newest release tag and latest-commit plugins to the branch tip, and opens a PR that auto-merges
     when no hook files changed. It never runs `apm update` on commit pins.
   - Add `~/.apm/apm.yml` as a dotfiles asset that pins only `ray-manaloto/skills#vX.Y.Z`.
   - Add a mise bootstrap lifecycle step that runs `apm install -g` non-interactively.
   - Move MCP declarations out of the rendered Codex, OpenCode and agy templates into the apm catalog. Add a doctor
     row that fails when a catalog MCP server has no `mcp-policy.json` entry.
   - Use native-CLI installs only where step 4 shows apm falls short.
   - Remove undeclared agy plugins.
   - Copy plugin data at cutover.
   - Cutover: make apm the installer, and disable `bootstrap:reviewer-plugins` and mise `[skills]` without deleting
     them. Deleting them is a follow-up PR after one green lock-step sync on every environment; the lead runs that
     sync and queues the delete PR, so do not delete them in this PR.
   - Hourly bumps of the skills tag go through the mise upgrade-PR workflow (#1062).
   - The bootstrap step runs on every machine (Mac host, pc, VM, every container) through the lock-step sync; build
     and prove it only inside the pc container.
   - Glossary: propose `GLOSSARY.md` entries for "plugin catalog" (the pinned set of plugins, skills and MCP servers
     released as one skills-repo version) and "native-CLI fallback" (a plugin installed with a harness's own plugin
     command because apm can't produce a working plugin for that harness).

6. **Checks (no unit tests).**
   - Add a doctor check and an hk step that run `apm doctor` and `apm audit --ci`. `apm doctor` has no JSON output,
     so use its exit code.
   - Compare each harness's own listing with the end-state table: `claude plugin list --json`,
     `codex plugin list`, agy's plugin list, and the OpenCode config.
   - Compare resolved commits across machines.
   - The `mcp-policy.json` doctor row from step 5.
   - Run these checks in `mise doctor project`, the hk pre-commit hook and the hk pre-push hook.

7. **Trust.** After the Codex hooks change, run `mise run codex:hook-trust --repair` and confirm the
   `codex-hook-trust` doctor check passes.

8. **Reviews before READY.**
   - The Claude `/code-review` with the repo's REVIEW.md. If the REVIEW.md or `/eval-builder` work is unfinished,
     finish it first.
   - Codex's native code review at model astra, effort `persistent`.
   - The usual Stage 1 and Stage 2 from `task-agent-brief`.

9. **Ship.** Ship to READY with `pr:ship` and stop. The lead merges. In the READY report, give the lead the rollout
   plan below with the exact listing commands and the end-state table to check against.

## After merge (the lead's rollout)

On the first lock-step sync after merge, the lead holds the Mac host with `sync:hold`, lets the containers, pc and the
VM run the apm step, and checks each harness listing against the end-state table. Then the lead lifts the hold, the
Mac host runs it, and the lead does the Mac live proof.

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
