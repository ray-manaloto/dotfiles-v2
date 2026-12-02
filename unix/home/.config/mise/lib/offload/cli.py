"""Cyclopts CLIs for `offload:run`, `offload:verify`, and `offload:quota`."""

from __future__ import annotations

import logging
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import cyclopts
import orjson

from dotfiles_py.generated.common.envelope_schema import CommonReturnCode
from dotfiles_py.generated.offload_policy_schema import OffloadHost, OffloadPolicy
from dotfiles_py.generated.offload_report_schema import (
    OffloadActionStatus,
    OffloadCommand,
    OffloadErrorCode,
    OffloadErrorEntry,
    OffloadQuotaLevel,
    OffloadReportResponse,
)
from dotfiles_py.logging import configure_logging, get_logger
from dotfiles_py.time_ns import now_ns_pair
from fleet.core import HostProbeError, Runner, default_runner
from offload import core

JsonFlag = Annotated[bool, cyclopts.Parameter(name="--json", negative="")]
ApplyFlag = Annotated[bool, cyclopts.Parameter(name="--apply", negative="")]
ScheduledFlag = Annotated[bool, cyclopts.Parameter(name="--scheduled", negative="")]
RefreshFlag = Annotated[bool, cyclopts.Parameter(name="--refresh", negative="")]
CheckFlag = Annotated[bool, cyclopts.Parameter(name="--check", negative="")]


def _emit(payload: dict) -> None:
    sys.stdout.write(orjson.dumps(payload).decode() + "\n")


def _gib(n: int) -> str:
    return f"{n / 1024**3:.1f} GiB"


def _tib(n: int) -> str:
    return f"{n / 1024**4:.2f} TiB"


def _envelope_error(
    command: OffloadCommand,
    code: OffloadErrorCode,
    message: str,
    *,
    host: OffloadHost | None = None,
    apply: bool = False,
    ret_code: CommonReturnCode = CommonReturnCode.RET_SKIPPED,
) -> OffloadReportResponse:
    ts, ns = now_ns_pair()
    from dotfiles_py.generated.common.envelope_schema import ReturnEntry

    return OffloadReportResponse(
        command=command,
        host=host,
        apply=apply,
        actions=[],
        quota=None,
        timestamp=ts,
        timestamp_unix_ns=ns,
        errors=[OffloadErrorEntry(code=code, message=message)],
        returns=[ReturnEntry(code=ret_code, message=message)],
    )


def _setup_logging(state_root: Path | None) -> None:
    sdir = core.state_dir(state_root)
    configure_logging(
        jsonl_path=sdir / "offload.log.jsonl",
        level=logging.WARNING,
        file_level=logging.INFO,
    )


def _render_actions(resp: OffloadReportResponse) -> list[str]:
    mode = "APPLY" if resp.apply else "DRY-RUN (pass --apply to upload)"
    if resp.command is OffloadCommand.VERIFY:
        mode = "VERIFY (read-only)"
    host_label = resp.host.value if resp.host else "unknown"
    lines = [f"== offload:{resp.command.value} ({host_label}): {mode}"]
    if not resp.actions and not resp.errors:
        lines.append("   no matching archive candidates")
    for a in resp.actions:
        note = f" ({a.note})" if a.note else ""
        lines.append(
            f"   {a.status.value.upper():8} {a.rule_id}: {a.source_path} -> {a.remote_path} [{_gib(a.bytes)}]{note}"
        )
    for e in resp.errors:
        lines.append(f"FAIL  {e.message or e.code.value}")
    return lines


