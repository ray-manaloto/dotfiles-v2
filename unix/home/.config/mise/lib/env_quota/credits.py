"""API credit per provider, from the files that the daily `console-balance` job writes. Never opens a browser."""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

import orjson

from api_ledger.ledger import Ledger, LedgerError, load_caps
from dotfiles_py.generated.api_ledger_schema import ApiPool
from dotfiles_py.generated.env_quota_schema import EnvQuotaCredit
from env_board.balance import parse_iso

CAPS = Path(__file__).resolve().parents[2] / "assets" / "api" / "caps.toml"
FILES = {
    ApiPool.ANTHROPIC: "console-balance.json",
    ApiPool.OPENAI: "openai-balance.json",
}
STALE = timedelta(hours=48)
CLOCK_SLACK = timedelta(minutes=5)


def balance_dir() -> Path:
    """Where the job writes. It pins ~/.cache, because mise points XDG_CACHE_HOME elsewhere for its children."""
    pinned = os.environ.get("HERDR_USAGE_CONSOLE_CACHE")
    return (
        Path(pinned).parent if pinned else Path.home() / ".cache" / "herdr-usage-limits"
    )


def read_credit(
    pool: ApiPool, path: Path, cap_left: float | None, now: datetime
) -> EnvQuotaCredit:
    """One credit row; raises when the file holds no usable reading."""
    reading = orjson.loads(path.read_bytes())["reading"]
    read_at = parse_iso(reading["read_at"])
    if read_at is None or read_at - now > CLOCK_SLACK:
        raise ValueError("no usable read time")
    age = max(timedelta(0), now - read_at)
    age_seconds = int(age.total_seconds())
    if age > STALE:
        return EnvQuotaCredit(
            provider=pool,
            cap_left_usd=cap_left,
            reason="the balance was read over 48 hours ago",
            read_at=reading["read_at"],
            age_seconds=age_seconds,
        )
    if pool is ApiPool.ANTHROPIC:
        grants = [
            (g["remaining_usd"], g["expires_at"])
            for g in reading["promo"]
            if not g["expired"]
        ]
    else:
        grants = [(reading["next_expiry_usd"], reading["next_expiry_at"])]
    left = reading["total_usd"] + 0.0  # a text here raises
    ahead: list[tuple[datetime, float, str]] = []
    for usd, at in grants:
        if not at:
            continue
        expires = parse_iso(at)
        if expires is None:
            raise ValueError("unreadable expiry")
        if expires <= now:
            # OpenAI names a day without an hour: its credit stops counting when that day begins.
            left -= usd
        elif usd > 0:
            ahead.append((expires, float(usd), at))
    left = round(max(left, 0.0), 2)
    _, next_usd, next_at = min(ahead, default=(None, None, None))
    reason = None
    if cap_left is None:
        reason = "our monthly limit could not be read"
    elif cap_left <= 0:
        reason = "our monthly limit leaves nothing"
    return EnvQuotaCredit(
        provider=pool,
        usable_usd=None if cap_left is None else min(left, cap_left),
        left_usd=left,
        cap_left_usd=cap_left,
        next_expiry_usd=next_usd,
        next_expiry_at=next_at,
        reason=reason,
        read_at=reading["read_at"],
        age_seconds=age_seconds,
    )


def read_credits(now: datetime) -> list[EnvQuotaCredit]:
    try:
        spend = Ledger().spend(load_caps(CAPS), FILES)
        caps = {p.pool: round(max(p.remaining_usd, 0.0), 2) for p in spend}
    except (LedgerError, OSError):
        caps = {}
    rows = []
    for pool, name in FILES.items():
        try:
            rows.append(read_credit(pool, balance_dir() / name, caps.get(pool), now))
            continue
        except FileNotFoundError:
            reason = "no balance file on this machine"
        except (OSError, ValueError, LookupError, TypeError):
            reason = "the balance file holds no usable reading"
        rows.append(
            EnvQuotaCredit(provider=pool, cap_left_usd=caps.get(pool), reason=reason)
        )
    return rows


def describe_credit(credit: EnvQuotaCredit) -> str:
    def usd(value: float | None) -> str:
        return "unknown" if value is None else f"${value:.2f}"

    parts = [
        f"{usd(credit.usable_usd)} usable",
        f"{usd(credit.left_usd)} left",
        f"our monthly limit leaves {usd(credit.cap_left_usd)}",
    ]
    if credit.next_expiry_at:
        parts.append(f"{usd(credit.next_expiry_usd)} expires {credit.next_expiry_at}")
    if credit.age_seconds is not None:
        parts.append(f"read {credit.age_seconds // 3600}h ago")
    if credit.reason:
        parts.append(credit.reason)
    return f"API credit {credit.provider.value}: {', '.join(parts)}"
