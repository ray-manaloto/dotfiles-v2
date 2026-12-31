"""maintenance:daily runner and the maintenance-last-run doctor check (stdlib only).

`run` executes every maintenance step, never stopping at the first failure, and appends one JSONL
record per run to $XDG_STATE_HOME/dotfiles-v2/maintenance/maintenance-daily.log.jsonl: task, mode,
scheduled, started/timestamp (`YYYYmmddTHHMMSS.NNNNNNNNN±HHMM`) with their `*_unix_ns`, outcome, rc,
steps[] (name, rc, outcome, duration_s, tail, fix), closed errors[] (STEP_FAILED) and returns[]
(RET_OK | RET_FAILED). It is plain stdlib JSON, not a generated model, so the runner works without
the repo venv (the same constraint as the other lib/ stdlib modules). A `--scheduled` run takes a lock
and goes ahead only when it is due:

* the last successful applying run is at least MIN_AGE (20h) old, and
* it happened before the most recent preferred-hour slot (DOTFILES_MAINTENANCE_HOUR, default 04:00),
  so a catch-up run after a missed slot drifts back to the preferred hour on the next day, and
* a failed applying run is retried RETRY_AFTER (6h) later, not on every hourly trigger.

`check` is the maintenance-last-run doctor row: it fails when the last applying maintenance:daily run
or this host's last applying host:reclaim run failed or is older than MAX_AGE (26h), and names the
failed step with a one-line fix.

The lock and the gate make a duplicate trigger (pc runs both a systemd timer and the pitchfork cron)
harmless. This module uses only the standard library so maintenance runs even when the repo venv
is broken.
"""

from __future__ import annotations

import argparse
import codecs
import collections
import contextlib
import datetime as dt
import errno
import fcntl
import io
import json
import os
import re
import selectors
import signal
import subprocess
import sys
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

NS_PER_HOUR = 3600 * 10**9
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
MIN_AGE_HOURS = 20
RETRY_AFTER_HOURS = 6
MAX_AGE_HOURS = 26
TAIL_LINES = 5
STEP_TIMEOUT = 30 * 60
FAILURE_HEAD = 10
FAILURE_TAIL = 10
DUE_LIMIT = 5
LINE_MAX_CHARS = 300

_NOISE_LINE = re.compile(
    r"(?:"
    r"Run with --verbose|MISE_VERBOSE=1"
    r"|^(?:mise ERROR\s+)?(?:Location|Version):(?:\s|$)"
    r"|^\[[^\]]+\]\s+ERROR\s+(?:task failed\b|script\b.*exited with (?:code|status)\b"
    r"|error running\b.*exited with (?:code|status)\b)"
    r"|^mise ERROR\s+(?:Failed to run task\b|(?:\d+\s+)?task(?:\(s\))?\s+failed\b"
    r"|script\b.*exited with (?:code|status)\b|error running\b.*exited with (?:code|status)\b"
    r"|Command exited with\b|\d+:\s*(?:task failed|script exited with status)\b"
    r"|src/|\d{4}\.\d+\.\d+\b)"
    r"|^src/task/"
    r"|^host:prune:\s+(?:\d+ step\(s\) failed;|mise prune is blocked;)"
    r"|^HINT(?:\s|:)"
    r"|^the hub runs again$"
    r"|^gh-email-readable:\s+primary email verified=true$"
    r")"
)
_STRONG_FAILURE = re.compile(
    r"^(?:FAILED|BLOCKED)(?:\s|:)|^host:lock-reap:\s+lock-reap:\s+FAILED\b"
)
_FAILURE_LINE = re.compile(
    r"^(?:FAILED|BLOCKED|ERROR|FAIL|REPAIR)(?:\s|:)"
    r"|^mise ERROR\b"
    r"|\bstaging-dir-check-failed:"
    r"|^host:lock-reap:\s+lock-reap:\s+(?:failed:|FAILED\b|leases:\s+sweep failed"
    r"|.*:\s+(?:skipped,\s+cannot\b|cannot (?:stat|list)\b)"
    r"|leases:\s+.*:\s+skipped:|leases:\s+sweep:.*\b[1-9]\d* not killed)"
    r"|^agentsview:maintenance:"
    r"|^agentsview:\s+not installed\b"
    r"|^mirrors:\s+(?:could not|gio is unavailable)\b"
    r"|^(?:gh:login-check|gh-scopes|gh-email-readable):"
    r"|^(?:host:packages|brew-packages-current):"
    r"|Permission denied|os error \d+|Traceback \(most recent call last\)|(?<![A-Za-z])Error:"
)
# A FAILED line that names no reason, and how that section prints its reason. Paired by name:
# another section's ERROR (one host:prune may even forgive) must not pass as the cause.
_SECTION_CAUSE = {"FAILED Trash retention": "ERROR trash-retention:"}
# The line the runner adds itself: the step did not finish, so nothing above it is the reason.
_RUNNER_TIMEOUT = re.compile(r": timed out after [\d.]+s$")
_BENIGN_PREFIX = re.compile(
    r"^(?:WARN|KEEP|SKIP|REMOVED|CLEANED|UNINSTALLED|UNTRACKED|BACKED UP|DRY-RUN|MODE|OK)(?:\s|:)"
    r"|^host:packages:\s+every declared package is current$"
)

