"""Append-only per-pool ledger with fail-closed admission (issue #139, D10).

Every paid run reserves its full budget under one file lock before it starts. The reservation
counts against the pool's monthly cap until the run settles, so a run that dies without settling
keeps costing its whole budget (never less). Unreadable, corrupt, or locked state refuses the run.
"""

from __future__ import annotations

import math
import os
import re
import signal
import stat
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
    ApiGroupCap,
    ApiGroupSpend,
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
BILLING_LAG_NS = (
    3600 * 10**9
)  # a run that settled this shortly before a reading may be missing from it
DEAD_RUN_NS = 24 * BILLING_LAG_NS
GROUP_NAME = re.compile(r"^[a-z][a-z0-9-]{0,39}$")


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


def load_groups(path: Path) -> dict[str, ApiGroupCap]:
    """Read the optional `[groups.<name>]` sub-caps; a malformed table refuses every run."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8")).get("groups", {})
        if not isinstance(data, dict):
            raise ValueError("[groups] must be a table of tables")
        groups = {}
        for name, table in data.items():
            if not GROUP_NAME.fullmatch(name):
                raise ValueError(f"bad group name {name!r}")
            group = ApiGroupCap.model_validate(table)
            if not math.isfinite(group.cap_usd):
                raise ValueError(f"group {name} cap_usd must be finite")
            groups[name] = group
        return groups
    except (OSError, tomllib.TOMLDecodeError, ValidationError, ValueError) as exc:
        raise LedgerError(
            ApiLedgerErrorCode.ERR_CAP_UNSET,
            f"cannot read cap groups from {path}: {exc}",
        ) from None


def cap_for(caps: ApiCapsConfig, pool: ApiPool) -> float:
    return float(getattr(caps, pool.value))


class PoolState:
    """Folded view of one pool's ledger for one month (behaviour, not a DTO)."""

    def __init__(self, pool: ApiPool, month: str) -> None:
        self.pool = pool
        self.month = month
        self.settled_usd = 0.0
        self.open_runs: dict[str, ApiOpenRun] = {}
        self.group_settled_usd: dict[str, float] = {}

    @property
    def reserved_usd(self) -> float:
        return sum(r.budget_usd for r in self.open_runs.values())

    def group_reserved_usd(self, group: str) -> float:
        return sum(r.budget_usd for r in self.open_runs.values() if r.group == group)

    def group_open_runs(self, group: str) -> int:
        return sum(1 for r in self.open_runs.values() if r.group == group)


