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
| `protected` | Never touched by any automation. Its absence is drift. `cs-guest` is the only one. |

Anything the registry does not declare is drift. An interactive `host:reclaim --apply` may remove it,
or an ephemeral object, once it is unused and older than the retention window. Persistent and
protected declarations always shield.

## Commands

| Command | What it does |
|---|---|
| `mise run fleet:status --target all` | Probes the Mac, pc and the VM concurrently through mise's own parallel runner (`mise run -j 3 ... :::` with `--report-file`; output is grouped per target and each target's exit code is exact). Reports disk use, Docker's own reclaimable sizes and drift. Exits 1 if a target is unreachable or a disk is at or above the fail threshold. Run it from the Mac. |
| `mise run host:reclaim` | Dry run on this host. Lists every prune command, and the objects it would remove where the tool can preview them. |
| `mise run host:reclaim --target all --apply` | Fans out the same way: the Mac leaf runs locally, the pc leaf runs `host:reclaim` over ssh, and the VM leaf runs it through `tart exec`. |
| `mise run host:reclaim --include-volumes --apply` | Also removes unused volumes the registry does not declare. Volumes hold state, so this flag is never scheduled. |

## Retention policy (`retention` in the registry)

`host:reclaim` calls only built-in tools:

- **Containers:** `docker rm` removes stopped containers not declared persistent or protected, once they are older than `container_exited_days`.
- **Dangling images:** `docker image prune --filter until=24h`.
- **Unused images:** `docker rmi` removes images not declared persistent or protected that no container uses (by full image ID from `docker inspect`), once they are older than `image_unused_days`. An image pulled by digest only (tag `<none>`) is removed by ID.
- **BuildKit cache:** `docker buildx prune` runs twice with `--filter type!=exec.cachemount`, so the apt and downloads-cas cache mounts always survive. The first run applies `--filter until=<build_cache_keep_hours>h`. The second applies the size cap `--max-used-space <build_cache_max_used_gb>gb`.
- **Tart:** `tart prune --entries caches --older-than <tart_cache_older_than_days>`. Local VMs (`--entries vms`) are never pruned.
- **mise:** `mise cache prune`. There is no `mise prune`: `host:prune` owns it, and a running build may use an undeclared tool.
- **uv:** `uv cache prune` with `UV_LOCK_TIMEOUT=60`. A busy cache is skipped until the next run. It never runs with `--force`.
- **npm:** `npm cache verify`.

## Schedule

`host:reclaim --scheduled` applies on the local host only and reclaims **caches only** (owner
decision, 2026-12-01): dangling images, BuildKit, Tart caches and the mise, uv and npm caches. It
reports, but never removes, undeclared containers, images and volumes; remove those with an
interactive `host:reclaim --apply`. It exits 0 inside a dev container or when the checkout has no
`.venv`, and fails when Docker is unreachable on a host the registry declares Docker workloads for.
Every status and reclaim run is also logged as JSONL under
`$XDG_STATE_HOME/dotfiles-v2/fleet/`.

| Host | Declared in | When |
|---|---|---|
| Mac host and VM | `unix/home/.config/pitchfork/config.toml` (`[daemons.host-reclaim]`, cron) | Daily at 04:41 |
| pc | `unix/home/.config/mise/config.pc.toml` (`host-reclaim` and `host-reclaim-timer`, installed as `~/.config/systemd/user/dev.mise.host-reclaim.{service,timer}` by `pc:apply-system`) | 30 min after boot, then daily |

## Doctor checks (live host only, skipped under `DOTFILES_DOCTOR_SCOPE=repo`)

- **`disk-pressure`** warns at `disk_warn_percent` (85%) and fails at `disk_fail_percent` (95%). It checks the data volume: `/System/Volumes/Data` on macOS, `/` on pc. The message names Docker's reclaimable sizes and the exact `host:reclaim` command.
- **`fleet-drift`** is warn-only and always passes. It lists undeclared workloads and declared ones that are missing.

## Docker Desktop: how freed space returns to the Mac

Docker Desktop stores everything in the sparse file `Docker.raw`. Deleting images, containers or build
cache frees blocks inside the VM. Docker Desktop then returns them to macOS by itself, which can take a
few minutes. Measure the real size with `du -h Docker.raw`; `ls` shows only the logical maximum.

- To cap the file, set **Settings → Resources → Advanced → Disk usage limit** in Docker Desktop.
- Never run the `--privileged` `docker/desktop-reclaim-space` container.
- Files deleted inside a running container are not returned this way. Remove the container or image instead.
