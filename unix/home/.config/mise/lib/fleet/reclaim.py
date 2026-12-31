"""host:reclaim planning and execution: built-in prune tools only, dry run unless applied.

Policy (from the registry `retention` block):
- stopped containers not declared persistent or protected that exited more than
  `container_exited_days` ago (State.FinishedAt): `docker rm <full ID>`;
- dangling images older than 24h that no container uses: `docker rmi <ID>...` (never a
  daemon-wide `image prune`);
- images not declared persistent or protected that no container uses, older than `image_unused_days`: `docker rmi`;
- BuildKit records unused for `build_cache_keep_hours`, then a `build_cache_max_used_gb` cap
  that may also take younger records (least recently used first), never the
  `exec.cachemount` records (apt, downloads-cas): `docker buildx prune --builder <target>`;
- scheduled runs (`--scheduled`) reclaim caches only: every container and image rule above
  is report-only there, and BuildKit keeps the age bound and skips the size cap unless
  `--enforce-cap` is passed (owner decisions, 2026-12-01); with `--enforce-cap` the cap runs
  only when the data volume is at or above `disk_warn_percent` and the cache is over the cap,
  re-checked right before it runs (the age prune may have freed disk), under the `docker-build`
  lock on the Mac/VM where build sites share it (busy: skipped, retried next run); `--cap-now`
  drops the disk-level condition (the cap still waits for a cache over the cap), for the
  pc:update window that trims the cache before the nightly snapshot (#869, owner ruling 2026-12-20);
- unused undeclared volumes: reported, removed only with `--include-volumes` (never scheduled);
- Tart OCI/IPSW caches: `tart prune --entries caches` (never `--entries vms`, so no local VM is pruned);
- `mise cache prune -v`, `uv cache prune` (`UV_LOCK_TIMEOUT=300`,
  uv's own default, never `--force`), `npm cache verify`. A mise cache prune that stops on entries another user
  (root) owns is skipped with those entries and the one-line `sudo chown` fix as its note, not failed (#1118).
Applied runs record each action's change in free space (`freed_bytes`) and, for a failure, the last lines of
its output (`output_tail`) with the first real error line as the note, not the tool's closing footer.
`mise prune` is deliberately absent: `host:prune` owns it.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import orjson

import flock_exec
import mise_cache_owner
from dotfiles_py.generated.fleet_registry_schema import (
    FleetHost,
    FleetKind,
    FleetRegistry,
    FleetRetention,
)
from dotfiles_py.generated.host_reclaim_schema import (
    HostReclaimTargetReport,
    ReclaimAction,
    ReclaimSource,
    ReclaimStatus,
)
from fleet.core import (
    Runner,
    Target,
    batches,
    container_names,
    declared,
    docker_available,
    docker_json,
    expects_docker,
    image_ref,
    inspect_lines,
    older_than,
    parse_rfc3339,
    shields,
    used_image_ids,
    verify_docker_endpoint,
)

BUILD_CACHE_KEEP_TYPE = "type!=exec.cachemount"
# Shared with build sites: mac_build_guard wraps every Mac Docker Desktop build and holds this lock
# for the whole build, and the scheduled cap prune takes it non-blocking so it never evicts warm
# layers under a build. Same lock path convention as flock_exec.lock_path.
BUILD_LOCK = "docker-build"
# uv's own default lock wait (5 minutes). 60 s skipped the 2026-12-02 run while an agent held the cache.
UV_LOCK_TIMEOUT_S = "300"
TAIL_LINES = 20
TAIL_WIDTH = 300
# mise always closes an error with this hint; it says nothing about the cause.
MISE_FOOTER = re.compile(r"Run with --verbose|MISE_VERBOSE=1")
APPLY_TIMEOUT_S = 1800.0
SCHEDULED_NOTE = (
    "report only on scheduled runs; remove with an interactive `host:reclaim --apply`"
)
# Only these finished states are removal candidates; anything unknown is left alone.
REMOVABLE_STATES = frozenset({"exited", "dead", "created"})
UV_BUSY = re.compile(
    r"(timed? ?out|timeout).*lock|lock.*(timed? ?out|timeout)", re.IGNORECASE
)


def _exited_before(
    target: Target, runner: Runner, ids: Sequence[str], cutoff: datetime
) -> dict[str, str]:
    """Map short container IDs to full IDs for containers that finished before *cutoff*.

    A container removed between `ps -a` and this call makes `docker inspect` exit non-zero while
    still printing the others; that one is simply not a candidate (never removed), and the rest
    of the plan, including the scheduled cache prunes, goes ahead. A never-started container
    (FinishedAt 0001-01-01) is never selected either; remove it by hand.
    """
    if not ids:
        return {}
    lines = inspect_lines(
        target,
        runner,
        ids,
        ["--type", "container", "--format", "{{.Id}} {{.State.FinishedAt}}"],
    )
    old: dict[str, str] = {}
    for line in lines:
        parts = line.split()
        if len(parts) != 2:
            continue
        full, finished = parts
        stamp = parse_rfc3339(finished)
        if stamp is not None and stamp < cutoff:
            for short in ids:
                if full.startswith(short) or short.startswith(full):
                    old[short] = full
    return old


def _removals(
    source: ReclaimSource,
    prefix: Sequence[str],
    ids: Sequence[str],
    items: Sequence[str],
    *,
    note: str | None,
    skip: bool,
) -> list[ReclaimAction]:
    """One action per bounded batch of IDs, so a large host never overflows one argv."""
    id_batches = batches(ids)
    item_batches = (
        batches(items) if len(items) == len(ids) else [list(items)] * len(id_batches)
    )
    return [
        _action(source, [*prefix, *chunk], shown, note=note, skip=skip)
        for chunk, shown in zip(id_batches, item_batches, strict=True)
    ]


def _action(
    source: ReclaimSource,
    argv: Sequence[str],
    items: Sequence[str] = (),
    *,
    note: str | None = None,
    skip: bool = False,
    lock: str | None = None,
) -> ReclaimAction:
    return ReclaimAction(
        source=source,
        argv=list(argv),
        items=list(items),
        status=ReclaimStatus.SKIPPED if skip else ReclaimStatus.PLANNED,
        note=note,
        lock=lock,
    )


def _docker_actions(
    registry: FleetRegistry,
    target: Target,
    runner: Runner,
    now: datetime,
    *,
    include_volumes: bool,
    scheduled: bool,
) -> list[ReclaimAction]:
    r = registry.retention
    host = target.host
    docker = target.docker()
    containers = docker_json(target, runner, ["ps", "-a"])
    # Full image IDs from `docker inspect`: the `ps` Image column holds whatever the user typed.
    used_images = used_image_ids(target, runner)
    actions: list[ReclaimAction] = []

    candidates = {
        str(c.get("ID", "")): container_names(c)[0]
        for c in containers
        if str(c.get("State", "")) in REMOVABLE_STATES
        and c.get("ID")
        and container_names(c) != ["?"]
        and not any(
            shields(declared(registry, host, FleetKind.CONTAINER, n))
            for n in container_names(c)
        )
    }
    # Removal goes by immutable full ID, so a same-named replacement is never the one removed.
    exited = _exited_before(
        target,
        runner,
        sorted(candidates),
        now - timedelta(days=r.container_exited_days),
    )
    stale = sorted(exited, key=lambda short: candidates[short])
    if stale:
        actions.extend(
            _removals(
                ReclaimSource.DOCKER_CONTAINERS,
                [*docker, "rm"],
                [exited[s] for s in stale],
                [candidates[s] for s in stale],
                note=SCHEDULED_NOTE if scheduled else None,
                skip=scheduled,
            )
        )
    else:
        actions.append(
            _action(
                ReclaimSource.DOCKER_CONTAINERS,
                [],
                note="no undeclared stopped container exited long enough ago",
                skip=True,
            )
        )

    images = docker_json(target, runner, ["image", "ls", "--no-trunc"])
    dangling = sorted(
        str(i.get("ID", ""))
        for i in images
        if image_ref(i) is None
        and str(i.get("ID", "")) not in used_images
        and older_than(str(i.get("CreatedAt", "")), 1, now)
    )
    if dangling:
        actions.extend(
            _removals(
                ReclaimSource.DOCKER_IMAGES_DANGLING,
                [*docker, "rmi"],
                dangling,
                dangling,
                note=SCHEDULED_NOTE if scheduled else None,
                skip=scheduled,
            )
        )
    else:
        actions.append(
            _action(
                ReclaimSource.DOCKER_IMAGES_DANGLING,
                [],
                note="no unused dangling image older than 24h",
                skip=True,
            )
        )

    # Decide per full image ID across all of its references, and remove by that ID: a tag that
    # moves to a fresh build between planning and apply then never takes the new image with it.
    by_id: dict[str, list[dict]] = {}
    for image in images:
        if image_ref(image) is not None:
            by_id.setdefault(str(image.get("ID", "")), []).append(image)
    unused_ids: list[str] = []
    unused_refs: list[str] = []
    multi_ref: list[str] = []
    for image_id, rows in sorted(by_id.items()):
        if not image_id or image_id in used_images:
            continue
        refs = [ref for ref in (image_ref(row) for row in rows) if ref is not None]
        if any(shields(declared(registry, host, FleetKind.IMAGE, ref)) for ref in refs):
            continue
        if not all(
            older_than(str(row.get("CreatedAt", "")), r.image_unused_days, now)
            for row in rows
        ):
            continue
        if len(set(refs)) > 1:
            # `rmi <ID>` without -f refuses an ID referenced by several repositories, and -f
            # would also bypass Docker's in-use guard. Removing by tag would reopen the retag
            # race, so these are reported for a manual decision instead of planned to fail.
            multi_ref.append(" ".join(sorted(set(refs))))
            continue
        unused_ids.append(image_id)
        unused_refs.append(refs[0])
    if multi_ref:
        actions.append(
            _action(
                ReclaimSource.DOCKER_IMAGES_UNUSED,
                [],
                multi_ref,
                note="unused and old, but each has several tags: review, then "
                "`docker rmi <tag>` by hand",
                skip=True,
            )
        )
    if unused_ids:
        actions.extend(
            _removals(
                ReclaimSource.DOCKER_IMAGES_UNUSED,
                [*docker, "rmi"],
                unused_ids,
                unused_refs,
                note=SCHEDULED_NOTE if scheduled else None,
                skip=scheduled,
            )
        )
    elif not multi_ref:
        actions.append(
            _action(
                ReclaimSource.DOCKER_IMAGES_UNUSED,
                [],
                note="no undeclared unused image is old enough",
                skip=True,
            )
        )

    volumes = docker_json(target, runner, ["volume", "ls", "--filter", "dangling=true"])
    orphan = sorted(
        str(v.get("Name", ""))
        for v in volumes
        if declared(registry, host, FleetKind.VOLUME, str(v.get("Name", ""))) is None
    )
    if not orphan:
        actions.append(
            _action(
                ReclaimSource.DOCKER_VOLUMES,
                [],
                note="no unused undeclared volume",
                skip=True,
            )
        )
    else:
        actions.extend(
            _removals(
                ReclaimSource.DOCKER_VOLUMES,
                [*docker, "volume", "rm"],
                orphan,
                orphan,
                note=None
                if include_volumes
                else "report only; pass --include-volumes to remove",
                skip=not include_volumes,
            )
        )
    return actions


SIZE_UNITS = {"": 0, "k": 1, "K": 1, "m": 2, "M": 2, "g": 3, "G": 3, "t": 4, "T": 4}
SIZE_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*([kKmMgGtT]?)(i?B)")


def _parse_du_size(raw: str) -> int | None:
    """Bytes from a Docker human size (`122.8GB`, `512kB`, `1.5GiB`); None when unparsable."""
    match = SIZE_RE.fullmatch(raw.strip())
    if not match:
        return None
    value = float(match[1])
    base = 1024 if match[3] == "iB" else 1000
    return int(value * base ** SIZE_UNITS[match[2]])


def build_cache_bytes(target: Target, runner: Runner) -> int | None:
    """Total BuildKit cache size from `docker buildx du`'s `Total:` line; None when unknown."""
    rc, out, _ = runner(
        [*target.docker(), "buildx", "du", "--builder", target.builder()], 120.0
    )
    if rc != 0:
        return None
    for line in reversed(out.splitlines()):
        text = line.strip()
        if text.startswith("Total:"):
            return _parse_du_size(text.split(":", 1)[1])
    return None


