# PR shipping protocol (dotfiles-v2)

Status: v2, adopted 2026-11-25 after an adversarial (EGM) review of v1.
Applies to every agent-authored change in this public repository.

This page is the shipping guide hub. The procedures are organized by topic below.

## Decision

See [the shipping decision](shipping/review-and-receipts.md#decision).

## Roles

See [shipping roles](shipping/review-and-receipts.md#roles).

## Steps

See [worktree, gate, review, and receipt steps](shipping/review-and-receipts.md#steps) and [shipping, waiting, merging, and landing](shipping/pr-finish.md#pr-finish).

## Live proof

A PR that changes user-level mise config (`unix/home/.config/mise/**`), doctor checks (`mise/conf.d/doctor-*.toml` and the user-global ones), bootstrap tasks, container, VM, pc or sync tasks, or the image (`docker/ubuntu/**`) cannot be reported READY or merged until its changes ran on every environment that executes them. The path scope is the third output (`live_proof`, `live_proof_tier`) of `tasks/py/ci_changes.py`; docs-only and unrelated PRs need nothing.

1. Run `~/.local/bin/dotfiles-sanctioned pr:live-proof` on the committed head (`--base <sha>` replays another commit). It exports the head and the merge base with `git archive` into a mktemp dir under `/tmp` inside each environment (Mac host, `pc`, the VM, the dotfiles containers, every running `proj-*` guest), runs the head's changed doctor-check bodies and the check-mode bootstrap tasks there against the export's own global config, does the same for the base, prints one row per environment and removes the scratch dir (verified on a second connection). It syncs nothing, takes no project lock and never changes a guest's branch. Environments run in parallel with per-environment buffering, and the exit status is the fail-closed aggregate.
2. A change to a config file (tool pins, env, settings: `config*.toml`, non-doctor `conf.d`, `assets/`, `mise.toml`, `hk.pkl`), a doctor file that also carries tools or env, a removed check, or a script or library no check body covers also runs the whole `mise doctor project` per environment (the "full" tier). Every environment gets the whole checkout; the base is sent as a delta over the head.
3. Baseline-relative: a failure that is new on the head blocks; a failure already on the base is listed and does not. A bootstrap task runs only through the read-only mode it declares on a `# live-proof:` line (`check args=...`, `scratch-home inputs=...` with a throwaway HOME, or `none <reason>`). The declaration is read from the engine's own tree, so a PR cannot declare its task away. A changed task declared `none` is listed as "no check mode" and not run (a task new to the engine that declares `none` needs an owner acceptance naming `task:<name>`); the `bootstrap-live-proof-declared` doctor check fails when a task has no line.
4. Unavailable targets: a target in the lock-step hold file (today the Mac container; `DOTFILES_LOCKSTEP_HOLD` is ignored here) is listed as held and never blocks. An unreachable target, or output that ends before its end marker, is "not proven" and blocks READY and merge, because only environments the changed files execute on are probed.
5. The receipt lives in `<git-common-dir>/live-proof-receipt.json`, keyed by the head sha and bound to its tree and merge base. `pr:ship` runs `live_proof.py gate --at ship` before shipkit (not skippable with `--skip-local-gates`). `pr:finish` runs `gate --at merge`: it re-runs the changed-items proof on the exact merge sha, recomputes the scope from the diff, and refuses a missing, stale, partial or red receipt. A new commit, a merge of `main`, or a receipt copied from another sha invalidates it.
6. Override: nothing for agents or the lead. An owner acceptance (`tasks/py/owner_acceptance.py`, the one record format shared with the `pr:finish` review-findings override) is a PR comment containing `OWNER-ACCEPT live-proof <full head sha> targets=<env>[,<env>]` from a human (not a bot) account with admin permission on the repository; the gate reads it with the GitHub API and accepts exactly the named not-proven targets for exactly that head. A new failure is never accepted, by any comment. Enforcement is GitHub's own: who may comment as an admin is the repo's permission model, and an agent holding the owner's token could post one, so this is as strong as that token, not stronger. With no PR yet there is nothing to read, so an unreachable target blocks the first `pr:ship`.

The post-merge lock-step sync stays as the backstop.

## Lock-step sync

See the [lock-step sync procedure](shipping/lockstep-sync.md#lock-step-sync).

## Re-shipping a finished head

See [pr:reship](shipping/reship.md#re-shipping-a-finished-head).

## Stacked pull requests

See the [stacked pull request procedure](shipping/stacked-prs.md#stacked-pull-requests).

## Shared gate slots

See [shared gate slots](shipping/gate-slots.md#shared-gate-slots).

### Measured on the Mac host (2026-12-01)

See [measurements](shipping/gate-slots.md#measured-on-the-mac-host-2026-12-01).

## Enforcement

See [shipping enforcement](shipping/review-and-receipts.md#enforcement).

## Preconditions kept by guards

See [preconditions kept by guards](shipping/review-and-receipts.md#preconditions-kept-by-guards).

## Known limits

See [shipping limits](shipping/pr-finish.md#known-limits) and [lock-step sync limits](shipping/lockstep-sync.md#known-limits-follow-up).
