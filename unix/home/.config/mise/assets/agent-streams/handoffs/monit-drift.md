# Handoff: monit-drift (monitrc fix never applied to the Mac)

unblocks: none

## Goal and current state

A monit disk alert fired at 14:08 although the disk is fine (81% used, ~363 GiB free). `disk:log` was killed by monit's
timeout during the load spike; the 2026-12-04 fix (commit bf5005ae: status>1 goes to `monit:probe-slow`, 90 s timeout, task
file run directly) was never applied to this Mac. Goal: (1) ops fix on the live Mac (DONE), (2) a PR with
(a) a doctor check that the live monitrc equals the rendered one and monit has read it since it changed,
(b) the sync that writes monitrc reloads monit when the file changed. Red-to-green proof for each.

- Worktree: ~/dev/github/ray-manaloto/dotfiles-v2-monit-drift
- Branch: wt/monit-drift, PLAN_ID 2026-12-06-monit-drift
- Head sha: 7874a88328cc098301e40d6f139ecd7777b90258 (= origin/main at creation; NO commits made, no gates run, no PR)
- Uncommitted (all intended):
  - unix/home/.config/mise/tasks/host/services (monitrc_digest + reload_monit; reload after the launchd apply when the digest changed and monit answers `summary`)
  - unix/home/.config/mise/lib/disk_watch/check.py (rendered_monitrc, monit_loaded_at, monitrc_problem; wired into `monit()` so the existing `monit` finding of `disk:check` warns on drift or an unread change; no schema change)
  - tests/test_disk_watch.py (3 new tests at the end: drift, unread change then reload clears it, ok)
  - tests/test_native_status_probes.py (parametrised `test_host_services_reloads_monit_only_when_monitrc_changed`: changed+running reloads, unchanged does not, changed+not running does not)
  - Added `import time` to tests/test_disk_watch.py.
- A targeted `mise run py:test tests/test_disk_watch.py tests/test_native_status_probes.py` was started in the background;
  its result was not read before the handoff. Rerun it first (it is a targeted run, not a ship gate).

## Ops result (done, with evidence)

- Phase 1 loop: ~/dev/tmp/monit-drift/loop.sh (diffs live monitrc vs the render via
  `mise -C ~ bootstrap files status`, checks the status>1 rule, and that monit's last start/reload in monit.log is not older than the file mtime).
  RED before: `update file:~/.config/monit/monitrc ...`, "live file lacks status > 1 rule", monit up 3d15h on a Dec 2 file
  (`with timeout 50 seconds`, `if status != 0`).
- Fix: `MISE_YES=1 mise run host:services --apply-files </dev/null` ("mise system files: applied 2 change(s)"; also created the
  declared codex-catalog-warm dir and loaded the codex-catalog-warmer agent). monitrc rewritten 14:10, mode 0600.
  Then `monit -c ~/.config/monit/monitrc -t` ("Control file syntax OK") and `monit -c ... reload`.
- GREEN after: loop exits 0 ("ok: monitrc matches render", "ok: live file has status>1 rule", monit last read 14:10:28 after the 14:10:04 write).
  Live file now: `check program disk-log with path ".../.config/mise/tasks/disk/log" with timeout 90 seconds`, `if status == 1 -> monit:alert`,
  `if status > 1 -> monit:probe-slow`. `monit status disk-log`: status OK, monitored, last exit value 0.
- Note: the `launchd-agents apply` inside host:services bounced the monit daemon at 14:10:07 (log: "Monit stopped", restarted 14:10:09) before my explicit reload;
  harmless, but it means a `--apply-files` run can restart monit on its own.

## Why sync never applied bf5005ae (verified)

1. `[bootstrap.files]` is NOT skipped when the file exists: `mise bootstrap files status` reported `update` for monitrc and apply rewrote it. The writer simply never ran.
2. The only thing that writes monitrc is `mise run host:services --apply-files` (docs/disk-watch.md "Applying it on the Mac host", docs/mise-services.md): the Mac host has no full bootstrap.
   Without `--apply-files` the task only previews files (`bootstrap files apply --dry-run`).
3. The lock-step sync (`sync:all`, started by `pr:land`) runs, for the Mac target, only `host:trust`, `reviewer-plugins`, `dotfiles` (0.48 s, links dotfiles) and `env:doctor`
   (see ~/.local/state/dotfiles-v2/lockstep/receipts/, e.g. the b114a4217333 run). It never calls host:services, so merges since Dec 4 synced runs but not monitrc.
4. Nothing detected the drift: `host:services --check` uses `files status --missing`, which does not flag an `update`, and the doctor `monit` finding only checked that monit answered.
5. Even a rewritten file is not read until `monit reload` (monit had been running 3d15h); docs only said to restart manually.
Open question for the lead (not done, out of scope): whether the Mac lock-step should run `host:services --apply-files` (risk: it acts on every home declaration; per-merge rebuild concerns in the ctr-mac hold). The doctor check added here turns the drift into a visible warning meanwhile.

## Exact next steps

1. Wave position: HOLD before gates. Do not run `gate:slot`, `pr:ship-gates` or `pr:ship` until the shepherd releases a slot (the lead releases gate slots in the shepherd's order). Reply "ready for slot" to the lead when code is final.
2. In the worktree: rerun `MISE_YES=1 mise run py:test tests/test_disk_watch.py tests/test_native_status_probes.py </dev/null` and read the result.
3. Red proof for the code: reverse-apply only the two source files (host/services, check.py) from `git diff` (no stash/checkout), run the new tests (expect failures), reapply, rerun (green). Save the patch outside the repo first.
4. Update docs: `docs/disk-watch.md:69-70` (monit finding now also warns on drift/unread change; replace the manual `launchctl kickstart -k gui/$(id -u)/dev.mise.monit` restart sentence with `host:services --apply-files` auto-reload); `docs/mise-services.md` (`monit disk watch`, adding reload note); and the comment above `[bootstrap.macos.launchd.agents.monit]` in `unix/home/.config/mise/config.macos.toml:172`.
5. `mise run learn`/PLAN files: keep `.planning/2026-12-06-monit-drift/task_plan.md` current; re-attest after edits (`sh ~/.local/share/agy-pwf/current/.agents/skills/planning-with-files/scripts/attest-plan.sh --target 2026-12-06-monit-drift`).
6. Commit by explicit file names (message file + `git commit -F`, attribution `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`), Stage 1 review loop (Agent reviewer, pool per docs/pr-shipping-protocol.md), then (after the slot is released) `mise run gate:slot -- mise run pr:ship-gates`, Stage 1/2 receipts, `~/.local/bin/dotfiles-sanctioned --slot pr:ship`, stop at READY. Stage 2 `--run` can use the new tests or the loop.
7. Confirm doctor surfacing: `disk:check`'s `monit` finding is already wired via `[doctor.checks.disk-host]` (`unix/home/.config/mise/config.toml:654-657`, `docs/disk-watch.md:16,51-52`); confirm `mise doctor` surfaces the new drift warning on the Mac host.

## Suggested skills

- mattpocock-skills:diagnosing-bugs (loop, red/green discipline)
- task-agent-brief (steps 3 to 8: review, gates, receipts, ship, stop)
- verification-altitude (unit tests for the check/task logic here; doctor check for live-file facts)
- mise-bootstrap-ops (bootstrap files/launchd semantics)
- post-task-learn (after merge, before pr:land)

## Correction (lead, after handoff)

- The targeted pytest run never ran: it was killed (SIGTERM) while queued for a gate slot (py:test needs a lane). New tests are unconfirmed; no red->green proof yet. Step 2: run py:test once the shepherd releases a slot.