# (task, apply flag, preview flag, one-line fix shown by the doctor row on failure)
STEPS: tuple[tuple[str, str | None, str | None, str], ...] = (
    (
        "host:prune",
        "--apply",
        None,
        "run `mise run host:prune --apply` and fix the first ERROR/FAILED/BLOCKED line; mise cache entries another user owns "
        "are a WARN line, not a failure, and the mise-cache-writable doctor row prints their sudo chown fix",
    ),
    (
        "host:harden-bins",
        "--scheduled",
        "--scheduled --dry-run",
        "run `mise run host:harden-bins --full` on the named target and fix the reported scan error",
    ),
    (
        # A preview must not pass --scheduled, which prunes.
        "agentsview:maintenance",
        "--scheduled",
        None,
        "if the hub is not running, start it with `systemctl --user start dev.mise.agentsview-hub.service`; otherwise "
        "run `mise run agentsview:maintenance --apply` on this machine and fix the error it prints, "
        "then re-run `mise run maintenance:daily --apply`",
    ),
    (
        # The reaper applies by default. A preview must explicitly forbid removal.
        "host:lock-reap",
        None,
        "--check",
        "run `mise run host:lock-reap --check` to diagnose the failure, then retry `mise run maintenance:daily --apply`",
    ),
    (
        # Read-only in every mode: a narrowed or expired owner login fails the run the day it happens.
        "gh:login-check",
        None,
        None,
        "run `mise run gh:login-check` and follow its hint (assets/gh-scopes.json lists the required scopes)",
    ),
    (
        # Mac host only (it skips elsewhere). A preview must not pass --scheduled, which upgrades.
        "host:packages",
        "--scheduled",
        None,
        "run `mise run host:packages --apply` and follow its message; the way back is in docs/mise-services.md",
    ),
    (
        # Mac host only (it skips elsewhere). A download that failed after a merge is tried again here (#1821).
        "host:compose",
        None,
        "--dry-run",
        "run `mise run host:compose` and follow its message (docs/mise-services.md)",
    ),
    (
        # Full remote Codex plugin check (local records cannot detect account-side disablement or removal, #1302).
        # Runs host then running containers strictly sequentially with a slow-line per-target timeout.
        "codex:remote-plugins-check",
        "--scheduled",
        "--dry-run",
        "run `mise run codex:remote-plugins-check` and re-enable or reinstall any missing remote Codex plugin",
    ),
    (
        # Last: the steps above finish on the mise they started with (D407).
        "host:mise-update",
        "--apply",
        None,
        "run `mise run host:mise-update --apply` from a terminal; it names the machine or container that failed",
    ),
)

RECLAIM_FIX = (
    "run `mise run host:reclaim --apply` and read its FAILED line; mise cache entries another user owns skip "
    "mise_cache (not a failure) and the mise-cache-writable doctor row prints their sudo chown fix"
)


def _say(message: str, err: bool = False) -> None:
    (sys.stderr if err else sys.stdout).write(message + "\n")


def _state_base() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".local" / "state"
    return base / "dotfiles-v2"


def default_log() -> Path:
    return _state_base() / "maintenance" / "maintenance-daily.log.jsonl"


def default_reclaim_log() -> Path:
    # Written by host:reclaim (lib/fleet/cli.py `_state_log`), one record per run.
    return _state_base() / "fleet" / "host-reclaim.log.jsonl"


