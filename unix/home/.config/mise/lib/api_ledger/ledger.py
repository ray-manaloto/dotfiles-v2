"""Append-only per-pool ledger with fail-closed admission (issue #139, D10).

Every paid run reserves its full budget under one file lock before it starts. The reservation
counts against the pool's monthly cap until the run settles, so a run that dies without settling
keeps costing its whole budget (never less). Unreadable, corrupt, or locked state refuses the run.
"""

from __future__ import annotations

import os
import signal
import time
import tomllib
import uuid
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import filelock
import psutil
from pydantic import ValidationError

from dotfiles_py.generated.api_ledger_schema import (
    ApiCapsConfig,
    ApiCostSource,
    ApiLedgerEntry,
    ApiLedgerEntryKind,
    ApiLedgerErrorCode,
    ApiLedgerErrorEntry,
    ApiOpenRun,
    ApiPool,
    ApiPoolSpend,
    ApiSettleReport,
    ApiSignalledRun,
    ApiStopSignal,
)
from dotfiles_py.time_ns import now_ns_pair

LOCK_TIMEOUT_SEC = 10.0
CENT = 1e-9  # float tolerance when comparing against a cap
STOP_FILE = "STOP"


class LedgerError(RuntimeError):
    """A refusal or state failure that maps to one ApiLedgerErrorEntry."""

    def __init__(self, code: ApiLedgerErrorCode, message: str) -> None:
        super().__init__(message)
        self.entry = ApiLedgerErrorEntry(code=code, message=message[:300])


def default_state_dir() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".local" / "state"
    return base / "dotfiles-v2" / "api-ledger"


