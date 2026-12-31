"""Read live agent health and per-harness quota for project doctor."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

# The watcher alerts early at 85% agy context
# used, while doctor warns at 90% used for imminent exhaustion; both use 15%
# Codex context left. Weekly quota warns at 10% left for every harness (lead
# ruling 2026-12-04), the point where the shepherd moves work to the next one.
AGY_WATCHER_CONTEXT_USED = 85
AGY_DOCTOR_CONTEXT_USED = 90
CODEX_CONTEXT_LEFT = 15
LOW_WEEKLY_LEFT = 10
# ~/.claude/statusline.sh refreshes this file at least once a minute while a
# Claude session renders; older than this means no live session is reporting.
CLAUDE_USAGE_STALE_SECONDS = 15 * 60
CLAUDE_WINDOWS = (("five_hour", "5-hour"), ("seven_day", "Weekly"))
# mise.toml gives agent-tab-health 180s; finish inside it so a slow Herdr or
# quota probe degrades to a warning instead of a killed check.
CHECK_BUDGET_SECONDS = 160
QUOTA_TIMEOUT_SECONDS = 60
READ_TIMEOUT_SECONDS = 10
DRAIN_TIMEOUT_SECONDS = 2
HARNESSES = {
    "antigravity": "agy",
    "codex": "codex",
    "claude-code": "claude",
    "claude": "claude",
}
# agy and Codex come from env:quota (zero-token `agy usage --json` and the Codex
# app-server rate limits); Claude comes from the statusline cache file.
PROBED_HARNESSES = ("agy", "codex")
HOOK_FAILURE = re.compile(
    r"^[ \t]*(?:[•●⚠⎿└][ \t]*)*(?:Hook failed\b|(?:PreToolUse|PostToolUse|SessionStart|Stop)"
    r"\b[^\n]{0,160}\bhook (?:error|failed|timed out)\b)",
    re.I | re.M,
)
_CONTEXT = {
    "codex": re.compile(r"(?:^|·)[ \t]*Context (\d{1,3})% left\b", re.M | re.I),
    "agy": re.compile(
        r"(?:^|\|)[ \t]*ctx (?:[\d.]+[km]?/~?[\d.]+[km]? *\()?(\d{1,3})%",
        re.M | re.I,
    ),
    "claude": re.compile(r"[▓░]{8} (\d{1,3})% (?:to compact|of window)\b"),
}


def context(agent: str, screen: str) -> int | None:
    """Read only the harness footer. Codex reports remaining context, the others used."""
    pattern = _CONTEXT.get(HARNESSES.get(agent, agent))
    if not pattern:
        return None
    values = pattern.findall("\n".join(screen.rstrip().splitlines()[-6:]))
    return int(values[-1]) if values and int(values[-1]) <= 100 else None


class Deadline:
    def __init__(self, seconds: float) -> None:
        self.end = time.monotonic() + seconds

    def left(self, cap: float) -> float:
        return min(cap, self.end - time.monotonic())


def tab_health(agent: str, cwd: str | None, screen: str) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    if cwd:
        try:
            Path(cwd).stat()
        except (FileNotFoundError, NotADirectoryError):
            errors.append("working directory disappeared; close the landed tab")
        except OSError:
            errors.append("working directory could not be inspected; check access")
    matches = list(HOOK_FAILURE.finditer(screen))
    if matches:
        if any(
            "plugin contents changed"
            in " ".join(screen[m.start() :].splitlines()[:3]).lower()
            for m in matches
        ):
            errors.append("hook trust changed; review /hooks and restart this tab")
        else:
            errors.append(
                "hook failed; inspect the hook error and working directory before resuming"
            )
    pct = context(agent, screen)
    if agent == "codex" and pct is not None and pct <= CODEX_CONTEXT_LEFT:
        warnings.append(f"Codex context {pct}% left; checkpoint before continuing")
    if agent == "antigravity" and pct is not None and pct >= AGY_DOCTOR_CONTEXT_USED:
        warnings.append(f"agy context {pct}% used; checkpoint and restart this tab")
    return errors, warnings


# Process groups of in-flight probes, so a SIGTERM to the check reaps them too.
_ACTIVE_PROBES: set[int] = set()


def _kill_group(pgid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)


def _on_sigterm(signum: int, _frame: object) -> None:
    for pgid in list(_ACTIVE_PROBES):
        _kill_group(pgid)
    raise SystemExit(128 + signum)


def _read(*args: str, timeout: float = READ_TIMEOUT_SECONDS) -> str:
    """Run a probe in its own session so a timeout also kills its descendants."""
    if timeout <= 0:
        raise subprocess.TimeoutExpired(args, 0)
    # Spawn and register atomically with respect to SIGTERM: a TERM landing
    # between exec and the registration would miss this probe's session, which
    # the wrapper's later killpg of the check's own group cannot reach.
    # Main thread only: the mask and the Python handler are both per main thread.
    # A pending TERM raising at unmask leaves proc un-waited; harmless, the
    # handler has SIGKILLed its group and the check is exiting.
    old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            # A tab screen can hold arbitrary bytes; never let one abort the check.
            errors="replace",
            start_new_session=True,
            # The blocked mask survives exec; give the probe its normal one.
            preexec_fn=lambda: signal.pthread_sigmask(signal.SIG_SETMASK, old_mask),
        )
        _ACTIVE_PROBES.add(proc.pid)
    finally:
        # A pending SIGTERM is delivered here, with the probe already registered.
        signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
    with proc:
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc.pid)
            try:
                proc.communicate(timeout=DRAIN_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                # A descendant outside the group still holds the pipe: drop it.
                if proc.stdout:
                    proc.stdout.close()
                proc.wait()
            raise
        finally:
            _ACTIVE_PROBES.discard(proc.pid)
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, args)
    return out


def _percent(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if 0 <= value <= 100 else None


def _when(epoch: object) -> str:
    if isinstance(epoch, bool) or not isinstance(epoch, (int, float)):
        return "unknown"
    try:
        return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%dT%H:%MZ")
    except (OverflowError, OSError, ValueError):
        return "unknown"


def _iso_epoch(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def probed_quota(deadline: Deadline) -> tuple[list[str], list[str]]:
    """Return (table rows, warnings) for agy and Codex from env:quota."""
    rows: list[str] = []
    warnings: list[str] = []
    try:
        payload = json.loads(
            _read(
                "mise",
                "run",
                "env:quota",
                "--harness",
                ",".join(PROBED_HARNESSES),
                "--json",
                timeout=deadline.left(QUOTA_TIMEOUT_SECONDS),
            )
        )
        if not isinstance(payload, dict) or not isinstance(
            payload.get("readings"), list
        ):
            raise TypeError("expected quota readings list")
        # Antigravity has one reading per model group.
        readings: dict[str, list[dict]] = {}
        for row in payload["readings"]:
            if isinstance(row, dict) and isinstance(row.get("quota"), dict):
                readings.setdefault(row["harness"], []).append(row["quota"])
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return [], [
            "agy and codex quota unavailable; inspect mise run env:quota --json"
        ]
    for name in PROBED_HARNESSES:
        quotas = readings.get(name, [])
        windows = [
            w
            for quota in quotas
            for w in quota.get("windows") or []
            if isinstance(w, dict) and isinstance(w.get("label"), str)
        ]
        weekly = [w for w in windows if "Weekly" in w["label"].split(" · ")]
        if not all(quota.get("probe_ok") for quota in quotas) or not weekly:
            warnings.append(f"{name} weekly quota unavailable; inspect env:quota")
        for window in windows:
            label = window["label"]
            left = _percent(window.get("remaining_percent"))
            if left is None:
                rows.append(f"{name:<6} {label:<34} unknown")
                if window in weekly:
                    warnings.append(
                        f"{name} {label} quota unavailable; inspect env:quota"
                    )
                continue
            reset = window.get("reset")
            rows.append(
                f"{name:<6} {label:<34} {left:5.1f}% left  resets {_when(_iso_epoch(reset))}"
            )
            if window in weekly and left <= LOW_WEEKLY_LEFT:
                warnings.append(
                    f"{name} {label} quota {left:.1f}% left; check capacity before assigning reviews"
                )
    return rows, warnings


def claude_usage_path() -> Path:
    return Path.home() / ".cache" / "claude-usage.json"


def _claude_usage() -> tuple[dict, int]:
    data = json.loads(claude_usage_path().read_text(encoding="utf-8"))
    if not isinstance(data, dict) or type(data.get("written_at_unix_ns")) is not int:
        raise ValueError("invalid Claude usage snapshot")
    return data, data["written_at_unix_ns"]


def claude_exhausted(now: float) -> bool:
    """Use the live statusline instead of polling Claude on a five-minute loop."""
    data, written = _claude_usage()
    # A statusline can refresh the file after the scan took its time.
    if abs(now - written / 1e9) > CLAUDE_USAGE_STALE_SECONDS:
        raise ValueError("stale Claude usage snapshot")
    windows = [data[key] for key, _ in CLAUDE_WINDOWS if data.get(key) is not None]
    if not windows or not all(isinstance(window, dict) for window in windows):
        raise ValueError("no usable Claude usage window")
    invalid = False
    for window in windows:
        used = _percent(window.get("used_percentage"))
        reset = window.get("resets_at")
        if used is None or (used > 95 and type(reset) not in (int, float)):
            invalid = True
        elif used > 95 and reset > now:
            return True
    if invalid:
        raise ValueError("invalid Claude usage window")
    return False


def claude_quota(now: float | None = None) -> tuple[list[str], list[str]]:
    """Return (table rows, warnings) from the statusline's claude-usage.json."""
    now = time.time() if now is None else now
    try:
        data, written_ns = _claude_usage()
    except FileNotFoundError:
        return [], [
            "claude quota unknown: ~/.cache/claude-usage.json missing; "
            "open a subscriber Claude session with the managed statusline"
        ]
    except (OSError, ValueError, TypeError):
        return [], ["claude quota unreadable: ~/.cache/claude-usage.json is malformed"]
    rows: list[str] = []
    warnings: list[str] = []
    age = now - written_ns / 1e9
    stale = age > CLAUDE_USAGE_STALE_SECONDS
    for key, label in CLAUDE_WINDOWS:
        window = data.get(key)
        if not isinstance(window, dict):
            continue
        used = _percent(window.get("used_percentage"))
        resets_at = window.get("resets_at")
        if used is None:
            continue
        left = 100 - used
        reset_passed = (
            isinstance(resets_at, (int, float))
            and not isinstance(resets_at, bool)
            and resets_at <= now
        )
        stale = stale or reset_passed
        rows.append(
            f"{'claude':<6} {label:<34} {left:5.1f}% left  resets {_when(resets_at)}"
        )
        if label == "Weekly" and left <= LOW_WEEKLY_LEFT:
            warnings.append(
                f"claude {label} quota {left:.1f}% left; check capacity before assigning reviews"
            )
    if not rows:
        warnings.append(
            "claude quota unreadable: ~/.cache/claude-usage.json has no windows"
        )
    elif not any(row.split()[1] == "Weekly" for row in rows):
        warnings.append(
            "claude weekly quota unavailable; the last statusline payload had no seven_day window"
        )
    if rows and stale:
        warnings.append(
            f"claude quota stale (written {int(age // 60)}m ago or a window has reset); "
            "values may be outdated until a Claude session refreshes its statusline"
        )
    return rows, warnings


