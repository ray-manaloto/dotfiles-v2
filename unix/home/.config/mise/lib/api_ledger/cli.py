"""`mise run api:run|api:spend|api:stop`: admission wrapper, spend report and stop switch (issue #139)."""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated

import cyclopts
import orjson

from api_ledger.ledger import (
    Ledger,
    LedgerError,
    load_caps,
    load_groups,
    read_settle_report,
    stop_runs,
)
from dotfiles_py.generated.api_ledger_schema import (
    ApiCostSource,
    ApiLedgerErrorCode,
    ApiLedgerErrorEntry,
    ApiPool,
    ApiRunOutcome,
    ApiSpendResponse,
)
from dotfiles_py.generated.common.envelope_schema import CommonReturnCode, ReturnEntry
from dotfiles_py.logging import configure_logging, get_logger
from dotfiles_py.time_ns import now_ns_pair
from env_quota.credits import free_credit

SETTLE_ENV = "API_LEDGER_SETTLE_FILE"
RUN_ID_ENV = "API_LEDGER_RUN_ID"
SELF_STOP_GRACE_SEC = 10.0

app = cyclopts.App(name="api-ledger", version_flags=())
JsonFlag = Annotated[bool, cyclopts.Parameter(name="--json", negative="")]


def _setup(state_dir: Path | None) -> Ledger:
    ledger = Ledger(state_dir)
    try:
        ledger.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        jsonl = ledger.dir / "events.log.jsonl"
    except OSError:
        jsonl = None
    # Refusals are already printed as one plain stderr line; the JSONL sink keeps the detail.
    configure_logging(jsonl_path=jsonl, level=logging.ERROR, file_level=logging.INFO)
    return ledger


def _emit(model: ApiRunOutcome | ApiSpendResponse, json_out: bool) -> None:
    if json_out:
        sys.stdout.write(orjson.dumps(model.model_dump(mode="json")).decode() + "\n")