def current_month(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y-%m")


def load_caps(path: Path) -> ApiCapsConfig:
    """Read `[caps]` from caps.toml; any problem refuses every run (no default caps)."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        return ApiCapsConfig.model_validate(data.get("caps"))
    except (OSError, tomllib.TOMLDecodeError, ValidationError) as exc:
        raise LedgerError(
            ApiLedgerErrorCode.ERR_CAP_UNSET,
            f"cannot read pool caps from {path}: {exc}",
        ) from None


def cap_for(caps: ApiCapsConfig, pool: ApiPool) -> float:
    return float(getattr(caps, pool.value))


OpenRun = ApiOpenRun


class PoolState:
    """Folded view of one pool's ledger for one month (behaviour, not a DTO)."""

    def __init__(self, pool: ApiPool, month: str) -> None:
        self.pool = pool
        self.month = month
        self.settled_usd = 0.0
        self.open_runs: dict[str, ApiOpenRun] = {}

    @property
    def reserved_usd(self) -> float:
        return sum(r.budget_usd for r in self.open_runs.values())


class Ledger:
    """One state directory: `<pool>.jsonl` files, `ledger.lock`, and the sticky `STOP` flag."""

    def __init__(self, state_dir: Path | None = None) -> None:
        self.dir = (state_dir or default_state_dir()).expanduser()

    # -- storage -----------------------------------------------------------------------------

    def _ensure_dir(self) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.dir.chmod(0o700)
        except OSError as exc:
            raise LedgerError(
                ApiLedgerErrorCode.ERR_LEDGER_CORRUPT, f"cannot use {self.dir}: {exc}"
            ) from None

    def path(self, pool: ApiPool) -> Path:
        return self.dir / f"{pool.value}.jsonl"

    @contextmanager
    def locked(self) -> Generator[None]:
        self._ensure_dir()
        lock = filelock.FileLock(
            str(self.dir / "ledger.lock"), timeout=LOCK_TIMEOUT_SEC
        )
        try:
            with lock:
                yield
        except filelock.Timeout:
            raise LedgerError(
                ApiLedgerErrorCode.ERR_LEDGER_LOCKED,
                f"ledger lock busy for {LOCK_TIMEOUT_SEC:.0f}s; refusing to guess the spend",
            ) from None

    def entries(self, pool: ApiPool) -> list[ApiLedgerEntry]:
        path = self.path(pool)
        if not path.exists():
            return []
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            raise LedgerError(
                ApiLedgerErrorCode.ERR_LEDGER_CORRUPT, f"cannot read {path}: {exc}"
            ) from None
        out: list[ApiLedgerEntry] = []
        for n, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                entry = ApiLedgerEntry.model_validate_json(line)
            except ValidationError:
                raise LedgerError(
                    ApiLedgerErrorCode.ERR_LEDGER_CORRUPT,
                    f"{path}:{n} is not a valid ledger entry; fix or move the file before spending",
                ) from None
            if entry.pool != pool:
                raise LedgerError(
                    ApiLedgerErrorCode.ERR_LEDGER_CORRUPT,
                    f"{path}:{n} names pool {entry.pool.value}",
                )
            out.append(entry)
        return out

    def _append(self, entry: ApiLedgerEntry) -> None:
        path = self.path(entry.pool)
        line = entry.model_dump_json(exclude_none=True) + "\n"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, line.encode())
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError as exc:
            raise LedgerError(
                ApiLedgerErrorCode.ERR_LEDGER_CORRUPT, f"cannot append to {path}: {exc}"
            ) from None

    @staticmethod
    def _entry(
        kind: ApiLedgerEntryKind,
        run_id: str,
        pool: ApiPool,
        month: str,
        *,
        label: str | None = None,
        budget_usd: float | None = None,
        pid: int | None = None,
        pid_create_time: float | None = None,
        actual_usd: float | None = None,
        cost_source: ApiCostSource | None = None,
        exit_code: int | None = None,
    ) -> ApiLedgerEntry:
        ts, ns = now_ns_pair()
        return ApiLedgerEntry(
            kind=kind,
            run_id=run_id,
            pool=pool,
            month=month,
            label=label,
            budget_usd=budget_usd,
            pid=pid,
            pid_create_time=pid_create_time,
            actual_usd=actual_usd,
            cost_source=cost_source,
            exit_code=exit_code,
            timestamp=ts,
            timestamp_unix_ns=ns,
        )

    # -- state -------------------------------------------------------------------------------

    def state(self, pool: ApiPool, month: str | None = None) -> PoolState:
        month = month or current_month()
        st = PoolState(pool=pool, month=month)
        months: dict[str, str] = {}
        for e in self.entries(pool):
            if e.kind is ApiLedgerEntryKind.RESERVE:
                months[e.run_id] = e.month
                if e.month == month:
                    st.open_runs[e.run_id] = OpenRun(
                        run_id=e.run_id,
                        pool=pool,
                        budget_usd=float(e.budget_usd or 0.0),
                        label=e.label,
                    )
            elif e.kind is ApiLedgerEntryKind.START:
                run = st.open_runs.get(e.run_id)
                if run is not None:
                    st.open_runs[e.run_id] = run.model_copy(
                        update={"pid": e.pid, "pid_create_time": e.pid_create_time}
                    )
            # A settle always counts in the month its reservation was made.
            elif (
                e.kind is ApiLedgerEntryKind.SETTLE
                and months.get(e.run_id, e.month) == month
            ):
                st.open_runs.pop(e.run_id, None)
                st.settled_usd += float(e.actual_usd or 0.0)
        return st

    def stopped(self) -> bool:
        return (self.dir / STOP_FILE).exists()

    def spend(
        self, caps: ApiCapsConfig | None, pools: Iterable[ApiPool] = tuple(ApiPool)
    ) -> list[ApiPoolSpend]:
        out = []
        for pool in pools:
            st = self.state(pool)
            cap = cap_for(caps, pool) if caps is not None else 0.0
            out.append(
                ApiPoolSpend(
                    pool=pool,
                    month=st.month,
                    cap_usd=cap,
                    settled_usd=round(st.settled_usd, 6),
                    reserved_usd=round(st.reserved_usd, 6),
                    remaining_usd=round(cap - st.settled_usd - st.reserved_usd, 6),
                    open_runs=len(st.open_runs),
                )
            )
        return out

    # -- admission and settlement ----------------------------------------------------------

    def reserve(
        self,
        pool: ApiPool,
        budget_usd: float,
        caps: ApiCapsConfig,
        label: str | None = None,
    ) -> str:
        if not budget_usd > 0:
            raise LedgerError(
                ApiLedgerErrorCode.ERR_INVALID_INPUT, "budget must be greater than 0"
            )
        with self.locked():
            if self.stopped():
                raise LedgerError(
                    ApiLedgerErrorCode.ERR_STOPPED,
                    "api:stop is in effect; run `mise run api:stop --clear` to allow paid runs again",
                )
            cap = cap_for(caps, pool)
            if cap <= 0:
                raise LedgerError(
                    ApiLedgerErrorCode.ERR_CAP_UNSET,
                    f"pool {pool.value} has no monthly cap (0 = off)",
                )
            st = self.state(pool)
            committed = st.settled_usd + st.reserved_usd
            if committed + budget_usd > cap + CENT:
                raise LedgerError(
                    ApiLedgerErrorCode.ERR_CAP_EXCEEDED,
                    f"pool {pool.value} {st.month}: ${committed:.2f} committed + ${budget_usd:.2f} "
                    f"would pass the ${cap:.2f} cap",
                )
            run_id = uuid.uuid4().hex
            self._append(
                self._entry(
                    ApiLedgerEntryKind.RESERVE,
                    run_id,
                    pool,
                    st.month,
                    budget_usd=budget_usd,
                    label=label,
                )
            )
            return run_id

    def record_start(self, pool: ApiPool, run_id: str, pid: int) -> None:
        try:
            created = psutil.Process(pid).create_time()
        except psutil.Error:
            created = None
        with self.locked():
            self._append(
                self._entry(
                    ApiLedgerEntryKind.START,
                    run_id,
                    pool,
                    self._month_of(pool, run_id),
                    pid=pid,
                    pid_create_time=created,
                )
            )

    def settle(
        self,
        pool: ApiPool,
        run_id: str,
        actual_usd: float,
        source: ApiCostSource,
        exit_code: int | None,
    ) -> None:
        with self.locked():
            self._append(
                self._entry(
                    ApiLedgerEntryKind.SETTLE,
                    run_id,
                    pool,
                    self._month_of(pool, run_id),
                    actual_usd=round(max(actual_usd, 0.0), 6),
                    cost_source=source,
                    exit_code=exit_code,
                )
            )

    def _month_of(self, pool: ApiPool, run_id: str) -> str:
        for e in self.entries(pool):
            if e.run_id == run_id and e.kind is ApiLedgerEntryKind.RESERVE:
                return e.month
        raise LedgerError(
            ApiLedgerErrorCode.ERR_LEDGER_CORRUPT, f"no reservation for run {run_id}"
        )

    # -- stop switch ---------------------------------------------------------------------------

    def set_stop(self, stop: bool) -> None:
        with self.locked():
            flag = self.dir / STOP_FILE
            if stop:
                flag.touch(mode=0o600, exist_ok=True)
            else:
                flag.unlink(missing_ok=True)

    def open_runs(self) -> list[OpenRun]:
        runs: list[OpenRun] = []
        for pool in ApiPool:
            # every month, not just the current one: a run that crossed midnight UTC is still live
            months = {e.month for e in self.entries(pool)}
            for month in sorted(months):
                runs.extend(self.state(pool, month).open_runs.values())
        return runs


