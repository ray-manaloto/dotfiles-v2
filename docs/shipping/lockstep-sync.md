# Lock-step sync

Decision D20: every merged change reaches every target (the Mac host, `pc`, the `mac` and `pc` containers and the `vm`) and
is verified, with no manual step. `pr:land` triggers it before its live project doctor (`tasks/py/lockstep_sync.py trigger`); it never
blocks and never fails the land. `mise run sync:all` runs the same sync by hand and is idempotent.
The lead host is the only owner (#940): inside a guest (`container=docker` or the VM's `vm-env.sh`, the markers the doctor
checks use) `trigger` prints one line saying so and marks nothing, starts no runner and prints no sync warnings, `sync:all`
and `runner` refuse with exit 2, and the `lockstep-sync` doctor check is not applicable.

Both the strict Mac check and `pc` host verification require a successful `mise -C ~ dot status --json` with at least
one managed entry across `files` and `edits`. Each collection present must be a list of entries with a state.
If the inventory is empty, check that `~/.config/mise/conf.d/dotfiles.toml` is loaded on the target.

- **What it runs:** per target, concurrently with a buffered log each: `mac` runs `host:trust`, `reviewer_plugins.py sync`, then
  `land-dotfiles --apply --strict` (applies declared dotfiles from the main checkout and fails while any is missing or drifted, or
  when the check cannot run), then `claude-mirrors` and `bootstrap:skills` (drops the skill links of a removed tool); `pc` is `pc:sync` (bootstrap, then `tasks/pc/host-verify`: fails while any declared dotfile is missing, differs or has no source, or a locked global tool is not installed; `env:doctor --target pc-host` runs the same check); `ctr-pc` and `ctr-mac` are `container:sync --target <t> --ref main`; `vm` is
  `vm:sync --ref main`; each runs `env:doctor --target <t>`. The VM and shared containers run
  `mise doctor project` inside that probe. Both hosts also run it as a separate required step in their managed checkout.
  The Mac first runs `host:prune --staging-only --apply` so newly unreferenced staging directories need not wait
  for scheduled maintenance. The pc profile excludes disabled tools and lead-only sync history from its checks. Every running `proj-<repo>` guest on `pc` is a further
  target (`proj-<repo>`, discovered per run with `docker ps`; an unreadable listing fails the run closed): it runs
  `container:sync --project ray-manaloto/<repo> --target pc --ref main` in place, then `mise doctor project` inside the guest. It
  is never recreated (no `up`) and its volumes are never touched; one failing target never blocks the others, and a `pc`
  hold holds them too. `sync:all --targets proj-<repo>` runs one. When the mise pin changed since a target's last sync
  (the digest-pinned `FROM` line and both `min_version` lines), that target runs its `*:up` first.
  `container:sync` also moves a guest's mise forward to the pin in place with `sudo -n` (see `docs/project-containers.md`), so a project guest
  that is older only in mise needs no rebuild.
  Container sync also checks the live development container against the runtime settings for the selected revision. Drift triggers one guarded
  `container:up` and sync retry, and the live doctor verifies the resulting policy. Use the pause switch below
  for a container with active work before landing a policy change that requires recreation.
  `container:up` removes or stops a guest if and only if it is idle, and closes the check-then-remove race by pausing it first.
  It counts `docker exec` IDs and Tailscale SSH login processes (`docker top`); when any exist it defers instead: the guest keeps
  running, `container:sync` applies the ref in place, and a `pending-recreate-<key>.json` record in the lock-step state dir
  (shown by `sync:all --status` as `recreate deferred: ... pending <age>`) makes the next `ctr-pc` / `ctr-mac` run retry
  the recreate once no session is live. A deferred project guest (`proj-*`) is listed there too, but lock-step does not
  retry it: re-run `mise run container:up --project <owner>/<repo>`. When the first count is zero the guest is paused
  (`docker pause`, the cgroup freezer): the daemon rejects `docker exec` on a paused container and the frozen `tailscaled`
  cannot accept or spawn an SSH login. The sessions are counted again while paused; a session that appeared leads to
  unpause and defer. An idle guest stops while its replacement uses the same ports and volumes. It stays available
  for recovery until the candidate completes setup and passes the running check. Failed setup stops the candidate,
  restores the checkout and restarts a previously running guest. Shared volume writes persist. The pending record
  clears only on success. Every error path before the stop retries the
  unpause (including the EXIT trap) and warns with the manual command if it cannot, a guest an earlier run left paused is
  refused with that hint, and sessions that cannot be read, or a guest that cannot be paused, refuse (fail-closed). <!-- env-policy: ok a paused guest is a sync mechanism, not a rule -->
  Best-effort remainder: an SSH handshake that has not yet spawned a login shell is dropped when the guest goes away,
  `docker attach` and processes started outside Docker and Tailscale SSH are not counted, and a `SIGKILL` of
  `container:up` between the pause and the stop leaves the guest paused (`docker unpause <id>`). While paused the
  guest is briefly off the tailnet; `docker stop` of a paused guest is not delayed (measured: about 1s).
  Pass `--allow-active-sessions` to kill live sessions on purpose (no pause, no count).
  The kernel frees the lock when the pc SSH session or Mac lock descriptor closes. A live candidate still using
  the build volume blocks another launch. Both `up` and `sync` check for unpublished commits before moving /workspace.
  Exit is fail-closed: a target that left no result counts as failed.