def stamp(ns: int) -> str:
    """`YYYYmmddTHHMMSS.NNNNNNNNN±HHMM` in local time."""
    moment = dt.datetime.fromtimestamp(ns // 10**9).astimezone()
    return f"{moment:%Y%m%dT%H%M%S}.{ns % 10**9:09d}{moment:%z}"


def read_records(path: Path) -> list[dict[str, Any]]:
    """Every well-formed record, oldest first; a torn or foreign line is ignored."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    records = []
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and isinstance(
            record.get("timestamp_unix_ns"), int
        ):
            records.append(record)
    return records


def _lines_backwards(path: Path, chunk: int = 1 << 20) -> Iterator[bytes]:
    """The file's lines, last first, read in chunks (the host:reclaim log grows to tens of MB)."""
    try:
        handle = path.open("rb")
    except FileNotFoundError:
        return
    with handle:
        handle.seek(0, os.SEEK_END)
        position = handle.tell()
        rest = b""
        while position > 0:
            step = min(chunk, position)
            position -= step
            handle.seek(position)
            parts = (handle.read(step) + rest).split(b"\n")
            rest = parts.pop(0)
            for line in reversed(parts):
                if line.strip():
                    yield line
        if rest.strip():
            yield rest


def last_slot_ns(now_ns: int, preferred_hour: int) -> int:
    """The most recent local preferred-hour:00 at or before now."""
    now = dt.datetime.fromtimestamp(now_ns / 10**9).astimezone()
    slot = now.replace(hour=preferred_hour, minute=0, second=0, microsecond=0)
    if slot > now:
        slot -= dt.timedelta(days=1)
    return int(slot.timestamp()) * 10**9


def _hours(ns: int) -> str:
    return f"{ns / NS_PER_HOUR:.1f}h"


def gate(
    records: Sequence[dict[str, Any]],
    now_ns: int,
    preferred_hour: int,
    *,
    min_age_hours: int = MIN_AGE_HOURS,
    retry_after_hours: int = RETRY_AFTER_HOURS,
) -> tuple[bool, str]:
    """Whether a scheduled run is due now, with the reason."""
    applied = [r for r in records if r.get("mode") == "apply"]
    successes = [r["timestamp_unix_ns"] for r in applied if r.get("outcome") == "ok"]
    last_failed = bool(applied) and applied[-1].get("outcome") != "ok"
    if successes and not last_failed:
        last_ok = max(successes)
        slot = last_slot_ns(now_ns, preferred_hour)
        if last_ok >= slot:
            return (
                False,
                f"already succeeded at {stamp(last_ok)}, after the {preferred_hour:02d}:00 slot",
            )
        if now_ns - last_ok < min_age_hours * NS_PER_HOUR:
            return (
                False,
                f"last success {_hours(now_ns - last_ok)} ago (< {min_age_hours}h)",
            )
    if last_failed:
        # The latest applying run failed (even after a success in this slot, e.g. a manual --apply): the
        # doctor row is red, so retry once the backoff has passed rather than wait for the next slot.
        last_try = applied[-1]["timestamp_unix_ns"]
        if now_ns - last_try < retry_after_hours * NS_PER_HOUR:
            return False, (
                f"last run failed at {stamp(last_try)}; retrying {retry_after_hours}h after it "
                "(see `mise doctor project` row maintenance-last-run)"
            )
    if not successes:
        return True, "no successful run recorded"
    return (
        True,
        f"last success {_hours(now_ns - max(successes))} ago, before the {preferred_hour:02d}:00 slot",
    )


def _clean_line(raw: str) -> str:
    cleaned = _ANSI.sub("", raw.rstrip())
    if len(cleaned) > LINE_MAX_CHARS:
        return cleaned[: LINE_MAX_CHARS - 3] + "..."
    return cleaned


def _is_noise_line(line: str) -> bool:
    return bool(_NOISE_LINE.search(line.lstrip()))


def _is_failure_line(line: str) -> bool:
    stripped = line.lstrip()
    if not stripped or _is_noise_line(stripped):
        return False
    # staging-dir-check-failed uses a `SKIP  ` prefix even though it causes host:prune to fail.
    if "staging-dir-check-failed:" in stripped:
        return True
    if _BENIGN_PREFIX.match(stripped):
        return False
    return bool(_FAILURE_LINE.search(stripped))


def _merge_lines(*groups: Sequence[tuple[int, str]]) -> list[str]:
    by_index: dict[int, str] = {}
    for group in groups:
        for idx, text in group:
            by_index.setdefault(idx, text)
    return [by_index[idx] for idx in sorted(by_index)]


def _failure_summary(tail: Sequence[str], rc: int | None) -> str:
    lines = [cleaned for line in tail if (cleaned := _ANSI.sub("", str(line)).strip())]
    if not lines:
        return f"exit {rc}"
    if rc == 124 and _RUNNER_TIMEOUT.search(lines[-1]):
        return lines[-1]
    strong = list(
        dict.fromkeys(
            line
            for line in lines
            if _STRONG_FAILURE.search(line) and not _is_noise_line(line)
        )
    )
    if strong:
        chosen = list(strong[:3])
        if any("(see above)" in item for item in chosen):
            detail = next(
                (line for line in lines if "staging-dir-check-failed:" in line),
                None,
            )
            if detail and detail not in chosen:
                chosen.append(detail)
        for failed, prefix in _SECTION_CAUSE.items():
            if failed in chosen:  # after the FAILED lines, so a long reason cuts none
                chosen.extend([x for x in lines if x.startswith(prefix)][:1])
        joined = "; ".join(chosen)
        if len(joined) > LINE_MAX_CHARS:
            return joined[: LINE_MAX_CHARS - 3] + "..."
        return joined
    for line in lines:
        if _is_failure_line(line):
            return line
    for line in reversed(lines):
        if not _is_noise_line(line):
            return line
    return lines[-1]


def _run_step(task: str, flag: str | None) -> tuple[int, list[str], float]:
    argv = ["mise", "run", task]
    if flag is not None:
        argv.extend(flag.split())
    tail: collections.deque[tuple[int, str]] = collections.deque(maxlen=TAIL_LINES)
    due: list[tuple[int, str]] = []
    fail_head: list[tuple[int, str]] = []
    fail_tail: collections.deque[tuple[int, str]] = collections.deque(
        maxlen=FAILURE_TAIL
    )
    started = time.monotonic()
    # AgentsView allows 10m for prune, 1h for compaction and 5m for hub recovery.
    # codex:remote-plugins-check checks host + running containers sequentially (40m per target on a slow line).
    hub = task == "agentsview:maintenance"
    if hub:
        timeout = 2 * 60 * 60
    elif task == "codex:remote-plugins-check":
        timeout = 3 * 60 * 60
    else:
        timeout = STEP_TIMEOUT
    deadline = started + timeout
    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return 127, [f"{task}: {exc}"], time.monotonic() - started
    assert proc.stdout is not None
    line_no = 0

    def remember(line: str) -> None:
        nonlocal line_no
        cleaned = _clean_line(line)
        if not cleaned.strip():
            return
        entry = (line_no, cleaned)
        line_no += 1
        tail.append(entry)
        if cleaned.lstrip().startswith("DUE:") and len(due) < DUE_LIMIT:
            due.append(entry)
        if _is_failure_line(cleaned):
            if len(fail_head) < FAILURE_HEAD:
                fail_head.append(entry)
            else:
                fail_tail.append(entry)

    decoder = io.IncrementalNewlineDecoder(
        codecs.getincrementaldecoder("utf-8")("replace"), translate=True
    )
    pending = ""
    timed_out = False
    try:
        # EOF can outlive the child (an inherited pipe) or precede it. Bound both.
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise subprocess.TimeoutExpired(argv, timeout)
                block = os.read(proc.stdout.fileno(), 65536)
                text = decoder.decode(block, final=not block)
                sys.stdout.write(text)
                sys.stdout.flush()
                lines = (pending + text).split("\n")
                pending = lines.pop()[-65536:]
                for line in lines:
                    remember(line)
                if not block:
                    break
        rc = proc.wait(timeout=max(0, deadline - time.monotonic()))
    except BaseException as exc:
        # Let mise forward TERM once. A second signal can cut off the hub's EXIT trap.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            if hub and proc.poll() is None:
                proc.terminate()
            else:
                os.killpg(proc.pid, signal.SIGTERM)
            until = time.monotonic() + (300 if hub else min(5, timeout))
            while time.monotonic() < until:
                proc.poll()
                os.killpg(proc.pid, 0)
                time.sleep(0.05)
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)
        if not isinstance(exc, subprocess.TimeoutExpired):
            raise
        timed_out = True
        rc = 124
    finally:
        proc.stdout.close()
    if pending.strip():
        remember(pending)
    if timed_out:
        message = f"{task}: timed out after {timeout}s"
        remember(message)
        _say(f"{message}. Run `mise run maintenance:daily --dry-run`.", err=True)
    if rc == 0:
        kept = _merge_lines(due, tail)
    else:
        kept = _merge_lines(fail_head, fail_tail, tail)
    return rc, kept, time.monotonic() - started


