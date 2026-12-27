"""Read review queue metadata from running development containers."""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import partial
from pathlib import Path

from fleet import core, watch_queue_files
from fleet.watch_rules import Idle, Kind, read_queue

# Run the same read-only code even in guests with an older checkout.
_LIST = Path(watch_queue_files.__file__).read_text()


def idle_requesters(tabs, info, local: core.FleetHost | None = None) -> dict[str, Idle]:
    """Index exact, unique IDs and names per Herdr host. Count busy names too."""
    found: dict[str, Idle] = {}
    seen = set()
    for tab in tabs:
        host, _, address = tab.address.rpartition("/")
        scope = found.setdefault(host, {})
        since = info.get(tab.address, {}).get("status_ms")
        keys = {address, tab.name}
        if host or local:
            prefix = host or str(local)
            keys.update({f"{prefix}/{address}", f"{prefix}/{tab.name}"})
        for key in keys:
            if (host, key) in seen:
                scope.pop(key, None)
            elif tab.status == "idle" and type(since) is int and since > 0:
                scope[key] = (tab.address, since)
            seen.add((host, key))
    return found


def _entries(target: core.Target, container_id: str) -> dict[str, tuple[int, int, str]]:
    argv = [
        *target.docker(),
        "exec",
        "--user",
        "dev",
        container_id,
        "/usr/bin/python3",
        "-I",
        "-B",
        "-c",
        _LIST,
    ]
    rc, out, _ = core.default_runner(target.argv(argv), 15)
    if rc == 75:
        raise FileNotFoundError("Queue changed during guest read")
    if rc:
        raise OSError("Guest listing failed")
    files = {}
    if out and not out.endswith("\0"):
        raise ValueError("Incomplete queue listing")
    for record in out.split("\0")[:-1]:
        name, inode, modified, tab = record.split("\t")
        if (
            not re.fullmatch(r"[\w.-]+\.json", name)
            or name in files
            or not inode.isdecimal()
            or not modified.isdecimal()
            or (tab and not watch_queue_files.REQUESTER.fullmatch(tab))
        ):
            raise ValueError("Invalid queue entry")
        files[name] = (int(inode), int(modified), tab)
    return files


def _check_project(target: core.Target, cid: str, name: str) -> None:
    # Match the ownership check in tasks/lib/project-workspace.sh. Docker's
    # comma-separated ps output cannot unambiguously encode a label value.
    argv = [
        *target.docker(),
        "container",
        "inspect",
        "--format",
        '{{index .Config.Labels "io.dotfiles-v2.project"}}',
        cid,
    ]
    rc, label, _ = core.default_runner(target.argv(argv), 15)
    if rc or label.rstrip("\n") != "ray-manaloto/" + name.removeprefix("proj-"):
        raise OSError("Unverified project guest")


def guest_queues(
    now: float,
    emit: Callable[[Kind, str, str], None],
    error: Callable[[str], None],
    idle: dict[str, Idle] | None = None,
    scheduled_host: core.FleetHost | None = None,
) -> None:
    """Use Docker's full ID so a recreated guest cannot take over a pending read."""
    try:
        local = scheduled_host or core.detect_local_host(core.default_runner)
    except core.HostProbeError:
        error("Could not identify host for review queues")
        return
    if local not in {core.FleetHost.MAC, core.FleetHost.PC}:
        return
    hosts = (
        [local]
        if scheduled_host or local == core.FleetHost.PC
        else [local, core.FleetHost.PC]
    )
    for host in hosts:
        target = core.resolve_target(host, local)
        requesters = (idle or {}).get("" if local == host else host.value)
        try:
            rows = core.docker_json(target, core.default_runner, ["ps", "--no-trunc"])
        except (RuntimeError, ValueError):
            error(f"Review queue inventory unavailable on {host.value}")
            continue
        for row in rows:
            name = row.get("Names")
            if not isinstance(name, str) or not name:
                error(f"Invalid container name on {host.value}")
                continue
            if name != "dotfiles-v2" and (
                host != core.FleetHost.PC
                or not re.fullmatch(r"proj-[a-z0-9][a-z0-9-]*", name)
            ):
                continue
            subject = f"{host.value}/{name}"
            cid = row.get("ID")
            if not isinstance(cid, str) or not re.fullmatch("[a-f0-9]{64}", cid):
                error(f"Invalid container ID for {subject}")
                continue
            try:
                if name.startswith("proj-"):
                    _check_project(target, cid, name)
                # Herdr's host-level reviewer count cannot establish a guest's capacity.
                for kind, detail in read_queue(
                    partial(_entries, target, cid), None, now, requesters
                ):
                    emit(kind, subject, detail)
            except (OSError, ValueError, OverflowError):
                error(f"Review queue unavailable for {subject}")