- **Rollout and health verdicts (owner decision 2026-12-19, "option 1"):** each target's result in `<target>.json` and
  the receipt carries two verdicts (see GLOSSARY.md).
  - **Rollout** (blocks merges): `*:up` when it runs, the sync steps above, then `rollout-verify`
    (`tasks/py/rollout_verify.py`, run inside the target). It checks three things:
    - the dotfiles-v2 checkout HEAD is the synced sha, or a pushed descendant of it when `pc:sync` or `vm:sync` stayed put past the pin;
    - `land-dotfiles --check --strict` passes: every entry is in a healthy state (an allowlist) and nothing is orphaned;
    - `mise ls --missing` lists no locked tool.

    The target's `status` and `rc` are the rollout verdict. The receipt status, `last-success`, `sync:red` and the leaf's exit code read only rollout.

    Each target writes its rollout to `<target>.json` before starting health. After every target reports, the
    dispatcher checks the Mac checkout and any required push CI result. It writes the rollout receipt, run ID,
    SHA and expected target list together in `runner.json`. At this point `sync:all --status` shows
    `rollout done, health still running`. The live receipt is valid only while the runner holds `runner.lock`.
    Each target replaces its file with both verdicts when health ends. Only then does the dispatcher publish
    the completed receipt and update `last.json` and, for a full success, `last-success.json`.

    On the Mac, `claude-mirrors` runs the main checkout's `claude_mirrors.py apply` immediately after dotfiles.
    The log and `targets.mac.rollout.claude_mirrors` record its `add` and `remove` lists, relative to `~/.claude`.
    A shared skill that depends on a proposed removal stops this step before any links change. Personal directories
    stay in place and appear in the log. On refusal, `sync:all --status` shows `rollout.reason` and the remaining
    sync steps in `rollout.not_run`. The subsequent tool skill refresh still runs on success and only warns on failure.

  - **Health** (shown, never blocks): the Mac staging prune, the host `mise doctor project` steps, `env:doctor` or
    the guest `mise doctor project`, and Mac image housekeeping. It runs only after the rollout passes (`not-run`
    otherwise). A target that is red only on health stays `ok`.

  - `sync:all --status`, the run summary and `ready:table` (column `(e) sync rollout/health`, plus a "Why not
    green" line) show both verdicts and name the failed steps or doctor checks. A red health verdict does not change READY.

  - At most two guest `mise doctor project` runs go at once (flock slots in the run directory), so a sync does not
    load `pc` with every guest doctor together; their sync steps stay concurrent. A doctor that waits 30 minutes
    for a slot is a health failure (`no guest doctor slot`), never an endless wait.

    When a new land or forced sync is pending, the runner waits for all rollout verdicts and starts no further
    health check. A check that already runs finishes first, because ending the local `docker` or `ssh` client would
    leave its doctor running in the guest. The old receipt keeps each rollout verdict and records
    `stopped for a pending sync before <check>` under the affected target's failed health steps. This keeps one
    rollout at a time and the same two-doctor limit. A repeat already covered by the rollout leaves health running.

  - The doctors run with `--json`. After the slot is released, each failed check (up to 8, 180 s in all per target)
    is re-run once through `doctor:explain`, and its full output is appended to the leaf log as `rerun|` lines
    (#946). A pass on the re-run is logged as flaky and does not turn health green.

  - Drift (origin moved mid-sync) is a health row. Its one retry never replaces a rollout that passed at the verified
    sha: a retry that fails rollout keeps the first attempt and names the failed retry in `retried`.

  - `rollout-verify` accepts a pushed descendant of `origin/main` only; on a run with `--ref` other than `main` a
    stayed-put checkout fails it (`sync:red` reads `main` runs only).
- **Image builds:** on `main`, a container target runs `container:up` (a full image build) only when its image
  inputs changed since the recorded build (`build-ctr-<t>.json`); otherwise the log says `build skipped` and only
  `container:sync` runs. `docker/ubuntu/Dockerfile` phase 1b copies an explicit file list rather than the whole
  `unix/home/.config/mise/` directory (`tests/test_dockerfile_phase1b_inputs.py`), and for `ctr-mac` (#649), ignored files
  excluded by `.dockerignore` (`__pycache__`, `*.pyc`, `.DS_Store`) no longer block the build skip. The build is
  recorded right after it completes even when live sessions defer the swap (`pending-recreate-mac.json`), and the next run
  reuses that recorded image (`retry-image`) instead of rebuilding. `ctr-pc` keeps its unmodified input and status checks.
  Every Mac Docker Desktop build (`container:up`, `cpp:cert --build`) runs under `tasks/py/mac_build_guard.py`: it needs
  40 GiB free on the data volume to start and stops the build's process group when free space drops under 25 GiB (exit 73).
  It also holds a shared `docker-build` lock (`$XDG_STATE_HOME/dotfiles-v2/docker-build.lock`) for the build, so the
  scheduled `host:reclaim` size-cap prune skips instead of evicting layers in use; when that exclusive prune holds the
  lock past the bounded wait (300 s), the guard starts nothing and exits 75 (`EX_TEMPFAIL`, retryable), which the
  callers report as an ordinary failure.
- **Coalescing:** Both `pr:land` and `sync:watch` write the same dirty marker. A kernel `flock` on `runner.lock` limits
  them to one detached runner (no plist or crontab). Writers and the runner briefly take `dirty.lock` to update or
  claim the marker. A later land or watch tick preserves a pending force request from `sync:hold --off` or `sync:now`.
  The runner fetches before checking a repeat. It skips only when the marker's full SHA matches the refreshed
  `origin/main` and `last.json` and `last-success.json` record the same successful run with no held or explicitly
  selected targets. When CI is required, both the watcher and the runner also require `ci_gate` to record a
  successful push or merge queue run for that commit. A manual, bypassed or missing verdict sends the request
  through the CI gate. When rechecking such a success at the same tip, the runner checks CI once, even with
  a hold, pending recreate or later skipped or targeted run. Pending, cancelled or unreadable CI releases the
  merge gate until fallback. Red CI records a skip. Green CI runs the rollout, including any catch-up work.
  The next verified full success covers repeats even with an export warning. New or forced work and failed
  fetches keep the normal wait. Newer lands coalesce into one run against the latest `main`. When the checkout has `gate:slot`, only
  the triggered `ctr-mac` target takes a lane, and only for `container:up`. Other targets can finish even
  if admission fails. If a Mac image builds but setup fails, lockstep retains its verified build metadata
  and retries setup with the same immutable image while its inputs still match.
- **Merge-queue CI (D155):** the merge queue tests the exact commit that becomes `main`, so a completed, successful
  `ci.yml` `merge_group` run whose `head_sha` equals the sha being synced starts the sync without waiting for main's
  push run (about 13 minutes saved per merge). For main pushes that need lint and bootstrap, CI can reuse both
  results when it classified the diff and verified that both jobs passed in that successful queue run. If the
  lookup fails or either result is missing, CI runs both checks. Main still exports the image cache when needed.
  The push run is read once at that moment and again when the sync writes its
  rollout verdict (`push_run_report`). Unless that read already failed the run, it is read once more when health ends. It blocks the sync when a job other than an export leg ended in anything but `success`,
  `skipped` or `neutral` (`failure`, `timed_out`, `cancelled`, `startup_failure` and any unknown conclusion), or when the
  run ended without success and no such job can be named (unreadable jobs included). The export legs are the jobs named
  exactly `Image Build (linux/amd64)` and `Image Build (linux/arm64)`: the jobs API gives display names only, and on a
  push run of `main` the `if:` conditions in `ci.yml` leave `image-build-export` as the only job with those names (doctor
  check `image-build-cache` pins the names). An export leg that failed or was cancelled is a `WARNING` in the receipt's
  `ci_gate` and in `sync:all --status`, never a blocker; the aggregate `Image Build` check is a `WARNING` only when an
  export leg is bad and `Changes` and `Compose Config` concluded `success` (on a ref other than `main` nothing is advisory), and `Image Build Health` blocks like any other job. A merge_group run that failed, was
  cancelled, is for another sha, has no id, is missing or cannot be read never satisfies the wait: the gate below applies.
  Known limits of the owner's ruling (D155), each a `WARNING` and never a silent pass: a push run that is not visible or
  that `gh` cannot read ("unreadable"), and a push run not finished at the last read. The warning names the jobs still
  going; a job that both events run is not waited for, because the merge_group run already passed that job on the same
  sha. A push run that goes red after that read does not change the receipt. A drift retry reads the new tip's push run once
  before retrying; the next sync run, which the moved tip always queues, writes that tip's verdict.
- **Main checkout fast-forward (#1073):** a merge that no `pr:land` follows (Renovate automerge, the hourly
  `mise upgrade --pr` auto-merge) leaves the Mac main checkout behind, and `container:up` and every rollout-verify read its
  HEAD. The runner's CI gate and `run` fetch `origin/<ref>` by name first, anonymously over https as `sync:watch` reads it
  (the pitchfork runner has no ssh agent; `sync:watch` only ran `git ls-remote`, so the tracking ref can be stale). A
  failed fetch fails closed: the CI gate takes no verdict and keeps polling (a timeout names the fetch failure), and
  `run` stops with a receipt `error` naming it. Then, when the `mac` target runs
  (selected and not held) and the main checkout is not already at the sha, moves it with `git merge --ff-only <sha>`
  before any target starts. It refuses when the checkout is on another branch, is not clean, or holds commits
  `origin/<ref>` lacks: the `mac` target then fails with that reason as its `error` (the run is `failed`) and the checkout
  is left as it was, while pc, the VM and the guests, which do not read it, still sync; a `merge --ff-only` that fails at
  move time does the same. The order is `pr:finish`'s: refuse early, check the host mise floor at the incoming sha, move,
  then `mise deps uv` and `mise deps bun` (warn-only, as `pr:finish`; on every sync the `mac` target runs, so a failed
  refresh is retried). The checks live once in
  `tasks/py/main_checkout_ff.py`, shared with `pr:finish`. A drift retry moves the checkout to the retried tip the same way.
  The merge is never killed mid-write: a SIGTERM or Ctrl-C (a pitchfork restart, a lease kill) waits for it to finish,
  then stops the run, so no stale `index.lock` or half-written tree is left. A stale `index.lock` found later is named in
  the refusal.
- **Lock reaper:** `unix/home/.config/mise/lib/lock_reaper.py` runs at the start of every foreground lock-step `run`
  and of every background runner (started by `sync:all --trigger`, `pr:land` and the `sync-watch` cron), before the
  sync starts git (never for `--status`, never in a guest), and at the start of `pr:land`, and `maintenance:daily` runs it as `host:lock-reap` (owner ruling
  2026-12-20, #1117). It removes only what the kernel proves unheld: `lease sweep`; a git `index.lock`, `HEAD.lock`,
  `ORIG_HEAD.lock`, `packed-refs.lock` or `refs/**/*.lock` older than an hour that no process has open while no git
  process runs in that repo (kept whenever the process view is incomplete: `/proc` with `hidepid`, or a git pid that
  `ps` lists and `lsof` cannot place); and `scratchdaemon-*` lock-probe directories whose `*.flock` files are all free. A RETAINED
  project-lock marker of a real daemon is never removed (it means the guest state is unverified) and is printed with the
  command that clears it. A reaper failure prints a WARNING and the sync or land continues.
- **Main CI gate:** otherwise only a sha whose `ci.yml` push run on `main` (found by `head_sha`, read-only `gh api`) concluded
  `success` is synced. Running, queued or missing: wait, coalescing to the newest sha. Cancelled by a newer merge: wait for
  the newer sha. Red or timed out (`DOTFILES_LOCKSTEP_CI_TIMEOUT`): write a `skipped` receipt and a loud warning, no sync.
  `DOTFILES_LOCKSTEP_REQUIRE_CI=0` bypasses the gate and the receipt records `ci_gate: bypassed`. The runner passes the
  verified sha as `run --sha`; `run` exits 76 without syncing when `origin/main` has moved since.
- **Receipt and state:** `~/.local/state/dotfiles-v2/lockstep/` (`$XDG_STATE_HOME`; the runner, `--status`, the
  `lockstep-sync` doctor check and `sync_red` all resolve it through one function, `state_dir()`). `runner.log` rotates to
  `runner.log.1` past 8 MiB. A `runner.lock` that exists but cannot be probed reports "cannot tell whether a lock-step
  runner is alive" and fails the doctor check, never "no runner is alive". The state directory holds `last.json`,
  `receipts/<run_id>.json` (schema `schemas/lockstep_receipt.schema.json`) and per-run logs. Only an `ok` run on
  `main` that covers all five fixed targets without `--targets` updates `last-success.json`. Deliberately held targets
  count toward coverage. The receipt lists them under `held` and `sync:all --status` prints `held: ctr-mac`.
  `pc:sync`, `container:sync` and `vm:sync` take `--sha <40-hex>` and the runner passes the verified sha to
  each: the leaf checks out exactly that commit (it must be an ancestor of `origin/<ref>`, else the leaf fails closed; a checkout already past it, e.g. after `*:up`, stays put), even
  when `origin` has moved on; without `--sha` they track the branch tip as before. Status `synced-unverified` is the
  defensive path: the main checkout the `mac` target syncs from is not at the verified sha, or a drift retry ran a target at
  a newer tip (`synced_sha` names that commit; receipt note only). A target whose rollout passed and whose only health failure is the doctor's `drift: checkout is ...` row (origin/<ref> moved while it
  synced) is re-resolved and retried once at the new tip (a sha-pinned run only follows a tip whose main CI is green;
  otherwise the dirty marker below covers it); any other failure is never retried. A moved `origin/<ref>` just re-dirties the marker so the runner CI-gates and syncs the newer tip. Read it with
  `mise run sync:all --status`.
- **Pause switch:** To hold a target for a merge, run `mise run sync:hold --on`. Sanctioned commands honour only
  the hold file (`<state>/hold`) that this command writes. Run `mise run sync:hold --off` from the main
  checkout to clear it and start catch-up. Like `mise run sync:all --trigger`, it refuses a linked
  worktree before changing the hold or any pending sync.
  `DOTFILES_LOCKSTEP_HOLD=1` affects only a sync process that receives it directly. `dotfiles-sanctioned` drops the variable.
  By default, `--on` holds `pc` and `ctr-pc` (which drives Docker on `pc`). An empty hold file also holds both targets.
  Holding just `pc` with `--targets pc` also holds `ctr-pc` and every project guest on that host.
  Use `--targets` to select other targets and `--reason` to record why. Other targets still sync. An otherwise successful
  run is `ok`, so `last-success` advances and the age/behind warnings stop. The receipt lists `held` and the runner
  reports `HELD`. A run where every target is held is `partial`.
- **Merge proof (#939, #963, #1589).** `mise run sync:red` and `pr:finish` check the rollout against the live remote head.
  During a run they require that run's own rollout receipt, including every discovered project guest. An older
  success cannot stand in for a missing verdict. Health can still be running. If main's push run was unfinished, unreadable or
  not visible at the rollout verdict, a job in it can still fail: merges then wait until the read at the end of health
  settles it or the runner releases its lock. A sync started by hand or with the CI gate bypassed never reads the push run,
  so merges always wait for its lock. Once the runner releases its lock,
  only the completed receipts count, even if an abrupt exit left `runner.json` on disk.
  Only `ok` with every fixed target and every discovered project guest `ok` or explicitly `held` passes; it reads each
  target's rollout verdict only, so a red health verdict never blocks a merge. The verdict lists holds.
  When the same commit has failed twice, `tasks/py/tell_owner.py` sends one message to the owner's phone through pc's
  `hw-notify` (a macOS notification if that fails), and one more when `main` is good again. A red health verdict sends
  nothing. The hourly `maintenance:daily` timers also report a pc checkout behind `main` or a pc out of reach for more
  than 6 hours, and a failed last run of `mise-upgrade.yml` or `health.yml`. The `sync-notice-route`
  doctor check proves the route and fails when the hourly run has not ended well for 12 hours. Recovering from red
  always costs a full sync. A successful `--targets` run skips project discovery and cannot clear a failure, even if it lists all five fixed targets.
  A newer `partial` or `synced-unverified` run blocks even with explicit targets. Run `mise run sync:all` from the up-to-date main checkout.
  The `sync-red` doctor check skips guests and hosts without local sync history. It warns while a runner is live.
  The standalone `sync:red` command exits nonzero until it can prove the rollout.
  During health, a lead override still has to name the last **finished** red run (D155).
  A red rollout becomes eligible only when its completed receipt is published.
  After main advances, the post-land doctor can flag stale proof before the next sync starts.
  See [the merge gate](pr-finish.md#pr-finish) for the override and revert path.
- **Doctor:** the `lockstep-sync` check FAILS when the last all-target sync is more than
  `DOTFILES_LOCKSTEP_MAX_MERGES` (3) merges or `DOTFILES_LOCKSTEP_MAX_HOURS` (24) hours behind `origin/main` (it only warns while
  a runner is live, because the doctors that run inside a sync would otherwise fail the sync that clears the lag). It warns when a target
  failed, when a target is held, or when a pending sync has no runner. `pr:land` prints the same lines before it triggers the next sync. It
  fails when the lock-step state directory exists but holds no successful all-target sync, and stays silent only where `sync:all` never ran (no state directory).
- **Sudoers validation.** Inside the Tart guest, `vm:up` and `vm:sync` check sudoers before editing login profiles.
  When a pinned revision predates the helper, `vm:sync` leaves system files alone. A missing tracked helper
  stops the sync. Full `vm:up` requires a revision with the helper because it applies system files.
  The helper requires noninteractive sudo and corrects
  [the image's 0640 mode](https://github.com/cirruslabs/macos-image-templates/issues/402) on `admin-nopasswd` to 0440
  without rewriting it. It checks the full policy with `visudo -c`, stages the declared HOME rule as root:wheel 0440
  and checks that file with `visudo -c -f` before renaming it to `/etc/sudoers.d/dotfiles-v2-set-home`. If the final
  policy check fails, the same privileged process restores the previous file or removes the new one, then checks again.
  Inspect `sudo -n visudo -c` in the guest on failure. If `/etc/sudoers.d/dotfiles-v2-set-home.lock` remains,
  check for an active writer and inspect the adjacent staging directory for a previous policy before recovery.
  Routine sync leaves other system files, services and launchd alone. The Mac host still needs the one-time owner apply.
- **System files.** `pc:sync` runs `--only dotfiles,tools,task`. System files, services and the
  firewall change only through `pc:apply-system` (`--apply`, plus `--allow-runner-change` when runner content changes and every slot is idle).
  A pending one fails the pc target's `bootstrap-status` and `bootstrap-plan` doctor rows in the sync, and `mise run pc:apply-system` previews it.
- **Auto trigger (event source):** nothing has to land through `pr:land` any more. The `sync-watch` pitchfork cron (every
  5 minutes, `unix/home/.config/pitchfork/config.toml`, Mac host) runs `mise run sync:watch`: one `git ls-remote origin main`;
  when `main` moved it appends a `dev.dotfiles-v2.main.changed` event (CloudEvents JSON: `data.sha`, `data.previous_sha`) and,
  unless that sha is already covered, calls `sync:all --trigger` (coalesced, CI-gated). The watcher ignores older
  `last-success.json` entries marked `explicit_targets` because those runs skipped project discovery. If the watcher
  already saw a successful commit before receipts recorded `ci_gate`, the event tick stays idle. The
  `sync-watch-fallback` cron (every 2 hours) checks CI coverage even for that commit and retries a failed
  run. Latency for any merge to `main`, landed or not: the sync starts within 5 minutes, then waits for that sha's main CI;
  a failed run is retried within 2 hours (event mode never retriggers a sha it already triggered). `mise run sync:now` is the on-demand one-liner (`sync:watch --force`). `gh event listen` only streams pull-request
  resources, so it cannot see a push to `main`; a GitHub webhook needs a public ingress and a secret (owner step, not done).
  Subscribe without touching the producer: `tail -F ~/.local/state/dotfiles-v2/events/events.jsonl`, or drop an executable in
  `~/.config/dotfiles-v2/hooks/dev.dotfiles-v2.main.changed.d/` (or `all.d/`); it gets the event JSON on stdin, a 30 s limit, and
  a failing hook never blocks the sync (`tasks/py/event_source.py`; the harness release watcher reuses `emit()`).

## Known limits (follow-up)

A manual `sync:all` takes the same runner lock and skips the gate slot. It pins no SHA. Its `rollout-verify` checks
each target against the SHA the run resolved.
