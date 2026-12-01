"""CLIs for `fleet:status` (drift and disk view) and `host:reclaim` (built-in prune tools)."""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Annotated, Literal

import cyclopts
import orjson

from dotfiles_py.generated.common.envelope_schema import CommonReturnCode, ReturnEntry
from dotfiles_py.generated.fleet_registry_schema import FleetHost, FleetRegistry
from dotfiles_py.generated.fleet_status_schema import (
    FleetDiskLevel,
    FleetDrift,
    FleetErrorCode,
    FleetErrorEntry,
    FleetStatusResponse,
    FleetTargetReport,
)
from dotfiles_py.generated.host_reclaim_schema import (
    HostReclaimResponse,
    HostReclaimTargetReport,
    ReclaimStatus,
)
from dotfiles_py.logging import configure_logging, get_logger
from dotfiles_py.time_ns import now_ns_pair
from fleet import core, reclaim

TargetName = Literal["host", "mac", "pc", "vm", "all"]
CheckName = Literal["disk", "drift"]
REMOTE_MISE = "/usr/local/bin/mise"
REMOTE_RECLAIM_TIMEOUT_S = 3600.0
ALL_HOSTS = (FleetHost.MAC, FleetHost.PC, FleetHost.VM)


def _err(code: FleetErrorCode, message: str, **detail: str) -> FleetErrorEntry:
    return FleetErrorEntry(code=code, message=message, detail=detail or None)


def _hosts(target: TargetName, local: FleetHost | None) -> list[FleetHost]:
    if target == "all":
        return list(ALL_HOSTS)
    if target == "host":
        if local is None:
            raise ValueError(
                "this machine is not a fleet host (dev container or unknown OS)"
            )
        return [local]
    return [FleetHost(target)]


def _emit(payload: dict) -> None:
    sys.stdout.write(orjson.dumps(payload).decode() + "\n")


def _fan_out[T](hosts: Sequence[FleetHost], fn: Callable[[FleetHost], T]) -> list[T]:
    """Run *fn* per host concurrently; results keep the host order (per-target buffering)."""
    if len(hosts) == 1:
        return [fn(hosts[0])]
    with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
        return list(pool.map(fn, hosts))


# ---------------------------------------------------------------- fleet:status


def collect_status(
    registry: FleetRegistry,
    hosts: Sequence[FleetHost],
    local: FleetHost | None,
    runner: core.Runner,
    *,
    ssh_host: str = "pc",
    usage: Callable | None = None,
) -> FleetStatusResponse:
    def one(host: FleetHost) -> tuple[FleetTargetReport, list[FleetErrorEntry]]:
        errors: list[FleetErrorEntry] = []
        try:
            target = core.resolve_target(host, local, ssh_host)
        except ValueError as exc:
            return (
                FleetTargetReport(
                    target=host, reachable=False, observations=[], reclaimable=[]
                ),
                [_err(FleetErrorCode.ERR_UNREACHABLE, str(exc), target=host.value)],
            )
        try:
            disk = core.read_disk(
                target,
                runner,
                registry.retention,
                **({"usage": usage} if usage else {}),
            )
        except RuntimeError as exc:
            errors.append(
                _err(FleetErrorCode.ERR_UNREACHABLE, str(exc), target=host.value)
            )
            return (
                FleetTargetReport(
                    target=host, reachable=False, observations=[], reclaimable=[]
                ),
                errors,
            )
        observations, recl = [], []
        try:
            with_docker = core.docker_available(target, runner)
            observations = core.observe(
                registry, target, runner, with_docker=with_docker
            )
            if with_docker:
                recl = core.reclaimable(target, runner)
        except RuntimeError as exc:
            errors.append(
                _err(FleetErrorCode.ERR_COMMAND_FAILED, str(exc), target=host.value)
            )
        if disk.level is not FleetDiskLevel.OK:
            errors.append(
                _err(
                    FleetErrorCode.ERR_DISK_PRESSURE,
                    f"{host.value} {disk.path} at {disk.used_percent}% ({disk.level.value})",
                    target=host.value,
                )
            )
        return (
            FleetTargetReport(
                target=host,
                reachable=True,
                disk=disk,
                observations=observations,
                reclaimable=recl,
            ),
            errors,
        )

    results = _fan_out(hosts, one)
    errors = [e for _, errs in results for e in errs]
    timestamp, ns = now_ns_pair()
    return FleetStatusResponse(
        targets=[report for report, _ in results],
        errors=errors,
        returns=[
            ReturnEntry(
                code=CommonReturnCode.RET_PARTIAL if errors else CommonReturnCode.RET_OK
            )
        ],
        timestamp=timestamp,
        timestamp_unix_ns=ns,
    )