def cap_skip_reason(
    retention: FleetRetention, disk, cache_bytes: int | None, *, any_level: bool = False
) -> str | None:
    """Why the size-cap prune must wait, or None when disk pressure and the cache both call for it.

    Shared by planning and the scheduled apply-time recheck: the age prune that runs first can
    free enough disk that the cap is no longer warranted. `any_level` (`--cap-now`) needs no
    disk reading: only a cache over the cap.
    """
    if not any_level:
        if disk is None:
            return "size cap skipped: disk use unknown"
        if disk.used_percent < retention.disk_warn_percent:
            return f"size cap waits for disk >= {retention.disk_warn_percent}% (now {disk.used_percent}%)"
    if cache_bytes is None:
        return "size cap skipped: `docker buildx du` gave no total (cache size unknown)"
    cap_bytes = retention.build_cache_max_used_gb * 1024**3
    if cache_bytes <= cap_bytes:
        return (
            f"size cap: cache {cache_bytes / 1024**3:.1f} GiB is under the "
            f"{retention.build_cache_max_used_gb} GiB cap"
        )
    return None


def cap_decision(
    target: Target,
    runner: Runner,
    retention: FleetRetention,
    disk,
    *,
    any_level: bool = False,
) -> tuple[str | None, int | None]:
    """`(cap_skip_reason, cache bytes)` from a fresh disk reading; the cache is probed once, and
    only when disk pressure warrants it.

    `docker buildx du` can take its 120 s timeout, and the scheduled call runs while holding the
    exclusive `docker-build` lock, so a low disk reading (or none) must reject before the probe.
    The measured size is returned so the caller never probes a second time.
    """
    if not any_level:
        reason = cap_skip_reason(retention, disk, None)
        if reason is not None and (
            disk is None or disk.used_percent < retention.disk_warn_percent
        ):
            return reason, None
    cache_bytes = build_cache_bytes(target, runner)
    return cap_skip_reason(
        retention, disk, cache_bytes, any_level=any_level
    ), cache_bytes


