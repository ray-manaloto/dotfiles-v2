"""CLIs for `fleet:status` (drift and disk view) and `host:reclaim` (built-in prune tools)."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Annotated, Literal

import cyclopts
import orjson

from dotfiles_py.generated.common.envelope_schema import CommonReturnCode, ReturnEntry
from dotfiles_py.generated.fleet_registry_schema import (
    FleetHost,
    FleetRegistry,
    FleetRetention,
)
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


def _per_target[T](
    hosts: Sequence[FleetHost],
    fn: Callable[[FleetHost], T],
    on_error: Callable[[FleetHost, Exception], T],
) -> list[T]:
    """Run *fn* per host in order. `--target all` is fanned out by mise itself (`mise run -j ... :::`
    in the task wrapper), so a process normally sees one host. An unexpected exception becomes that
    host's error result (*on_error*), so the response envelope always survives.
    """
    results: list[T] = []
    for host in hosts:
        try:
            results.append(fn(host))
        except Exception as exc:
            results.append(on_error(host, exc))
    return results


def _state_log(name: str) -> Path:
    """JSONL audit sink under $XDG_STATE_HOME/dotfiles-v2/fleet/ (file sink of the dual-sink logger)."""
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".local" / "state"
    path = base / "dotfiles-v2" / "fleet" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


# ---------------------------------------------------------------- fleet:status


def collect_status(
    registry: FleetRegistry,
    hosts: Sequence[FleetHost],
    local: FleetHost | None,
    runner: core.Runner,
    *,
    ssh_host: str = "pc",
    usage: Callable | None = None,
    check: CheckName | None = None,
) -> FleetStatusResponse:
    """Collect per-target reports; a `disk` check reads only the disk (plus `system df` when the
    level is not OK), and a `drift` check skips `system df`, so neither can exceed its doctor
    timeout on an unrelated slow probe."""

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
        if check == "disk":
            if disk.level is not FleetDiskLevel.OK:
                try:
                    if core.docker_available(target, runner):
                        recl = core.reclaimable(target, runner)
                except RuntimeError:
                    recl = []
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
                    observations=[],
                    reclaimable=recl,
                ),
                errors,
            )
        try:
            with_docker = core.docker_available(target, runner)
            if with_docker:
                try:
                    core.verify_docker_endpoint(target, runner)
                except RuntimeError as exc:
                    with_docker = False
                    errors.append(
                        _err(
                            FleetErrorCode.ERR_COMMAND_FAILED,
                            str(exc),
                            target=host.value,
                        )
                    )
            elif core.expects_docker(registry, host):
                errors.append(
                    _err(
                        FleetErrorCode.ERR_COMMAND_FAILED,
                        f"docker is not reachable on {host.value}, which the registry declares Docker workloads for",
                        target=host.value,
                    )
                )
            if (
                host is FleetHost.MAC
                and target.local
                and core.shutil.which("tart") is None
            ):
                errors.append(
                    _err(
                        FleetErrorCode.ERR_COMMAND_FAILED,
                        "tart is not on PATH on mac; Tart VM drift was not checked",
                        target=host.value,
                    )
                )
            observations = core.observe(
                registry, target, runner, with_docker=with_docker
            )
            if with_docker and check != "drift":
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

    def crashed(
        host: FleetHost, exc: Exception
    ) -> tuple[FleetTargetReport, list[FleetErrorEntry]]:
        return (
            FleetTargetReport(
                target=host, reachable=False, observations=[], reclaimable=[]
            ),
            [
                _err(
                    FleetErrorCode.ERR_UNKNOWN,
                    f"{host.value}: {exc!r}"[:300],
                    target=host.value,
                )
            ],
        )

    results = _per_target(hosts, one, crashed)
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


def _signed_gib(n: int) -> str:
    """Freed space with two decimals and a sign: a prune often frees well under 1 GiB."""
    return f"{n / 1024**3:+.2f} GiB"


def _reclaim_hint(report: FleetTargetReport) -> str:
    ranked = sorted(
        (r for r in report.reclaimable if core.size_bytes(r.reclaimable) > 0),
        key=lambda r: core.size_bytes(r.reclaimable),
        reverse=True,
    )
    top = ", ".join(f"{r.source} {r.reclaimable}" for r in ranked[:3])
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
                if report.reclaimable:
                    lines.append(f"INFO  {t}: {_reclaim_hint(report)}")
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
    configure_logging(
        jsonl_path=_state_log("fleet-status.log.jsonl"),
        level=logging.WARNING,
        file_level=logging.INFO,
    )
    try:
        reg = core.load_registry(registry)
    except ValueError as exc:
        sys.stderr.write(f"fleet:status: {exc}\n")
        return 2
    try:
        local = core.detect_local_host(core.default_runner)
    except core.HostProbeError as exc:
        if check == "drift":
            sys.stdout.write(f"WARN  fleet-drift: {exc}\n")
            return 0
        sys.stderr.write(f"FAIL  fleet:status: {exc}\n")
        return 1
    try:
        hosts = _hosts(target, local)
    except ValueError as exc:
        if check is not None:
            sys.stdout.write(f"SKIP: fleet {check} check ({exc})\n")
            return 0
        sys.stderr.write(f"fleet:status: {exc}\n")
        return 2
    resp = collect_status(
        reg, hosts, local, core.default_runner, ssh_host=host, check=check
    )
    get_logger("fleet.status").info("fleet_status", response=resp)
    lines, rc = render_status(resp, check)
    if json_out:
        _emit(resp.model_dump(mode="json"))
    else:
        sys.stdout.write("\n".join(lines) + "\n")
    return rc


# ---------------------------------------------------------------- host:reclaim


def _scheduled_cap_gate(
    target: core.Target,
    runner: core.Runner,
    retention: FleetRetention,
    usage: Callable | None,
    cap_now: bool = False,
) -> Callable[[reclaim.ReclaimAction], str | None]:
    """Re-decide the scheduled BuildKit cap right before it runs: the earlier prunes may have
    freed enough disk (or the cache may have shrunk) that the cap is no longer warranted."""
    kw = {"usage": usage} if usage else {}

    def gate(_action: reclaim.ReclaimAction) -> str | None:
        try:
            disk = core.read_disk(target, runner, retention, **kw)
        except RuntimeError:
            if not cap_now:
                return "size cap skipped: disk use unknown"
            disk = None
        reason, _cache_bytes = reclaim.cap_decision(
            target, runner, retention, disk, any_level=cap_now
        )
        return reason

    return gate


def run_local_leaf(
    registry: FleetRegistry,
    target: core.Target,
    runner: core.Runner,
    *,
    apply: bool,
    include_volumes: bool,
    scheduled: bool = False,
    enforce_cap: bool = False,
    cap_now: bool = False,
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
            registry,
            target,
            runner,
            core.utcnow(),
            include_volumes=include_volumes,
            scheduled=scheduled,
            disk=before,
            enforce_cap=enforce_cap,
            cap_now=cap_now,
        )
    except RuntimeError as exc:
        errors.append(
            _err(FleetErrorCode.ERR_COMMAND_FAILED, str(exc), target=target.host.value)
        )
        return reclaim.report(target, [], apply=apply, disk_before=before), errors
    after = None
    if apply:

        def free() -> int:
            return core.read_disk(target, runner, registry.retention, **kw).free_bytes

        cap_gate = (
            _scheduled_cap_gate(
                target, runner, registry.retention, usage, cap_now=cap_now
            )
            if scheduled and enforce_cap
            else None
        )
        actions = reclaim.apply_actions(actions, runner, free=free, cap_gate=cap_gate)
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
    limit = registry.retention.disk_warn_percent
    result = reclaim.report(
        target, actions, apply=apply, disk_before=before, disk_after=after
    )
    # Free space moves by itself on a live disk, so "nothing" is anything under 0.1 GB.
    freed = result.freed_bytes or 0
    if after is not None and after.used_percent >= limit and freed < 10**8:
        sys.stderr.write(
            f"WARN host:reclaim: freed under 0.1 GB and {after.path} is still at {after.used_percent}% "
            f"(limit {limit}%)\n"
        )
    return result, errors


def run_remote_leaf(
    target: core.Target, runner: core.Runner, *, apply: bool, include_volumes: bool
) -> tuple[list[HostReclaimTargetReport], list[FleetErrorEntry]]:
    # The remote leaf is told which machine it must be; one reached under the wrong alias finds
    # that it is not that host and refuses before planning or applying anything.
    cmd = [
        REMOTE_MISE,
        "run",
        "host:reclaim",
        "--target",
        target.host.value,
        "--expect-local",
        "--json",
    ]
    if apply:
        cmd.append("--apply")
    if include_volumes:
        cmd.append("--include-volumes")
    rc, out, err = runner(target.argv(cmd), REMOTE_RECLAIM_TIMEOUT_S)
    # Its stderr holds the only record of what was deleted there, and its warnings.
    sys.stderr.write(reclaim.URL_USERINFO.sub(r"\1***@", err))
    last = next(
        (ln for ln in reversed(out.strip().splitlines()) if ln.startswith("{")), ""
    )
    try:
        resp = HostReclaimResponse.model_validate(orjson.loads(last))
    except (orjson.JSONDecodeError, ValueError):
        detail = (err or out).strip().splitlines()
        return [], [
            _err(
                FleetErrorCode.ERR_UNREACHABLE,
                f"host:reclaim on {target.host.value} gave no report (rc={rc}): "
                f"{detail[-1][:200] if detail else 'no output'}",
                target=target.host.value,
            )
        ]
    # A valid document is not success: the leaf must report exactly this target and mode, and a
    # non-zero exit stays a failure even then. A matching report is kept, so the operator still
    # sees which actions ran before the failure.
    reports = list(resp.reports)
    matches = (
        len(reports) == 1
        and reports[0].target is target.host
        and reports[0].apply is apply
    )
    if not matches:
        seen = [(r.target.value, r.apply) for r in reports]
        return [], [
            _err(
                FleetErrorCode.ERR_COMMAND_FAILED,
                f"host:reclaim on {target.host.value} exited {rc} with reports {seen}; "
                f"expected one {target.host.value} report with apply={apply}",
                target=target.host.value,
            ),
            *resp.errors,
        ]
    errors = list(resp.errors)
    if rc != 0:
        errors.insert(
            0,
            _err(
                FleetErrorCode.ERR_COMMAND_FAILED,
                f"host:reclaim on {target.host.value} exited {rc}; its report is kept",
                target=target.host.value,
            ),
        )
    return reports, errors


def collect_reclaim(
    registry: FleetRegistry,
    hosts: Sequence[FleetHost],
    local: FleetHost | None,
    runner: core.Runner,
    *,
    apply: bool,
    include_volumes: bool,
    scheduled: bool = False,
    enforce_cap: bool = False,
    cap_now: bool = False,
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
                scheduled=scheduled,
                enforce_cap=enforce_cap,
                cap_now=cap_now,
                usage=usage,
            )
            return [report], errors
        return run_remote_leaf(
            target, runner, apply=apply, include_volumes=include_volumes
        )

    def crashed(
        host: FleetHost, exc: Exception
    ) -> tuple[list[HostReclaimTargetReport], list[FleetErrorEntry]]:
        return [], [
            _err(
                FleetErrorCode.ERR_UNKNOWN,
                f"{host.value}: {exc!r}"[:300],
                target=host.value,
            )
        ]

    results = _per_target(hosts, one, crashed)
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
            freed = (
                f" [freed {_signed_gib(a.freed_bytes)}]"
                if a.freed_bytes is not None
                else ""
            )
            lines.append(
                f"   {a.status.value.upper():8} {a.source.value}: {cmd}{tail}{note}{freed}"
            )
            if a.status is ReclaimStatus.FAILED:
                rc = 1
                lines.extend(f"      | {ln}" for ln in a.output_tail)
        if report.disk_after is not None:
            d = report.disk_after
            lines.append(
                f"   disk after:  {d.path} {d.used_percent}% used, {_gib(d.free_bytes)} free"
            )
        if report.freed_bytes is not None:
            lines.append(f"   freed:       {_signed_gib(report.freed_bytes)}")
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
    enforce_cap: bool = False,
    cap_now: bool = False,
    include_volumes: bool = False,
    json_out: Annotated[bool, cyclopts.Parameter(name="--json", negative="")] = False,
    registry: Path | None = None,
    expect_local: bool = False,
) -> int:
    """Reclaim disk with built-in prune tools per the fleet registry (dry run by default)."""
    configure_logging(
        jsonl_path=_state_log("host-reclaim.log.jsonl"),
        level=logging.WARNING,
        file_level=logging.INFO,
    )
    for flag, given in (("--enforce-cap", enforce_cap), ("--cap-now", cap_now)):
        if given and not scheduled:
            sys.stderr.write(
                f"host:reclaim: {flag} needs --scheduled (an interactive --apply already enforces the cap)\n"
            )
            return 2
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
    try:
        local = core.detect_local_host(core.default_runner)
    except core.HostProbeError as exc:
        # Never a SKIP: on a real fleet host this would silently disable the schedule.
        sys.stderr.write(f"host:reclaim: {exc}\n")
        return 1
    if expect_local and (target in ("all", "host") or local is not FleetHost(target)):
        # A remote leaf must be the host it was sent to; reached under the wrong alias it stops
        # here instead of planning, applying or dispatching onward.
        sys.stderr.write(
            f"host:reclaim: this machine is {local.value if local else 'not a fleet host'}, "
            f"not {target}; refusing\n"
        )
        return 2
    try:
        hosts = _hosts(target, local)
    except ValueError as exc:
        hosts = []
        failure = exc
    else:
        failure = None
    if registry is not None and any(h is not local for h in hosts):
        # Remote leaves apply their own installed registry; an override would silently not travel.
        sys.stderr.write(
            "host:reclaim: --registry applies to the local host only; drop it for remote targets\n"
        )
        return 2
    if failure is not None:
        exc = failure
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
        scheduled=scheduled,
        enforce_cap=enforce_cap or cap_now,
        cap_now=cap_now,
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