def _gib(n: int) -> str:
    return f"{n / 1024**3:.0f} GiB"


def _reclaim_hint(report: FleetTargetReport) -> str:
    top = ", ".join(
        f"{r.source} {r.reclaimable}"
        for r in report.reclaimable
        if not r.reclaimable.startswith("0B")
    )
    cmd = f"mise run host:reclaim --target {report.target.value}"
    return f"reclaimable: {top or 'none reported by docker'}; preview with `{cmd}`, then add --apply"


def render_status(
    resp: FleetStatusResponse, check: CheckName | None
) -> tuple[list[str], int]:
    """Text lines and exit code. disk: FAIL rows fail; drift: warn-only; no check: fail closed."""
    lines: list[str] = []
    rc = 0
    for report in resp.targets:
        t = report.target.value
        if not report.reachable:
            row = f"{t}: unreachable"
            if check == "drift":
                lines.append(f"WARN  fleet-drift: {row}")
            else:
                lines.append(f"FAIL  {t}: unreachable")
                rc = 1
            continue
        disk = report.disk
        if check in (None, "disk") and disk is not None:
            label = {
                FleetDiskLevel.OK: "OK  ",
                FleetDiskLevel.WARN: "WARN",
                FleetDiskLevel.FAIL: "FAIL",
            }[disk.level]
            msg = f"{label}  disk-pressure {t}: {disk.path} {disk.used_percent}% used, {_gib(disk.free_bytes)} free"
            if disk.level is not FleetDiskLevel.OK:
                msg += f"; {_reclaim_hint(report)}"
            lines.append(msg)
            if disk.level is FleetDiskLevel.FAIL:
                rc = 1
        if check in (None, "drift"):
            bad = [o for o in report.observations if o.drift is not FleetDrift.OK]
            ok = len(report.observations) - len(bad)
            prefix = "WARN  fleet-drift" if check == "drift" else "DRIFT"
            for o in bad:
                lines.append(
                    f"{prefix} {t}: {o.kind.value} {o.name} ({o.state}) {o.drift.value}"
                )
            if check is None:
                lines.append(
                    f"OK    {t}: {ok} declared workload(s) in their expected state"
                )
    if check is None:
        for e in resp.errors:
            if e.code is not FleetErrorCode.ERR_DISK_PRESSURE:
                lines.append(f"FAIL  {e.message}")
                rc = 1
    if check == "drift":
        for e in resp.errors:
            if e.code is FleetErrorCode.ERR_COMMAND_FAILED:
                lines.append(f"WARN  fleet-drift: {e.message}")
        rc = 0
    return lines, rc


status_app = cyclopts.App(name="fleet-status", version_flags=())


@status_app.default
def status(
    *,
    target: TargetName = "all",
    host: str = "pc",
    check: CheckName | None = None,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json", negative="")] = False,
    registry: Path | None = None,
) -> int:
    """Report declared-vs-running drift and disk pressure for the fleet."""
    configure_logging(level=logging.WARNING)
    try:
        reg = core.load_registry(registry)
    except ValueError as exc:
        sys.stderr.write(f"fleet:status: {exc}\n")
        return 2
    local = core.detect_local_host(core.default_runner)
    try:
        hosts = _hosts(target, local)
    except ValueError as exc:
        if check is not None:
            sys.stdout.write(f"SKIP: fleet {check} check ({exc})\n")
            return 0
        sys.stderr.write(f"fleet:status: {exc}\n")
        return 2
    resp = collect_status(reg, hosts, local, core.default_runner, ssh_host=host)
    get_logger("fleet.status").info("fleet_status", response=resp)
    lines, rc = render_status(resp, check)
    if json_out:
        _emit(resp.model_dump(mode="json"))
    else:
        sys.stdout.write("\n".join(lines) + "\n")
    return rc


