#!/usr/bin/env python3
"""Collect every locally readable AI-credit balance into one 0600 cache.

Zero agent tokens, zero Chrome: the sources are the local API ledger
(`$XDG_STATE_HOME/dotfiles-v2/api-ledger/<pool>.jsonl` folded against
`assets/api/caps.toml`), bounded CLI probes (`colab usage`, `modal billing
summary`, `gcloud billing budgets list`, `gh api` billing) and the harness
usage caches the statuslines already write. Each probe is time-bounded with
stdin closed, so an interactive auth prompt can never hang the cron. A failed
probe becomes a row with `error` set, never a fatal exit.

The one browser-only balance (Anthropic prepaid credits, read by
`mise run api:balance` inside the owner's signed-in Chrome) is never fetched
here: it is carried forward from the previous cache, or seeded from the
legacy env-board balance cache, with `stale: true` and its original
`read_at`, until the next manual `api:balance` read.

Output shape is pinned by schemas/credits_cache.schema.json
(credits-cache/v1). The write is atomic (temp file in the cache dir, fsync,
os.replace) and mode 0600. Docs: docs/credits-statusline.md.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = "credits-cache/v1"
DEFAULT_TIMEOUT_S = 8
ERROR_MAX_LEN = 200


def _ns_timestamp(epoch_ns: int) -> str:
    """YYYYmmddTHHMMSS.NNNNNNNNN±HHMM, the dotfiles-v2 timestamp form."""
    sec, rem = divmod(epoch_ns, 1_000_000_000)
    local = datetime.fromtimestamp(sec).astimezone()
    return f"{local:%Y%m%dT%H%M%S}.{rem:09d}{local:%z}"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def state_dir() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "dotfiles-v2"


def cache_home() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    return Path(xdg) if xdg else Path.home() / ".cache"


def default_cache_file() -> Path:
    override = os.environ.get("CREDITS_CACHE_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return state_dir() / "credits" / "cache.json"


def default_caps_file() -> Path:
    override = os.environ.get("CREDITS_CAPS_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    root = Path(__file__).resolve().parents[2]
    return root / "unix/home/.config/mise/assets/api/caps.toml"


def default_ledger_dir() -> Path:
    override = os.environ.get("CREDITS_LEDGER_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return state_dir() / "api-ledger"


def _finite(value: float | None) -> float | None:
    """Drop non-finite numbers so the cache is always standard JSON."""
    if value is None:
        return None
    return float(value) if math.isfinite(float(value)) else None


def _row(
    source_id: str,
    kind: str,
    label: str,
    value: float | None,
    unit: str,
    *,
    cap: float | None = None,
    stale: bool = False,
    read_at: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    if value is not None and error is None and not math.isfinite(float(value)):
        value, error = None, "non-finite value"
    value = _finite(value)
    cap = _finite(cap)
    return {
        "id": source_id,
        "kind": kind,
        "label": label,
        "value": value,
        "cap": cap,
        "unit": unit,
        "stale": stale,
        "read_at": read_at if read_at is not None else _now_iso(),
        "error": error,
    }


def _clean_error(text: str) -> str:
    """One truncated line of probe output, credential-shaped text redacted.

    We never echo the environment, but a CLI's own error output can carry
    userinfo URLs, bearer tokens or key-shaped strings; none of that is
    persisted into the cache.
    """
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    text = re.sub(r"(://)[^/@\s]+@", r"\1***@", text)
    text = re.sub(r"(?i)\b(bearer|basic)\s+\S+", r"\1 ***", text)
    text = re.sub(r"\bsk-[A-Za-z0-9_\-]{8,}\b", "sk-***", text)
    text = re.sub(
        r"(?i)\b(api[_-]?key|access[_-]?token|secret|password)\b\s*[:=]\s*\S+",
        r"\1=***",
        text,
    )
    text = " ".join(text.split())
    return text[:ERROR_MAX_LEN]


# -- local API ledger ----------------------------------------------------------


class LedgerUnreadable(Exception):
    """An existing ledger file could not be read (never silently zero)."""


def _ledger_committed(path: Path, month: str) -> float:
    """Settled spend + open reservations for one pool-month (advisory fold).

    Mirrors api_ledger.Ledger.state tolerantly: malformed lines are skipped
    because this collector only displays, it never admits spend.
    """
    reserved: dict[str, float] = {}
    settled: set[str] = set()
    spent = 0.0
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return 0.0  # pool simply has no ledger yet: zero is the truth
    except OSError as exc:
        # An existing but unreadable ledger must never publish as zero
        # spend; the caller turns this into a per-pool error row.
        raise LedgerUnreadable(str(exc)) from exc
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        run_id = entry.get("run_id")
        kind = entry.get("kind")
        if not isinstance(run_id, str):
            continue
        if kind == "reserve":
            budget = entry.get("budget_usd")
            if run_id not in reserved and isinstance(budget, (int, float)):
                reserved[run_id] = float(budget)
                if entry.get("month") != month:
                    reserved[run_id] = -1.0  # reserved in another month: ignore
        elif kind == "settle" and run_id in reserved and run_id not in settled:
            settled.add(run_id)
            if reserved[run_id] >= 0:
                actual = entry.get("actual_usd")
                spent += float(actual) if isinstance(actual, (int, float)) else 0.0
    open_reserved = sum(
        budget
        for run_id, budget in reserved.items()
        if budget >= 0 and run_id not in settled
    )
    return round(spent + open_reserved, 2)


def ledger_sources(caps_file: Path, ledger_dir: Path) -> list[dict[str, Any]]:
    try:
        caps_doc = tomllib.loads(caps_file.read_text(encoding="utf-8"))
        caps = caps_doc.get("caps") or {}
        if not isinstance(caps, dict):
            raise ValueError("caps table is not a mapping")
    except (OSError, tomllib.TOMLDecodeError, ValueError) as exc:
        # Never silent: an unreadable caps file is one visible error row, so
        # the missing ledger balances are explained instead of absent.
        return [
            _row(
                "api-ledger",
                "ledger",
                "api-ledger",
                None,
                "USD",
                error=_clean_error(str(exc)) or "caps unreadable",
            )
        ]
    month = datetime.now(UTC).strftime("%Y-%m")
    rows: list[dict[str, Any]] = []
    for pool in sorted(caps):
        cap_raw = caps[pool]
        cap = (
            float(cap_raw)
            if isinstance(cap_raw, (int, float)) and not isinstance(cap_raw, bool)
            else None
        )
        try:
            value = _ledger_committed(ledger_dir / f"{pool}.jsonl", month)
        except LedgerUnreadable as exc:
            rows.append(
                _row(
                    f"api-{pool}",
                    "ledger",
                    pool,
                    None,
                    "USD",
                    cap=cap,
                    error=_clean_error(str(exc)) or "ledger unreadable",
                )
            )
            continue
        rows.append(
            _row(
                f"api-{pool}",
                "ledger",
                pool,
                value,
                "USD",
                cap=cap,
            )
        )
    return rows


# -- carried-forward browser-only balance --------------------------------------


# Tuple alias (not an inline except tuple) so the formatter cannot strip
# the parentheses back to the Python 3.14-only PEP 758 form.
_TOLERANT_READ_ERRORS = (OSError, json.JSONDecodeError, UnicodeDecodeError)


def _read_json_tolerant(path: Path) -> tuple[Any, bool]:
    """(parsed, present-but-unreadable). Bad shape is data, never an exception."""
    try:
        return json.loads(path.read_text(encoding="utf-8")), False
    except FileNotFoundError:
        return None, False
    except _TOLERANT_READ_ERRORS:
        return None, True


def anthropic_balance_row(cache_file: Path) -> dict[str, Any] | None:
    """Carry the Anthropic prepaid balance forward; never fetch it.

    A previous cache with a corrupt shape (non-object document, non-list
    `sources`, non-mapping rows) is treated as empty, never a crash; when
    such a cache existed and no legacy seed rescues the balance, the row
    says so instead of vanishing silently.
    """
    carried: tuple[float, str] | None = None
    prev, prev_bad = _read_json_tolerant(cache_file)
    if isinstance(prev, dict):
        prev_sources = prev.get("sources")
        if isinstance(prev_sources, list):
            for source in prev_sources:
                if (
                    isinstance(source, dict)
                    and source.get("id") == "anthropic-balance"
                    and isinstance(source.get("value"), (int, float))
                    and not isinstance(source.get("value"), bool)
                    and math.isfinite(float(source["value"]))
                    and isinstance(source.get("read_at"), str)
                    and source.get("read_at")
                ):
                    carried = (float(source["value"]), source["read_at"])
                    break
        elif "sources" in prev:
            prev_bad = True
    elif prev is not None:
        prev_bad = True
    if carried is None:
        legacy_file = Path(
            os.environ.get("CREDITS_LEGACY_BALANCE_FILE", "").strip()
            or state_dir().parent / "env-board" / "balance-cache.json"
        )
        legacy, _legacy_bad = _read_json_tolerant(legacy_file)
        if isinstance(legacy, dict):
            read = legacy.get("read")
            if isinstance(read, dict):
                # Total balance, matching docs/credits-statusline.md; promo
                # leftovers are a subset, not the balance.
                value = read.get("total_usd", read.get("promo_left_usd"))
                read_at = read.get("read_at")
                if (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(float(value))
                    and isinstance(read_at, str)
                    and read_at
                ):
                    carried = (float(value), read_at)
    if carried is None:
        if prev_bad:
            return _row(
                "anthropic-balance",
                "browser-carried",
                "anthropic-bal",
                None,
                "USD",
                stale=True,
                error="previous credits cache unreadable (treated as empty)",
            )
        return None
    value, read_at = carried
    return _row(
        "anthropic-balance",
        "browser-carried",
        "anthropic-bal",
        value,
        "USD",
        stale=True,
        read_at=read_at,
    )


# -- bounded CLI probes --------------------------------------------------------


def _probe(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
    """Run one probe with stdin closed; returns (returncode, stdout, stderr)."""
    binary = shutil.which(argv[0])
    if binary is None:
        raise FileNotFoundError(argv[0])
    proc = subprocess.run(
        [binary, *argv[1:]],
        capture_output=True,
        text=True,
        timeout=timeout_s,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _probe_row(
    source_id: str,
    label: str,
    unit: str,
    timeout_s: float,
    run: Any,
) -> dict[str, Any]:
    """Run a probe callable; any failure becomes an error row, never fatal."""
    try:
        value = run()
    except subprocess.TimeoutExpired:
        return _row(
            source_id,
            "cli",
            label,
            None,
            unit,
            error=f"timeout after {timeout_s:g}s",
        )
    except FileNotFoundError:
        return _row(
            source_id, "cli", label, None, unit, error=f"{label} CLI not installed"
        )
    except (OSError, ValueError) as exc:
        return _row(
            source_id,
            "cli",
            label,
            None,
            unit,
            error=_clean_error(str(exc)) or "probe failed",
        )
    if isinstance(value, tuple):  # (None, error-message)
        return _row(source_id, "cli", label, None, unit, error=value[1])
    return _row(source_id, "cli", label, float(value), unit)


def colab_source(timeout_s: float) -> dict[str, Any]:
    def run() -> Any:
        code, out, err = _probe(["colab", "usage"], timeout_s)
        text = out + "\n" + err
        match = re.search(r"([\d,]+(?:\.\d+)?)\s*CCU", text)
        if code != 0 or match is None:
            if "authoriz" in text.lower() or "consent" in text.lower():
                return (
                    None,
                    "colab: unauthenticated (run `colab usage` once interactively)",
                )
            return (None, _clean_error(text) or f"colab exited {code}")
        return float(match.group(1).replace(",", ""))

    return _probe_row("colab", "colab", "CCU", timeout_s, run)


def modal_source(timeout_s: float) -> dict[str, Any]:
    def run() -> Any:
        code, out, err = _probe(["modal", "billing", "summary"], timeout_s)
        text = out + "\n" + err
        if "token missing" in text.lower() or "could not authenticate" in text.lower():
            return (None, "modal: token missing (run `modal token new`)")
        match = re.search(r"[Tt]otal[^\n$]*\$([\d,]+(?:\.\d+)?)", text) or re.search(
            r"\$([\d,]+(?:\.\d+)?)", text
        )
        if code != 0 or match is None:
            return (None, _clean_error(text) or f"modal exited {code}")
        return float(match.group(1).replace(",", ""))

    return _probe_row("modal", "modal", "USD", timeout_s, run)


def gcloud_source(timeout_s: float) -> dict[str, Any]:
    def run() -> Any:
        code, out, err = _probe(
            ["gcloud", "billing", "accounts", "list", "--format=value(name)"],
            timeout_s,
        )
        account = out.strip().splitlines()[0].strip() if out.strip() else ""
        if code != 0 or not account:
            return (None, _clean_error(err or out) or "gcloud: no billing account")
        code, out, err = _probe(
            [
                "gcloud",
                "billing",
                "budgets",
                "list",
                f"--billing-account={account}",
                "--format=value(name)",
            ],
            timeout_s,
        )
        if code != 0:
            return (None, _clean_error(err or out) or f"gcloud exited {code}")
        return float(sum(1 for line in out.splitlines() if line.strip()))

    return _probe_row("gcloud-budgets", "gcloud", "budgets", timeout_s, run)


def gh_source(timeout_s: float) -> dict[str, Any]:
    def run() -> Any:
        code, out, err = _probe(["gh", "api", "user", "--jq", ".login"], timeout_s)
        login = out.strip()
        if code != 0 or not login:
            return (None, _clean_error(err or out) or "gh: no authenticated user")
        code, out, err = _probe(
            [
                "gh",
                "api",
                f"users/{login}/settings/billing/actions",
                "--jq",
                ".total_spend",
            ],
            timeout_s,
        )
        if code != 0:
            return (None, _clean_error(err or out) or f"gh billing exited {code}")
        try:
            return float(out.strip())
        except ValueError:
            return (None, "gh: unparsable billing response")

    return _probe_row("gh-billing", "gh", "USD", timeout_s, run)


# -- harness usage caches ------------------------------------------------------


def harness_cache_sources(cache_root: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    claude_file = cache_root / "claude-usage.json"
    claude, claude_bad = _read_json_tolerant(claude_file)
    if claude_bad:
        rows.append(
            _row(
                "claude-usage",
                "cache",
                "claude-usage",
                None,
                "%",
                error="claude usage cache unreadable",
            )
        )
    if isinstance(claude, dict):
        for key, label in (("five_hour", "claude-5h"), ("seven_day", "claude-wk")):
            window = claude.get(key)
            if isinstance(window, dict) and isinstance(
                window.get("used_percentage"), (int, float)
            ):
                rows.append(
                    _row(
                        f"claude-{key}",
                        "cache",
                        label,
                        float(window["used_percentage"]),
                        "%",
                        cap=100.0,
                    )
                )
    agy_file = cache_root / "herdr-usage-limits" / "antigravity.json"
    agy, agy_bad = _read_json_tolerant(agy_file)
    if agy_bad:
        rows.append(
            _row(
                "agy-usage",
                "cache",
                "agy-usage",
                None,
                "%",
                error="antigravity usage cache unreadable",
            )
        )
    quota = agy.get("quota") if isinstance(agy, dict) else None
    if isinstance(quota, dict):
        for key in sorted(quota):
            entry = quota[key]
            if isinstance(entry, dict) and isinstance(
                entry.get("remaining_fraction"), (int, float)
            ):
                used_pct = round((1.0 - float(entry["remaining_fraction"])) * 100, 1)
                rows.append(
                    _row(
                        f"agy-{key}",
                        "cache",
                        f"agy-{key}",
                        used_pct,
                        "%",
                        cap=100.0,
                    )
                )
    return rows


# -- assembly + atomic write ---------------------------------------------------


def collect(
    *,
    caps_file: Path,
    ledger_dir: Path,
    cache_file: Path,
    timeout_s: float,
) -> dict[str, Any]:
    sources: list[dict[str, Any]] = []
    sources.extend(ledger_sources(caps_file, ledger_dir))
    carried = anthropic_balance_row(cache_file)
    if carried is not None:
        sources.append(carried)
    sources.append(colab_source(timeout_s))
    sources.append(modal_source(timeout_s))
    sources.append(gcloud_source(timeout_s))
    sources.append(gh_source(timeout_s))
    sources.extend(harness_cache_sources(cache_home()))
    return {
        "schema": SCHEMA,
        "generated_at": _ns_timestamp(time.time_ns()),
        "sources": sources,
    }


def write_cache(cache: dict[str, Any], cache_file: Path) -> None:
    cache_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(cache_file.parent), prefix=".cache.tmp.", suffix=".json"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(cache, handle, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, cache_file)
        # Fsync the parent directory so the rename itself is durable.
        dir_fd = os.open(cache_file.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _default_timeout() -> int:
    """CREDITS_CLI_TIMEOUT as whole seconds; junk falls back to the default."""
    raw = os.environ.get("CREDITS_CLI_TIMEOUT", "").strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_TIMEOUT_S
    return value if value > 0 else DEFAULT_TIMEOUT_S


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-file", type=Path, default=default_cache_file())
    parser.add_argument("--caps-file", type=Path, default=default_caps_file())
    parser.add_argument("--ledger-dir", type=Path, default=default_ledger_dir())
    parser.add_argument(
        "--timeout",
        type=int,
        default=_default_timeout(),
        help="per-probe timeout in seconds (default 8)",
    )
    parser.add_argument("--json", action="store_true", help="print the cache JSON")
    args = parser.parse_args(argv)

    cache = collect(
        caps_file=args.caps_file,
        ledger_dir=args.ledger_dir,
        cache_file=args.cache_file,
        timeout_s=args.timeout,
    )
    try:
        write_cache(cache, args.cache_file)
    except OSError as exc:
        sys.stderr.write(f"credits:collect: cannot write {args.cache_file}: {exc}\n")
        return 1
    errors = sum(1 for s in cache["sources"] if s.get("error"))
    if args.json:
        sys.stdout.write(json.dumps(cache, indent=2) + "\n")
    else:
        sys.stdout.write(
            f"credits:collect: {len(cache['sources'])} sources "
            f"({errors} errors) -> {args.cache_file}\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