class Ledger:
    """One state directory: `<pool>.jsonl` files, `ledger.lock`, and the sticky `STOP` flag."""

    def __init__(self, state_dir: Path | None = None) -> None:
        self.dir = (state_dir or default_state_dir()).expanduser()

    # -- storage -----------------------------------------------------------------------------

    def _ensure_dir(self) -> None:
        try:
            if not self.dir.is_dir():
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
        except OSError as exc:
            raise LedgerError(
                ApiLedgerErrorCode.ERR_LEDGER_LOCKED,
                f"cannot take the ledger lock: {exc}",
            ) from None

    def entries(self, pool: ApiPool, *, tolerant: bool = False) -> list[ApiLedgerEntry]:
        """Parse a pool's ledger. Strict mode raises on any bad line; tolerant mode skips it."""
        path = self.path(pool)
        if not path.exists():
            return []
        try:
            lines = path.read_text(
                encoding="utf-8", errors="replace" if tolerant else "strict"
            ).splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            raise LedgerError(
                ApiLedgerErrorCode.ERR_LEDGER_CORRUPT, f"cannot read {path}: {exc}"
            ) from None
        out: list[ApiLedgerEntry] = []
        for n, line in enumerate(lines, 1):
            if not line.strip():
                continue
            problem = None
            try:
                entry = ApiLedgerEntry.model_validate_json(line)
            except ValidationError:
                entry, problem = None, f"{path}:{n} is not a valid ledger entry"
            if entry is not None and entry.pool != pool:
                problem = f"{path}:{n} names pool {entry.pool.value}"
            if (
                entry is not None
                and entry.actual_usd is not None
                and not math.isfinite(entry.actual_usd)
            ):
                problem = f"{path}:{n} has a non-finite cost"
            if (
                entry is not None
                and entry.kind is ApiLedgerEntryKind.SETTLE
                and entry.actual_usd is None
            ):
                problem = f"{path}:{n} settles with no cost"
            if problem is not None:
                if tolerant:
                    continue
                raise LedgerError(
                    ApiLedgerErrorCode.ERR_LEDGER_CORRUPT,
                    f"{problem}; fix or move the file before spending",
                )
            assert entry is not None
            out.append(entry)
        return out

    def _append(self, entry: ApiLedgerEntry) -> None:
        path = self.path(entry.pool)
        data = (entry.model_dump_json(exclude_none=True) + "\n").encode()
        try:
            fd = os.open(
                path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600
            )
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view) :]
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
        group: str | None = None,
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
            group=group,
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

    def state(
        self, pool: ApiPool, month: str | None = None, *, tolerant: bool = False
    ) -> PoolState:
        """Fold one pool's entries for one UTC month (the month each run was reserved in).

        Strict mode treats a duplicate reservation, a second settle, or a settle or start with no
        reservation as corrupt state, so a damaged ledger refuses admission instead of guessing.
        """
        month = month or current_month()
        st = PoolState(pool=pool, month=month)
        reserved: dict[str, str] = {}
        groups: dict[str, str | None] = {}
        settled: set[str] = set()

        def corrupt(message: str) -> None:
            if not tolerant:
                raise LedgerError(ApiLedgerErrorCode.ERR_LEDGER_CORRUPT, message)

        for e in self.entries(pool, tolerant=tolerant):
            if e.kind is ApiLedgerEntryKind.RESERVE:
                if e.run_id in reserved:
                    corrupt(f"{pool.value}: run {e.run_id} is reserved twice")
                    continue
                if e.budget_usd is None or not math.isfinite(e.budget_usd):
                    corrupt(f"{pool.value}: run {e.run_id} has no finite budget")
                    continue
                reserved[e.run_id] = e.month
                groups[e.run_id] = e.group
                if e.month == month:
                    st.open_runs[e.run_id] = ApiOpenRun(
                        run_id=e.run_id,
                        pool=pool,
                        budget_usd=float(e.budget_usd),
                        label=e.label,
                        group=e.group,
                    )
            elif e.run_id not in reserved:
                corrupt(
                    f"{pool.value}: run {e.run_id} has a {e.kind.value} with no reservation"
                )
            elif e.kind is ApiLedgerEntryKind.START:
                run = st.open_runs.get(e.run_id)
                if run is not None:
                    st.open_runs[e.run_id] = run.model_copy(
                        update={"pid": e.pid, "pid_create_time": e.pid_create_time}
                    )
            elif e.kind is ApiLedgerEntryKind.SETTLE:
                if e.run_id in settled:
                    corrupt(f"{pool.value}: run {e.run_id} is settled twice")
                    continue
                settled.add(e.run_id)
                if reserved[e.run_id] == month:
                    st.open_runs.pop(e.run_id, None)
                    st.settled_usd += float(e.actual_usd or 0.0)
                    if (g := groups[e.run_id]) is not None:
                        st.group_settled_usd[g] = st.group_settled_usd.get(
                            g, 0.0
                        ) + float(e.actual_usd or 0.0)
        return st

    def spent_since(self, pool: ApiPool, read_at_ns: int) -> float:
        """What runs of any month cost, or still hold, that a balance read at `read_at_ns` may not show.

        A settled run counts in full when it settled after the reading (less the billing lag). An unsettled one holds
        its budget, unless its process is gone and it was reserved more than a day before the reading.
        """
        spent = 0.0
        entries = self.entries(pool)
        months = {e.month for e in entries}
        still_open = {
            r.run_id: r for m in months for r in self.state(pool, m).open_runs.values()
        }
        for e in entries:
            if e.kind is ApiLedgerEntryKind.SETTLE:
                if e.timestamp_unix_ns >= read_at_ns - BILLING_LAG_NS:
                    spent += float(e.actual_usd or 0.0)
            elif e.kind is ApiLedgerEntryKind.RESERVE and e.run_id in still_open:
                run = still_open[e.run_id]
                if (
                    e.timestamp_unix_ns >= read_at_ns - DEAD_RUN_NS
                    or live_process(run) is not None
                ):
                    spent += float(run.budget_usd)
        return spent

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

    def group_spend(self, groups: dict[str, ApiGroupCap]) -> list[ApiGroupSpend]:
        out = []
        for name, g in sorted(groups.items()):
            st = self.state(g.pool)
            settled = st.group_settled_usd.get(name, 0.0)
            reserved = st.group_reserved_usd(name)
            out.append(
                ApiGroupSpend(
                    group=name,
                    pool=g.pool,
                    month=st.month,
                    cap_usd=float(g.cap_usd),
                    settled_usd=round(settled, 6),
                    reserved_usd=round(reserved, 6),
                    remaining_usd=round(g.cap_usd - settled - reserved, 6),
                    open_runs=st.group_open_runs(name),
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
        *,
        group: str | None = None,
        groups: dict[str, ApiGroupCap] | None = None,
        credit: tuple[float, int] | None = None,
    ) -> str:
        """Reserve under the pool cap and, with `group`, also under that group's sub-cap (same lock).

        `credit` is the free credit left and when it was read (epoch ns): the run must also fit into what is left of it.
        """
        if not (math.isfinite(budget_usd) and budget_usd > 0):
            raise LedgerError(
                ApiLedgerErrorCode.ERR_INVALID_INPUT,
                "budget must be a finite number above 0",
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
            if credit is not None:
                free_usd, read_at_ns = credit
                left = free_usd - self.spent_since(pool, read_at_ns)
                if not budget_usd <= left + CENT:
                    raise LedgerError(
                        ApiLedgerErrorCode.ERR_CREDIT_EXCEEDED,
                        f"pool {pool.value}: ${budget_usd:.2f} does not fit into the ${max(left, 0.0):.2f} of free "
                        "credit left",
                    )
            if group is not None:
                g = (groups or {}).get(group)
                if g is None:
                    raise LedgerError(
                        ApiLedgerErrorCode.ERR_CAP_UNSET,
                        f"group {group!r} has no sub-cap; add [groups.{group}] to caps.toml",
                    )
                if g.pool is not pool:
                    raise LedgerError(
                        ApiLedgerErrorCode.ERR_CAP_UNSET,
                        f"group {group} caps pool {g.pool.value}, not {pool.value}",
                    )
                if g.cap_usd <= 0:
                    raise LedgerError(
                        ApiLedgerErrorCode.ERR_CAP_UNSET,
                        f"group {group} has no monthly cap (0 = off)",
                    )
                used = st.group_settled_usd.get(group, 0.0) + st.group_reserved_usd(
                    group
                )
                if used + budget_usd > g.cap_usd + CENT:
                    raise LedgerError(
                        ApiLedgerErrorCode.ERR_CAP_EXCEEDED,
                        f"group {group} {st.month}: ${used:.2f} committed + ${budget_usd:.2f} "
                        f"would pass the ${g.cap_usd:.2f} group cap",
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
                    group=group,
                )
            )
            return run_id

    def record_start(self, pool: ApiPool, run_id: str, pid: int) -> bool:
        """Record the child's identity; returns True if api:stop is in effect (the caller must kill it)."""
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
            # Checked under the same lock api:stop takes, so a stop either sees this START or is seen here.
            return self.stopped()

    def settle(
        self,
        pool: ApiPool,
        run_id: str,
        actual_usd: float,
        source: ApiCostSource,
        exit_code: int | None,
    ) -> None:
        if not math.isfinite(actual_usd):
            raise LedgerError(
                ApiLedgerErrorCode.ERR_INVALID_INPUT, "settlement cost must be finite"
            )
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
            self._set_stop_unlocked(stop)

    def _set_stop_unlocked(self, stop: bool) -> None:
        flag = self.dir / STOP_FILE
        if stop:
            flag.touch(mode=0o600, exist_ok=True)
        else:
            flag.unlink(missing_ok=True)

    def open_runs(self, *, tolerant: bool = False) -> list[ApiOpenRun]:
        runs: list[ApiOpenRun] = []
        for pool in ApiPool:
            # every month, not just the current one: a run that crossed midnight UTC is still live
            months = {e.month for e in self.entries(pool, tolerant=tolerant)}
            for month in sorted(months):
                runs.extend(
                    self.state(pool, month, tolerant=tolerant).open_runs.values()
                )
        return runs


def live_process(run: ApiOpenRun) -> psutil.Process | None:
    """The run's process only if pid and create_time both still match (pid reuse is never signalled)."""
    if run.pid is None or run.pid_create_time is None:
        return None
    try:
        proc = psutil.Process(run.pid)
        if abs(proc.create_time() - run.pid_create_time) > 0.01:
            return None
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None
        return proc
    except psutil.Error:
        return None


def stop_runs(ledger: Ledger, grace_sec: float = 10.0) -> list[ApiSignalledRun]:
    """Set the sticky stop flag, then SIGTERM (and after grace, SIGKILL) every live paid run's group.

    The flag and the run list are taken under one lock, and damaged ledger lines are skipped rather
    than fatal, so the kill switch still works on a ledger that admission would refuse.
    """
    try:
        with ledger.locked():
            ledger._set_stop_unlocked(True)
            runs = ledger.open_runs(tolerant=True)
    except LedgerError:
        # A stuck lock must not disable the kill switch: set the flag and scan without it.
        ledger._ensure_dir()
        ledger._set_stop_unlocked(True)
        runs = ledger.open_runs(tolerant=True)
    signalled: list[ApiSignalledRun] = []
    live: list[ApiOpenRun] = []
    for run in runs:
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
        live.append(run)
    deadline = time.monotonic() + grace_sec
    while live and time.monotonic() < deadline:
        live = [r for r in live if live_process(r) is not None]
        if live:
            time.sleep(0.1)
    for run in live:
        proc = live_process(run)  # re-check identity right before the SIGKILL
        if proc is None:
            continue
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            continue
        signalled.append(
            ApiSignalledRun(
                run_id=run.run_id,
                pool=run.pool,
                pid=proc.pid,
                signal=ApiStopSignal.SIGKILL,
            )
        )
    return signalled


MAX_REPORT_BYTES = 4096


def read_settle_report(path: Path) -> float | None:
    """Provider-reported cost the child wrote, or None (then the full budget is charged).

    The file is child-controlled: open it without following symlinks, require a small regular file,
    and accept only a finite, non-negative number.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = os.read(fd, MAX_REPORT_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(data) > MAX_REPORT_BYTES:
        return None
    try:
        usd = float(ApiSettleReport.model_validate_json(data).usd)
    except (ValidationError, ValueError):
        return None
    return usd if math.isfinite(usd) and usd >= 0 else None
