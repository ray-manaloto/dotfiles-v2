# Folder trust for mise and AI harnesses

The goal (decision D37) is to trust once per project, on the main checkout, and have every git
worktree and every environment inherit it with no per-worktree prompt. mise's `trusted_config_paths`
in `unix/home/.config/mise/config.toml` is the single list of trusted roots.

| Tool | Where it records trust | Covers new worktrees? |
|---|---|---|
| mise | `trusted_config_paths` (prefix match), plus mise's own trust store | Yes, two ways. A prefix root covers every worktree under it. Independently, mise (checked live on 2026.12.0) shares a trusted main-checkout config with its linked worktrees (mise PR 14902; the worktree must be registered at its current path, so run `git worktree repair` after moving one; a symlinked main checkout shares nothing). `mise trust --worktrees` (PR 16155) also covers worktrees created later. Keep `paranoid` unset: it disables sharing and refuses `--worktrees`, approves each file by content, and since mise 2026.11.15 refuses any config reached through the `~/.config/mise` link |
| Claude Code | `~/.claude.json` (or `$CLAUDE_CONFIG_DIR/.claude.json`) `projects.<repo>.hasTrustDialogAccepted` | Yes: trust is keyed on the git root, and a worktree uses its main checkout's root. Trusting only a parent folder does not cover project allow rules, and nested repos do not inherit, so `host:trust` writes one entry per owner repo (Claude Code permissions docs, "Project allow rules and workspace trust", read 2026-12-02; pre-trust is the documented `hasTrustDialogAccepted` setting). This replaces the earlier parent-folder claim, which the docs do not support |
| Codex | `~/.codex/config.toml` `[projects."<repo>"] trust_level` | Yes: a worktree inherits its main repo's trust (checked live 2026-11-28) |
| Codex project hooks | `~/.codex/config.toml` `[hooks.state."<main checkout>/.codex/hooks.json:<event>:<i>:<j>"]` | Yes: in a worktree Codex loads the main checkout's `.codex/hooks.json` under the main checkout's keys, so its trust applies (codex 0.172.0, checked live 2026-11-29). A worktree's own edits to that file take effect only after they merge |
| agy (Antigravity CLI) | `~/.gemini/antigravity-cli/settings.json` `trustedWorkspaces`, exact folders only | No: even a subfolder of a trusted folder prompts (checked live 2026-11-28) |
| OpenCode, zcode | No trust prompt | Not applicable |

## `mise run host:trust`

The task fills in what the native cascades do not cover: agy's exact-folder list, plus the Codex and Claude Code
per-repo entries that a fresh environment does not have yet.

It finds:

- **Roots:** the trusted roots that exist on this host.
- **Repos:** the owner's repos that sit directly in those roots. A repo counts when its origin is
  a `ray-manaloto` or `sortakool` repo.
- **Worktrees:** every git worktree of those repos, wherever it lives, that is not on an
  `agent/*` branch (outside the roots, a detached worktree is skipped too).
- **Scratch folders (agy only):** `/build`, when that folder exists, and each folder directly in it (shared exchange
  folders such as `/build/apm-catalog`), because agy trusts exact folders only.

What it writes:

- **agy:** it adds all of those folders to `trustedWorkspaces`, and drops entries whose folder no
  longer exists. All other agy settings stay as they are.
- **Codex:** it adds `[projects."<repo>"]` entries for repos that are missing one.
- **Claude Code:** it sets `projects."<repo>".hasTrustDialogAccepted` for owner repos that lack it (main
  checkouts only; worktrees resolve to them). Existing fields are kept, and the write is atomic with mode 0600.

Safety scope:

- Third-party clones under a root are skipped. The worktree root (`DOTFILES_WORKTREE_ROOT`) is deliberately not a root (#852), so a worktree there is trusted per worktree through its owner repo.
- A linked worktree is trusted wherever it lives when git ties it to an owner repo under a root. `agent/*` fleet worktrees and worktrees of repos outside the roots are never trusted.
- It does not touch Codex hook trust. That stays in Codex's `/hooks` screen, which the
  `codex-hook-trust` gate enforces.

When it runs:

- `worktree:new` runs it, so a new worktree is trusted before an agent opens it.
- `worktree:rm`, which `pr:land` also calls, runs it, so a removed worktree loses its trust entry.
- `container:up`, `container:sync`, `vm:up`, `vm:sync`, `pc:sync` run it in the guest after bootstrap (the guest roots come from `MISE_TRUSTED_CONFIG_PATHS`; a Claude Code state file that does not parse is skipped with a warning, never overwritten), so a fresh
  container, VM or pc checkout is trusted without a manual `host:trust`.
- `mise run host:trust --check` (the `harness-trust` doctor check) changes nothing and exits 1
  when anything is missing. On CI and in repo scope (`DOTFILES_DOCTOR_SCOPE=repo`, as in `pr:ship`)
  it prints a skip line instead, so a new folder never blocks an unrelated ship.

agy has no pre-trust flag (only `--dangerously-skip-permissions`, which we never use) and no parent-folder trust, so
its list is the one place a worktree needs an entry. Worktrees made by `worktree:new` get it automatically; one made
by hand anywhere (on a branch) gets it on the next `host:trust`. Non-git scratch folders are deliberately not trusted.

An agy session that was already running when its folder was added keeps its old list until it
restarts. Answer that session's prompt once; new sessions do not ask.

## Sandboxed Codex reviews of container work

From the task worktree, run `codex --profile review review --base origin/main`.
On a guest still running the earlier pinned debugger seccomp profile, the first
sandboxed command can fail because bubblewrap cannot create its namespace. Use
the host worktree for that review until `container:up` recreates the guest with
the D46 flags (seccomp unconfined), which lift that limit.

To check the review sandbox without starting a model session, run
`codex sandbox --profile review -- /usr/bin/true`. A zero exit status confirms
that the sandbox can launch a command.

## Third-party code under a trusted root

mise and Claude trust everything under `~/dev/github/ray-manaloto`. That includes two
third-party clones, `agent-framework-research` (microsoft) and `google-docs-mcp` (a-bonus).
Keep third-party clones at `~/dev/github/<owner>/<repo>` so they stay outside the trusted root.

`host:trust --check` counts a Claude Code state file that has never been created as missing, so a host where
Claude Code has not run yet reports exit 1 until `host:trust` applies.
