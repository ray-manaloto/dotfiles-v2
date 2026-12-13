# Dev root, repos root and worktree root

Three mise variables name where code lives, so no consumer hardcodes a home path (issue #852). They are declared once
in `unix/home/.config/mise/conf.d/roots.toml` and exported to every process mise starts.

| mise var | Env export | Default | Holds |
|---|---|---|---|
| `dev_root` | `DOTFILES_DEV_ROOT` | `$HOME/dev` | everything below |
| `repos_root` | `DOTFILES_REPOS_ROOT` | `<dev_root>/github` | `<owner>/<repo>` checkouts (`ray-manaloto`, `jdx`, ...) |
| `worktree_root` | `DOTFILES_WORKTREE_ROOT` | `<dev_root>/worktrees.noindex` | `<repo>/<slug>` task worktrees; Spotlight skips a `.noindex` directory |

- **Use them:** in a mise template write `{{ vars.dev_root }}` (also `repos_root`, `worktree_root`); in a shell or script read
  the env name. `repos_root` stops at `github` because the owner directory is data (`ray-manaloto` and the read-only
  `jdx`, `risu729` mirrors share it), not a root.
- **Override:** export `DOTFILES_DEV_ROOT` before mise starts; the other two follow. A layer may redeclare one var:
  `config.container.toml` sets `worktree_root = "/build/worktrees"`. That is one variable with a per-target value:
  a container's `HOME` is not a volume, while `/build` is the persistent `<name>-build` volume owned by `dev`. The Tart VM
  keeps the default (`$HOME/dev/worktrees.noindex` on its persistent disk). <!-- dev-root: ok -->
- **Trust:** mise `[settings]` are not templated, so `trusted_config_paths` cannot name these vars. mise unions the
  `MISE_TRUSTED_CONFIG_PATHS` environment variable with that list, so `roots.toml` exports it with `worktree_root`
  appended (an existing value is kept). It reaches every mise started from an activated shell or a mise task.
- **Ratchet:** the `dev-root-literals` doctor check fails when more tracked lines hold a literal dev-root path than
  `mise/dev-root-literals.baseline` records. Convert a literal, then lower the baseline. Prose that must show an example
  carries `dev-root: ok` on its line. Generated `inventory/` snapshots are not counted.

This change only declares the roots; worktree creation (shipkit) and each harness keep their current paths until the activation step.
