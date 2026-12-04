"""Keep Codex's remote plugin catalog cache warm (stdlib only, Python 3.9 syntax).

Codex caches the ~120 MB `openai-curated-remote` catalog under
`$CODEX_HOME/cache/remote_plugin_catalog/*.json` for 3 hours. A stale cache makes
`codex plugin list -m openai-curated-remote` refetch it synchronously (about 140 s), which is
longer than the lock-step `bootstrap:reviewer-plugins` bound, and a killed fetch writes nothing.
This job pays that fetch in the background instead, with a generous bound, so the lock-step sync
finds a fresh cache. The TTL cannot be forced, so the job only calls Codex once the cache is nearly
expired; it holds a lock so runs never overlap, and it touches no credentials (Codex reads its own).
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import signal
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

MARKETPLACE = "openai-curated-remote"
COMMAND = ["codex", "plugin", "list", "-m", MARKETPLACE]
# Codex's cache TTL is 3 h; call it only when the cache is this old (a fresh one makes the call a no-op).
REFRESH_AFTER = timedelta(minutes=181)
FUTURE_SKEW = timedelta(minutes=5)
DEFAULT_TIMEOUT_S = 900
LOG_LIMIT_BYTES = 512 * 1024
LOG_KEEP_BYTES = 64 * 1024
_FETCHED_AT = re.compile(rb'"fetched_at"\s*:\s*"([^"]+)"')


def _now() -> datetime:
    raw = os.environ.get("CODEX_CATALOG_WARM_NOW")
    if not raw:
        return datetime.now(timezone.utc)
    stamp = datetime.fromisoformat(raw)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def parse_stamp(text: str) -> datetime:
    """RFC 3339 with up to 9 fractional digits and a trailing Z (Python 3.9 reads only 6)."""
    text = text.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    stamp = datetime.fromisoformat(text)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def newest_fetch(codex_home: Path) -> datetime | None:
    """Newest `fetched_at` among the catalog cache files, or None. Reads only each file's head."""
    cache = codex_home / "cache" / "remote_plugin_catalog"
    newest: datetime | None = None
    for path in sorted(cache.glob("*.json")):
        try:
            with open(path, "rb") as handle:
                head = handle.read(8192)
        except OSError:
            continue
        match = _FETCHED_AT.search(head)
        if not match:
            continue
        try:
            stamp = parse_stamp(match.group(1).decode("ascii"))
        except (ValueError, UnicodeDecodeError):
            continue
        if newest is None or stamp > newest:
            newest = stamp
    return newest


def _killpg(pid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pid, sig)


def _log(state: Path, message: str) -> None:
    log = state / "warm.log"
    try:
        if log.stat().st_size > LOG_LIMIT_BYTES:
            tail = log.read_bytes()[-LOG_KEEP_BYTES:]
            log.write_bytes(tail)
    except OSError:
        pass
    line = "{} {}\n".format(
        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), message
    )
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(line)
    os.chmod(log, 0o600)


def main() -> int:
    home = Path(os.environ["HOME"])
    codex_home = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    state = home / ".local" / "state" / "dotfiles-v2" / "codex-catalog-warm"
    state.mkdir(parents=True, exist_ok=True)
    os.chmod(state, 0o700)

    lock = open(state / "lock", "w")  # noqa: SIM115 - held (flock) for the whole run
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        _log(state, "skip: already running")
        return 0

    fetched = newest_fetch(codex_home)
    baseline = fetched
    if fetched is not None:
        age = _now() - fetched
        if age < -FUTURE_SKEW:
            # A fetched_at in the future never expires: refetch instead of skipping forever.
            _log(state, "warn: cache fetched_at is in the future; refetching")
            age = REFRESH_AFTER
            baseline = None  # any sane stamp written by this run counts as a refresh
        if age < REFRESH_AFTER:
            _log(state, f"skip: cache fresh ({int(age.total_seconds() // 60)} min old)")
            return 0
        before = f"cache {int(age.total_seconds() // 60)} min old"
    else:
        before = "no cache"

    try:
        timeout = float(os.environ.get("CODEX_CATALOG_WARM_TIMEOUT", DEFAULT_TIMEOUT_S))
    except ValueError:
        timeout = float(DEFAULT_TIMEOUT_S)

    started = datetime.now(timezone.utc)
    try:
        proc = subprocess.Popen(
            COMMAND,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        _log(state, f"failed: cannot start codex: {exc}")
        return 127
    try:
        _, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _killpg(proc.pid, signal.SIGTERM)
        try:
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            _killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.communicate(timeout=5)
        _log(state, f"failed: timed out after {timeout:.0f}s ({before})")
        return 1
    seconds = (datetime.now(timezone.utc) - started).total_seconds()
    if proc.returncode != 0:
        tail = (
            (err or b"").decode("utf-8", "replace").strip()[-300:].replace("\n", " | ")
        )
        _log(
            state,
            f"failed: exit {proc.returncode} after {seconds:.0f}s ({before}): {tail}",
        )
        return 1
    after = newest_fetch(codex_home)
    if (
        after is not None
        and after <= _now() + FUTURE_SKEW
        and (baseline is None or after > baseline)
    ):
        _log(state, f"warmed: {seconds:.0f}s ({before})")
    else:
        # Codex exited 0 but wrote no newer cache: it judged the cache still fresh (TTL not yet reached).
        _log(state, f"noop: cache not refreshed after {seconds:.0f}s ({before})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