def _cap_lock(target: Target) -> str | None:
    """The lock the cap must hold on this host, or None where no build site shares it.

    `mac_build_guard` wraps every Mac/VM Docker Desktop build and holds `docker-build` for its
    whole life. pc builds run from another HOME or inside dev containers and share no lock with
    pc's reclaim (docs/fleet-registry.md), so requiring it there would only skip a prune.
    """
    if target.host in (FleetHost.MAC, FleetHost.VM):
        return BUILD_LOCK
    return None


def _cap_action(
    registry: FleetRegistry,
    target: Target,
    runner: Runner,
    *,
    scheduled: bool,
    disk,
    enforce_cap: bool,
    cap_now: bool = False,
) -> ReclaimAction:
    """The `build_cache_max_used_gb` cap: always interactive; on a schedule only with
    --enforce-cap, only at or above `disk_warn_percent` disk use, and only when the cache
    is actually over the cap (a `docker buildx du` probe, skipped when it cannot read)."""
    r = registry.retention
    lock = _cap_lock(target)
    argv = [
        *target.docker(),
        "buildx",
        "prune",
        "--builder",
        target.builder(),
        "--force",
        "--filter",
        BUILD_CACHE_KEEP_TYPE,
        "--max-used-space",
        f"{r.build_cache_max_used_gb}gb",
    ]
    if not scheduled:
        return _action(
            ReclaimSource.DOCKER_BUILD_CACHE,
            argv,
            note="size cap; least recently used first, may take records younger than the age bound; cache mounts are kept",
            lock=lock,
        )
    if not enforce_cap:
        return _action(
            ReclaimSource.DOCKER_BUILD_CACHE,
            argv,
            note=(
                "size cap runs only on an interactive `host:reclaim --apply`; a scheduled run "
                "enforces it only with --enforce-cap (owner decision, 2026-12-01)"
            ),
            skip=True,
            lock=lock,
        )
    reason, cache_bytes = cap_decision(target, runner, r, disk, any_level=cap_now)
    if reason or cache_bytes is None:
        return _action(
            ReclaimSource.DOCKER_BUILD_CACHE,
            argv,
            note=reason or "size cap skipped: cache size unknown",
            skip=True,
            lock=lock,
        )
    level = "--cap-now" if cap_now else f"{disk.used_percent}% disk"
    note = (
        f"size cap: {cache_bytes / 1024**3:.1f} GiB over the {r.build_cache_max_used_gb} GiB cap "
        f"at {level}"
    )
    if lock:
        note += f"; runs under the {lock} lock"
    return _action(ReclaimSource.DOCKER_BUILD_CACHE, argv, note=note, lock=lock)


