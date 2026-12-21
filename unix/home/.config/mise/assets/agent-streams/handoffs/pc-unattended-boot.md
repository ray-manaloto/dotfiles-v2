# Handoff: pc-unattended-boot (TPM2 auto-unlock for pc)

unblocks: none

Moving from the diagnosis session to a new session managed by the shepherd. Wave 3: hold until the shepherd
releases a slot (admission is resource-based: `mise run gate:slot --status --json`; Mac load high). Do not run gates or `pr:ship` before that.

## Current state

- Worktree: `~/dev/github/ray-manaloto/dotfiles-v2-pc-unattended-boot`
- Branch `wt/pc-unattended-boot`, PLAN_ID `2026-12-06-pc-unattended-boot` (plan re-attested after editing; re-run
  `bash ~/.claude/plugins/marketplaces/planning-with-files/scripts/attest-plan.sh --target 2026-12-06-pc-unattended-boot`
  after any `task_plan.md` edit).
- HEAD `e6c72ea5` (review round 1 fixed; merged origin/main at 9cf3f8b earlier; main has likely moved, merge it, never rebase).
- No PR yet. Nothing enrolled on pc. pc state is unchanged (read-only probes only).
- **Uncommitted round-2 fixes** in the worktree (git status: docs/pc-machine-bootstrap.md,
  schemas/pc_unattended_boot.schema.json, tasks/pc/unattended-boot, tasks/py/pc_unattended_boot.py,
  tests/test_pc_unattended_boot.py, unix/home/.config/mise/lib/dotfiles_py/generated/pc_unattended_boot_schema.py).
  Round-2 reviewer findings fixed there: removed `add_all_modules` (could fail every mkinitcpio build), optional
  `add_module "tpm_crb?"`; image check requires every file the unseal needs; new `unproven` verdict until this
  boot's kernel log has `dotfiles-clevis: tpm unlock ok` (hook writes it to /dev/kmsg); hook passes the encrypt
  flags (`--allow-discards`, `--perf-no_read_workqueue`) via `clevis-luks-unlock -o`, wraps the unseal in
  `timeout 30`, returns 0 on every path; drop-in needs both hook files; unprep and prep rollback check results;
  enroll no longer fails on a not-yet-green preflight; tests run the hook under bash and dash with Omarchy's
  real cryptdevice, run the install hook's `build()` against stubs, and cover `unproven`.
  Generated schema models were refreshed with `mise run py:codegen`.

## Verified so far

- Diagnosis (file below): the 28 min stall (shutdown 12:55:14, boot 13:24:19) was the initrd waiting for the LUKS
  passphrase; root LUKS2 had only a password keyslot and no tokens; Omarchy's busybox `encrypt` hook cannot use a
  token; the owner confirmed they typed the passphrase. Kernel ring gap: `[3.617638] device-mapper: ioctl ...
  initialised` to `[1698.701772] nvidia-drm Flip event timeout`. The nvidia flip timeout is a symptom, and whether
  the prompt was invisible (nvidia early KMS) is NOT proven.
- Live read-only on pc: `status`/`preflight` print no-token, exit 10; `boot-health` exits 1 (RED 1745 s and 1695.1 s;
  earlier reboots 35, 52, 92 s are green).
- The standalone Linux suite passed on e6c72ea5 (6031 passed, 99 skipped). Hooks (hk) passed on every commit through e6c72ea5.
- After the round-2 edits only `tests/test_pc_unattended_boot.py` was run (niced, all passed); NOT yet run on the
  uncommitted edits: full pytest via pr:ship-gates, hk pre-commit.
- Round-1 and round-2 reviews were by read-only general-purpose subagents; round-2 findings are fixed but not re-reviewed.

## Next steps (after the shepherd releases a slot)

1. `git -C <worktree> fetch origin`; merge origin/main if it moved (never rebase).
2. Commit the uncommitted edits by naming files (stage explicitly; message via file + `git commit -F`; end with
   the `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>` line). hk pre-commit runs ruff/ty/doctor
   canary checks; a dcg block on heredoc-written python scripts is a known false positive: write script files
   with the Write tool, then run them.
3. Spawn a fresh read-only round-2 re-review on the new head (brief in the Stage 1 section of the task-agent-brief
   skill); fix every critical/high/medium; commit.
4. Run `MISE_YES=1 mise run pr:verification-budget </dev/null` on the committed HEAD. Stop on failure and restart this check if HEAD changes.
5. `MISE_YES=1 mise run gate:slot -- mise run pr:ship-gates </dev/null` on the clean commit.
6. Write `.planning/<PLAN_ID>/reviews/stage1.md` (template: `python3 -I -B ~/.gemini/config/hooks/agy-code-review-guard.py
   --print-template --head <sha> --review-report <path>`), `--record`, then `--verify --run "<cmd>" --proof "<obs>"`.
   Stage 2 command that can fail: `ssh pc /usr/bin/python3 -I -B - boot-health < <abs>/tasks/py/pc_unattended_boot.py`
   must exit 1 today (RED) is the regression loop, and `.venv/bin/python -B -m pytest -q tests/test_pc_unattended_boot.py`
   drives the verdicts; use `--red-run` per the protocol doc if the guard asks.
   Research receipts for Stage 1 `research`: local used; history used (agentsview: Nov 12/17/20 "TPM or SSH unlock");
   openwiki not-applicable; ctx7 used (library lookup; docs read from man.archlinux.org); exa not-run; firecrawl used
   (webclaw on ArchWiki); last30days used (v4.9.0 via fnox proxy; Reddit HTTP 402 credits, GitHub 403 rate limit, X
   no hit; PR "last30days-launch" does not exist); github used (omacom/omarchy issues 15798, 21374, PRs 20208,
   15709, 21887); browser-browse-mcp used (owner's Chrome: hn.algolia.com, old.reddit.com/r/omarchy, github issues;
   x.com failed; Discord not visited). Full text is in the research file.
