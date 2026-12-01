"""host:reclaim planning and execution: built-in prune tools only, dry run unless applied.

Policy (from the registry `retention` block):
- undeclared stopped containers older than `container_exited_days`: `docker rm`;
- dangling images older than 24h: `docker image prune`;
- undeclared images that no container uses, older than `image_unused_days`: `docker rmi`;
- BuildKit records unused for `build_cache_keep_hours`, then a `build_cache_max_used_gb` cap,
  never the `exec.cachemount` records (apt, downloads-cas): `docker buildx prune`;
- unused undeclared volumes: reported, removed only with `--include-volumes` (never scheduled);
- Tart OCI/IPSW caches: `tart prune --entries caches` (never `--entries vms`, so cs-guest is safe);
- `mise cache prune`, `uv cache prune` (lock wait capped, never `--force`), `npm cache verify`.
`mise prune` is deliberately absent: `host:prune` owns it.
"""

from __future__ import annotations

import shutil
from collections.abc import Sequence
from datetime import datetime

from dotfiles_py.generated.fleet_registry_schema import (
    FleetHost,
    FleetKind,
    FleetRegistry,
)
from dotfiles_py.generated.host_reclaim_schema import (
    HostReclaimTargetReport,
    ReclaimAction,
    ReclaimSource,
    ReclaimStatus,
)
from fleet.core import (
    RUNNING_STATES,
    Runner,
    Target,
    declared,
    docker_available,
    docker_json,
    image_ref,
    older_than,
)

BUILD_CACHE_KEEP_TYPE = "type!=exec.cachemount"
UV_LOCK_TIMEOUT_S = "60"
APPLY_TIMEOUT_S = 1800.0


def _action(
    source: ReclaimSource,
    argv: Sequence[str],
    items: Sequence[str] = (),
    *,
    note: str | None = None,
    skip: bool = False,
) -> ReclaimAction:
    return ReclaimAction(
        source=source,
        argv=list(argv),
        items=list(items),
        status=ReclaimStatus.SKIPPED if skip else ReclaimStatus.PLANNED,
        note=note,
    )


def _docker_actions(
    registry: FleetRegistry,
    target: Target,
    runner: Runner,
    now: datetime,
    *,
    include_volumes: bool,
) -> list[ReclaimAction]:
    r = registry.retention
    host = target.host
    docker = target.docker()
    containers = docker_json(target, runner, ["ps", "-a"])
    used_images = {str(c.get("Image", "")) for c in containers}
    actions: list[ReclaimAction] = []

    stale = sorted(
        str(c.get("Names", ""))
        for c in containers
        if str(c.get("State", "")) not in RUNNING_STATES
        and declared(registry, host, FleetKind.CONTAINER, str(c.get("Names", "")))
        is None
        and older_than(str(c.get("CreatedAt", "")), r.container_exited_days, now)
    )
    actions.append(
        _action(
            ReclaimSource.DOCKER_CONTAINERS,
            [*docker, "rm", *stale] if stale else [],
            stale,
            note=None if stale else "no undeclared stopped container is old enough",
            skip=not stale,
        )
    )

    images = docker_json(target, runner, ["image", "ls"])
    dangling = sorted(str(i.get("ID", "")) for i in images if image_ref(i) is None)
    actions.append(
        _action(
            ReclaimSource.DOCKER_IMAGES_DANGLING,
            [*docker, "image", "prune", "--force", "--filter", "until=24h"],
            dangling,
            note=None if dangling else "no dangling image",
            skip=not dangling,
        )
    )

    unused = []
    for image in images:
        ref = image_ref(image)
        if ref is None or ref in used_images or str(image.get("ID", "")) in used_images:
            continue
        if declared(registry, host, FleetKind.IMAGE, ref) is not None:
            continue
        if older_than(str(image.get("CreatedAt", "")), r.image_unused_days, now):
            # A digest-only pull (tag <none>) is removable only by ID: `rmi repo` means repo:latest.
            untagged = str(image.get("Tag", "")) in ("", "<none>")
            unused.append(str(image.get("ID", "")) if untagged else ref)
    unused.sort()
    actions.append(
        _action(
            ReclaimSource.DOCKER_IMAGES_UNUSED,
            [*docker, "rmi", *unused] if unused else [],
            unused,
            note=None if unused else "no undeclared unused image is old enough",
            skip=not unused,
        )
    )

    actions.append(
        _action(
            ReclaimSource.DOCKER_BUILD_CACHE,
            [
                *docker,
                "buildx",
                "prune",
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
        _action(
            ReclaimSource.DOCKER_BUILD_CACHE,
            [
                *docker,
                "buildx",
                "prune",
                "--force",
                "--filter",
                BUILD_CACHE_KEEP_TYPE,
                "--max-used-space",
                f"{r.build_cache_max_used_gb}gb",
            ],
            note="size cap; least recently used first, cache mounts are kept",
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
        actions.append(
            _action(
                ReclaimSource.DOCKER_VOLUMES,
                [*docker, "volume", "rm", *orphan],
                orphan,
                note=None
                if include_volumes
                else "report only; pass --include-volumes to remove",
                skip=not include_volumes,
            )
        )
    return actions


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
        (ReclaimSource.MISE_CACHE, "mise", ["mise", "cache", "prune"]),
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
) -> list[ReclaimAction]:
    """Actions for the local target. Raises RuntimeError when Docker answers but a listing fails."""
    if not target.local:
        raise ValueError(
            "plan() runs on the machine it reclaims; remote targets run their own leaf"
        )
    actions: list[ReclaimAction] = []
    if docker_available(target, runner):
        actions.extend(
            _docker_actions(
                registry, target, runner, now, include_volumes=include_volumes
            )
        )
    else:
        actions.append(
            _action(
                ReclaimSource.DOCKER_IMAGES_DANGLING,
                [],
                note="docker not reachable",
                skip=True,
            )
        )
    actions.extend(_tool_actions(registry, target))
    return actions


def apply_actions(
    actions: Sequence[ReclaimAction], runner: Runner
) -> list[ReclaimAction]:
    """Run every planned action in order; a failure is recorded and the rest still run."""
    done: list[ReclaimAction] = []
    for action in actions:
        if action.status is not ReclaimStatus.PLANNED:
            done.append(action)
            continue
        rc, out, err = runner(action.argv, APPLY_TIMEOUT_S)
        if rc == 0:
            done.append(
                action.model_copy(update={"status": ReclaimStatus.APPLIED, "rc": rc})
            )
            continue
        text = (err or out).strip()
        if action.source is ReclaimSource.UV_CACHE and "lock" in text.lower():
            done.append(
                action.model_copy(
                    update={
                        "status": ReclaimStatus.SKIPPED,
                        "rc": rc,
                        "note": "uv cache in use (lock timeout); retried on the next run",
                    }
                )
            )
            continue
        done.append(
            action.model_copy(
                update={
                    "status": ReclaimStatus.FAILED,
                    "rc": rc,
                    "note": text.splitlines()[-1][:300] if text else f"exit {rc}",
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
    return HostReclaimTargetReport(
        target=target.host,
        apply=apply,
        actions=list(actions),
        disk_before=disk_before,
        disk_after=disk_after,
    )
