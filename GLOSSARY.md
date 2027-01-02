# dotfiles-v2

The vocabulary for keeping every machine, container and VM that runs agents in step with `main`, and for deciding when each one is ready for C++26 work.

## Language

**Target**:
Anything that receives merged changes and is judged for readiness. The target names are `mac` (the Mac host), `pc` (the remote Linux host), `vm` (the Tart macOS VM), `ctr-pc` and `ctr-mac` (the dotfiles-v2 containers on `pc` and on the Mac), and one `proj-<repo>` per project guest.
_Avoid_: Environment, node

**Guest**:
A container or VM that exists to give agents a reproducible environment, as opposed to a bare host.
_Avoid_: Sandbox, box

**Proj target**:
A guest that runs the agents of one project repository other than dotfiles-v2, named `proj-<repo>`.
_Avoid_: Project container, project box

**C++-ready target**:
A target that passes its C++26 readiness checks and project health checks, where an agent can ship its own pull request through the sanctioned task and other agents can message it. A non-C++ project target is exempt from the C++26 checks. For mac, vm and ctr-pc, which have no project, the check is `cpp:smoke` (D119); the full D45 sequence for them is follow-up L2-4. The pc host is a runtime host and reads `n/a: runtime host` (D120).
_Avoid_: Green target, done target

**Ready table**:
The single scoreboard showing, for each target, whether it is C++-ready, produced from real probes and never kept by hand.
_Avoid_: Status list, checklist

**Dev root**:
The one directory that holds all code on a target, mise var `dev_root` and env `DOTFILES_DEV_ROOT` (default `<HOME>/dev`); the repos root and worktree root derive from it (`docs/dev-roots.md`).
_Avoid_: Workspace root, code dir

**Repos root**:
`<dev root>/github`, mise var `repos_root` and env `DOTFILES_REPOS_ROOT`; it holds the `<owner>/<repo>` main checkouts.
_Avoid_: Checkout root

**Worktree root**:
`<dev root>/worktrees.noindex` by default, mise var `worktree_root` and env `DOTFILES_WORKTREE_ROOT`; task worktrees live at `<worktree root>/<repo>/<slug>`. A project guest redeclares it on its persistent build volume.
_Avoid_: Sibling directory, worktree dir

**Scratch root**:
`<dev root>/tmp`, mise var `scratch_root` and env `DOTFILES_SCRATCH_ROOT`; disposable per-task working files that are never committed.
_Avoid_: Temp dir, sandbox dir

**Clean-up limit**:
How long an unused item is kept before automatic clean-up moves or removes it. Each limit is set once for all projects.

## Shipping and sync

**Sanctioned task**:
A task that publishes refs, dispatches workflows or posts comments without an owner prompt, because it runs from a pinned copy that a caller's worktree cannot change.
_Avoid_: Allowed command, trusted task

**Lock-step sync**:
The automatic rollout of every merged change on `main` to every target, verified on each, with no manual step.
_Avoid_: Deploy, mirror

**Rollout verdict**:
Whether a lock-step sync actually delivered the merged change to a target: the target runs the synced commit with its declared dotfiles and locked tools in place. A failed rollout verdict blocks further merges until it is fixed or deliberately overridden.
_Avoid_: Sync status, deploy result

**Health verdict**:
Whether a target's own checks passed after a lock-step sync, judged separately from the rollout. It is shown wherever sync results are read but never blocks a merge, because a busy target can fail a check for reasons the merged change did not cause.
_Avoid_: Doctor status, target status

**Held target**:
A target the lock-step sync skips on purpose while the rest proceeds, until the hold is cleared. Holding `pc` also holds the guests on it.
_Avoid_: Paused target, frozen target

## Process

**Stop rule**:
The limit on review rounds per pull request, after which only the most severe findings get commits; bot and AI reviews are advisory and a depleted service never blocks.
_Avoid_: Review limit, round cap