def _build_cache_actions(
    registry: FleetRegistry,
    target: Target,
    runner: Runner,
    *,
    scheduled: bool,
    disk=None,
    enforce_cap: bool = False,
    cap_now: bool = False,
) -> list[ReclaimAction]:
    r = registry.retention
    docker = target.docker()
    actions: list[ReclaimAction] = []
    actions.append(
        _action(
            ReclaimSource.DOCKER_BUILD_CACHE,
            [
                *docker,
                "buildx",
                "prune",
                "--builder",
                target.builder(),
                "--force",
                "--filter",
                BUILD_CACHE_KEEP_TYPE,
                "--filter",
                f"until={r.build_cache_keep_hours}h",
            ],
            note="age bound; cache mounts are kept",
        )
    )
    actions.append(
        _cap_action(
            registry,
            target,
            runner,
            scheduled=scheduled,
            disk=disk,
            enforce_cap=enforce_cap,
            cap_now=cap_now,
        )
    )
    return actions


def _build_folder_actions(
    registry: FleetRegistry, target: Target, runner: Runner, disk, *, docker: bool
) -> list[ReclaimAction]:
    """At the disk limit: build folders of merged worktrees, and those unused for 48 hours, here and in
    every running project container (D526). The script itself decides what is safe."""
    if disk is None or disk.used_percent < registry.retention.disk_warn_percent:
        return []
    flags = ["--builds", "unused", "--apply"]
    local = str(Path(__file__).resolve().parents[1] / "trash_retention.py")
    # The runner's limit kills only the process it started (for a container, the docker client).
    step = ["timeout", str(int(APPLY_TIMEOUT_S) - 100), "python3", "-I", "-B"]
    argvs = [[*step, local, *flags]]
    skipped: list[ReclaimAction] = []
    if docker:
        guest = "/home/dev/.config/mise/lib/trash_retention.py"
        try:
            rows = docker_json(target, runner, ["ps", "-a"])
        except RuntimeError as exc:  # the cache prunes must still run on a full disk
            note = f"project containers not searched: {exc}"[:300]
            skipped = [_action(ReclaimSource.BUILD_FOLDERS, [], note=note, skip=True)]
            rows = []
        for row in sorted(rows, key=lambda r: container_names(r)[0]):
            name = container_names(row)[0]
            project = "io.dotfiles-v2.project=" in str(row.get("Labels", ""))
            unfinished = "-candidate-" in name or "-failed-" in name
            if str(row.get("State", "")) == "running" and (
                name == "dotfiles-v2"
                or (name.startswith("proj-") and project and not unfinished)
            ):
                inside = ["exec", name, *step, guest, *flags]
                argvs.append(target.argv([*target.docker(), *inside]))
    return [_action(ReclaimSource.BUILD_FOLDERS, argv) for argv in argvs] + skipped


