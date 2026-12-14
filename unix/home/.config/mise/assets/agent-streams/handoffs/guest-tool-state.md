# Handoff: guest-tool-state (C++-ready (a) and (b) for proj-cpp-core and proj-shipkit)

`<scratch>` below means the shepherd scratch directory `~/dev/tmp` on the Mac host.

## Current state

- Worktree: <worktree dotfiles-v2-guest-tool-state>
- Branch: wt/guest-tool-state, PLAN_ID 2026-12-06-guest-tool-state
- Head: a533e244 (feature commit 70159317 plus a merge of origin/main). Tree clean. Not pushed: no remote branch, no PR.
- PR title (planned): fix(guest): pinact gets the GitHub lease; cert B2 counts project worktree pins
- PR body: <scratch>/guest-tool-state/prbody.md
- Stage 1 report: <worktree dotfiles-v2-guest-tool-state>/.planning/2026-12-06-guest-tool-state/reviews/stage1.md
- Receipts recorded at a533e244: Stage 1 (round 1, zero critical/high/medium; F1 rejected, F2-F5 deferred) and Stage 2. Local `pr:ship-gates` passed on a533e244 (log: <scratch>/guest-tool-state/gates2.log).
- A `pr:ship` was queued on gate:slot and then stopped on the lead's hold, before any push. Nothing is running.
- Probe scripts and logs live in <scratch>/guest-tool-state/ (probe*.sh, cert1.log, refresh-cpp1.log).

## What the change does

- Adds unix/home/.config/agent-secrets/bin/pinact: asks the sibling gh wrapper for the lease (`gh auth token`), sets GITHUB_TOKEN in the real pinact's environment only, refuses an unauthenticated run.
- config.container.toml and config.vm.toml: `[wrappers.pinact]` and a `shims.exclude` entry. config.toml `[dotfiles]` links the wrapper.
- tasks/py/doctor_checks.py `_check_guest_lease_wrappers`, called from config-hygiene: every agent-secrets/bin wrapper except claude needs the link, the wrapper and the shim exclusion in both guest layers.
- docker/ubuntu/cpp-cert/ubuntu-probes.sh B2: a shim also counts as active when a linked git worktree of /project pins the tool (compiler drivers still never qualify).
- Tests: tests/test_guest_pinact_wrapper.py, and a new case in tests/test_cpp_guest_accept.py. Doc: docs/secrets.md.

## Verified

- proj-cpp-core (a): `mise run ready:table --refresh proj-cpp-core`, run from this worktree so the cert uses its probes, stored receipt READY 5 of 5 steps (cert, reflection, project-hk, project-doctor, ready). The guest's `mise doctor project` passes (99 passed, 0 failed).
- The earlier cpp-core reds (reflection, osv-scanner, doctor) were a race: a ~12 minute mise reinstall of clang-p2996 and bumped tools (18:14 to 18:27 UTC) overlapped the lead's refresh and two lockstep syncs. What started that install is unproven. No guard was designed for it.
- B2 root cause: cpplint and gersemi shims are kept by the live agent's linked worktrees of /project under ~/wt (linux-triplets and reopen-build-lane pin them). `mise prune` cannot remove them. Those worktrees were not touched.
- pinact wrapper, live in the proj-shipkit guest (using a /tmp copy, no guest state changed): unauthenticated budget 0, plain `pinact run --verify-comment --check` exit 3 (the hk failure), through the wrapper exit 0, a bogus parent GITHUB_TOKEN replaced by the lease. Probe: <scratch>/guest-tool-state/probe15.sh.

## Not verified

- proj-shipkit (a) through `ready:table`: the wrapper is not in the guest until the branch is synced or merged.
- proj-shipkit (b) was not rechecked after the pc:update restart.
- Untouched, for the lead: shipkit's /project/mise.toml pins clang-format@23.1.x, which no backend resolves (a warning on every mise call there).

## Next steps, in order

1. Hold until the shepherd releases a slot (wave 2 #7; admission is resource-based: `mise run gate:slot --status --json`). Start no gate:slot, pr:ship-gates or pr:ship before that.
2. `git -C <worktree> fetch origin`. If origin/main moved, merge it (never rebase), then redo `MISE_YES=1 mise run gate:slot -- mise run pr:ship-gates`, and re-record Stage 1 (--record) and Stage 2 (--verify) for the new head.
3. `~/.local/bin/dotfiles-sanctioned --slot pr:ship --title "<title above>" --body-file <scratch>/guest-tool-state/prbody.md </dev/null`. Run it in the background: the slot wait can exceed 10 minutes. Do not wrap it in `timeout`, which kills the waiter. Read every bot thread.
4. Per the lead: `mise run container:sync --project ray-manaloto/shipkit --target pc --ref wt/guest-tool-state` (proj-shipkit only; never recreate; leave the live agent alone). Then `mise run ready:table --refresh proj-shipkit`, run from the worktree. Expect (a) ok. Then run `mise doctor project` in the guest for (b).
5. Re-sync proj-shipkit to main: `mise run container:sync --project ray-manaloto/shipkit --target pc`.
6. Report READY to "main" with the refresh proof for both guests. Stop there; the lead merges with pr:finish.
7. After the merge: post-task-learn review, `mise run pr:land` from the worktree.

## Rules to keep

- Probe guests with `env -i HOME=/home/dev bash -l -s` and MISE_AUTO_INSTALL=0 MISE_NOT_FOUND_AUTO_INSTALL=0. Never recreate containers. Never touch the ctr-mac hold. Never print tokens.
- Write probe scripts with the Write tool, not heredoc redirects (dcg blocks them). On a dcg block, ask the lead.
- Avoid the standalone word "push" in Bash commands.
- pc is updated by `pc:update`, which stops containers and may reboot it. Wait for its restore phase.

## Suggested skills

- task-agent-brief
- verification-altitude
- mattpocock-skills:diagnosing-bugs
- mise-bootstrap-ops
- post-task-learn (after the merge)