def _execute_run(
    *,
    rule: str | None = None,
    apply: bool = False,
    scheduled: bool = False,
    json_out: bool = False,
    policy: Path | None = None,
    runner: Runner | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    state_root: Path | None = None,
    now: datetime | None = None,
    platform: str | None = None,
    root: Path | None = None,
) -> int:
    _setup_logging(state_root)
    active_runner = runner or default_runner
    active_now = now or datetime.now(UTC)
    try:
        loaded: OffloadPolicy = core.load_policy(policy)
    except ValueError as exc:
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.RUN,
                    OffloadErrorCode.ERR_POLICY_INVALID,
                    str(exc),
                    apply=apply or scheduled,
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(f"offload:run: {exc}\n")
        return 2

    try:
        host = core.detect_offload_host(
            active_runner, platform=platform, home=home, root=root
        )
    except HostProbeError as exc:
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.RUN,
                    OffloadErrorCode.ERR_HOST_PROBE_FAILED,
                    str(exc),
                    apply=apply or scheduled,
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(f"FAIL  offload:run: {exc}\n")
        return 1

    if host is None:
        msg = "this machine is not an offload fleet host (mac or pc)"
        if scheduled:
            if json_out:
                _emit(
                    _envelope_error(
                        OffloadCommand.RUN,
                        OffloadErrorCode.ERR_HOST_UNSUPPORTED,
                        msg,
                        apply=True,
                        ret_code=CommonReturnCode.RET_SKIPPED,
                    ).model_dump(mode="json")
                )
            else:
                sys.stdout.write(f"SKIP: offload:run --scheduled ({msg})\n")
            return 0
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.RUN,
                    OffloadErrorCode.ERR_HOST_UNSUPPORTED,
                    msg,
                    apply=apply,
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(f"offload:run: {msg}\n")
        return 2

    effective_apply = apply or scheduled
    try:
        resp = core.run_offload(
            loaded,
            host,
            active_runner,
            active_now,
            apply=effective_apply,
            rule_id=rule,
            home=home,
            state_root=state_root,
            env=env,
        )
    except core.CredentialsMissingError as exc:
        if scheduled:
            if json_out:
                _emit(
                    _envelope_error(
                        OffloadCommand.RUN,
                        OffloadErrorCode.ERR_CREDENTIALS_MISSING,
                        f"not provisioned: {exc}",
                        host=host,
                        apply=effective_apply,
                        ret_code=CommonReturnCode.RET_SKIPPED,
                    ).model_dump(mode="json")
                )
            else:
                sys.stdout.write(
                    f"SKIP: offload:run --scheduled (not provisioned: {exc})\n"
                )
            return 0
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.RUN,
                    OffloadErrorCode.ERR_CREDENTIALS_MISSING,
                    str(exc),
                    host=host,
                    apply=effective_apply,
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(
                f"offload:run: {exc}; follow docs/offload.md to provision Google Drive OAuth secrets\n"
            )
        return 2
    except core.CredentialsInvalidError as exc:
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.RUN,
                    OffloadErrorCode.ERR_CREDENTIALS_INVALID,
                    str(exc),
                    host=host,
                    apply=effective_apply,
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(f"offload:run: invalid credentials: {exc}\n")
        return 2
    except core.RunLockBusyError as exc:
        if scheduled:
            if json_out:
                _emit(
                    _envelope_error(
                        OffloadCommand.RUN,
                        OffloadErrorCode.ERR_LOCK_BUSY,
                        f"busy: {exc}",
                        host=host,
                        apply=effective_apply,
                        ret_code=CommonReturnCode.RET_SKIPPED,
                    ).model_dump(mode="json")
                )
            else:
                sys.stdout.write(f"SKIP: offload:run --scheduled (busy: {exc})\n")
            return 0
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.RUN,
                    OffloadErrorCode.ERR_LOCK_BUSY,
                    str(exc),
                    host=host,
                    apply=effective_apply,
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(f"offload:run: {exc}\n")
        return 1
    except ValueError as exc:
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.RUN,
                    OffloadErrorCode.ERR_INVALID_INPUT,
                    str(exc),
                    host=host,
                    apply=effective_apply,
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(f"offload:run: {exc}\n")
        return 2

    get_logger("offload.run").info("offload_run", response=resp)
    if json_out:
        _emit(resp.model_dump(mode="json"))
    else:
        sys.stdout.write("\n".join(_render_actions(resp)) + "\n")
    has_failure = bool(resp.errors) or any(
        a.status is OffloadActionStatus.FAILED for a in resp.actions
    )
    return 1 if has_failure else 0