@app.command(name="run")
def run_cmd(
    *cmd: str,
    pool: ApiPool,
    budget_usd: float,
    caps: Path,
    label: str | None = None,
    group: str | None = None,
    state_dir: Path | None = None,
    json_out: JsonFlag = False,
) -> int:
    """Reserve BUDGET_USD in POOL, run CMD in its own process group, then settle its cost."""
    ledger = _setup(state_dir)
    log = get_logger("api_ledger")
    ts, ns = now_ns_pair()
    outcome = ApiRunOutcome(
        pool=pool,
        budget_usd=budget_usd,
        timestamp=ts,
        timestamp_unix_ns=ns,
        errors=[],
        returns=[],
    )
    # An explicitly empty --group must not silently mean "no group" (fail closed); omit the flag instead.
    problem = (
        "no command given"
        if not cmd
        else "--group is empty; name a cap group or omit the flag"
        if group is not None and not group.strip()
        else None
    )
    if problem is not None:
        outcome = outcome.model_copy(
            update={
                "errors": [
                    ApiLedgerErrorEntry(
                        code=ApiLedgerErrorCode.ERR_INVALID_INPUT,
                        message=problem,
                    )
                ],
                "returns": [ReturnEntry(code=CommonReturnCode.RET_SKIPPED)],
            }
        )
        sys.stderr.write(f"api:run: {problem}\n")
        _emit(outcome, json_out)
        return 2
    try:
        run_id = ledger.reserve(
            pool,
            budget_usd,
            load_caps(caps),
            label,
            group=group,
            groups=load_groups(caps) if group is not None else None,
            credit=free_credit(pool),
        )
    except LedgerError as exc:
        log.warning(
            "api_run_refused", pool=pool, budget_usd=budget_usd, error=exc.entry
        )
        sys.stderr.write(f"api:run: refused: {exc}\n")
        _emit(
            outcome.model_copy(
                update={
                    "errors": [exc.entry],
                    "returns": [ReturnEntry(code=CommonReturnCode.RET_SKIPPED)],
                }
            ),
            json_out,
        )
        return 3

    errors: list[ApiLedgerErrorEntry] = []
    settle_file = ledger.dir / "settle" / f"{run_id}.json"
    try:
        settle_file.parent.mkdir(mode=0o700, exist_ok=True)
    except OSError as exc:
        errors.append(_err(ApiLedgerErrorCode.ERR_LEDGER_CORRUPT, f"settle dir: {exc}"))
    env = dict(os.environ, **{SETTLE_ENV: str(settle_file), RUN_ID_ENV: run_id})
    exit_code: int | None = None
    child: subprocess.Popen[bytes] | None = None
    reaped = False
    pending: list[int] = []

    def forward(signum: int, _frame: object) -> None:
        # Signals that arrive before the child exists are replayed to it once it does.
        if child is None:
            pending.append(signum)
        elif not reaped:
            _killpg(child.pid, signum)

    old = {
        s: signal.signal(s, forward)
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    }
    try:
        if not errors:
            try:
                child = subprocess.Popen(list(cmd), env=env, start_new_session=True)
            except OSError as exc:
                errors.append(_err(ApiLedgerErrorCode.ERR_COMMAND_FAILED, str(exc)))
        if child is not None:
            try:
                stopped = ledger.record_start(pool, run_id, child.pid)
            except LedgerError as exc:
                # Without a recorded identity api:stop could not reach it, so it must not run.
                stopped = True
                errors.append(exc.entry)
            if stopped or pending:
                # api:stop's sweep may already have passed this run, so the wrapper escalates itself.
                _killpg(child.pid, signal.SIGTERM)
                if not _wait_exit_unreaped(child.pid, timeout=SELF_STOP_GRACE_SEC):
                    _killpg(child.pid, signal.SIGKILL)
            _wait_exit_unreaped(child.pid)
            # Kill whatever the leader left behind in its group before the pid can be reused.
            _killpg(child.pid, signal.SIGKILL)
            exit_code = child.wait()
            reaped = True
    finally:
        for s, h in old.items():
            signal.signal(s, h)

    # Trust a cost report as-is only from a child that ran and exited cleanly. A failed child is
    # charged the budget, unless its report is higher: that can only raise the charge, never lower it.
    reported = read_settle_report(settle_file) if child is not None else None
    if reported is not None and exit_code != 0 and not reported > budget_usd:
        reported = None
    with contextlib.suppress(OSError):
        settle_file.unlink(missing_ok=True)
    if child is None:
        actual, source = (
            0.0,
            ApiCostSource.PROVIDER,
        )  # nothing ran, so nothing was spent
    elif reported is None:
        actual, source = budget_usd, ApiCostSource.BUDGET
    else:
        actual, source = reported, ApiCostSource.PROVIDER
    try:
        ledger.settle(pool, run_id, actual, source, exit_code)
    except LedgerError as exc:
        # The reservation stays open at its full budget, which over-counts but never under-counts.
        errors.append(exc.entry)
    failed = bool(errors) or exit_code != 0
    outcome = outcome.model_copy(
        update={
            "run_id": run_id,
            "actual_usd": round(actual, 6),
            "cost_source": source,
            "exit_code": exit_code,
            "errors": errors,
            "returns": [
                ReturnEntry(
                    code=CommonReturnCode.RET_PARTIAL
                    if failed
                    else CommonReturnCode.RET_OK
                )
            ],
        }
    )
    log.info("api_run_settled", outcome=outcome)
    overrun = round(actual - budget_usd, 6)
    if overrun > 0:
        # The true cost is recorded (never clamped), so the pool can pass its cap by the overrun;
        # a caller whose budget does not cover its worst case must raise its floor.
        log.warning(
            "api_run_overrun",
            pool=pool,
            run_id=run_id,
            budget_usd=budget_usd,
            actual_usd=round(actual, 6),
            overrun_usd=overrun,
        )
        sys.stderr.write(
            f"WARNING api:run: {pool.value} run {run_id[:8]} settled ${actual:.4f}, "
            f"over its ${budget_usd:.4f} reservation by ${overrun:.4f}\n"
        )
    _emit(outcome, json_out)
    if not json_out:
        sys.stderr.write(
            f"api:run: {pool.value} run {run_id[:8]} settled ${actual:.4f} ({source.value}) exit={exit_code}\n"
        )
    if errors:
        return 1
    if exit_code is None:
        return 1
    return 128 - exit_code if exit_code < 0 else exit_code


def _err(code: ApiLedgerErrorCode, message: str) -> ApiLedgerErrorEntry:
    return ApiLedgerErrorEntry(code=code, message=message[:300])


def _killpg(pgid: int, signum: int) -> None:
    with contextlib.suppress(OSError):
        os.killpg(pgid, signum)


