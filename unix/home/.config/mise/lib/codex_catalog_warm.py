"""Keep Codex's remote plugin catalog cache warm (stdlib only, Python 3.9 syntax).

Codex caches the ~360 MB (measured 357-359 MB on 2026-12-27; grew from ~120 MB)
`openai-curated-remote` catalog under `$CODEX_HOME/cache/remote_plugin_catalog/*.json` for 3 hours.
A stale cache makes `codex plugin list -m openai-curated-remote` refetch it synchronously (several
minutes on a busy or slow line), which is longer than the lock-step `bootstrap:reviewer-plugins`
bound, and a killed fetch writes nothing.
This job pays that fetch in the background instead, with a generous bound, so the lock-step sync
finds a fresh cache. The TTL cannot be forced, so the job only calls Codex once the cache is nearly
expired; it holds a lock so runs never overlap, and it touches no credentials (Codex reads its own).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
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
# Failure backoff: 10 min doubling per consecutive failure, capped at 3 h (the cache TTL).
BACKOFF_BASE = timedelta(minutes=10)
BACKOFF_CAP = timedelta(hours=3)
BACKOFF_FILE = "backoff.json"
_STR = rb'"[^"\\]*(?:\\.[^"\\]*)*'
# One JSON token: a complete string, a structural character, or (group "open") a string left unterminated
# at the end of the buffer, which the next chunk completes. Numbers and literals are skipped.
_TOKEN = re.compile(
    rb"(?P<str>" + _STR + rb'")|(?P<punct>[{}\[\]:,])|(?P<open>' + _STR + rb"\\?\Z)"
)
CHUNK_BYTES = 1024 * 1024
MAX_TOKEN_BYTES = (
    8 * 1024 * 1024
)  # one string longer than this is not a catalog; give up (None)
_KEY = b'"fetched_at"'


def _now() -> datetime:
    raw = os.environ.get("CODEX_CATALOG_WARM_NOW")
    if not raw:
        return datetime.now(timezone.utc)
    return parse_stamp(raw)


def parse_stamp(text: str) -> datetime:
    """RFC 3339 with up to 9 fractional digits and a trailing Z (Python 3.9 reads only 6)."""
    text = text.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    stamp = datetime.fromisoformat(text)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def read_fetched_at(path: Path) -> str | None:
    """Top-level `fetched_at` string of a catalog cache file, or None.

    The files are hundreds of MB (~360 MB as of 2026-12-27), so they are read in 1 MiB chunks (never loaded whole) and walked token by token,
    tracking object depth, so only the top-level key counts wherever it sits; the tokenizer state and an
    unterminated string carry across chunks. The walk stops at the first hit: in the real cache it is the
    second key, so the cost is one chunk; only a file with the key after the payload pays for a full scan.
    Plain buffered reads: a file truncated or rewritten mid-scan just reads as EOF (a memory map would SIGBUS).
    """
    depth = 0
    expect_key = False
    key = None
    want_value = False
    carry = b""
    try:
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(CHUNK_BYTES)
                if not chunk:
                    return None  # EOF (or truncated mid-scan): no fetched_at found
                buf = carry + chunk
                last = None
                for match in _TOKEN.finditer(buf):
                    last = match
                    kind = match.lastgroup
                    if kind == "open":
                        break
                    tok = match.group()
                    if kind == "punct":
                        if tok == b"{" or tok == b"[":
                            depth += 1
                            expect_key = tok == b"{" and depth == 1
                            want_value = False
                        elif tok == b"}" or tok == b"]":
                            depth -= 1
                            want_value = False
                        elif tok == b",":
                            expect_key = depth == 1
                            want_value = False
                        else:  # ":"
                            want_value = depth == 1 and key == _KEY
                    elif depth == 1:  # a string at the top level: a key or a value
                        if expect_key:
                            key, expect_key = tok, False
                        elif want_value:
                            return json.loads(tok.decode("utf-8"))
                    else:
                        want_value = False
                if last is not None and last.lastgroup == "open":
                    carry = buf[last.start() :]
                    if len(carry) > MAX_TOKEN_BYTES:
                        return None
                else:
                    carry = b""
    except (OSError, ValueError):  # unreadable or undecodable
        return None


def newest_fetch(codex_home: Path) -> datetime | None:
    """Newest top-level `fetched_at` among the catalog cache files, or None."""
    cache = codex_home / "cache" / "remote_plugin_catalog"
    newest: datetime | None = None
    for path in sorted(cache.glob("*.json")):
        raw = read_fetched_at(path)
        if raw is None:
            continue
        try:
            stamp = parse_stamp(raw)
        except ValueError:
            continue
        if newest is None or stamp > newest:
            newest = stamp
    return newest


def state_dir(home: Path) -> Path:
    return home / ".local" / "state" / "dotfiles-v2" / "codex-catalog-warm"


def backoff_delay(failures: int) -> timedelta:
    """10 min, 20 min, 40 min ... capped at 3 h, for the Nth consecutive failure."""
    return min(BACKOFF_BASE * (2 ** min(max(failures - 1, 0), 10)), BACKOFF_CAP)


def read_backoff(
    state: Path, now: datetime | None = None
) -> tuple[int, datetime | None]:
    """(consecutive failures, next attempt time) from the state dir; (0, None) when absent or corrupt."""
    try:
        data = json.loads((state / BACKOFF_FILE).read_text(encoding="utf-8"))
        failures = int(data["failures"])
        next_attempt = parse_stamp(str(data["next_attempt"]))
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return 0, None
    if failures < 1:
        return 0, None
    # A far-future stamp (clock jump, hand edit) must not block the warmer for good: never wait past the cap.
    ceiling = (now or _now()) + BACKOFF_CAP
    return failures, min(next_attempt, ceiling)


def _record_failure(state: Path, now: datetime) -> str:
    failures, _ = read_backoff(state, now)
    failures += 1
    next_attempt = now + backoff_delay(failures)
    body = json.dumps(
        {
            "failures": failures,
            "next_attempt": next_attempt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    )
    tmp = state / (BACKOFF_FILE + ".tmp")
    tmp.write_text(body, encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, state / BACKOFF_FILE)
    return f"failures={failures} next attempt {next_attempt.strftime('%Y-%m-%dT%H:%M:%SZ')}"


def _fail(state: Path) -> str:
    """Record a failure; never let a state-write error hide the failure being logged."""
    try:
        return _record_failure(state, _now())
    except OSError as exc:
        return f"backoff not recorded: {exc}"


def _clear_backoff(state: Path) -> None:
    with contextlib.suppress(OSError):
        (state / BACKOFF_FILE).unlink()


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
    state = state_dir(home)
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
            _clear_backoff(
                state
            )  # something (or the user's Codex) refreshed it: start over
            _log(state, f"skip: cache fresh ({int(age.total_seconds() // 60)} min old)")
            return 0
        before = f"cache {int(age.total_seconds() // 60)} min old"
    else:
        before = "no cache"

    failures, next_attempt = read_backoff(state)
    if next_attempt is not None and _now() < next_attempt:
        _log(
            state,
            f"backoff: {failures} consecutive failures, next attempt {next_attempt.strftime('%Y-%m-%dT%H:%M:%SZ')} ({before})",
        )
        return 0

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
        _log(
            state,
            f"failed: cannot start codex: {exc}; {_fail(state)}",
        )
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
        _log(
            state,
            f"failed: timed out after {timeout:.0f}s ({before}); {_fail(state)}",
        )
        return 1
    seconds = (datetime.now(timezone.utc) - started).total_seconds()
    if proc.returncode != 0:
        tail = (
            (err or b"").decode("utf-8", "replace").strip()[-300:].replace("\n", " | ")
        )
        _log(
            state,
            f"failed: exit {proc.returncode} after {seconds:.0f}s ({before}); {_fail(state)}{': ' + tail if tail else ''}",
        )
        return 1
    after = newest_fetch(codex_home)
    if (
        after is not None
        and after <= _now() + FUTURE_SKEW
        and (baseline is None or after > baseline)
    ):
        _clear_backoff(state)
        _log(state, f"warmed: {seconds:.0f}s ({before})")
    else:
        # Codex exited 0 but wrote no newer cache (it judged the cache fresh, or fetched nothing): not a
        # success, so it backs off like a failure instead of being retried every 10 minutes.
        _log(
            state,
            f"noop: cache not refreshed after {seconds:.0f}s ({before}); {_fail(state)}",
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