def _execute_verify(
    *,
    rule: str | None = None,
    json_out: bool = False,
    policy: Path | None = None,
    runner: Runner | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    state_root: Path | None = None,
    now: datetime | None = None,
    platform: str | None = None,
    root: Path | None = None,
) -> int:
    _setup_logging(state_root)
    active_runner = runner or default_runner
    active_now = now or datetime.now(UTC)
    try:
        loaded = core.load_policy(policy)
    except ValueError as exc:
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.VERIFY,
                    OffloadErrorCode.ERR_POLICY_INVALID,
                    str(exc),
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(f"offload:verify: {exc}\n")
        return 2

    try:
        host = core.detect_offload_host(
            active_runner, platform=platform, home=home, root=root
        )
    except HostProbeError as exc:
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.VERIFY,
                    OffloadErrorCode.ERR_HOST_PROBE_FAILED,
                    str(exc),
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(f"FAIL  offload:verify: {exc}\n")
        return 1

    if host is None:
        msg = "this machine is not an offload fleet host (mac or pc)"
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.VERIFY,
                    OffloadErrorCode.ERR_HOST_UNSUPPORTED,
                    msg,
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(f"offload:verify: {msg}\n")
        return 2

    try:
        resp = core.verify_offload(
            loaded,
            host,
            active_runner,
            active_now,
            rule_id=rule,
            home=home,
            state_root=state_root,
            env=env,
        )
    except core.CredentialsMissingError as exc:
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.VERIFY,
                    OffloadErrorCode.ERR_CREDENTIALS_MISSING,
                    str(exc),
                    host=host,
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(
                f"offload:verify: {exc}; follow docs/offload.md to provision Google Drive OAuth secrets\n"
            )
        return 2
    except core.CredentialsInvalidError as exc:
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.VERIFY,
                    OffloadErrorCode.ERR_CREDENTIALS_INVALID,
                    str(exc),
                    host=host,
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(f"offload:verify: invalid credentials: {exc}\n")
        return 2
    except ValueError as exc:
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.VERIFY,
                    OffloadErrorCode.ERR_INVALID_INPUT,
                    str(exc),
                    host=host,
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(f"offload:verify: {exc}\n")
        return 2

    get_logger("offload.verify").info("offload_verify", response=resp)
    if json_out:
        _emit(resp.model_dump(mode="json"))
    else:
        sys.stdout.write("\n".join(_render_actions(resp)) + "\n")
    has_failure = bool(resp.errors) or any(
        a.status is OffloadActionStatus.FAILED for a in resp.actions
    )
    return 1 if has_failure else 0


def _execute_quota(
    *,
    refresh: bool = False,
    check: bool = False,
    json_out: bool = False,
    policy: Path | None = None,
    runner: Runner | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    state_root: Path | None = None,
    now_s: float | None = None,
    platform: str | None = None,
    root: Path | None = None,
) -> int:
    _setup_logging(state_root)
    active_runner = runner or default_runner
    try:
        loaded = core.load_policy(policy)
    except ValueError as exc:
        if check:
            sys.stdout.write(f"WARN  drive-quota: {exc}\n")
            return 0
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.QUOTA,
                    OffloadErrorCode.ERR_POLICY_INVALID,
                    str(exc),
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(f"offload:quota: {exc}\n")
        return 2

    try:
        host = core.detect_offload_host(
            active_runner, platform=platform, home=home, root=root
        )
    except HostProbeError as exc:
        if check:
            sys.stdout.write(f"WARN  drive-quota: {exc}\n")
            return 0
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.QUOTA,
                    OffloadErrorCode.ERR_HOST_PROBE_FAILED,
                    str(exc),
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(f"FAIL  offload:quota: {exc}\n")
        return 1

    if host is None:
        msg = "not an offload fleet host"
        if check:
            sys.stdout.write(f"SKIP: drive-quota ({msg})\n")
            return 0
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.QUOTA,
                    OffloadErrorCode.ERR_HOST_UNSUPPORTED,
                    msg,
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(f"offload:quota: {msg}\n")
        return 2

    try:
        resp = core.quota_report(
            loaded,
            active_runner,
            host=host,
            refresh=refresh,
            state_root=state_root,
            env=env,
            now_s=now_s,
        )
    except core.CredentialsMissingError as exc:
        if check:
            sys.stdout.write(f"SKIP: drive-quota (not provisioned: {exc})\n")
            return 0
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.QUOTA,
                    OffloadErrorCode.ERR_CREDENTIALS_MISSING,
                    str(exc),
                    host=host,
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(
                f"offload:quota: {exc}; follow docs/offload.md to provision Google Drive OAuth secrets\n"
            )
        return 2
    except core.CredentialsInvalidError as exc:
        if check:
            sys.stdout.write(f"WARN  drive-quota (credentials invalid: {exc})\n")
            return 0
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.QUOTA,
                    OffloadErrorCode.ERR_CREDENTIALS_INVALID,
                    str(exc),
                    host=host,
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(f"offload:quota: invalid credentials: {exc}\n")
        return 2
    except RuntimeError as exc:
        if check:
            sys.stdout.write(f"SKIP: drive-quota (offline or probe error: {exc})\n")
            return 0
        if json_out:
            _emit(
                _envelope_error(
                    OffloadCommand.QUOTA,
                    OffloadErrorCode.ERR_QUOTA_FAILED,
                    str(exc),
                    host=host,
                ).model_dump(mode="json")
            )
        else:
            sys.stderr.write(f"FAIL  offload:quota: {exc}\n")
        return 1

    get_logger("offload.quota").info("offload_quota", response=resp)
    q = resp.quota
    assert q is not None
    if json_out:
        _emit(resp.model_dump(mode="json"))
        return 0
    summary = (
        f"Google One: {_tib(q.pooled_used)} / {_tib(q.total)} ({q.used_percent:.1f}%)"
        f" · Drive {_tib(q.drive_used)} · Trash {_gib(q.trashed)} · Gmail+Photos {_gib(q.other)}"
        f"{' [cached]' if q.cached else ''}"
    )
    if check:
        prefix = "OK   " if q.level is OffloadQuotaLevel.OK else "WARN "
        sys.stdout.write(f"{prefix} drive-quota ({q.level.value}): {summary}\n")
        return 0
    sys.stdout.write(f"{q.level.value.upper():5} {summary}\n")
    return 0