def _wait_exit_unreaped(pid: int, timeout: float | None = None) -> bool:
    """Wait until pid exits but leave it unreaped, so its pid (and group id) cannot be reused yet.

    Returns True once it has exited (or is not our child), False if timeout passed first.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        flags = os.WEXITED | os.WNOWAIT | (os.WNOHANG if deadline is not None else 0)
        try:
            if os.waitid(os.P_PID, pid, flags) is not None:
                return True
        except InterruptedError:
            continue
        except ChildProcessError:
            return True
        if deadline is not None:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)


def _spend_response(
    ledger: Ledger, caps_path: Path, signalled: list | None = None
) -> ApiSpendResponse:
    ts, ns = now_ns_pair()
    errors: list[ApiLedgerErrorEntry] = []
    try:
        caps = load_caps(caps_path)
    except LedgerError as exc:
        caps, errors = None, [exc.entry]
    pools = []
    try:
        pools = ledger.spend(caps)
    except LedgerError as exc:
        errors.append(exc.entry)
    groups = []
    try:
        groups = ledger.group_spend(load_groups(caps_path))
    except LedgerError as exc:
        errors.append(exc.entry)
    return ApiSpendResponse(
        stopped=ledger.stopped(),
        pools=pools,
        groups=groups,
        signalled=signalled or [],
        timestamp=ts,
        timestamp_unix_ns=ns,
        errors=errors,
        returns=[
            ReturnEntry(
                code=CommonReturnCode.RET_PARTIAL if errors else CommonReturnCode.RET_OK
            )
        ],
    )


def _print_spend(resp: ApiSpendResponse) -> None:
    if resp.stopped:
        sys.stdout.write(
            "STOPPED  paid runs are refused until `mise run api:stop --clear`\n"
        )
    for p in resp.pools:
        cap = "off" if p.cap_usd <= 0 else f"${p.cap_usd:.2f}"
        sys.stdout.write(
            f"{p.pool.value:<9} {p.month}  cap {cap:>8}  settled ${p.settled_usd:.2f}  "
            f"reserved ${p.reserved_usd:.2f} ({p.open_runs} open)  remaining ${max(p.remaining_usd, 0):.2f}\n"
        )
    for g in resp.groups:
        cap = "off" if g.cap_usd <= 0 else f"${g.cap_usd:.2f}"
        sys.stdout.write(
            f"  group {g.group} ({g.pool.value})  cap {cap:>8}  settled ${g.settled_usd:.2f}  "
            f"reserved ${g.reserved_usd:.2f} ({g.open_runs} open)  remaining ${max(g.remaining_usd, 0):.2f}\n"
        )
    for s in resp.signalled:
        sys.stdout.write(
            f"signalled {s.signal.value} {s.pool.value} run {s.run_id[:8]} pid {s.pid}\n"
        )
    for e in resp.errors:
        sys.stdout.write(f"ERROR {e.code.value}: {e.message}\n")


@app.command(name="spend")
def spend_cmd(
    *,
    caps: Path,
    state_dir: Path | None = None,
    doctor: bool = False,
    json_out: JsonFlag = False,
) -> int:
    """Per-pool spend this UTC month. --doctor prints WARNING lines and always exits 0."""
    ledger = _setup(state_dir)
    resp = _spend_response(ledger, caps)
    if json_out:
        _emit(resp, True)
    elif doctor:
        if resp.stopped:
            sys.stdout.write("WARNING api-spend: api:stop is in effect\n")
        for p in resp.pools:
            if p.cap_usd > 0 and p.settled_usd + p.reserved_usd >= 0.8 * p.cap_usd:
                sys.stdout.write(
                    f"WARNING api-spend: {p.pool.value} at ${p.settled_usd + p.reserved_usd:.2f} of ${p.cap_usd:.2f}\n"
                )
        for g in resp.groups:
            if g.cap_usd > 0 and g.settled_usd + g.reserved_usd >= 0.8 * g.cap_usd:
                sys.stdout.write(
                    f"WARNING api-spend: group {g.group} at ${g.settled_usd + g.reserved_usd:.2f} of ${g.cap_usd:.2f}\n"
                )
        for e in resp.errors:
            sys.stdout.write(f"WARNING api-spend: {e.code.value}: {e.message}\n")
        sys.stdout.write("api-spend: ok\n" if not resp.errors else "")
        return 0
    else:
        _print_spend(resp)
    return 1 if resp.errors else 0


@app.command(name="stop")
def stop_cmd(
    *,
    caps: Path,
    state_dir: Path | None = None,
    clear: bool = False,
    grace_sec: float = 10.0,
    json_out: JsonFlag = False,
) -> int:
    """Refuse new paid runs and stop every live one (--clear lifts the stop)."""
    ledger = _setup(state_dir)
    try:
        if clear:
            ledger.set_stop(False)
            signalled = []
        else:
            signalled = stop_runs(ledger, grace_sec=grace_sec)
    except (LedgerError, OSError) as exc:
        sys.stderr.write(f"api:stop: {exc}\n")
        return 1
    resp = _spend_response(ledger, caps, signalled)
    get_logger("api_ledger").info(
        "api_stop", stopped=resp.stopped, signalled=resp.signalled
    )
    if json_out:
        _emit(resp, True)
    else:
        _print_spend(resp)
    return 1 if resp.errors else 0


def main(argv: Sequence[str] | None = None) -> int:
    return app(argv, result_action="return_value")