def _tool_actions(registry: FleetRegistry, target: Target) -> list[ReclaimAction]:
    r = registry.retention
    actions: list[ReclaimAction] = []
    if target.host is FleetHost.MAC:
        if shutil.which("tart"):
            actions.append(
                _action(
                    ReclaimSource.TART_CACHES,
                    [
                        "tart",
                        "prune",
                        "--entries",
                        "caches",
                        "--older-than",
                        str(r.tart_cache_older_than_days),
                    ],
                    note="OCI and IPSW caches only; local VMs are never pruned",
                )
            )
        else:
            actions.append(
                _action(
                    ReclaimSource.TART_CACHES, [], note="tart not installed", skip=True
                )
            )
    for source, tool, argv in (
        (ReclaimSource.MISE_CACHE, "mise", ["mise", "cache", "prune", "-v"]),
        (
            ReclaimSource.UV_CACHE,
            "uv",
            ["env", f"UV_LOCK_TIMEOUT={UV_LOCK_TIMEOUT_S}", "uv", "cache", "prune"],
        ),
        (ReclaimSource.NPM_CACHE, "npm", ["npm", "cache", "verify"]),
    ):
        if shutil.which(tool):
            actions.append(_action(source, argv))
        else:
            actions.append(_action(source, [], note=f"{tool} not installed", skip=True))
    return actions


