# Handoff: pc-update-resume (wave 2 #8)

unblocks: none

## Current state

- Worktree: `~/dev/github/ray-manaloto/dotfiles-v2-pc-update-resume`
- Branch: `wt/pc-update-resume`, PLAN_ID `2026-12-06-pc-update-resume`
- Head: `6d1ef996` (clean tree, nothing uncommitted, no PR opened yet)
- Last reviewed head: `1214385a` (Stage 1 rounds 1 and 2: zero open critical, high or medium). `origin/main` was merged afterwards (`622396bc`), then the preflight commit `6d1ef996` was added on top, so it is unreviewed.
- Plan: `.planning/2026-12-06-pc-update-resume/task_plan.md`. Stage 1 draft: `.planning/2026-12-06-pc-update-resume/reviews/stage1.md` (head field says `1214385a`; regenerate for the new head, keep F1-F11 and add round 3).
- Scratch (not committed): `~/dev/tmp/pcu-schema/` (edit scripts, commit messages, gate logs).

### What the PR does (Step 1 a-f)

- a. `docker top <c> -eo pid,args` (old `-eo args` always found 0 agents). Test goes red on the old form.
- b. Each live agent is recorded as `{agent, name, args}` under `live_agent_containers[].sessions` in `run.json`. After containers are restored, `relaunch_agents` runs `container:rc -p <project> --name <name>` in a detached tmux session under `systemd-run --user --scope`. Every restore path goes through `restore_and_relaunch`.
- c. Verification waits for DNS, sets `MISE_ENV=linux,pc` (root cause: `pc_run` scrubs `MISE_*`, so `pc:doctor` tried `ssh pc`), and retries network-only failures. `ready_table.transport` and `lockstep_sync.pc_docker` go local on the pc host (`ssh pc` does not resolve on pc).
- d. `agents-secrets`, `harness-upgrade`, `pc-update-resume` declare `after`/`wants = network-online.target` plus a bounded `getent` wait in `exec_start_pre` (user manager has no `network-online.target`, so the wait does the work). The resume unit's wait has a leading `-` so DNS never blocks the restore. See `docs/mise-services.md`.
- e. The helper prints `pc-update: rebooting` on stderr; `tasks/pc/update` exits 0 only for marker plus ssh 255 or a signal exit (>= 128).
- f. No documented path existed, so `pc:update --clear-backoff` was added. It removes a failed `last-report.json` (the copy stays in `reports/`). It has not been run on pc: run it after the PR merges and syncs, then confirm `last-report.json` is gone. Do not hand-edit it.
- g. Preflight gate (added by the lead's later message), commit `6d1ef996`: see the contract below.

## Verified and not verified

Verified:

- The standalone Linux suite on pc passed on `622396bc`: 5992 passed (an earlier run on the same head had one timing flake in `tests/test_pc_runner_stop.py`, unrelated to this diff, 9 vs 10 s).
- `tests/test_pc_update.py` passes single-process on the Mac at `6d1ef996` (after the preflight work).
- The wrapper reboot logic via a simulated `pc_run`; `systemd-run --user` accepts the `ExecStartPre` quoting on pc (tmux 3.8, `new-session -e` is supported).
- The patched `ready_table` printed READY for pc when run on pc against an extracted copy of the tree.
- Step 0: all five guest agents relaunched with the same names (cpp-core-claude, ctr-pc-claude, skills-claude, shipkit-claude, knowledge-base-v2-claude) in herdr tabs. The `guest-agent-rc` doctor row passed for the four proj-* guests; ctr-pc-claude is not covered by that row.

Not verified:

- Full pytest and the other `pr:ship-gates` checks on `6d1ef996`.
- Stage 1 round 3 on `6d1ef996` (preflight code, `--reboot-now`, doctor WARN, hold file) and its receipt.
- The real relaunch path on pc (systemd-run plus tmux plus `container:rc` end to end), the real preflight script (it lands in the other PR), and `--clear-backoff` on pc.
- The new unit settings have not been applied on pc (`pc:apply-system --apply` happens after merge).
- Not done by decision: the slow-boot diagnosis (`diag-pc-slow-boot.md`) was dropped; a dedicated agent owns it.

## Next steps (exact order; hold until the shepherd releases a slot)

1. Wait for the shepherd's release message (admission is resource-based: `mise run gate:slot --status --json`; Mac load was ~350). Run no gates or tests before that.
2. `git -C <worktree> fetch origin`, merge `origin/main` if it moved (never rebase), and check whether `wt/pc-unattended-boot` has merged; the preflight code guards a missing script, so either order works.
3. Follow task-agent-brief step 4 on the clean commit. Require `pr:verification-budget` and slotted `pr:ship-gates` to pass. Repeat on any review fix before recording receipts.
4. Stage 1 round 3: one read-only general-purpose Agent reviewer on `git diff origin/main...HEAD`, focused on `git diff 1214385a..HEAD` minus the merge. Fix every critical, high, medium finding, commit, re-review. Because `.planning/2026-12-06-pc-update-resume/reviews/stage1.md` already exists, generate the template without overwriting (`python3 -I -B ~/.gemini/config/hooks/agy-code-review-guard.py --print-template --head <sha>` to stdout or pass a new file path — `--review-report <existing>` fails with `file already exists`), keep the research array and `verification_altitude` already filled, and run `--record`.
5. Stage 2: `--verify --run "<command>" --proof "<observed>"` with absolute paths; a suitable run is the targeted test file plus the wrapper tests, which can fail.
6. Confirm the clean HEAD matches the gates and both review receipts. If it changed, repeat steps 3–5. Stage files by name and follow the lead's attribution instructions.
7. `~/.local/bin/dotfiles-sanctioned --slot pr:ship --title "fix(pc-update): relaunch agents after the reboot, wait for the network, gate the reboot on the unattended-boot preflight" --body-file <file> </dev/null`; PR body ends with `🤖 Generated with [Claude Code](https://claude.com/claude-code)`. Stop at READY; the lead merges with `pr:finish`.
8. Report the PR number and head sha to the lead. After merge: `pr:land` is run by the lead flow; then `mise run pc:update --clear-backoff` once pc has synced.

## Preflight contract (from the lead; owned by `wt/pc-unattended-boot`)

- Call: `python3 -I -B <checkout>/tasks/py/pc_unattended_boot.py preflight --json` on pc (it uses `sudo -n`, up to about 45 s; the code allows 90 s).
- Exit 0: an unattended reboot is safe. 10: needs a human or unproven, do not reboot. 2: unknown, treated as 10. A missing script is treated as 10.
- JSON fields: `unattended`, `code`, `verdict`, `reason`, `proven`, `pending_boot_packages`. Schema: `schemas/pc_unattended_boot.schema.json` (in the `wt/pc-unattended-boot` worktree until merged).
- Call twice: before the drain and just before `systemctl reboot`.
- On 10 or 2: install, record reboot-required, restore workloads, report "reboot pending, needs owner at console". Reboot only through an owner-run `pc:update --reboot-now`.
- Doctor `pc-updates-current` warns "reboot held: needs owner at console" while held.
- Implemented in `tasks/py/pc_update.py` (`reboot_gate`, `write_hold`, `clear_hold`, `_run_mutating`), `tasks/pc/update` (`--reboot-now`), `tasks/py/doctor_checks.py`, `docs/pc-machine-bootstrap.md`. State file on pc: `~/.local/state/dotfiles-v2/pc-update/reboot-held.json`.

## Gotchas learned

- A Mac under load can make `gate:slot` wait up to 30 minutes (exit 75). Report that timeout to the lead. The default `pr:ship-gates` run releases the local lane before waiting for the remote legs when run separately from shipping.
- `py:test` forwards targeted file args (`mise run py:test tests/test_pc_update.py`) into `local_gate_receipt.py suite` inside `gate:slot` (`mise.toml:50`, `docs/shipping/review-and-receipts.md:49`), or run `mise run gate:slot -- uv run --offline --locked pytest ...`.
- dcg blocks pipelines into `ssh ... 'cmd | tail'` and very large heredocs: write scripts with the Write tool and run `bash <file>`. Never `rm` on pc (`mise run pc:trash`).
- Stream agent tabs follow `docs/agent-streams.md` (`agents:launch`); general Herdr agent tabs are launched with `herdr-app do tab.new ... --argv [...]`; typing into an old zsh tab with `hc send` wraps text in a tag and breaks.
- ctx7 was out of quota during research; recorded as `failed` in the Stage 1 draft.

## Suggested skills

- `task-agent-brief` (the whole shipping contract and report format)
- `verification-altitude` (filling the Stage 1 altitude line)
- `stacked-prs` is not needed (main-targeting PR)
- `research-sweep` (only if a research route needs rerunning for the new head)
- `herdr-core` (tabs for the relaunched agents)
- `mise-bootstrap-ops` (systemd unit declarations, `pc:apply-system`)