7. `~/.local/bin/dotfiles-sanctioned --slot pr:ship --title "feat(pc): TPM2 auto-unlock task, boot-health loop, reboot-gate preflight and doctor row" --body-file <file> </dev/null`;
   PR body ends with `🤖 Generated with [Claude Code](https://claude.com/claude-code)`. Stop at READY; the lead merges.
   Report to the lead: findings, PR number, READY sha, the owner one-liner.

- Do NOT touch `tasks/py/pc_update.py` or its units (another agent's PR). Do not enroll anything on pc.

## Interfaces

- Preflight (sent to the pc-update agent, guarded so a missing file counts as exit 10):
  `python3 -I -B <checkout>/tasks/py/pc_unattended_boot.py preflight --json` on pc. Exit 0 unattended reboot safe;
  10 unlock needs a human (no token, `unproven`, unusable token, PCR change pending); 2 could not tell (treat as 10).
  JSON fields: `unattended`, `code`, `verdict`, `reason`, `proven`, `pending_boot_packages`, `bound_pcrs`, `tokens`
  (schema: `schemas/pc_unattended_boot.schema.json`). Call before the drain (sees pending packages) and again right
  before `systemctl reboot` (sees the rebuilt boot image). With no token or `unproven`: install, record
  reboot-required, restore workloads, report "reboot pending, needs owner at console"; reboot only via an owner-run
  `--reboot-now`. Doctor row `pc-updates-current` should WARN (not red) when the reboot is held for this reason.
- Owner one-liner (after merge and lock-step sync puts the task on pc; needs the owner's terminal, refuses without one):
  `mise run pc:unattended-boot enroll`
  The only human step is typing the existing LUKS passphrase once at the `clevis luks bind` prompt (agents never
  enroll). Then ONE ATTENDED REBOOT at the console to prove it: until a boot logs `dotfiles-clevis: tpm unlock ok`
  the verdict is `unproven` and the preflight says needs-human. If that boot asks for the passphrase, re-bind with
  `mise run pc:unattended-boot remove` then `enroll`. Undo: `mise run pc:unattended-boot remove`.
- Regression loop (read-only): `ssh pc /usr/bin/python3 -I -B - boot-health < tasks/py/pc_unattended_boot.py`
  (exit 1 RED when the newest reboot took over 180 s or the first 10 minutes of the kernel ring have a gap over 180 s).

## Lead rulings

- Owner: TPM auto-unlock is the target end state; not worried about theft; "you and the other agents own the projects
  and must do all work except when a human is physically needed"; the one physical step is the passphrase at enroll.
- Tailscale-SSH initramfs unlock as a remote fallback: yes, a follow-up PR after this one (lead logged it).
- Secure Boot via Omarchy 4.6 and the IP KVM purchase: the lead asks the owner with the enroll one-liner when the PR
  is READY. Do not block on them.
- Design choices already ruled: PCR 7 only; clevis on the busybox initramfs (keeps Omarchy snapshot-restore and
  splash hooks), not `sd-encrypt`; own initcpio hook, no AUR/yay; no token means WARN and `pc:update` does not reboot.

## Pointers

- Diagnosis: `~/dev/tmp/lead-2026-11-30/diag-pc-slow-boot.md`
- Research (facts with sources, /simplify lenses on pc_update.py, Research checked line):
  `~/dev/tmp/lead-2026-11-30/research-pc-update-modern.md`
- Code: `tasks/py/pc_unattended_boot.py`, `tasks/pc/unattended-boot`, doctor row `pc-unattended-boot` in `mise.toml` and
  `tasks/py/doctor_checks.py`, canary `tests/fixtures/doctor-canaries/pc-unattended-boot/`, docs section
  "Unattended boot" in `docs/pc-machine-bootstrap.md`.
- Scratch: commit message files in `~/dev/tmp/pc-unattended-boot/`.

## Suggested skills

`task-agent-brief` (the shipping contract), `verification-altitude` (Stage 1 `verification_altitude` line),
`research-sweep` / `last30days-browser-fallback` (receipts), `post-task-learn` (after the merge),
`mattpocock-skills:diagnosing-bugs` (if the first attended reboot shows the TPM unlock failing).

## Known gaps

- The clevis runtime scripts may need more of the initramfs than the install hook adds; only an attended reboot proves it.
- Secure Boot is off, so PCR 7 does not measure the boot image (documented trade-off).
- `pc:update` wiring is another agent's PR; the preflight is the only coupling.