def plan(
    registry: FleetRegistry,
    target: Target,
    runner: Runner,
    now: datetime,
    *,
    include_volumes: bool = False,
    scheduled: bool = False,
    disk=None,
    enforce_cap: bool = False,
    cap_now: bool = False,
) -> list[ReclaimAction]:
    """Actions for the local target.

    Raises RuntimeError when a listing fails, or when Docker is unreachable on a host the registry
    declares Docker workloads for (a scheduled run must not pass while doing nothing).
    """
    if not target.local:
        raise ValueError(
            "plan() runs on the machine it reclaims; remote targets run their own leaf"
        )
    actions: list[ReclaimAction] = []
    endpoint_error: RuntimeError | None = None
    if docker_available(target, runner):
        try:
            verify_docker_endpoint(target, runner)
        except RuntimeError as exc:
            if not scheduled:
                raise
            endpoint_error = exc
    if endpoint_error is not None:
        # The wrong engine gets nothing, not even the cache prunes.
        actions.append(
            _action(
                ReclaimSource.DOCKER_CONTAINERS,
                [],
                note=f"docker skipped: {endpoint_error}"[:300],
                skip=True,
            )
        )
    elif docker_available(target, runner):
        try:
            actions.extend(
                _docker_actions(
                    registry,
                    target,
                    runner,
                    now,
                    include_volumes=include_volumes,
                    scheduled=scheduled,
                )
            )
        except RuntimeError as exc:
            # Interactive removal needs a complete inventory; a scheduled run only reports those
            # rules, so it records the gap and still runs its cache prunes.
            if not scheduled:
                raise
            actions.append(
                _action(
                    ReclaimSource.DOCKER_CONTAINERS,
                    [],
                    note=f"inventory incomplete, removal report skipped: {exc}"[:300],
                    skip=True,
                )
            )
        actions.extend(
            _build_cache_actions(
                registry,
                target,
                runner,
                scheduled=scheduled,
                disk=disk,
                enforce_cap=enforce_cap,
                cap_now=cap_now,
            )
        )
    elif expects_docker(registry, target.host):
        raise RuntimeError(
            f"docker is not reachable on {target.host.value}, which the registry declares Docker workloads for"
        )
    else:
        actions.append(
            _action(
                ReclaimSource.DOCKER_CONTAINERS,
                [],
                note="no Docker on this host",
                skip=True,
            )
        )
    actions.extend(_tool_actions(registry, target))
    actions.extend(
        _build_folder_actions(
            registry,
            target,
            runner,
            disk,
            docker=endpoint_error is None and docker_available(target, runner),
        )
    )
    return actions


RECHECKED_IMAGE_SOURCES = frozenset(
    {ReclaimSource.DOCKER_IMAGES_DANGLING, ReclaimSource.DOCKER_IMAGES_UNUSED}
)
FRESH_VOLUME = timedelta(days=1)


def _same_refs(current: set[str], planned: set[str]) -> bool:
    """True when an image's references are what the plan saw. A digest-only pull is planned as
    the bare repository; the engine may list it as `repo@sha256:...` (containerd store) or as no
    tag at all (classic store), and both mean "unchanged"."""
    names = {ref.split("@", 1)[0] for ref in current}
    if names == planned:
        return True
    bare = {ref for ref in planned if ":" not in ref.rsplit("/", 1)[-1]}
    return (
        bool(bare)
        and bare == planned
        and names <= planned
        and not any("@" not in ref for ref in current)
    )


def _recheck(action: ReclaimAction, runner: Runner, now: datetime) -> ReclaimAction:
    """Re-read the objects of a queued removal just before it runs and drop any whose state no
    longer matches the plan: an image whose tags changed (a persistent tag added since the
    inventory) or a volume created within the last day (a same-named replacement)."""
    argv = list(action.argv)
    if action.source in RECHECKED_IMAGE_SOURCES and "rmi" in argv:
        cut = argv.index("rmi")
        ids = argv[cut + 1 :]
        if action.source is ReclaimSource.DOCKER_IMAGES_UNUSED and len(
            action.items
        ) == len(ids):
            expected = {i: {action.items[k]} for k, i in enumerate(ids)}
        else:
            expected = {i: set() for i in ids}
        rc, out, err = runner(
            [
                *argv[:cut],
                "image",
                "inspect",
                "--format",
                "{{.Id}} {{json .RepoTags}}",
                *ids,
            ],
            60.0,
        )
        now_tags: dict[str, set[str]] = {}
        for line in out.splitlines():
            image_id, _, tags = line.partition(" ")
            try:
                now_tags[image_id] = set(orjson.loads(tags) or [])
            except ValueError:
                continue
        problems = [ln for ln in err.splitlines() if ln.strip()]
        if rc != 0 and (not problems or not all("No such" in ln for ln in problems)):
            return action.model_copy(
                update={
                    "status": ReclaimStatus.FAILED,
                    "rc": rc,
                    "note": f"recheck failed: {err.strip()[:200]}",
                }
            )
        keep = [
            i for i in ids if i in now_tags and _same_refs(now_tags[i], expected[i])
        ]
        prefix = argv[: cut + 1]
    elif (
        action.source is ReclaimSource.DOCKER_VOLUMES
        and argv[-len(action.items) :] == list(action.items)
        and action.items
    ):
        cut = len(argv) - len(action.items)
        ids = argv[cut:]
        rc, out, err = runner(
            [
                *argv[: cut - 2],
                "volume",
                "inspect",
                "--format",
                "{{.Name}} {{.CreatedAt}}",
                *ids,
            ],
            60.0,
        )
        problems = [ln for ln in err.splitlines() if ln.strip()]
        if rc != 0 and (
            not problems or not all("no such" in ln.lower() for ln in problems)
        ):
            return action.model_copy(
                update={
                    "status": ReclaimStatus.FAILED,
                    "rc": rc,
                    "note": f"recheck failed: {err.strip()[:200]}",
                }
            )
        old = set()
        for line in out.splitlines():
            name, _, created = line.partition(" ")
            stamp = parse_rfc3339(created.strip())
            if stamp is not None and stamp < now - FRESH_VOLUME:
                old.add(name)
        keep = [i for i in ids if i in old]
        prefix = argv[:cut]
    else:
        return action
    if keep == ids:
        return action
    dropped = len(ids) - len(keep)
    note = f"{dropped} item(s) changed since planning and were kept"
    if not keep:
        return action.model_copy(update={"status": ReclaimStatus.SKIPPED, "note": note})
    shown = (
        [action.items[ids.index(i)] for i in keep]
        if len(action.items) == len(ids)
        else keep
    )
    return action.model_copy(
        update={"argv": [*prefix, *keep], "items": shown, "note": note}
    )


