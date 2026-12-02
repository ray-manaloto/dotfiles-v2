# PC machine bootstrap

The November 25, 2026 Option A cutover moved pc's machine bootstrap to
dotfiles-v2. The canonical declaration is
[`config.pc.toml`](../unix/home/.config/mise/config.pc.toml) in the
`linux,pc` environment. The former cpp-standard `mise.pc.toml` is retired
as a source of host configuration. cpp-standard was sunset on November 27,
2026, and nothing on pc is maintained from it. Its compiler-runner files on
pc (`/etc/gha-runner/cpp-compiler` and the `cpp-standard-amd64` runner
group) are legacy: do not extend them. This repository is the source of
truth for the runner launcher (guest secrets: `docs/secrets.md`).

Run `mise run pc:doctor` to check bootstrap drift, live kernel settings,
the Docker `--privileged` flag, CDI, pending updates, and runner firewall. The
apt-cache exception is a UFW forward rule under `ufw-user-forward`.
The pinned mise firewall backend supports host input and output rules.
Keep the existing forward exception in UFW and use the doctor to verify it.

Before changing the runner firewall or launcher, let the guarded `pc:apply-system` task
check that jobs are idle, stop the active runner slots, apply the reviewed
file changes, and restore the slots it stopped. Leave services running for
the task to inventory unless you intend to retire them. Recheck the fence after applying.
The declarations leave service restarts explicit. NVIDIA supplies
its refresh units with the toolkit package. Its settled CDI specification
lives under `/run/cdi`.

## Heavy CI on pc

Lint, Gates, and Tests and Bootstrap Convergence use GitHub-hosted runners by
default. The repository variable `PC_GATE_RUNNER=<qualified-full-workflow-sha>`
opts eligible jobs into the `dotfiles-v2-gates-v1` label only when the
hosted policy check observes the same GitHub `job.workflow_sha`. The owner (`sortakool`, including
subscription agents using that account) and Renovate may trigger jobs. Both
the original actor and the actor requesting a rerun must be allowed. A pull
request also needs an allowed author and a head in this repository. Pushes
must target main, and manual dispatches must target a branch. Other events
and contributors use hosted CI.

The JIT runner image must provide `bash` and `jq` on `PATH`: the runner invokes
the job-start admission hook with Bash, and the hook validates the event JSON
with `jq`. Include both in the disposable runner image and verify they are
available before registering a runner. At idle expiry, the launcher and
job-start hook claim the same directory in the fresh runner home. An admitted
job gets its 25-minute workflow allowance plus one minute to report its result.

Before enabling routing for a newly qualified workflow SHA:

1. Audit the organization runner groups, their selected repositories, workflow
   restrictions, public access and runner membership. Keep this repository
   outside shared pc groups. Check fork approval is `all_external_contributors`.
2. Apply the reviewed pc declarations during a runner maintenance window using
   the guarded `pc:apply-system` procedure below. On a systemd cgroup v2 host,
   `ghajobs.slice` caps the combined slot containers at 12 logical CPUs and
   32 GiB RAM with zero swap. On the 24-thread, 62 GiB pc this leaves 12
   threads of CPU capacity and about 30 GiB for embedding and other host work.
   Each slot's individual CPU, memory and PID limits still apply. Budget
   the sum of per-slot memory limits in `/etc/gha-runner/runner.json` against
   the 32 GiB ceiling, including the new slot and every service declared
   running in `unix/home/.config/mise/config.pc.toml`. Before applying, reduce
   the configured per-slot limits to fit. The `runner-memory-budget` check in
   `pc:doctor` fails while the enabled or active slots' limits exceed 32 GiB.
   To retire a slot, set its desired
   state to stopped and disabled in the managed configuration, drain its work
   and stop it before the guarded apply. The apply restores slots that were
   active at the start of its drain.