def quota(deadline: Deadline) -> tuple[list[str], list[str]]:
    rows, warnings = probed_quota(deadline)
    claude_rows, claude_warnings = claude_quota()
    return rows + claude_rows, warnings + claude_warnings


def _tab(row: object) -> tuple[str, str, str, str | None] | None:
    """Validate one `hc ls --json` terminal; None when it is not a live agent tab."""
    if not isinstance(row, dict):
        raise ValueError("terminal entry is not an object")
    if row.get("state") != "live":
        return None
    agent = row.get("agent")
    if not isinstance(agent, str):
        raise ValueError("terminal has a malformed agent")
    if agent not in HARNESSES:
        return None
    address = row.get("address")
    where = row.get("where")
    cwd = row.get("cwd")
    if not isinstance(address, str) or not address or address.startswith("-"):
        raise ValueError("invalid terminal address")
    if any(value is not None and not isinstance(value, str) for value in (where, cwd)):
        raise ValueError(f"terminal {address} has a malformed where or cwd")
    # Herdr's window app sets the `where` label. Tabs in a container have none.
    name = where.rsplit(" / ", 1)[-1] if where else row.get("name")
    return agent, address, name if isinstance(name, str) and name else address, cwd


def check() -> tuple[list[str], list[str], list[str], str]:
    """Return (errors, warnings, quota table rows, summary)."""
    deadline = Deadline(CHECK_BUDGET_SECONDS)
    signal.signal(signal.SIGTERM, _on_sigterm)
    if not shutil.which("hc"):
        rows, warnings = quota(deadline)
        return (
            [],
            ["Herdr hc unavailable; live tabs could not be inspected", *warnings],
            rows,
            "Herdr hc unavailable; skipped live tab inspection",
        )
    errors: list[str] = []
    warnings: list[str] = []
    count = 0
    try:
        rows = json.loads(_read("hc", "ls", "--json"))["terminals"]
        if not isinstance(rows, list):
            raise ValueError("expected terminal list")
    except (
        OSError,
        KeyError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
    ):
        rows = []
        errors.append("could not inspect Herdr terminal inventory; check hc ls --json")
    # Reserve time for the quota probe so the tab loop cannot starve it.
    tabs_deadline = Deadline(CHECK_BUDGET_SECONDS - QUOTA_TIMEOUT_SECONDS)
    skipped: list[str] = []
    for index, row in enumerate(rows):
        try:
            tab = _tab(row)
        except ValueError as exc:
            errors.append(f"hc ls --json terminal {index}: {exc}; check hc ls --json")
            continue
        if tab is None:
            continue
        agent, address, name, cwd = tab
        label = f"{name} ({address})"
        timeout = tabs_deadline.left(READ_TIMEOUT_SECONDS)
        if timeout <= 0:
            skipped.append(label)
            continue
        count += 1
        try:
            screen = _read("hc", "read", address, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            screen = ""
        if not screen.strip():
            errors.append(f"{label}: screen unavailable; inspect hc read")
        # A remote address (host/tab) has a cwd on another machine.
        failed, advisory = tab_health(
            agent, cwd if "/" not in address else None, screen
        )
        errors.extend(f"{label}: {message}" for message in failed)
        warnings.extend(f"{label}: {message}" for message in advisory)
    if skipped:
        warnings.append(
            f"time budget spent; not inspected: {', '.join(skipped)}; rerun doctor:explain agent-tab-health"
        )
    quota_rows, quota_warnings = quota(deadline)
    warnings.extend(quota_warnings)
    return errors, warnings, quota_rows, f"inspected {count} live agent tabs"
