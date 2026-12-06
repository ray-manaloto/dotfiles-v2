# dotfiles-v2

The vocabulary for keeping every machine, container and VM that runs agents in step with `main`, and for deciding when each one is ready for C++26 work.

## Language

**Target**:
A machine, container or VM that receives merged changes and is judged for readiness: `mac`, `pc`, `vm`, `ctr-pc`, `ctr-mac` or a project guest.
_Avoid_: Environment, node, host (when you mean any of these)

**Guest**:
A container or VM that exists to give agents a reproducible environment, as opposed to a bare host.
_Avoid_: Sandbox, box

**Proj target**:
The guest `proj-<repo>` that runs the agents of one project repository other than dotfiles-v2.
_Avoid_: Project container, project box

**C++-ready target**:
A target where the D45 C++26 readiness checks pass, `mise doctor project` and `claude-permission-drift` are green, an agent there ships its own pull request through the sanctioned task, and other agents can message it. A non-C++ project target is exempt from the C++26 checks.
_Avoid_: Green target, done target

**Ready table**:
The single scoreboard that shows each target's four C++-ready conditions, produced from real probes and never kept by hand.
_Avoid_: Status list, checklist

## Shipping and sync

**Sanctioned task**:
A task that publishes refs, dispatches workflows or posts comments without an owner prompt, run only from the pinned launcher so a caller's worktree cannot change what it does.
_Avoid_: Allowed command, trusted task

**Lock-step sync**:
The automatic rollout of every merged change on `main` to every target, verified on each, with no manual step.
_Avoid_: Deploy, mirror

**Held target**:
A target the lock-step sync skips on purpose while the rest proceeds, until the hold is cleared.
_Avoid_: Paused target, frozen target

## Process

**Stop rule**:
The cap of two review rounds per pull request, after which only critical and high findings get commits; bot and AI reviews are advisory and a depleted service never blocks.
_Avoid_: Review limit, round cap