3. Create the organization group `dotfiles-v2-ci`. Select only
   `ray-manaloto/dotfiles-v2`, allow public repositories and restrict workflows
   to `ray-manaloto/dotfiles-v2/.github/workflows/pc-gates.yml@<sha>`.
   Use the full commit SHA from the CI caller. The organization App needs
   self-hosted runner management and access to read the group's policy and
   selected repository. Run `gha-slot slot add dotfiles-v2 --scope org
   --group-id <id> --cpus 4 --memory 8g` to prepare a disabled slot.
   `gha-slot dry-run dotfiles-v2` shows the ID, label, slice and hook.
   Each new registration reads both group endpoints and sends the verified ID
   directly to the JIT endpoint. Each container accepts one job.
4. Run `mise run pc:qualify-once dotfiles-v2`. This unprivileged task uses
   the remote user's current `XDG_STATE_HOME` to acquire the same shared lock
   that `pc:sync` and `pc:apply-system` take exclusively, then passes the exact
   absolute path through `sudo`. The launcher independently takes a shared
   lock for the full registration and queue wait. Qualification and
   maintenance therefore cannot overlap. Direct `gha-slot once` for this
   repository is refused unless it receives the matching path from the task.
   The persistent `run` command for this repository is accepted only inside
   its matching systemd service. Verify the named runner appears online and
   idle in the dedicated group's runner list.
   On an owner-authored same-repository PR, apply the `pc-runner-deny` label.
   The qualification workflow requests the group
   directly. Check the job's scheduling message and runner assignment. Apply
   `pc-runner-allow` to call the pinned workflow with the same group and label.
   Require the permitted job to finish on the named JIT runner. A slow queue
   alone cannot establish refusal. Record both run IDs and cancel any remaining
   test job before enabling production routing. Check the job-start hook log
   and verify the container's cgroup parent and kernel limits. The hook checks
   event and actor identity before checkout.
5. The managed declaration for `gha-slot@dotfiles-v2` starts stopped and
   disabled. After both canaries pass, change that declaration to
   `state = "running"` and `enabled = true` in a reviewed change, merge it,
   sync the main checkout, then run guarded `pc:apply-system --apply
   --allow-runner-change`. The doctor inventories the service and future
   applies enforce its declared state. Verify a fresh
   runner is online in the dedicated group before setting
   `PC_GATE_RUNNER=<qualified-full-workflow-sha>`.

Before rotating the workflow pin, clear `PC_GATE_RUNNER` and keep it unset
through qualification so all revisions use hosted CI. Cancel queued pc runs
and start fresh hosted runs. Commit the reviewed workflow and update both callers and the launcher to
that commit in the same PR to protected main. CI verifies their pins and
compares the workflow blob at the pin to the proposed file. Once merged, let
jobs finish and use the guarded `pc:apply-system` procedure below to install
the reviewed launcher on pc. Let the task capture and restore the active slots.
Verify its `DOTFILES_WORKFLOW` matches the caller, then update the group
policy to the new pin. With `PC_GATE_RUNNER` still unset, run the deny and
allow canaries against a runner newly registered by that launcher, verify
both outcomes and the hook log, and record their run IDs. Set
`PC_GATE_RUNNER=<new-qualified-full-workflow-sha>` only after that
qualification passes. During a mismatch the launcher refuses
new registrations.

Routine mise and mise-action updates land in the checked-out composite action
and use the usual dependency update process. Renovate separates checkout
updates to the pinned workflow for manual review and a coordinated pin
rotation.

