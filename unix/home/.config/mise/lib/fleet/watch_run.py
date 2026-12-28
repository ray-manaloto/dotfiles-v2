"""Run one host's five-minute fleet watch or check the last completed scan."""

from __future__ import annotations

import re
import sys
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time_ns

from filelock import FileLock, Timeout

from dotfiles_py.generated.fleet_watch_run_schema import FleetWatchRun, ScreenAge
from fleet import core, watch, watch_alarm
from herdr_roll.models import write_atomic

MAX_AGE_NS = 600 * 10**9


def awaiting_first_scan(path: Path) -> bool:
    """Give a newly deployed job two ticks without claiming it ran."""
    if path.exists() or path.is_symlink():
        return False
    marker = path.with_suffix(".first-check")
    if not marker.exists():
        # Publish a complete timestamp without replacing a competing check's.
        with NamedTemporaryFile(dir=marker.parent) as stream:
            stream.write(str(time_ns()).encode("ascii"))
            stream.flush()
            with suppress(FileExistsError):
                marker.hardlink_to(stream.name)
    try:
        started = int(marker.read_text(encoding="ascii"))
    except ValueError:
        return False
    return 0 <= time_ns() - started < MAX_AGE_NS


def last_scan(path: Path) -> FleetWatchRun | None:
    try:
        return FleetWatchRun.model_validate_json(path.read_bytes())
    except (FileNotFoundError, ValueError):
        return None


def fresh(scan: FleetWatchRun) -> bool:
    return 0 <= time_ns() - scan.timestamp_unix_ns <= MAX_AGE_NS


def scan_host(host: core.FleetHost, path: Path) -> int:
    sources = watch.Sources.local()
    old = last_scan(path)
    history = (
        {
            (item.identity,): (bytes.fromhex(item.digest), item.since)
            for item in old.screens
            if item.since <= old.timestamp_unix_ns // 10**9
        }
        if old and fresh(old)
        else {}
    )
    snapshot = watch.collect(history, sources, scheduled_host=host)
    # Scheduled errors contain only source names, checked IDs and safe reasons.
    # Never serialize tab details, queue contents or subprocess diagnostics.
    sys.stdout.write(
        f"fleet:watch {host.value} tabs={len(snapshot.tabs)} errors={len(snapshot.errors)}\n"
    )
    for error in snapshot.errors:
        sys.stdout.write(f"ERROR {error.message}\n")
    for event in snapshot.events:
        if event.kind in (watch.Kind.REVIEW_QUEUE, watch.Kind.NEW_REVIEW_REQUEST):
            continue
        if not re.fullmatch(r"t[a-z0-9]+|reviewers|(?:pc|mac)/[\w-]+", event.subject):
            continue
        detail = ""
        if event.kind in (
            watch.Kind.REVIEW_RESULT_UNREAD,
            watch.Kind.REVIEW_UNCLAIMED,
        ) and (match := re.search(r"-([0-9a-f]{8}(?: t[a-z0-9]+)?)$", event.message)):
            detail = f" {match[1]}"
        sys.stdout.write(f"{event.kind.value} {event.subject}{detail}\n")
    state = FleetWatchRun(
        # A failed inventory observes no screens. Do not refresh old fingerprints.
        timestamp_unix_ns=old.timestamp_unix_ns
        if old and not sources.inventory_valid
        else snapshot.timestamp_unix_ns,
        complete=not snapshot.errors,
        screens=[
            ScreenAge(identity=key[0], digest=digest.hex(), since=since)
            for key, (digest, since) in history.items()
        ],
    )
    write_atomic(path, state.model_dump_json())
    return 0 if state.complete else 2


def run(*, check: bool, listen: bool = False) -> int:
    try:
        host = core.detect_local_host(core.default_runner)
        if host not in (core.FleetHost.MAC, core.FleetHost.PC):
            sys.stdout.write("SKIP: fleet:watch runs on the Mac host and pc\n")
            return 0
        path = (
            Path.home() / ".local/state/dotfiles-v2/fleet-watch" / f"{host.value}.json"
        )
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if listen:
            watch_alarm.listen(path.parent)
            return 0
        if check:
            if awaiting_first_scan(path):
                sys.stdout.write(
                    "WARN: waiting up to ten minutes for the first fleet:watch scan\n"
                )
                return 0
            last = last_scan(path)
            if last is None or not last.complete or not fresh(last):
                sys.stdout.write(
                    "FAIL: latest fleet:watch scan missing, incomplete or stale\n"
                )
                return 1
            sys.stdout.write(
                "PASS: latest fleet:watch scan complete within ten minutes\n"
            )
            return 0
        with FileLock(path.with_suffix(".lock"), timeout=0):
            return scan_host(host, path)
    except (OSError, Timeout, core.HostProbeError):
        sys.stderr.write("FAIL: fleet:watch host, lock or state unavailable\n")
        return 1
