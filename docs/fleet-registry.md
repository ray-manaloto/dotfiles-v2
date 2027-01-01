# Fleet registry, drift and disk reclaim

`unix/home/.config/mise/assets/fleet-registry.json` declares every long-running workload that should
exist on the Mac host, pc and the Tart VM, plus the retention policy for reclaiming disk. The schema
is `schemas/fleet_registry.schema.json`.

## Lifecycles

Each workload is a container, image, volume or Tart VM on one host. Its `name` is an exact name or an
fnmatch glob (`pc-x86-*`). For an image, the name is a repository, optionally with a tag.

| Lifecycle | Meaning |
|---|---|
| `persistent` | Should exist. Its absence is drift. |
| `ephemeral` | Comes and goes, such as CI runners, throwaway builds and base images. Never drift. Old, unused copies are still reclaimed. |
| `protected` | Automation leaves it alone. Its absence is drift unless the declaration is optional. |

Anything the registry does not declare is drift. An interactive `host:reclaim --apply` may remove it,
or an ephemeral object, when the per-type rule below allows it. Persistent and protected
declarations always shield, whatever their order in the file: when several declarations match a
name, the shielding one wins. A declared container counts as present for drift whether it is
running or stopped.

Fixed members of a stack are declared by exact name (each pc-hub container and volume, and the
seven `dotfiles-v2-*` data volumes per host), so a missing one shows as drift. The stack itself is
built from `ray-manaloto/pc-hub`; the registry only describes what should exist on the hosts. A declaration with
`"optional": true` (the pc hub's telemetry-profile containers and images) is never reported
missing, because the hub's default mode runs without it, but it still shields from reclaim. Globs are for families whose membership varies (`pc-x86-*`, `gha-*`).

The registry covers Docker objects and Tart VMs. Native services, such as `tailscaled` in the VM,
are covered by their own doctor checks (`docs/mise-services.md`), not by this registry.

## Host identity

`host:reclaim` and `fleet:status --target host` act on the local machine only when it provably is a
fleet host: the Mac is bare metal (`kern.hv_vmm_present` is 0); the VM is a macOS guest that also
has `~/.config/dotfiles-v2/vm-env.sh`; pc is a non-container Linux host that also has
`~/.config/dotfiles-v2/pc-env.sh`. Both markers are written by their bootstraps. Any other machine,
including any other macOS guest, is not a fleet host, and a scheduled run there
skips.

## Commands

| Command | What it does |
|---|---|
| `mise run fleet:status --target all` | Probes the Mac, pc and the VM concurrently through mise's own parallel runner (`mise run -j 3 ... :::` with `--report-file`; output is grouped per target and each target's exit code is exact). Reports disk use, Docker's own reclaimable sizes and drift. Exits 1 if a target is unreachable or a disk is at or above the fail threshold. Run it from the Mac. |
| `mise run host:reclaim` | Dry run on this host. Lists every prune command, and the objects it would remove where the tool can preview them. |
| `mise run host:reclaim --target all --apply` | Fans out the same way: the Mac leaf runs locally, the pc leaf runs `host:reclaim` over ssh, and the VM leaf runs it through `tart exec`. Leaves resolve `host:reclaim` from the same mise config dir as the invoking task. Each remote leaf is told which host it must be (`--target pc` or `--target vm`) and refuses before planning if it is not that machine. A remote leaf counts as successful only when it exits 0 and returns exactly one report for its own target and mode; a matching report from a failed leaf is still shown, so you can see which actions ran. `--registry` is refused here and for any remote target, because each remote leaf applies its own installed registry. |
| `mise run host:reclaim --include-volumes --apply` | Also removes unused volumes the registry does not declare. Volumes hold state, so this flag is never scheduled. |

## Retention policy (`retention` in the registry)

`host:reclaim` calls only built-in tools:

Every Docker and BuildKit command is pinned to the target's own context and builder
(`desktop-linux` on the Mac, `default` on pc) and runs with `DOCKER_HOST`, `DOCKER_CONTEXT`,
`DOCKER_TLS_VERIFY`, `DOCKER_CERT_PATH`, `DOCKER_CONFIG`, `BUILDX_CONFIG` and `BUILDX_BUILDER`
cleared, because `DOCKER_HOST` overrides even an explicit `--context default` and a context name
resolves through `DOCKER_CONFIG`. Before planning, the context must resolve to the host's own
engine socket (`~/.docker/run/docker.sock` on the Mac, `/var/run/docker.sock` on pc) and the
builder must be that context's own `docker`-driver builder. Otherwise an interactive run stops,
and a scheduled run skips all Docker and BuildKit work with a note. An ambient endpoint or
`docker buildx use` cannot redirect inventory or prunes.