app = cyclopts.App(name="offload", version_flags=())


@app.command(name="run")
def run_cmd(
    *,
    rule: str | None = None,
    apply: ApplyFlag = False,
    scheduled: ScheduledFlag = False,
    json_out: JsonFlag = False,
    policy: Path | None = None,
) -> int:
    """Plan or run 3-stage Google Drive cold archive offload."""
    return _execute_run(
        rule=rule,
        apply=apply,
        scheduled=scheduled,
        json_out=json_out,
        policy=policy,
    )


@app.command(name="verify")
def verify_cmd(
    *,
    rule: str | None = None,
    json_out: JsonFlag = False,
    policy: Path | None = None,
) -> int:
    """Verify local archive checksums against Google Drive without mutating files."""
    return _execute_verify(rule=rule, json_out=json_out, policy=policy)


@app.command(name="quota")
def quota_cmd(
    *,
    refresh: RefreshFlag = False,
    check: CheckFlag = False,
    json_out: JsonFlag = False,
    policy: Path | None = None,
) -> int:
    """Query Google One pooled storage quota via rclone about --json."""
    return _execute_quota(
        refresh=refresh,
        check=check,
        json_out=json_out,
        policy=policy,
    )


def main(argv: Sequence[str] | None = None) -> int:
    return app(argv, result_action="return_value")


def run_main(
    argv: Sequence[str] | None = None,
    *,
    runner: Runner | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    state_root: Path | None = None,
    now: datetime | None = None,
    platform: str | None = None,
    root: Path | None = None,
) -> int:
    """Entrypoint for `offload:run` (with injectable test hooks)."""
    run_app = cyclopts.App(name="offload-run", version_flags=())

    @run_app.default
    def _default(
        *,
        rule: str | None = None,
        apply: ApplyFlag = False,
        scheduled: ScheduledFlag = False,
        json_out: JsonFlag = False,
        policy: Path | None = None,
    ) -> int:
        return _execute_run(
            rule=rule,
            apply=apply,
            scheduled=scheduled,
            json_out=json_out,
            policy=policy,
            runner=runner,
            env=env,
            home=home,
            state_root=state_root,
            now=now,
            platform=platform,
            root=root,
        )

    return run_app(argv, result_action="return_value")


def verify_main(
    argv: Sequence[str] | None = None,
    *,
    runner: Runner | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    state_root: Path | None = None,
    now: datetime | None = None,
    platform: str | None = None,
    root: Path | None = None,
) -> int:
    """Entrypoint for `offload:verify` (with injectable test hooks)."""
    verify_app = cyclopts.App(name="offload-verify", version_flags=())

    @verify_app.default
    def _default(
        *,
        rule: str | None = None,
        json_out: JsonFlag = False,
        policy: Path | None = None,
    ) -> int:
        return _execute_verify(
            rule=rule,
            json_out=json_out,
            policy=policy,
            runner=runner,
            env=env,
            home=home,
            state_root=state_root,
            now=now,
            platform=platform,
            root=root,
        )

    return verify_app(argv, result_action="return_value")


def quota_main(
    argv: Sequence[str] | None = None,
    *,
    runner: Runner | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    state_root: Path | None = None,
    now_s: float | None = None,
    platform: str | None = None,
    root: Path | None = None,
) -> int:
    """Entrypoint for `offload:quota` (with injectable test hooks)."""
    quota_app = cyclopts.App(name="offload-quota", version_flags=())

    @quota_app.default
    def _default(
        *,
        refresh: RefreshFlag = False,
        check: CheckFlag = False,
        json_out: JsonFlag = False,
        policy: Path | None = None,
    ) -> int:
        return _execute_quota(
            refresh=refresh,
            check=check,
            json_out=json_out,
            policy=policy,
            runner=runner,
            env=env,
            home=home,
            state_root=state_root,
            now_s=now_s,
            platform=platform,
            root=root,
        )

    return quota_app(argv, result_action="return_value")
