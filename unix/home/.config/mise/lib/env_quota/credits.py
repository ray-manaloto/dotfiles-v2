"""API credit per provider, from the files that the daily `console-balance` job writes. Never opens a browser."""

from __future__ import annotations

import math
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import orjson

from api_ledger.ledger import Ledger, LedgerError, load_caps
from dotfiles_py.generated.api_ledger_schema import ApiLedgerErrorCode, ApiPool
from dotfiles_py.generated.env_quota_schema import EnvQuotaCredit
from env_board.balance import parse_iso

CAPS = Path(__file__).resolve().parents[2] / "assets" / "api" / "caps.toml"
FILES = {
    ApiPool.ANTHROPIC: "console-balance.json",
    ApiPool.OPENAI: "openai-balance.json",
}
STALE = timedelta(hours=48)
CLOCK_SLACK = timedelta(minutes=5)
GRANT_LIFE = timedelta(days=35)
UNREADABLE = "the balance file holds no usable reading"


def balance_dir() -> Path:
    """Where the job writes. It pins ~/.cache, because mise points XDG_CACHE_HOME elsewhere for its children."""
    pinned = os.environ.get("HERDR_USAGE_CONSOLE_CACHE")
    return (
        Path(pinned).parent if pinned else Path.home() / ".cache" / "herdr-usage-limits"
    )


class CreditUnknown(ValueError):
    """The free credit cannot be told; the text says why and is safe to print."""


def _reading(pool: ApiPool) -> dict:
    try:
        reading = orjson.loads((balance_dir() / FILES[pool]).read_bytes())["reading"]
        if not isinstance(reading, dict):
            raise ValueError("no reading")
        return reading
    except FileNotFoundError:
        raise CreditUnknown("no balance file on this machine") from None
    except (OSError, ValueError, LookupError, TypeError):
        raise CreditUnknown(UNREADABLE) from None


def _grants(
    pool: ApiPool, reading: dict, now: datetime
) -> list[tuple[datetime, float, str]]:
    """The free grants that still run: (expiry, USD left, expiry as read). Purchased credit is never among them."""
    if pool is ApiPool.ANTHROPIC:
        rows = [
            (g["remaining_usd"], g["expires_at"])
            for g in reading["promo"]
            if g["program"] == "subscription_api_credit" and not g["expired"]
        ]
    else:
        # The page does not name the kind. A subscription grant lasts one billing month; purchased credit lasts a year.
        rows = [
            (g["remaining_usd"], g["expires_at"])
            for g in reading["grants"]
            if g["available"]
            and g["expires_at"]
            and _day(g["expires_at"]) - _day(g["received_at"]) <= GRANT_LIFE
        ]
    out = []
    for usd, at in rows:
        expires = _day(at)
        if not math.isfinite(usd):
            raise ValueError("unreadable grant")
        # OpenAI names a day without an hour: its credit stops counting when that day begins.
        if expires > now and usd > 0:
            out.append((expires, float(usd), at))
    return sorted(out)


def _day(value: object) -> datetime:
    parsed = parse_iso(value)
    if parsed is None:
        raise ValueError("unreadable time")
    return parsed


def read_credit(pool: ApiPool, now: datetime) -> EnvQuotaCredit:
    """One credit row without our own spending and limit; raises when the file holds no usable reading."""
    reading = _reading(pool)
    try:
        read_at = _day(reading["read_at"])
        if read_at - now > CLOCK_SLACK:
            raise ValueError("read in the future")
        age = max(timedelta(0), now - read_at)
        row = EnvQuotaCredit(
            provider=pool,
            read_at=reading["read_at"],
            age_seconds=int(age.total_seconds()),
        )
        if age > STALE:
            return _with(row, reason="the balance was read over 48 hours ago")
        if reading["auto_reload"] is not False:
            return _with(row, reason="automatic top-up is on, or could not be read")
        grants = _grants(pool, reading, now)
        total = reading["total_usd"] + 0.0  # a text here raises
        if not math.isfinite(total):
            raise ValueError("unreadable total")
    except (ValueError, LookupError, TypeError):
        raise CreditUnknown(UNREADABLE) from None
    _, next_usd, next_at = grants[0] if grants else (None, None, None)
    return _with(
        row,
        left_usd=round(max(min(sum(g[1] for g in grants), total), 0.0), 2),
        next_expiry_usd=next_usd,
        next_expiry_at=next_at,
    )


def _with(row: EnvQuotaCredit, **changes: object) -> EnvQuotaCredit:
    return row.model_copy(update=changes)


def _read_at_ns(row: EnvQuotaCredit) -> int:
    return int(_day(row.read_at).timestamp() * 1e9)


def free_credit(pool: ApiPool, now: datetime | None = None) -> tuple[float, int] | None:
    """The free credit left and when it was read (epoch ns), for admission. None: this pool has no reader, only a cap."""
    if pool not in FILES:
        return None
    try:
        row = read_credit(pool, now or datetime.now(UTC))
        reason = row.reason
    except CreditUnknown as exc:
        row, reason = None, str(exc)
    if row is None or row.left_usd is None:
        raise LedgerError(
            ApiLedgerErrorCode.ERR_CREDIT_UNKNOWN,
            f"pool {pool.value}: the free credit left is unknown ({reason}); it is read daily on the Mac host",
        )
    return row.left_usd, _read_at_ns(row)


def read_credits(now: datetime) -> list[EnvQuotaCredit]:
    ledger = Ledger()
    try:
        spend = ledger.spend(load_caps(CAPS), FILES)
        caps = {p.pool: round(max(p.remaining_usd, 0.0), 2) for p in spend}
    except (LedgerError, OSError):
        caps = {}
    rows = []
    for pool in FILES:
        try:
            row = read_credit(pool, now)
        except CreditUnknown as exc:
            row = EnvQuotaCredit(provider=pool, reason=str(exc))
        rows.append(_with(row, cap_left_usd=caps.get(pool), **_usable(ledger, row, caps.get(pool))))  # fmt: skip
    return rows


def _usable(ledger: Ledger, row: EnvQuotaCredit, cap_left: float | None) -> dict:
    if row.left_usd is None:
        return {}
    if cap_left is None:
        return {"reason": "our monthly limit could not be read"}
    try:
        spent = ledger.spent_since(row.provider, _read_at_ns(row))
    except LedgerError:
        return {"reason": "our ledger could not be read"}
    usable = round(max(min(row.left_usd - spent, cap_left), 0.0), 2)
    if cap_left <= 0:
        return {"usable_usd": usable, "reason": "our monthly limit leaves nothing"}
    return {"usable_usd": usable}


def describe_credit(credit: EnvQuotaCredit) -> str:
    def usd(value: float | None) -> str:
        return "unknown" if value is None else f"${value:.2f}"

    parts = [
        f"{usd(credit.usable_usd)} usable",
        f"{usd(credit.left_usd)} free credit left",
        f"our monthly limit leaves {usd(credit.cap_left_usd)}",
    ]
    if credit.next_expiry_at:
        parts.append(f"{usd(credit.next_expiry_usd)} expires {credit.next_expiry_at}")
    if credit.age_seconds is not None:
        parts.append(f"read {credit.age_seconds // 3600}h ago")
    if credit.reason:
        parts.append(credit.reason)
    return f"API credit {credit.provider.value}: {', '.join(parts)}"
