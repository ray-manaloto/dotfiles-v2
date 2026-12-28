"""CLI behind the global tasks monit:alert, disk:log, disk:snapshot and disk:check (docs/disk-watch.md)."""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from typing import Annotated

import cyclopts

from disk_watch import check, watch
from dotfiles_py.generated.common.envelope_schema import (
    CommonErrorCode,
    CommonReturnCode,
    ErrorEntry,
    ReturnEntry,
)
from dotfiles_py.generated.disk_watch_schema import DiskCheckLevel, DiskCheckResponse
from dotfiles_py.time_ns import now_ns_pair
from fleet import core

app = cyclopts.App(name="disk-watch", version_flags=())


@app.command(name="alert")
def alert_cmd() -> int:
    """Notify the owner of a monit alert and record it in monit-alert.json."""
    record, failed = watch.alert(dict(os.environ), watch.state_dir())
    sys.stdout.write(record.model_dump_json() + "\n")
    if failed:
        sys.stderr.write("monit:alert: " + "; ".join(failed) + "\n")
        return 1
    return 0


@app.command(name="probe-slow")
def probe_slow_cmd() -> int:
    """Warn (at most once per 3.5 hours) that a monit probe was killed: the host is overloaded, not the disk."""
    record, failed = watch.probe_slow(dict(os.environ), watch.state_dir())
    # The raw description can contain a complete disk sample. Keep it in probe-slow.json only.
    summary = record.model_copy(update={"description": "Disk check cut off."})
    sys.stdout.write(summary.model_dump_json() + "\n")
    if failed:
        sys.stderr.write("monit:probe-slow: " + "; ".join(failed) + "\n")
        return 1
    return 0


@app.command(name="log")
def log_cmd() -> int:
    """Append one sample of free space and the biggest writers to samples.jsonl."""
    try:
        record, problem = watch.sample(watch.state_dir())
    except OSError as exc:
        sys.stderr.write(f"disk:log: {exc}\n")
        return 1
    sys.stdout.write(record.model_dump_json() + "\n")
    if problem:
        # monit's disk-log rule alerts on a non-zero exit (a failed scan, snapshot or baseline write; usually a full
        # disk). The sample line above was still written when possible.
        sys.stderr.write(f"disk:log: {problem}\n")
        return 1
    return 0


@app.command(name="snapshot")
def snapshot_cmd() -> int:
    """Record the biggest folders, ps and big or deleted-but-open files in a new folder."""
    try:
        done = watch.snapshot(watch.state_dir() / "snapshots", watch.roots())
    except OSError as exc:
        sys.stderr.write(f"disk:snapshot: {exc}\n")
        return 1
    sys.stdout.write(done.model_dump_json() + "\n")
    return 0


@app.command(name="check")
def check_cmd(
    *,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json", negative="")] = False,
) -> int:
    """Host disk doctor: fail at the registry fail threshold; warn on unlimited Content Caching or a stopped monit."""
    errors: list[ErrorEntry] = []
    returns: list[ReturnEntry] = []
    found = []
    try:
        host = core.detect_local_host(core.default_runner)
    except core.HostProbeError as exc:
        host = None
        errors.append(
            ErrorEntry(code=CommonErrorCode.ERR_PRECONDITION_FAILED, message=str(exc))
        )
    if host is None and not errors:
        returns.append(
            ReturnEntry(
                code=CommonReturnCode.RET_SKIPPED,
                message="not a fleet host (dev container or other guest)",
            )
        )
    elif host is not None:
        try:
            found = check.findings(core.load_registry(), host)
        except ValueError as exc:
            errors.append(
                ErrorEntry(code=CommonErrorCode.ERR_INVALID_INPUT, message=str(exc))
            )
    ts, ns = now_ns_pair()
    resp = DiskCheckResponse(
        findings=found,
        timestamp=ts,
        timestamp_unix_ns=ns,
        errors=errors,
        returns=returns,
    )
    failed = bool(errors) or any(f.level is DiskCheckLevel.FAIL for f in found)
    if json_out:
        sys.stdout.write(resp.model_dump_json() + "\n")
    else:
        for r in returns:
            sys.stdout.write(f"SKIP  disk:check: {r.message}\n")
        for f in found:
            sys.stdout.write(
                f"{f.level.value.upper():4}  {f.name.value}: {f.message}\n"
            )
        for e in errors:
            sys.stdout.write(f"FAIL  disk:check: {e.message}\n")
    return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    return app(argv, result_action="return_value")
