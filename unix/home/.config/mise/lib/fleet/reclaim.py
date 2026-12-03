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
  is report-only there, and BuildKit keeps the age bound but skips the size cap (owner
  decisions, 2026-12-01);
- unused undeclared volumes: reported, removed only with `--include-volumes` (never scheduled);
- Tart OCI/IPSW caches: `tart prune --entries caches` (never `--entries vms`, so no local VM is pruned);
- `mise cache prune -v` (one retry after `MISE_RETRY_DELAY_S`), `uv cache prune` (`UV_LOCK_TIMEOUT=300`,
  uv's own default, never `--force`), `npm cache verify`.
Applied runs record each action's change in free space (`freed_bytes`) and, for a failure, the last lines of
its output (`output_tail`) with the first real error line as the note, not the tool's closing footer.
`mise prune` is deliberately absent: `host:prune` owns it.
"""

from __future__ import annotations

import re
import shutil
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta

import orjson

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
# uv's own default lock wait (5 minutes). 60 s skipped the 2026-12-02 run while an agent held the cache.
UV_LOCK_TIMEOUT_S = "300"
# One retry for `mise cache prune`: a concurrent mise process can write into a directory the prune is
# evicting whole, which mise does not excuse (it only forgives entries that are already gone).
MISE_RETRY_DELAY_S = 30.0
# The retry is skipped after a timeout and gets a shorter limit, so both attempts plus the delay fit inside the
# remote leaf's 3600 s deadline (fleet/cli.py) with APPLY_TIMEOUT_S for the first attempt.
MISE_RETRY_TIMEOUT_S = 600.0
MISE_RETRY_MIN_S = 60.0
# fleet/cli.py REMOTE_RECLAIM_TIMEOUT_S (3600 s) less a reserve for planning, measuring and the report.
LEAF_BUDGET_S = 3300.0
TIMEOUT_RC = 124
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


def _build_cache_actions(
    registry: FleetRegistry, target: Target, *, scheduled: bool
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
                "--max-used-space",
                f"{r.build_cache_max_used_gb}gb",
            ],
            note=(
                "size cap runs only on an interactive `host:reclaim --apply`; scheduled runs keep "
                "the age bound only (owner decision, 2026-12-01)"
                if scheduled
                else "size cap; least recently used first, may take records younger than the age bound; cache mounts are kept"
            ),
            skip=scheduled,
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
        actions.extend(_build_cache_actions(registry, target, scheduled=scheduled))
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


def _lines(err: str, out: str) -> list[str]:
    """Every non-empty line of stderr, then stdout."""
    return [ln.rstrip() for ln in f"{err}\n{out}".splitlines() if ln.strip()]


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
                return line.strip()[:TAIL_WIDTH]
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
    except OSError, RuntimeError:
        return None


def apply_actions(
    actions: Sequence[ReclaimAction],
    runner: Runner,
    now: datetime | None = None,
    *,
    free: Callable[[], int | None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[ReclaimAction]:
    """Run every planned action in order; a failure is recorded and the rest still run.

    *free* returns the data volume's free bytes; when given, each action that runs records the change
    across it as `freed_bytes`. The one mise retry runs only when it fits, with its delay, inside
    LEAF_BUDGET_S from the start of this call, so a remote leaf still returns its report before the
    caller's deadline.
    """
    now = now or datetime.now(UTC)
    started = clock()
    done: list[ReclaimAction] = []
    for action in actions:
        if action.status is ReclaimStatus.PLANNED:
            action = _recheck(action, runner, now)
        if action.status is not ReclaimStatus.PLANNED:
            done.append(action)
            continue
        before = _measure(free)
        rc, out, err = runner(action.argv, APPLY_TIMEOUT_S)
        retried = False
        first = ""
        room = LEAF_BUDGET_S - (clock() - started) - MISE_RETRY_DELAY_S
        if (
            rc not in (0, TIMEOUT_RC)
            and action.source is ReclaimSource.MISE_CACHE
            and room >= MISE_RETRY_MIN_S
        ):
            first = _error_line(err, out) or _failure_note(err, out, rc)
            sleep(MISE_RETRY_DELAY_S)
            rc, out, err = runner(action.argv, min(MISE_RETRY_TIMEOUT_S, room))
            retried = True
        after = _measure(free)
        freed = after - before if before is not None and after is not None else None
        if rc == 0:
            done.append(
                action.model_copy(
                    update={
                        "status": ReclaimStatus.APPLIED,
                        "rc": rc,
                        "freed_bytes": freed,
                        "note": f"applied on retry; first attempt: {first}"[:TAIL_WIDTH]
                        if retried
                        else action.note,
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
        note = _failure_note(err, out, rc)
        if retried:
            # A retry that printed no error line keeps the first attempt's cause.
            if _error_line(err, out) is None and first:
                note = first
            note = f"failed twice ({MISE_RETRY_DELAY_S:g}s apart): {note}"[:TAIL_WIDTH]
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