Just before each removal runs, `--apply` re-reads what it is about to delete. It keeps an image
whose tags changed since planning (for example, a persistent tag added by a concurrent build) and
a volume created within the last day (for example, a same-named replacement), noting how many it
kept. If that re-read fails for any reason other than the object being gone, the removal fails
instead of running. ID lists go to Docker in batches of 100. A `docker inspect` failure is tolerated only when
every error says the object no longer exists; anything else stops the plan. On a scheduled run an
incomplete inventory only skips the report-only rules, and the cache prunes still run. Containers
are candidates only in the `exited`, `dead` or `created` state with a real name and ID.

On the Mac and pc the registry protects containers named `before-YYYYMMDD-<name>` (eight digits and a nonempty name).
These rollback copies are optional. Reclaim names each stopped copy as set aside, including with `--target all`.
Only the owner can approve removal by name. Even a stopped container keeps its image in use and its volumes out of
the unused list, including with `--include-volumes`. A name like `before-something` follows the usual rules.

- **Containers:** `docker rm <full ID>` removes stopped containers not declared persistent or protected, once they exited (`State.FinishedAt`) more than `container_exited_days` ago. Removal by ID means a same-named replacement is never the one removed. A container that never started has no exit time, so it is never selected; remove it by hand. A container removed while the plan is being built is simply dropped from it. <!-- env-policy: ok reclaim acts per resource kind, a mechanism -->
- **Dangling images:** `docker rmi <ID>...` removes untagged images older than 24h that no container uses. There is no daemon-wide `docker image prune`. Docker refuses to remove a dangling image that is still the parent of a tagged one; that action then shows as failed, and the rest of the run continues.
- **Unused images:** `docker rmi <full image ID>` removes an image only when no container uses it, none of its references is declared persistent or protected, and every reference is older than `image_unused_days`. Removal goes by ID, never by `repo:tag`, so a tag that moves to a fresh build between planning and apply never takes the new image with it. Without `-f`, Docker refuses an ID still referenced by more than one repository.
- **BuildKit cache:** `docker buildx prune` runs twice with `--filter type!=exec.cachemount`, so the apt and downloads-cas cache mounts always survive. The first run applies `--filter until=<build_cache_keep_hours>h`. The second applies the size cap `--max-used-space <build_cache_max_used_gb>gb`. The cap is a hard bound: when the cache is still over it, BuildKit removes the least recently used records, which can include records younger than the age window. It runs on an interactive `--apply`, and on a scheduled run only with `--enforce-cap`, only at or above `disk_warn_percent`, and only when `docker buildx du` reports the cache over the cap (both re-checked right before the scheduled cap runs, after the earlier prunes). The cap takes the `docker-build` lock wherever a build site holds it (the Mac and VM Docker Desktop builds go through `mac_build_guard`), and a busy lock skips it until the next run; the report names the reason. No pc build site holds that lock (pc builds run from another HOME or inside dev containers), so the cap there runs without it.
- **Volumes:** removed only with `--include-volumes`, and only when unused and undeclared. There is no age test, which is why this needs the explicit flag.
- **Tart:** `tart prune --entries caches --older-than <tart_cache_older_than_days>`. Local VMs (`--entries vms`) are never pruned.
- **mise:** `mise cache prune -v`. A failure keeps the first real error line as the note and the stderr tail
  (stderr first, URL credentials masked), so the cause of the next failure is on record; the 2026-12-02
  failure kept only mise's closing hint, so its root cause is not proven. There is no `mise prune`: `host:prune` owns it, and a running build may use an undeclared tool.