# ---------------------------------------------------------------- host:reclaim


def run_local_leaf(
    registry: FleetRegistry,
    target: core.Target,
    runner: core.Runner,
    *,
    apply: bool,
    include_volumes: bool,
    usage: Callable | None = None,
) -> tuple[HostReclaimTargetReport, list[FleetErrorEntry]]:
    errors: list[FleetErrorEntry] = []
    kw = {"usage": usage} if usage else {}
    before = None
    try:
        before = core.read_disk(target, runner, registry.retention, **kw)
    except RuntimeError as exc:
        errors.append(
            _err(FleetErrorCode.ERR_COMMAND_FAILED, str(exc), target=target.host.value)
        )
    try:
        actions = reclaim.plan(
            registry, target, runner, core.utcnow(), include_volumes=include_volumes
        )
    except RuntimeError as exc:
        errors.append(
            _err(FleetErrorCode.ERR_COMMAND_FAILED, str(exc), target=target.host.value)
        )
        return reclaim.report(target, [], apply=apply, disk_before=before), errors
    after = None
    if apply:
        actions = reclaim.apply_actions(actions, runner)
        try:
            after = core.read_disk(target, runner, registry.retention, **kw)
        except RuntimeError as exc:
            errors.append(
                _err(
                    FleetErrorCode.ERR_COMMAND_FAILED,
                    str(exc),
                    target=target.host.value,
                )
            )
    return reclaim.report(
        target, actions, apply=apply, disk_before=before, disk_after=after
    ), errors


def run_remote_leaf(
    target: core.Target, runner: core.Runner, *, apply: bool, include_volumes: bool
) -> tuple[list[HostReclaimTargetReport], list[FleetErrorEntry]]:
    cmd = [REMOTE_MISE, "run", "host:reclaim", "--target", "host", "--json"]
    if apply:
        cmd.append("--apply")
    if include_volumes:
        cmd.append("--include-volumes")
    rc, out, err = runner(target.argv(cmd), REMOTE_RECLAIM_TIMEOUT_S)
    last = next(
        (ln for ln in reversed(out.strip().splitlines()) if ln.startswith("{")), ""
    )
    try:
        resp = HostReclaimResponse.model_validate(orjson.loads(last))
    except orjson.JSONDecodeError, ValueError:
        detail = (err or out).strip().splitlines()
        return [], [
            _err(
                FleetErrorCode.ERR_UNREACHABLE,
                f"host:reclaim on {target.host.value} gave no report (rc={rc}): "
                f"{detail[-1][:200] if detail else 'no output'}",
                target=target.host.value,
            )
        ]
    return list(resp.reports), list(resp.errors)


def collect_reclaim(
    registry: FleetRegistry,
    hosts: Sequence[FleetHost],
    local: FleetHost | None,
    runner: core.Runner,
    *,
    apply: bool,
    include_volumes: bool,
    ssh_host: str = "pc",
    usage: Callable | None = None,
) -> HostReclaimResponse:
    def one(
        host: FleetHost,
    ) -> tuple[list[HostReclaimTargetReport], list[FleetErrorEntry]]:
        try:
            target = core.resolve_target(host, local, ssh_host)
        except ValueError as exc:
            return [], [
                _err(FleetErrorCode.ERR_UNREACHABLE, str(exc), target=host.value)
            ]
        if target.local:
            report, errors = run_local_leaf(
                registry,
                target,
                runner,
                apply=apply,
                include_volumes=include_volumes,
                usage=usage,
            )
            return [report], errors
        return run_remote_leaf(
            target, runner, apply=apply, include_volumes=include_volumes
        )

    results = _fan_out(hosts, one)
    reports = [r for rs, _ in results for r in rs]
    errors = [e for _, es in results for e in es]
    failed = any(a.status is ReclaimStatus.FAILED for r in reports for a in r.actions)
    if errors or failed:
        code = CommonReturnCode.RET_PARTIAL
    elif apply:
        code = CommonReturnCode.RET_OK
    else:
        code = CommonReturnCode.RET_DRY_RUN
    timestamp, ns = now_ns_pair()
    return HostReclaimResponse(
        reports=reports,
        errors=errors,
        returns=[ReturnEntry(code=code)],
        timestamp=timestamp,
        timestamp_unix_ns=ns,
    )