To return to hosted CI, clear the variable, cancel queued pc runs and start
fresh runs. GitHub queues an offline label for up to 24 hours. It has no
automatic hosted fallback for an already queued job. [GitHub runner routing](https://docs.github.com/en/actions/reference/runners/self-hosted-runners#routing-precedence-for-self-hosted-runners)

Image Build uses hosted amd64 and arm64 builders. The pc slot has no Docker
socket, and its network fence blocks host daemons. Moving amd64 image builds
requires a separately qualified, disposable BuildKit backend whose work is
also charged to the runner budget.

## Removing scratch files

Run `mise run pc:trash '~/dev/tmp/<task>'` to soft-delete a scratch path on
pc. The task runs [`pc_trash.py`](../tasks/py/pc_trash.py) on the host. The
script moves the path into `~/.local/share/Trash/files/` with a timestamp
suffix and writes a matching `.trashinfo` file, so desktop trash tools can
restore it. It resolves `~/` and relative paths against the remote home.

It refuses:

- paths outside the remote home
- top-level entries of the home, such as `~/dev`
- `~/.ssh`, `~/.gnupg`, `~/.config/fnox`, `~/.config/mise` and `~/.config/dcg`
- `~/.local/bin`, `~/.local/share/mise` and the Trash
- `~/dev/dotfiles-v2`
- anything inside or containing those paths
- paths with control characters (newline, tab, DEL), checked before connecting

Besides `/`, `$HOME` and its top-level entries, only these paths and the
dotfiles-v2 checkout are protected.

The move is a rename, so it also refuses a path on a different filesystem
from `~/.local/share/Trash`, such as a bind mount or tmpfs. Nothing is moved
in that case, and there is no copy fallback. Quote the path. If your shell expands `~` to the local home, the
task maps it back to the remote home. Add `--dry-run` to preview the move.

Agents use this task because dcg blocks `ssh pc 'mv ... Trash'`. See
[dcg upstream report drafts](dcg-upstream-reports.md).

## Cooling and hardware monitoring

The `linux,pc` bootstrap declares the NCT6775 module-load file, the NZXT H1
pump and radiator fan services, and the hardware watch and weekly heartbeat
timers. The timers start their static oneshot services. The cooling scripts
and unit files mirror the live files and have no automatic restart on file
changes. On a rebuild, verify the cooling units and tachometer readings
before putting the machine under load. The `cooling` line in `mise run pc:doctor`
checks both units and reads the pump and radiator fan speeds from hwmon.

Restore `/usr/local/sbin/hw-heartbeat`, `/usr/local/sbin/hw-notify`,
`/usr/local/bin/ntfy-qr`, and the root-only `/etc/hw-watch/ntfy-topic`
from the private machine configuration before enabling the monitoring timers
on a rebuild. These files carry host-specific notification details. Without
them, hardware watch still logs sensor readings to the journal, but phone
and desktop alerts and the weekly heartbeat are unavailable.

## Applying system files

`pc:sync` bootstraps only `dotfiles,tools,task`, and `pc:up` installs mise and then runs `pc:sync`.
Neither applies the `files`, `services` or `firewall` parts (nor `packages` or
`linux-systemd-units`), so a merged change to pc's system files does not reach the host by itself;
`mise run pc:doctor` reports it as `pc resources differ` with the command to run.

`mise run pc:apply-system` is the guarded path (`--host` selects another alias):

1. It takes the `pc-sync.lock` flock, requires a clean checkout on `main` whose HEAD is contained in
   `origin/main`, requires `~/.config/mise` linked to that checkout, and exits 4 when pc is offline.
   It never advances the checkout; run `pc:sync` first to pick up a merged change.
2. It prints `mise bootstrap plan` classified (`CHANGE`, `RUNNER`, `MANUAL`, `REFUSE`, `RESTART`) plus
   user-unit drift from `mise bootstrap linux systemd-units status --json` and the
   `--only files,services,firewall,linux-systemd-units --dry-run` output. Without `--apply` it stops here.
3. Only an allowlist of resources applies without a flag (smartd, scrutiny, disk-health, the hw-watch
   and hw-heartbeat units, the agents-secrets service and timer, the btrfs scrub timer, the cooling scripts; cooling services need the flag). Every other file, directory,
   service or firewall resource (`gha-slot*`, `gha-fence*`, `/etc/gha-runner/*`, `/etc/ufw/*`,
   `acu-trial`, docker, CDI, anything new) is runner-affecting: it is refused unless
   `--allow-runner-change` is passed, and then the task checks every `pc-x86-*` runner container for a
   `Runner.Worker` process, twice (preview and right before applying), and refuses (exit 5) while any
   slot runs a job, `docker ps` or the unit inventory fails, or any single active slot unit has no matching
   container (matched per slot, `pc-x86-<slot>-<timestamp>`). After the recheck the task stops every active
   `gha-slot@*` unit (bounded 90 s) to close job admission and starts them again on every exit path (exit 7 if one
   does not come back). Residual risk: `gha-slot` has no maintenance hook, so a job accepted between the final idle
   check and the stop completing is cancelled by the stop; it never runs beside the apply. A classifier
   crash or unknown exit code also refuses (exit 6).
4. `--apply` runs `mise bootstrap --only files`, `daemon-reload`, then
   `--only services,firewall`. When a user unit differs, the task then runs `--only linux-systemd-units`.
   This part acts on every declared user unit, so the runner guard checks all their names. Files do not notify services, so the task itself runs
   `systemctl reload-or-restart` for exactly the units that were active before and whose file changed
   (`smartd`, `scrutiny`, the `hw-watch` and `hw-heartbeat` timers), even when a later stage failed (exit 9). Restarts are queued in
   `~/.local/state/dotfiles-v2/apply-system.pending-restarts` before the files stage; a failed files stage keeps them
   queued, the next `--apply` retries them (even on a clean plan) and drops each entry only when its restart
   succeeds. It never restarts `gha-fence` or the cooling units.
5. Without a runner drain it compares every `gha-slot@*` `ActiveEnterTimestampMonotonic` before and after (exit 7 if one
   moved) and re-plans, failing with exit 8 when drift remains.

## Disk health

pc's only drive is a Sabrent Rocket 4.0 1TB NVMe (`/dev/nvme0`, btrfs on `/dev/mapper/root`). Its
lifetime `media_errors` read 2455 on 2026-11-30. btrfs device stats were all 0, the kernel log had no
I/O errors in 30 days, a full scrub found nothing, and SMART passed, so the count is treated as
historical. The accepted value is `NVME_MEDIA_ERRORS_BASELINE` in
[`disk-health.conf`](../unix/home/.config/mise/assets/pc/disk-health.conf), deployed to
`/etc/disk-health.conf`. `hw-watch` and `mise run pc:doctor` both read it.

The `linux,pc` bootstrap declares:

- **smartd:** `/etc/smartd.conf` watches `/dev/nvme0` and alerts on a critical warning, any increase
  in media errors or in the error-log count, and a temperature of 80 C or more. An alert runs
  `/usr/local/sbin/smartd-notify`, which writes to the journal (`journalctl -t smartd-notify`) and
  calls `hw-notify` when that private helper exists. Error-log entries that are only "Invalid Field in
  Command" from monitoring queries are logged as info, not alerts.
  smartd keeps no state across restarts, so an increase that happens while it is down is not alerted;
  `hw-watch` and `pc:doctor` still cover `media_errors`.
- **Scrutiny:** `scrutiny.service` runs the pinned omnibus image on the tailnet address of pc at
  `SCRUTINY_PORT` (8087), never on the LAN. It has `--device /dev/nvme0` plus `SYS_RAWIO` and
  `SYS_ADMIN` (both required for NVMe by the Scrutiny README), and no `--privileged`. Its config and
  history live in `/var/lib/scrutiny`. Renovate bumps the image tag and digest.
- **Monthly scrub:** the upstream `btrfs-scrub@-.timer` scrubs `/` once a month.

Open `http://<pc tailnet address>:8087` and read the NVMe card. The drive is healthy while the status
stays "Passed", the critical warning is 0, `Available Spare` is above its threshold, `Percentage Used`
is well below 100, and the media-error and error-log counts stay flat on the history graph. Only a
rising line matters: the lifetime totals are historical.

If `media_errors` grows (the `nvme-media-errors` line of `pc:doctor` fails, `hw-watch` logs
`ERR NVMe media_errors rose`, or smartd alerts):

1. Run `sudo btrfs device stats /` and `journalctl -k --since -30d | grep -i -E 'nvme|btrfs.*error'`.
2. Run `sudo btrfs scrub start -B /` and read `btrfs scrub status /`.
3. Check `sudo smartctl -x /dev/nvme0` for a critical warning, spare below threshold or heat.
4. If any of these show errors, back up and plan a drive replacement. If all are clean, the growth
   needs a second look before accepting it: only then raise `NVME_MEDIA_ERRORS_BASELINE`
   in `disk-health.conf` in a reviewed change.

`mise run pc:apply-system --apply` deploys these files and reload-or-restarts `smartd` or `scrutiny`
when it was already active and its file changed (see "Applying system files").
