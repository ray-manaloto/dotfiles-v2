"""Read review queue metadata from running development containers."""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import partial

from fleet import core
from fleet.watch_rules import Kind, read_queue

# A guest that has never received a request can have no queue yet. A failed
# directory traversal or listing must still fail the probe. Never read a brief.
_LIST = r"""
set -e
export LC_ALL=C
cd "$HOME"
for part in dev tmp agy-review-queue; do
    if [ ! -e "$part" ] && [ ! -L "$part" ]; then exit 0; fi
    cd "$part"
done
exec /usr/bin/find . -maxdepth 1 -name '*.json' -printf '%f\t%i\t%T@\0'
"""


def _entries(target: core.Target, container_id: str) -> dict[str, tuple[int, int]]:
    argv = [
        *target.docker(),
        "exec",
        "--user",
        "dev",
        container_id,
        "/bin/sh",
        "-c",
        _LIST,
    ]
    rc, out, _ = core.default_runner(target.argv(argv), 15)
    if rc:
        raise OSError("Guest listing failed")
    files = {}
    if out and not out.endswith("\0"):
        raise ValueError("Incomplete queue listing")
    for record in out.split("\0")[:-1]:
        name, inode, modified = record.split("\t")
        if (
            not re.fullmatch(r"[\w.-]+\.json", name)
            or name in files
            or not inode.isdecimal()
            or not re.fullmatch(r"\d+\.\d+", modified)
        ):
            raise ValueError("Invalid queue entry")
        files[name] = (int(inode), int(float(modified) * 1e9))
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
    now: float, emit: Callable[[Kind, str, str], None], error: Callable[[str], None]
) -> None:
    """Use Docker's full ID so a recreated guest cannot take over a pending read."""
    try:
        local = core.detect_local_host(core.default_runner)
    except core.HostProbeError:
        error("Could not identify host for review queues")
        return
    if local not in {core.FleetHost.MAC, core.FleetHost.PC}:
        return
    hosts = [local] if local == core.FleetHost.PC else [local, core.FleetHost.PC]
    for host in hosts:
        target = core.resolve_target(host, local)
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
                    partial(_entries, target, cid), None, now
                ):
                    emit(kind, subject, detail)
            except (OSError, ValueError, OverflowError):
                error(f"Review queue unavailable for {subject}")