def run(mode: str, scheduled: bool, preferred_hour: int, log: Path) -> int:
    log.parent.mkdir(parents=True, exist_ok=True)
    lock = (log.parent / "maintenance-daily.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN):
            raise
        if scheduled:
            _say(
                "SKIP: maintenance:daily --scheduled (another maintenance:daily run holds the lock)"
            )
            return 0
        _say(
            "maintenance:daily: another maintenance:daily run holds the lock; try again when it finishes",
            err=True,
        )
        return 1
    if scheduled:
        due, reason = gate(read_records(log), time.time_ns(), preferred_hour)
        if not due:
            _say(f"SKIP: maintenance:daily --scheduled (not due: {reason})")
            return 0
        _say(f"maintenance:daily --scheduled: due ({reason})")
    started_ns = time.time_ns()
    steps: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for task, apply_flag, preview_flag, fix in STEPS:
        flag = apply_flag if mode == "apply" else preview_flag
        rc, tail, seconds = _run_step(task, flag)
        if rc != 0:
            errors.append(
                {
                    "code": "STEP_FAILED",
                    "step": task,
                    "message": _failure_summary(tail, rc),
                }
            )
        steps.append(
            {
                "name": task,
                "rc": rc,
                "outcome": "ok" if rc == 0 else "failed",
                "duration_s": round(seconds, 3),
                "tail": tail,
                "fix": None if rc == 0 else fix,
            }
        )
    finished_ns = time.time_ns()
    failed = bool(errors)
    record = {
        "task": "maintenance:daily",
        "mode": mode,
        "scheduled": scheduled,
        "started": stamp(started_ns),
        "started_unix_ns": started_ns,
        "timestamp": stamp(finished_ns),
        "timestamp_unix_ns": finished_ns,
        "outcome": "failed" if failed else "ok",
        "rc": 1 if failed else 0,
        "steps": steps,
        "errors": errors,
        "returns": [{"code": "RET_FAILED" if failed else "RET_OK"}],
    }
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, separators=(",", ":")) + "\n")
    summary = ", ".join(f"{s['name']} {s['outcome']}" for s in steps)
    _say(f"maintenance:daily: {record['outcome']} ({summary}); recorded in {log}")
    return record["rc"]


