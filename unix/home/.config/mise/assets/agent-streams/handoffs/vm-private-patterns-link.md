# vm-private-patterns-link

Owner approval (2026-12-06, verbatim): "yes, hand the VM private-patterns link gap (env.sh only creates it at login) to the shepherd as a handoff in queue PR 3"

## Gap

## 618 (merged 8adbee7d) links `~/.config/agents/private-patterns.txt` to the delivered `private-patterns` in containers from `container:up` and `container:sync` through `tasks/lib/link-private-patterns.sh`, which replaces a stale or dangling link. The Tart VM has no such step. Only `unix/home/.config/agent-secrets/env.sh` creates the link there, at login, and it creates only a missing link: a stale one stays until someone moves it aside by hand. The `agent-private-patterns` doctor hint (unix/home/.config/mise/config.toml, `[doctor.checks.agent-private-patterns]`) tells VM users to do exactly that by hand

### Do

1. **Red first.** Add a test that fails today. #618's container tests are in `tests/test_container_sync_workspace_ready.py`, and the existing `vm:sync` tests are in `tests/test_lockstep_sync.py` and `tests/test_sync_targets.py`. The test checks that `vm:sync` (and `vm:up`, if it runs after the share is mounted) must run `link-private-patterns.sh "/Volumes/My Shared Files/agent-secrets"` inside the guest. Load the `verification-altitude` skill to confirm where this goes.
2. **vm:sync and vm:up.** In the guest `tart exec` heredoc, after the repo checkout is at the synced sha, run `/bin/sh <guest checkout>/tasks/lib/link-private-patterns.sh "/Volumes/My Shared Files/agent-secrets"`. On failure, print a WARN naming the doctor check `agent-private-patterns`, the same way `tasks/container/sync:142-146` does. Do not fail the sync.
3. **Doctor hint.** Once the VM links on sync, make the VM half of the hint match the container half: "run vm:sync (it creates the link and replaces a stale one)". Keep the advice to move aside a regular file.
4. **env.sh stays as it is**, the login-time fallback that only creates a missing link. Don't widen it.
5. **Verify on the real VM.** Make the link stale on the VM (point it somewhere else), run `mise run vm:sync`, then run `mise run doctor project` in the guest and check that `agent-private-patterns` passes. Record the commands and output in Stage 2. This never prints the patterns, only names and modes.

### Constraints

- Never copy credentials into the guest. The share stays read-only; this step only creates a symlink in the guest HOME.
- No `/Users` paths or private hostnames in commits.

Queue PR 3, with the four retro handoffs; agents-launch-pin-handoff stays last. Ship to READY with pr:ship and stop. The lead merges.
