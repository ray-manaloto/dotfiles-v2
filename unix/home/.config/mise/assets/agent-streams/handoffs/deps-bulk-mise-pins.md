# Handoff: extend deps:bulk to cover the mise pins in #575 (new stream, not started)

unblocks: none

Owner (verbatim, via shepherd session): "Widen the bulk batch to cover it" — #575 is the Renovate PR bumping mise to 2026.12.4 across ~12 files (workflows, Dockerfiles, tasks/*/up). Keep #575 OPEN until this lands; close it after the bulk batch that covers it merges.

## Order

Serialise AFTER handoffs/deps-bulk-publish-error.md merges (same files: tasks/py/deps_bulk*.py). The shepherd schedules it.

## Steps

1. `mise run worktree:new deps-bulk-mise-pins` (after the rollback fix is on main); load task-agent-brief + verification-altitude.
2. Read #575's diff (`gh pr diff 575`) to list every mise pin location (version + digest in Dockerfile FROM, workflow `mise_version`/install steps, unix/home/.config/mise/assets/mise-install.sh, mise.toml). The `mise-version-parity` doctor check (AGENTS.md) keeps them aligned — reuse it as the source of truth for the location list.
3. Teach deps:bulk to plan and apply the mise self-version bump across all those locations atomically (version + multi-arch digest from ghcr.io/jdx/mise), with the parity check as the post-apply gate. Red-first tests.
4. Run `mise run deps:bulk --apply` (no --ship) on the worktree; show the plan covers #575's 12 files and the parity check is green.
5. Hold before gates until the shepherd releases a slot; then Stage 1/2, pr:ship; report PR + sha to the shepherd (`dotfiles-v2-4f`).

## Suggested skills

task-agent-brief, verification-altitude, toolchain-update-review, mise-bootstrap-ops