def _maintenance_problems(log: Path, now_ns: int, max_age_hours: int) -> list[str]:
    applied = [r for r in read_records(log) if r.get("mode") == "apply"]
    if not applied:
        return [
            f"no applying maintenance:daily run is recorded in {log}; run `mise run maintenance:daily --apply` "
            "(the hourly scheduler runs it at DOTFILES_MAINTENANCE_HOUR once this host has the task)"
        ]
    last = applied[-1]
    when = last.get("timestamp", stamp(last["timestamp_unix_ns"]))
    problems = []
    if last.get("outcome") != "ok":
        steps = [
            s
            for s in last.get("steps", [])
            if isinstance(s, dict) and s.get("outcome") != "ok"
        ]
        for step in steps or [
            {"name": "maintenance:daily", "rc": last.get("rc"), "tail": [], "fix": None}
        ]:
            tail = step.get("tail") or []
            detail = _failure_summary(tail, step.get("rc"))
            fix = (
                step.get("fix")
                or "run `mise run maintenance:daily --apply` and read its output"
            )
            problems.append(
                f"maintenance:daily run at {when} failed at {step.get('name')} ({detail}); fix: {fix}"
            )
    age = now_ns - last["timestamp_unix_ns"]
    if age > max_age_hours * NS_PER_HOUR:
        problems.append(
            f"the last applying maintenance:daily run was {_hours(age)} ago (> {max_age_hours}h, at {when}): the hourly "
            "trigger is not firing; check `pitchfork status global/maintenance-daily` (Mac, VM) or "
            "`systemctl --user status dev.mise.maintenance-daily.timer` (pc)"
        )
    return problems


