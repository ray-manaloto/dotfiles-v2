# Folder trust for mise and AI harnesses

The goal is to trust once and have every worktree inherit it. mise's `trusted_config_paths` in
`unix/home/.config/mise/config.toml` is the single list of trusted roots.

| Tool | Where it records trust | Covers new worktrees? |
|---|---|---|
| mise | `trusted_config_paths`, matched by path prefix | Yes, if the worktree is under a root. Keep `paranoid` unset: it approves each file by content, and since mise 2026.11.15 it refuses any config reached through the `~/.config/mise` link |
| Claude Code | `~/.claude.json` `projects.<path>.hasTrustDialogAccepted`, checked up the parent folders | Yes: `~/dev/github/ray-manaloto` itself is trusted |
| Codex | `~/.codex/config.toml` `[projects."<repo>"] trust_level` | Yes: a worktree inherits its main repo's trust (checked live 2026-11-28) |
| Codex project hooks | `~/.codex/config.toml` `[hooks.state."<main checkout>/.codex/hooks.json:<event>:<i>:<j>"]` | Yes: in a worktree Codex loads the main checkout's `.codex/hooks.json` under the main checkout's keys, so its trust applies (codex 0.172.0, checked live 2026-11-29). A worktree's own edits to that file take effect only after they merge |
| agy (Antigravity CLI) | `~/.gemini/antigravity-cli/settings.json` `trustedWorkspaces`, exact folders only | No: even a subfolder of a trusted folder prompts (checked live 2026-11-28) |
| OpenCode, zcode | No trust prompt | Not applicable |

## `mise run host:trust`

The task fills in the gaps that agy's exact-folder list and Codex's per-repo entries leave.

It finds:

- **Roots:** the trusted roots that exist on this host.
- **Repos:** the owner's repos that sit directly in those roots. A repo counts when its origin is
  a `ray-manaloto` or `sortakool` repo.
- **Worktrees:** every git worktree of those repos that lies under a root and is not on an
  `agent/*` branch.

What it writes:

- **agy:** it adds all of those folders to `trustedWorkspaces`, and drops entries whose folder no
  longer exists. All other agy settings stay as they are.
- **Codex:** it adds `[projects."<repo>"]` entries for repos that are missing one.

Safety scope:

- Third-party clones under a root are skipped.
- Worktrees outside the roots (for example `/private/tmp` fleet worktrees) are never trusted.
- It does not touch Codex hook trust. That stays in Codex's `/hooks` screen, which the
  `codex-hook-trust` gate enforces.

When it runs:

- `worktree:new` runs it, so a new worktree is trusted before an agent opens it.
- `worktree:rm`, which `pr:land` also calls, runs it, so a removed worktree loses its trust entry.
- `mise run host:trust --check` (the `harness-trust` doctor check) changes nothing and exits 1
  when anything is missing. On CI and in repo scope (`DOTFILES_DOCTOR_SCOPE=repo`, as in `pr:ship`)
  it prints a skip line instead, so a new folder never blocks an unrelated ship.

An agy session that was already running when its folder was added keeps its old list until it
restarts. Answer that session's prompt once; new sessions do not ask.

## Sandboxed Codex reviews of container work

Run `codex --profile review review --base origin/main` from the task worktree on
the host. The pc and Mac Linux development containers use a filtered Docker
seccomp profile. It allows the operations LLDB and perf need, but blocks the
namespace creation that Codex's read-only Linux sandbox needs. Inside either
guest, Codex can start and then report a bubblewrap permission error on its
first sandboxed command.

To check the host review sandbox without starting a model session, run
`codex sandbox --profile review -- /usr/bin/true`. A zero exit status confirms
that the sandbox can launch a command.

## Third-party code under a trusted root

mise and Claude trust everything under `~/dev/github/ray-manaloto`. That includes two
third-party clones, `agent-framework-research` (microsoft) and `google-docs-mcp` (a-bonus).
Keep third-party clones at `~/dev/github/<owner>/<repo>` so they stay outside the trusted root.