- **uv:** `uv cache prune` with `UV_LOCK_TIMEOUT=300` (uv's own default; 60 seconds skipped the 2026-12-02 run). A cache still busy after that is skipped until the next run. It never runs with `--force`.
- **npm:** `npm cache verify`.

**What an applied run reports.** Each action that ran records `freed_bytes`, the change in the data volume's free
space across it (negative when something else wrote meanwhile), and the report records the total from `disk_before` to
`disk_after`; the text output prints both. A failed action keeps the last 20 lines of its output (`output_tail`, printed
under the action) and uses the first real error line as its note. Before 2026-12-02 the note was the output's last line,
which for mise is always its `Run with --verbose` footer, so the 04:41 `mise cache prune` failure that day lost its cause.

## Schedule

`host:reclaim --scheduled` applies on the local host only and reclaims **caches only** (owner <!-- env-policy: ok reclaim acts on the local machine's caches, a mechanism -->
decisions, 2026-12-01): BuildKit records past the age bound, Tart caches and the mise, uv and npm
caches. The BuildKit size cap runs on an interactive `--apply`, because it can take recently
used layers that the next large image build needs; a scheduled run enforces it only with
`--enforce-cap` (the Mac/VM schedule passes it), only when the data volume is at or above
`disk_warn_percent`, and only when the cache is over the cap (both re-checked right before the cap
runs, after the earlier prunes), under the `docker-build` lock that
Mac build sites hold through `mac_build_guard`, so a running build makes it skip instead of evicting
warm layers. The pc timer passes it too and runs hourly (#869, owner ruling 2026-12-20): pc builds run from
another HOME or inside dev containers and share no lock with pc's reclaim, so a cap there can cost a running build
warmth, never correctness; below `disk_warn_percent` the hourly run is a cheap check. `--cap-now` drops the disk-level
condition (the cache must still be over the cap); only `pc:update` passes it, between stopping the containers and
`omarchy update`, so the nightly snapshot captures a trimmed cache. Drop that step once the `pc-containerd-subvolume`
row is green. It removes no
container, image or volume of any kind, dangling images included. Its report lists the removal
candidates an interactive `host:reclaim --apply` would take; for the full inventory and drift, run
`fleet:status`. It exits 0 inside a dev container or on a machine that is not a fleet host (see
Host identity). On a fleet host it fails when the checkout has no `.venv` or when Docker is
unreachable on a host the registry declares Docker workloads for, so a broken schedule shows up as
a failed run rather than a silent no-op. Every status and reclaim run is also logged as JSONL under
`$XDG_STATE_HOME/dotfiles-v2/fleet/`.

| Host | Declared in | When |
|---|---|---|
| Mac host and VM | `unix/home/.config/pitchfork/config.toml` (`[daemons.host-reclaim]`, cron) | Daily at 04:41 |
| pc | `unix/home/.config/mise/config.pc.toml` (`host-reclaim` and `host-reclaim-timer`, installed as `~/.config/systemd/user/dev.mise.host-reclaim.service` and `dev.mise.host-reclaim-timer.timer` by `pc:apply-system`); pc renders the pitchfork config as a template that leaves `[daemons.host-reclaim]` out, so systemd is its only scheduler | Hourly at :37 (+ up to 5 min), `Persistent=true` |

### Event-driven and native BuildKit cleanup on pc (#869)

- **After every image build.** The lock-step sync (`ctr-mac`, `ctr-pc`) and `container:up --project` on pc run
  `tasks/py/build_cache_cleanup.py`: `buildx prune --max-used-space` (pc: `build_cache_max_used_gb` with
  `exec.cachemount` records kept, skipped while any record is in use; Mac: 20 GB as before), then `image rm` of the
  image the build replaced, only when it is dangling and no container uses it.
- **The image a container was started from stays.** With containerd's image store a build that names its image drops
  the one that had the name until then, even while a container uses it (moby/moby#48907, closed without a fix). So
  `container:up` builds without a name and moves the tag with `docker tag`, which keeps the old image untagged. Then,
  and again after a replaced container is gone, it removes the old image as `moby-dangling@<image ID>` without force:
  Docker refuses while a container was started from it, and an image with a name isn't found that way.
  `moby-dangling` is Docker's own, undocumented name. If it changes, `container:up` warns and old images stay longer.
  Each image gets one chance to be removed. An untagged one stays if a run is cut off after the build, if Docker
  doesn't answer at that moment, or if its container is a failed candidate that is removed later. Until #1927 is done
  `host:reclaim` neither lists nor removes those on the containerd store (`docker image ls --filter dangling=true`
  shows them).
  The row `guest-image-present` reports a container without its image.
- **Declared GC.** `config.pc.toml` declares `/etc/docker/daemon.json` with `builder.gc` (reserve 30GB, max 80GB =
  the registry cap, min-free 100GB). It is runner-affecting: apply it with
  `mise run pc:apply-system --apply --allow-runner-change` while the slots are idle; dockerd reads it at start, so
  restart dockerd in a drained window. The live row `buildkit-gc-policy` compares `docker buildx inspect` with it.

### Maintenance umbrella

`maintenance:daily` runs `host:prune --apply`, `agentsview:maintenance --scheduled`
(prune, then `db compact` when something was pruned) and `host:lock-reap` (kernel-proven lock cleanup, see "Lock reaper" in
`docs/shipping/lockstep-sync.md`) on the fleet host. `DOTFILES_AGENTSVIEW_RETENTION_DAYS` holds each machine's limit: 365 days in
`config.pc.toml`, 90 in `config.macos.toml` (D288). On `pc` the hub owns the archive, so the clean-up stops the hub's systemd
unit: at most once a week, from 02:00 to 05:00, under the Omarchy update lock, and only when a session is past the limit.
One that could not run prints `DUE`, which `maintenance-last-run` repeats as a warning; after two weeks it fails the run. It also runs the read-only
`gh:login-check` (owner `gh` login scopes and email probe, `docs/secrets.md`), so a narrowed or expired login fails the
day's run. On the Mac host its `host:compose` step retries a compose update that could not be downloaded, and its `host:packages` step upgrades the declared Homebrew packages
(`docs/mise-services.md`). Every fleet host also runs `codex:remote-plugins-check --scheduled`, which checks declared
remote Codex plugins with `--force-remote` (40-minute per-target limit for the ~360 MB catalog) on the host and then on
each running `dotfiles-v2`/`proj-*` container strictly one after the other, so account-side disablement or removal still
surfaces even though routine syncs read local install records (#1302). Its last step, `host:mise-update --apply`, moves
mise itself to the newest release there and in the same containers (D407, `docs/deps/upgrade-prs.md`). The Mac/VM pitchfork cron and the pc systemd timer both fire **hourly**; the runner
(`lib/maintenance_daily.py`) takes a lock and runs only when due: the last successful applying run is
at least 20h old and older than the latest `DOTFILES_MAINTENANCE_HOUR` slot (`tasks/maintenance/daily`,
staggered by default as `2` on pc, `4` on Mac, `5` on the VM so fleet hosts do not run remote catalog <!-- env-policy: ok staggered maintenance hours serialize fleet catalog downloads over one line -->
reads concurrently; `DOTFILES_MAINTENANCE_HOUR` overrides). A Mac asleep at 04:00 therefore catches up on wake and drifts back to
04:00 the next day, a failed run retries 6h later, and pc's duplicate trigger is a no-op. Every leaf
runs even when an earlier one fails. The deadline for exit and output from descendants is 30 minutes,
two hours for `agentsview:maintenance`, or three hours for `codex:remote-plugins-check`. After TERM the group has up to five seconds for cleanup,
or five minutes for AgentsView hub recovery. A timeout records exit 124 and the next step runs.
Each run (preview or apply) appends one record to
`~/.local/state/dotfiles-v2/maintenance/maintenance-daily.log.jsonl` with each step's exit code,
last output lines and fix; `host:reclaim` keeps its own record in `fleet/host-reclaim.log.jsonl`.
The doctor row `maintenance-last-run` fails on a fleet host when this host's last applying run of
either job failed or is older than 26h, naming the step and its fix; `mise-cache-writable` fails when
the last pass over the mise cache found an entry another user owns (left by a past mise run under sudo) or a directory it cannot
read, and prints the line that repairs it and makes a new pass. An entry that vanishes mid-scan passes (#1861).
Such entries no longer fail the cleanup itself (#1118): when the mise cache prune stops on them, `host:reclaim`
records the action as skipped and `host:prune` prints a `WARN`, both naming the entries and the same fix.
macOS sudo keeps the caller's HOME, so `config.macos.toml` installs `/etc/sudoers.d/dotfiles-v2-set-home`
(`Defaults always_set_home`, as Linux sudo already behaves) and the row `sudo-resets-home` fails while it is
missing; the hk step `sudo-mise-home` refuses any new sudo that runs mise without `-H` or a `HOME=`.
A command wrapper that only a clone of someone else's repository declares comes back with every `mise reshim`,
because mise rebuilds the wrappers of all configs it has loaded. `host:prune` therefore runs `mise trust --ignore`
on that config and then removes the wrapper. After that `mise run` in that clone fails, `mise env` and `mise ls`
leave its config out without an error, and `mise prune` may remove tool versions that only that clone selects (#1606).
To use mise there, set `MISE_TRUSTED_CONFIG_PATHS=<folder>` for that one command; the next reshim drops the wrapper
again. Do not add a stranger's clone to the `trusted_config_paths` setting: `host:trust` makes every folder in it
trusted for agy too. After a plain `mise trust <config>` the next prune ignores it again. When the clone has no origin, when any of its
remotes is outside GitHub or under one of the owner's accounts (a copy of our own checkout, or an upstream clone
with our fork as second remote, #1716), or when `trusted_config_paths` covers the clone or cannot be read, it leaves
the config alone, prints a `SKIP` line and removes only the wrapper, which the next reshim writes again. This step never drops
mise's record of a config, because `mise prune` would then uninstall that tree's tools. The owner's accounts are the two in
`lib/project_wrappers.py`; a clone from an organization of the owner counts as someone else's.
`host:prune` also drops mise's records of configs in scratch folders (`~/dev/tmp`, `/tmp`, `/dev/shm`, `$TMPDIR` and
`~/.cache/gate-remote.*`), here and after every land (`--staging-only`), because `mise doctor` and `mise prune` read each
one. A copy is recorded again when mise runs there. One that declares a tool, version or wrapper which the global
config lacks keeps its record, and so does a file that is not mise's own TOML, such as `.tool-versions`, or that cannot
be read.
The row `tracked-configs` fails above 8,000 records and names the biggest folders (#1563).
`host:prune` moves unused scratch to Trash after 7 days (`DOTFILES_SCRATCH_RETENTION_DAYS`, D191 / #1348).
Trash entries stay for 30 days (`DOTFILES_TRASH_RETENTION_DAYS`) until #2002 is complete.
`lib/trash_retention.py` applies these limits on the Mac, pc host and VM. The host passes both limits to running
`dotfiles-v2` and `proj-*` containers in sequence via `lib/maintenance-containers.sh`.
The host skips container cleanup if the Trash limit is missing or either supplied limit is invalid.
Scratch includes `DOTFILES_SCRATCH_ROOT`,
`~/.cache/gate-remote.*`, and dev-owned container `/tmp` entries (including `/tmp/gate-*`). The scanner keeps every scratch entry
and fails if Docker does not answer although there is a trace of an engine ([rules](pc-machine-bootstrap.md)).
`host:prune` collects every failed step (`mise prune --configs`, cache prune, reshim) and exits
non-zero at the end instead of aborting the later sections. It fails closed when the native prune
probe or its reference check is blocked, so the schedule surfaces the break instead of skipping it;
`mise run host:prune --allow-prune-skip` restores exit 0 for that case on provisioning paths
(`vm:up`, `vm:sync`). The reference check is per candidate: a referenced version keeps only itself,
mise's own version-prefix links (`installs/tombi/1.11 -> ./1.11.4`) are not references, and a process
whose cwd and executable its own user cannot read (pc's `sshd-session`) holds none. The agentsview
leaf runs only the real binary (never the `session` hub wrapper), never touches `remote-mirrors`, and
fails when the daemon is incompatible or the archive needs the writable daemon upgrade (restart the
daemon).

**Activation.** The routine landing sync does not install these. After this lands, the pitchfork
daemon is picked up by `host:services` on the Mac and the VM, and the pc units need
`mise run pc:apply-system` (owner-approved, it touches systemd). Verify activation with
`pitchfork list` on the Mac and VM and `systemctl --user list-timers 'dev.mise.host-reclaim*'` on
pc, then check the next run's JSONL log.

## Doctor checks (live host only, skipped under `DOTFILES_DOCTOR_SCOPE=repo`) <!-- env-policy: ok live-machine doctor checks need the live machine, a mechanism -->

- **`disk-pressure`** warns at `disk_warn_percent` (85%) and fails at `disk_fail_percent` (95%). It checks the data volume: `/System/Volumes/Data` on macOS, `/` on pc. It reads only the disk (and `docker system df` when the level is not OK), never the full workload inventory, so a slow probe cannot push it past its doctor timeout. The message names the three largest Docker reclaimable categories, largest first, and the exact `host:reclaim` command. These are Docker's own engine totals, which can include bytes the registry shields; the per-object plan from `host:reclaim` is authoritative, and the Tart and tool caches publish no size estimate.
- **Resume guard:** `gate:slot` (exit 73) refuses to start at or above `disk_fail_percent`, naming the
  free GiB and the `host:reclaim` steps (`docs/pr-shipping-protocol.md`, Shared gate slots).
- **`fleet-drift`** is warn-only and always passes. It lists undeclared workloads and declared ones that are missing.

## Docker Desktop: how freed space returns to the Mac

Docker Desktop stores everything in the sparse file `Docker.raw`. Deleting images, containers or build
cache frees blocks inside the VM. Docker Desktop then returns them to macOS by itself, which can take a
few minutes. Measure the real size with `du -h Docker.raw`; `ls` shows only the logical maximum.

- **Do not lower the Disk usage limit as a routine cap.** In Docker Desktop, reducing **Settings → Resources → Advanced → Disk usage limit** deletes the current disk image, with every container, image, volume and build cache in it. Treat it as a separate destructive operation that needs a backup and a plan to restore. Raising the limit is safe.
- Never run the `--privileged` `docker/desktop-reclaim-space` container.
- Files deleted inside a running container are not returned this way. Remove the container or image instead.