def live_process(run: OpenRun) -> psutil.Process | None:
    """The run's process only if pid and create_time both still match (pid reuse is never signalled)."""
    if run.pid is None or run.pid_create_time is None:
        return None
    try:
        proc = psutil.Process(run.pid)
        if abs(proc.create_time() - run.pid_create_time) > 0.01:
            return None
        return proc
    except psutil.Error:
        return None


def stop_runs(ledger: Ledger, grace_sec: float = 10.0) -> list[ApiSignalledRun]:
    """Set the sticky stop flag, then SIGTERM (and after grace, SIGKILL) every live paid run's group."""
    ledger.set_stop(True)
    signalled: list[ApiSignalledRun] = []
    live: list[tuple[OpenRun, psutil.Process]] = []
    for run in ledger.open_runs():
        proc = live_process(run)
        if proc is None:
            continue
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            continue
        signalled.append(
            ApiSignalledRun(
                run_id=run.run_id,
                pool=run.pool,
                pid=proc.pid,
                signal=ApiStopSignal.SIGTERM,
            )
        )
        live.append((run, proc))
    deadline = time.monotonic() + grace_sec
    while live and time.monotonic() < deadline:
        live = [
            (r, p)
            for r, p in live
            if p.is_running() and p.status() != psutil.STATUS_ZOMBIE
        ]
        if live:
            time.sleep(0.1)
    for run, proc in live:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            signalled.append(
                ApiSignalledRun(
                    run_id=run.run_id,
                    pool=run.pool,
                    pid=proc.pid,
                    signal=ApiStopSignal.SIGKILL,
                )
            )
        except OSError:
            pass
    return signalled


def read_settle_report(path: Path) -> float | None:
    """Provider-reported cost the child wrote, or None (then the full budget is charged)."""
    try:
        return float(ApiSettleReport.model_validate_json(path.read_bytes()).usd)
    except OSError, ValidationError, ValueError:
        return None