URL_USERINFO = re.compile(r"(\b[a-z][\w+.-]*://)[^/\s@]+@", re.IGNORECASE)


def _lines(err: str, out: str) -> list[str]:
    """Every non-empty line of stderr, then stdout; a URL's user:password part is masked before the line is shown
    or written to host-reclaim.log.jsonl."""
    return [
        URL_USERINFO.sub(r"\1***@", ln.rstrip())
        for ln in f"{err}\n{out}".splitlines()
        if ln.strip()
    ]


def _tail(err: str, out: str) -> list[str]:
    """At most TAIL_LINES lines, each cut to TAIL_WIDTH: the last stderr lines first (diagnostics), then the last
    stdout lines in what room is left, so verbose progress on stdout never pushes the error out."""
    errs = _lines(err, "")[-TAIL_LINES:]
    outs = (
        _lines("", out)[-(TAIL_LINES - len(errs)) :] if len(errs) < TAIL_LINES else []
    )
    return [ln[:TAIL_WIDTH] for ln in errs + outs]


def _error_line(err: str, out: str) -> str | None:
    """The first stderr line that names an error, else the first stdout one; mise's closing hint never counts."""
    for stream in (err, out):
        for line in stream.splitlines():
            if re.search(r"\berror\b", line, re.IGNORECASE) and not MISE_FOOTER.search(
                line
            ):
                return URL_USERINFO.sub(r"\1***@", line.strip())[:TAIL_WIDTH]
    return None


def _failure_note(err: str, out: str, rc: int) -> str:
    """From the whole output: the error line, else the last stderr line, else the last stdout line, never mise's
    closing hint; `exit N` when there is nothing else."""
    found = _error_line(err, out)
    if found:
        return found
    for stream in (err, out):
        rest = [ln for ln in _lines(stream, "") if not MISE_FOOTER.search(ln)]
        if rest:
            return rest[-1].strip()[:TAIL_WIDTH]
    return f"exit {rc}"


def _measure(free: Callable[[], int | None] | None) -> int | None:
    if free is None:
        return None
    try:
        return free()
    except (OSError, RuntimeError):
        return None


def _is_cap(action: ReclaimAction) -> bool:
    return (
        action.source is ReclaimSource.DOCKER_BUILD_CACHE
        and "--max-used-space" in action.argv
    )


def _cap_lock_fd() -> tuple[int | None, str]:
    """(fd, "") on the `docker-build` lock, or (None, reason) while a build holds it or it cannot be taken."""
    try:
        fd = flock_exec.acquire(BUILD_LOCK, 0)
    except OSError as exc:
        return None, f"cannot take the {BUILD_LOCK} lock: {exc}"
    if fd < 0:
        return None, f"{BUILD_LOCK} lock is busy (a build is running)"
    return fd, ""


def _foreign_mise_cache(runner: Runner, prune_output: str) -> str | None:
    """The foreign-owned entries of the cache `mise cache path` names, as a note with the fix, when one explains an
    entry the prune failed to remove; None otherwise."""
    rc, out, _err = runner(["mise", "cache", "path"], 60)
    cache = mise_cache_owner.parse_cache_path(rc, out)
    return (
        mise_cache_owner.foreign_note(cache, output=prune_output)
        if cache is not None
        else None
    )


