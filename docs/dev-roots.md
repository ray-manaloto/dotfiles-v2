# Dev root, repos root and worktree root

Three mise variables name where code lives, so no consumer hardcodes a home path (issue #852). They are declared once
in `unix/home/.config/mise/conf.d/roots.toml` and exported to every process mise starts.

| mise var | Env export | Default | Holds |
|---|---|---|---|
| `dev_root` | `DOTFILES_DEV_ROOT` | `$HOME/dev` | everything below |
| `repos_root` | `DOTFILES_REPOS_ROOT` | `<dev_root>/github` | `<owner>/<repo>` checkouts (`ray-manaloto`, `jdx`, ...) |
| `worktree_root` | `DOTFILES_WORKTREE_ROOT` | `<dev_root>/worktrees.noindex` | `<repo>/<slug>` task worktrees; Spotlight skips a `.noindex` directory |
| `scratch_root` | `DOTFILES_SCRATCH_ROOT` | `<dev_root>/tmp` | disposable per-task scratch (`<scratch_root>/<task>`); Spotlight skips it |

- **Use them:** in a mise template write `{{ vars.dev_root }}` (also `repos_root`, `worktree_root`); in a shell or script read
  the env name. `repos_root` stops at `github` because the owner directory is data (`ray-manaloto` and the read-only
  `jdx`, `risu729` mirrors share it), not a root.
- **Override:** export `DOTFILES_DEV_ROOT` before mise starts; the other three follow (an empty or blank value counts as unset; keep `trusted_config_paths` in `config.toml` naming the moved checkouts too). The `dev-roots-sane` doctor check fails when a root is not absolute or sits directly under `/`, which is also what an unset `HOME` produces. A layer may redeclare one var:
  `config.container.toml` sets `worktree_root = "/build/worktrees"`. That is one variable with a per-target value:
  a container's `HOME` is not a volume, while `/build` is the persistent `<name>-build` volume owned by `dev`. Guests also export `SHIPKIT_WORKTREE_ROOT` (the name shipkit reads) from the same var, and the `bootstrap:worktree-root` task creates `/build/worktrees` at sync (`container:sync` applies the `task` part, not `[bootstrap.directories]`); the `guest-worktree-root` doctor check proves it is exported, exists and sits on a mount. `scratch_root` keeps its default in a container: scratch is disposable, so a recreate may wipe it, and the build volume is left to builds.
  The Tart VM
  keeps the default (`$HOME/dev/worktrees.noindex` on its persistent disk). <!-- dev-root: ok -->
- **Checkout:** `DOTFILES_V2_ROOT` (existing name, set to `/workspace` by the container image) is the dotfiles-v2 checkout. The fragment
  keeps an exported value and otherwise derives it from the checkout that holds the symlinked global config dir, so a
  host export needs no second name; private repos such as pc-hub read this one (`dev-roots-sane` checks it).
- **Trust:** mise `[settings]` are not templated, so `trusted_config_paths` cannot name these vars, and a `MISE_TRUSTED_CONFIG_PATHS`
  export would replace that list, so the fragment exports no trust list. A first-level mise (launchd, cron, ssh, a git hook,
  `docker exec`) sees only the settings list (host and VM) or the `MISE_TRUSTED_CONFIG_PATHS` that the guest image ENV and
  `dotfiles-v2-env.sh` provide in its place. The worktree root is deliberately NOT in either list: the layout
  `<worktree root>/<repo>/<slug>` has no owner directory, so a blanket entry would load a third-party repo's `mise.toml`
  with no prompt. Each worktree is trusted individually (`mise trust <worktree>/mise.toml`; a worktree of a trusted main checkout also shares its trust, and shipkit's
  `worktree new` was proven to leave a loadable worktree in an untrusted root, #852). The `worktree-root-not-blanket-trusted` doctor check fails when the
  resolved `worktree_root` is in the effective list.
- **Ratchet:** the `dev-root-literals` doctor check stores no number. It counts tracked lines holding a literal dev-root
  path (a `~`, `$HOME` or `${HOME}` prefix before `/dev/` or a bare `/dev` root (not `/developer` or `/dev-x`), the owner checkout directory, a Python `Path.home()` or
  `expanduser` form of it) in the working tree and at `git merge-base HEAD origin/main`, and fails when the code/config
  count rises; prose (`*.md`) is reported only. Convert a literal and the next PR's comparison point drops with it. A line that
  must show an example carries `dev-root: ok`; generated `inventory/` snapshots (`env:inventory --write-repo`) are not counted.
  Outside CI it skips with a message on `origin/main` itself and where `origin/main` or a merge base is missing (no network). In GitHub Actions (`GITHUB_ACTIONS` set) a missing `origin/main` is fetched at depth 1 and a failed fetch fails the check; with no merge base (a shallow checkout) it compares with the first parent of the `pull_request` or `merge_group` merge ref (the main commit it was built on, fetched by sha, so a later push to main cannot move the baseline), or the `origin/main` tip when HEAD is not a merge. The CI doctor job and the local ship gates (`pr:ship-gates` runs `mise doctor project`) both enforce it.

shipkit places `worktree new` at `<worktree root>/<repo>/<slug>` because `roots.toml` exports `SHIPKIT_WORKTREE_ROOT` from `worktree_root` on every host and guest; `bootstrap:worktree-root` creates the root (mise `[bootstrap.directories]` keys are not templated), and the `worktree-outside-root` doctor check fails on a worktree created from 2026-12-13 on that lives elsewhere. Older worktrees are migrated separately; each harness keeps its current paths until its activation step.