def render_reclaim(resp: HostReclaimResponse) -> tuple[list[str], int]:
    lines: list[str] = []
    rc = 0
    for report in resp.reports:
        mode = "APPLY" if report.apply else "DRY-RUN (pass --apply to execute)"
        lines.append(f"== {report.target.value}: {mode}")
        if report.disk_before is not None:
            d = report.disk_before
            lines.append(
                f"   disk before: {d.path} {d.used_percent}% used, {_gib(d.free_bytes)} free"
            )
        for a in report.actions:
            cmd = " ".join(a.argv) if a.argv else "-"
            tail = (
                f" [{len(a.items)} item(s): {', '.join(a.items[:8])}{' ...' if len(a.items) > 8 else ''}]"
                if a.items
                else ""
            )
            note = f" ({a.note})" if a.note else ""
            lines.append(
                f"   {a.status.value.upper():8} {a.source.value}: {cmd}{tail}{note}"
            )
            if a.status is ReclaimStatus.FAILED:
                rc = 1
        if report.disk_after is not None:
            d = report.disk_after
            lines.append(
                f"   disk after:  {d.path} {d.used_percent}% used, {_gib(d.free_bytes)} free"
            )
    for e in resp.errors:
        lines.append(f"FAIL  {e.message}")
        rc = 1
    return lines, rc


reclaim_app = cyclopts.App(name="host-reclaim", version_flags=())


@reclaim_app.default
def reclaim_cmd(
    *,
    target: TargetName = "host",
    host: str = "pc",
    apply: bool = False,
    scheduled: bool = False,
    include_volumes: bool = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json", negative="")] = False,
    registry: Path | None = None,
) -> int:
    """Reclaim disk with built-in prune tools per the fleet registry (dry run by default)."""
    configure_logging(level=logging.WARNING)
    if scheduled and include_volumes:
        sys.stderr.write(
            "host:reclaim: --scheduled never removes volumes; drop --include-volumes\n"
        )
        return 2
    if scheduled and target != "host":
        sys.stderr.write(
            "host:reclaim: --scheduled runs only on the local host (--target host)\n"
        )
        return 2
    try:
        reg = core.load_registry(registry)
    except ValueError as exc:
        sys.stderr.write(f"host:reclaim: {exc}\n")
        return 2
    local = core.detect_local_host(core.default_runner)
    try:
        hosts = _hosts(target, local)
    except ValueError as exc:
        if scheduled:
            sys.stdout.write(f"SKIP: host:reclaim --scheduled ({exc})\n")
            return 0
        sys.stderr.write(f"host:reclaim: {exc}\n")
        return 2
    resp = collect_reclaim(
        reg,
        hosts,
        local,
        core.default_runner,
        apply=apply or scheduled,
        include_volumes=include_volumes,
        ssh_host=host,
    )
    get_logger("fleet.reclaim").info("host_reclaim", response=resp)
    lines, rc = render_reclaim(resp)
    if json_out:
        _emit(resp.model_dump(mode="json"))
    else:
        sys.stdout.write("\n".join(lines) + "\n")
    return rc


def status_main(argv: Sequence[str] | None = None) -> int:
    return status_app(argv, result_action="return_value")


def reclaim_main(argv: Sequence[str] | None = None) -> int:
    return reclaim_app(argv, result_action="return_value")