def _reclaim_problems(
    log: Path, target: str, now_ns: int, max_age_hours: int
) -> list[str]:
    for raw in _lines_backwards(log):
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        response = record.get("response") if isinstance(record, dict) else None
        if not isinstance(response, dict):
            continue
        reports = [
            r
            for r in response.get("reports") or []
            if isinstance(r, dict)
            and r.get("apply") is True
            and r.get("target") == target
        ]
        if not reports:
            # A run that failed before any target report (only errors[]) is a failed run, never skipped
            # in favour of an older success.
            errors = [e for e in response.get("errors") or [] if isinstance(e, dict)]
            if not response.get("reports") and errors:
                when = record.get("timestamp") or "an unknown time"
                return [
                    f"host:reclaim run at {when} failed before reporting ({e.get('code')}: {e.get('message')}); "
                    f"fix: {RECLAIM_FIX}"
                    for e in errors
                ]
            continue
        ns = record.get("timestamp_unix_ns")
        if not isinstance(ns, int):
            continue
        when = record.get("timestamp") or stamp(ns)
        problems = []
        for action in (
            a for r in reports for a in r.get("actions") or [] if isinstance(a, dict)
        ):
            if action.get("status") == "failed":
                tail = [
                    _ANSI.sub("", str(line))
                    for line in action.get("output_tail") or []
                    if str(line).strip()
                ]
                detail = next(
                    (str(t).strip() for t in tail if "denied" in str(t).lower()), None
                )
                detail = detail or (
                    str(tail[-1]).strip() if tail else f"rc {action.get('rc')}"
                )
                problems.append(
                    f"host:reclaim run at {when} failed at {action.get('source')} ({detail}); fix: {RECLAIM_FIX}"
                )
        for error in response.get("errors") or []:
            if isinstance(error, dict):
                problems.append(
                    f"host:reclaim run at {when} reported {error.get('code')}: {error.get('message')}"
                )
        if now_ns - ns > max_age_hours * NS_PER_HOUR:
            problems.append(
                f"the last applying host:reclaim run on {target} was {_hours(now_ns - ns)} ago (> {max_age_hours}h): "
                "its schedule is not firing (pitchfork global/host-reclaim on Mac and VM, the host-reclaim systemd timer on pc)"
            )
        return problems
    return [
        f"no applying host:reclaim run for {target} is recorded in {log}; run `mise run host:reclaim --apply`"
    ]


def check(
    log: Path,
    reclaim_log: Path,
    target: str,
    max_age_hours: int = MAX_AGE_HOURS,
    now_ns: int | None = None,
) -> int:
    now = time.time_ns() if now_ns is None else now_ns
    problems = _maintenance_problems(log, now, max_age_hours) + _reclaim_problems(
        reclaim_log, target, now, max_age_hours
    )
    if problems:
        for problem in problems:
            _say(f"maintenance-last-run: {problem}", err=True)
        return 1
    # A clean-up that waits for its next night stays visible without failing the row.
    last = [r for r in read_records(log) if r.get("mode") == "apply"][-1]
    for step in last.get("steps", []):
        for line in step.get("tail") or []:
            if line.startswith("DUE:"):
                # doctor:matrix prints the lines that start with WARN.
                _say(f"WARN  maintenance-last-run: {step.get('name')}: {line}")
    _say(
        f"maintenance-last-run: ok (maintenance:daily and host:reclaim on {target} succeeded within {max_age_hours}h)"
    )
    return 0


def _hour(value: str) -> int:
    if not value.isdecimal() or int(value) > 23:
        raise argparse.ArgumentTypeError(
            f"invalid DOTFILES_MAINTENANCE_HOUR '{value}' (want 0-23)"
        )
    return int(value)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="maintenance_daily", description=__doc__.splitlines()[0]
    )
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("run")
    run_p.add_argument("--mode", choices=("apply", "dry-run"), required=True)
    run_p.add_argument("--scheduled", action="store_true")
    run_p.add_argument("--preferred-hour", type=_hour, default=4)
    run_p.add_argument("--log", type=Path, default=None)
    check_p = sub.add_parser("check")
    check_p.add_argument("--target", choices=("mac", "pc", "vm"), required=True)
    check_p.add_argument("--log", type=Path, default=None)
    check_p.add_argument("--reclaim-log", type=Path, default=None)
    check_p.add_argument("--max-age-hours", type=int, default=MAX_AGE_HOURS)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    if args.command == "run":
        return run(
            args.mode, args.scheduled, args.preferred_hour, args.log or default_log()
        )
    return check(
        args.log or default_log(),
        args.reclaim_log or default_reclaim_log(),
        args.target,
        args.max_age_hours,
    )


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda sig, _: sys.exit(128 + sig))
    sys.exit(main())