def apply_actions(
    actions: Sequence[ReclaimAction],
    runner: Runner,
    now: datetime | None = None,
    *,
    free: Callable[[], int | None] | None = None,
    build_lock: Callable[[], tuple[int | None, str]] | None = None,
    cap_gate: Callable[[ReclaimAction], str | None] | None = None,
) -> list[ReclaimAction]:
    """Run every planned action in order; a failure is recorded and the rest still run.

    *free* returns the data volume's free bytes; when given, each action that runs records the change
    across it as `freed_bytes`. A size-cap action takes the lock its plan names (`action.lock`;
    *build_lock* returns the fd and an empty reason, or None and why not): an unavailable lock
    skips it, it is never a failure, and the next run retries. *cap_gate*, when given (the
    scheduled --enforce-cap run), re-decides the cap right before it runs, after the earlier
    actions and while the lock is held; it returns a skip reason or None.
    """
    now = now or datetime.now(UTC)
    done: list[ReclaimAction] = []
    for action in actions:
        if action.status is ReclaimStatus.PLANNED:
            action = _recheck(action, runner, now)
        if action.status is not ReclaimStatus.PLANNED:
            done.append(action)
            continue
        lock_fd = None
        if _is_cap(action):
            if action.lock:
                lock_fd, lock_reason = (build_lock or _cap_lock_fd)()
                if lock_fd is None:
                    done.append(
                        action.model_copy(
                            update={
                                "status": ReclaimStatus.SKIPPED,
                                "note": f"{lock_reason}; the cap prune is retried on the next run",
                            }
                        )
                    )
                    continue
            if cap_gate is not None:
                reason = cap_gate(action)
                if reason:
                    if lock_fd is not None:
                        os.close(lock_fd)
                    done.append(
                        action.model_copy(
                            update={"status": ReclaimStatus.SKIPPED, "note": reason}
                        )
                    )
                    continue
        try:
            before = _measure(free)
            rc, out, err = runner(action.argv, APPLY_TIMEOUT_S)
            after = _measure(free)
        finally:
            if lock_fd is not None:
                os.close(lock_fd)
        freed = after - before if before is not None and after is not None else None
        if action.source is ReclaimSource.BUILD_FOLDERS:
            # Deleted outright, so these lines are the only record, whatever it returned; stdout is the report.
            sys.stderr.write(f"{' '.join(action.argv)}\n{out}{err}")
            if rc == 2 and "unrecognized arguments: --builds" in err:
                note = "the container has not been synced with this change yet"
                done.append(
                    action.model_copy(
                        update={"status": ReclaimStatus.SKIPPED, "rc": rc, "note": note}
                    )
                )
                continue
        if rc == 0:
            done.append(
                action.model_copy(
                    update={
                        "status": ReclaimStatus.APPLIED,
                        "rc": rc,
                        "freed_bytes": freed,
                    }
                )
            )
            continue
        tail = _tail(err, out)
        if action.source is ReclaimSource.UV_CACHE and UV_BUSY.search(f"{err}\n{out}"):
            done.append(
                action.model_copy(
                    update={
                        "status": ReclaimStatus.SKIPPED,
                        "rc": rc,
                        "freed_bytes": freed,
                        "note": "uv cache in use (lock timeout); retried on the next run",
                    }
                )
            )
            continue
        if (
            action.source is ReclaimSource.MISE_CACHE
            and mise_cache_owner.PERMISSION_DENIED.search(f"{err}\n{out}")
        ):
            owned = _foreign_mise_cache(runner, f"{err}\n{out}")
            if owned:
                done.append(
                    action.model_copy(
                        update={
                            "status": ReclaimStatus.SKIPPED,
                            "rc": rc,
                            "note": owned,
                            "output_tail": tail,
                            "freed_bytes": freed,
                        }
                    )
                )
                continue
        note = _failure_note(err, out, rc)
        done.append(
            action.model_copy(
                update={
                    "status": ReclaimStatus.FAILED,
                    "rc": rc,
                    "note": note,
                    "output_tail": tail,
                    "freed_bytes": freed,
                }
            )
        )
    return done


def report(
    target: Target,
    actions: Sequence[ReclaimAction],
    *,
    apply: bool,
    disk_before=None,
    disk_after=None,
) -> HostReclaimTargetReport:
    freed = (
        disk_after.free_bytes - disk_before.free_bytes
        if apply and disk_before is not None and disk_after is not None
        else None
    )
    return HostReclaimTargetReport(
        target=target.host,
        apply=apply,
        actions=list(actions),
        disk_before=disk_before,
        disk_after=disk_after,
        freed_bytes=freed,
    )
