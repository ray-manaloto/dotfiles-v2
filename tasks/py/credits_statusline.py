#!/usr/bin/env python3
"""Render the credits cache as compact statusline segments. Cache reads only.

No network, no locks, no subprocesses: this file is safe to call on every
statusline render (Claude Code, agy, OpenCode, Herdr) and stays well under
100 ms. Stdin is never read, so a harness payload piped to the renderer (or
left unread by a wrapper) cannot block it. A missing or corrupt cache renders
nothing (plain) or an empty segment list (json) and still exits 0, because a
statusline must never break the harness it decorates.

Segments look like `api $37/$50 · colab 1800CCU` (the brief's example shape):
the label comes from the cache row, USD values render as `$37/$50` against
their cap, stale rows get a `~` prefix, and a cache older than 15 minutes
gains a `(~Nm)` age suffix. `--width` drops trailing segments until the line
fits, then ellipsizes the survivor. Docs: docs/credits-statusline.md.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

SCHEMA = "credits-cache/v1"
STALE_AGE_SUFFIX_S = 15 * 60
_NS_RE = re.compile(r"^(\d{8}T\d{6})\.(\d{9})(Z|[+-]\d{4})$")


def default_cache_file() -> Path:
    override = os.environ.get("CREDITS_CACHE_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "dotfiles-v2" / "credits" / "cache.json"


def _now_epoch() -> float:
    override = os.environ.get("CREDITS_NOW_EPOCH", "").strip()
    if override:
        try:
            return float(override)
        except ValueError:
            pass
    return time.time()


def parse_generated_at(value: Any) -> float | None:
    """Epoch seconds from a YYYYmmddTHHMMSS.NNNNNNNNN±HHMM stamp, or None."""
    if not isinstance(value, str):
        return None
    match = _NS_RE.match(value)
    if match is None:
        return None
    head, fraction, zone = match.groups()
    stamp = f"{head}.{fraction[:6]}{zone}"
    try:
        parsed = datetime.strptime(stamp, "%Y%m%dT%H%M%S.%f%z")
    except ValueError:
        return None
    return parsed.timestamp()


def _fmt_usd(value: float) -> str:
    text = f"{value:,.2f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"${text}"


def _fmt_number(value: float) -> str:
    if float(value).is_integer():
        return f"{int(value):,}"
    return f"{value:g}"


def format_value(source: dict[str, Any]) -> str:
    value = source.get("value")
    unit = str(source.get("unit") or "")
    cap = source.get("cap")
    if not isinstance(value, (int, float)):
        return "!"
    number = _fmt_number(float(value))
    if unit == "USD":
        text = _fmt_usd(float(value))
        if isinstance(cap, (int, float)) and float(cap) > 0:
            text = f"{text}/{_fmt_usd(float(cap))}"
        return text
    if unit == "%":
        text = f"{number}%"
        return text
    if unit == "CCU":
        return f"{number}CCU"
    text = f"{number} {unit}".strip()
    if isinstance(cap, (int, float)) and float(cap) > 0:
        text = f"{text}/{_fmt_number(float(cap))}"
    return text


def segment_for(source: dict[str, Any]) -> str:
    label = str(source.get("label") or source.get("id") or "?")
    prefix = "~" if source.get("stale") else ""
    return f"{prefix}{label} {format_value(source)}"


def fit_width(segments: list[str], width: int) -> list[str]:
    if width <= 0:
        return segments
    kept = list(segments)
    while len(kept) > 1 and len(" · ".join(kept)) > width:
        kept.pop()
    if kept and len(kept[0]) > width:
        kept[0] = kept[0][: max(0, width - 1)] + "…" if width > 0 else ""
    return kept


def _load_cache(cache_file: Path) -> tuple[dict[str, Any] | None, str]:
    """(cache, status): ok | missing | unreadable | invalid.

    "unreadable" (present but not decodable UTF-8 JSON text — the file
    exists yet cannot be read as the cache) renders a degraded segment
    instead of the empty missing-cache result; the renderer must never
    crash on a statusline render. Parenthesized exception tuples keep
    this parseable on Python < 3.14 (no PEP 758 dependency).
    """
    try:
        text = cache_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "missing"
    except UnicodeDecodeError:
        return None, "unreadable"
    except OSError:
        return None, "missing"
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None, "invalid"
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        return None, "invalid"
    if not isinstance(data.get("sources"), list):
        return None, "invalid"
    return data, "ok"


def load_cache(cache_file: Path) -> dict[str, Any] | None:
    data, _status = _load_cache(cache_file)
    return data


def render(
    cache: dict[str, Any] | None,
    *,
    width: int,
    now: float,
    unreadable: bool = False,
) -> dict[str, Any]:
    if cache is None:
        if unreadable:
            return {
                "segments": ["credits !"],
                "sources": [],
                "generated_at": None,
                "age_seconds": None,
                "stale": True,
                "error": "cache-unreadable",
            }
        return {
            "segments": [],
            "sources": [],
            "generated_at": None,
            "age_seconds": None,
            "stale": True,
            "error": "cache-unavailable",
        }
    sources = [s for s in cache["sources"] if isinstance(s, dict)]
    raw_generated = cache.get("generated_at")
    generated_at = parse_generated_at(raw_generated)
    age = int(now - generated_at) if generated_at is not None else None
    # Reserve room for the plain-line age suffix so `--width` bounds the
    # final line, suffix included (characters, not display cells). When
    # the suffix cannot fit alongside at least one segment character it
    # is omitted entirely rather than overflow (plain_line mirrors this).
    budget = width
    if width > 0 and age is not None and age > STALE_AGE_SUFFIX_S:
        suffix_len = len(age_suffix(age))
        if suffix_len < width:
            budget = width - suffix_len
    segments = fit_width([segment_for(s) for s in sources], budget)
    stale = any(s.get("stale") for s in sources) or (
        age is not None and age > STALE_AGE_SUFFIX_S
    )
    return {
        "segments": segments,
        "sources": sources,
        "generated_at": raw_generated if isinstance(raw_generated, str) else None,
        "age_seconds": age,
        "stale": stale,
    }


def age_suffix(age_seconds: int) -> str:
    return f" (~{age_seconds // 60}m)"


def plain_line(result: dict[str, Any], width: int = 0) -> str:
    segments = result["segments"]
    if not segments:
        return ""
    line = " · ".join(segments)
    age = result.get("age_seconds")
    if isinstance(age, int) and age > STALE_AGE_SUFFIX_S:
        suffix = age_suffix(age)
        # Mirror render()'s budget rule: omit a suffix that cannot fit
        # alongside at least one segment character within the width.
        if width <= 0 or len(suffix) < width:
            line = f"{line}{suffix}"
    if width > 0 and len(line) > width:
        line = line[: max(0, width - 1)] + "…" if width > 0 else ""
    return line


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-file", type=Path, default=default_cache_file())
    parser.add_argument(
        "--width",
        type=int,
        default=0,
        help="max plain-line width in characters (age suffix included); trailing segments drop (0 = unlimited)",
    )
    parser.add_argument(
        "--plain",
        action="store_true",
        help="print one compact plain line (the default)",
    )
    parser.add_argument("--json", action="store_true", help="print segments as JSON")
    args = parser.parse_args(argv)

    cache, status = _load_cache(args.cache_file)
    result = render(
        cache,
        width=args.width,
        now=_now_epoch(),
        unreadable=status == "unreadable",
    )
    if args.json:
        sys.stdout.write(json.dumps(result, indent=2) + "\n")
    else:
        line = plain_line(result, args.width)
        if line:
            sys.stdout.write(line + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
