"""Read live agent health for project doctor."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

AGY_DOCTOR_CONTEXT_USED = 90
CODEX_CONTEXT_LEFT = 15
LOW_WEEKLY_LEFT = 25
HARNESSES = {
    "antigravity": "agy",
    "codex": "codex",
    "claude-code": "claude",
    "claude": "claude",
}
HOOK_FAILURE = re.compile(
    r"^[ \t]*(?:[•●⚠⎿└][ \t]*)*(?:Hook failed\b|(?:PreToolUse|PostToolUse|SessionStart|Stop)"
    r"\b[^\n]{0,160}\bhook (?:error|failed|timed out)\b)",
    re.I | re.M,
)


def tab_health(agent: str, cwd: str | None, screen: str) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    if cwd:
        try:
            Path(cwd).stat()
        except FileNotFoundError, NotADirectoryError:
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
    # Only the harness footer describes this tab. A transcript may quote another tab.
    footer = "\n".join(screen.rstrip().splitlines()[-6:])
    if agent == "codex":
        values = re.findall(
            r"(?:^|·)\s*Context\s+(\d{1,3})% left\b", footer, re.M | re.I
        )
        if values and int(values[-1]) <= CODEX_CONTEXT_LEFT:
            warnings.append(
                f"Codex context {values[-1]}% left; checkpoint before continuing"
            )
    elif agent == "antigravity":
        values = re.findall(
            r"(?:^|\|)\s*ctx\s+(?:[\d.]+k/~?[\d.]+k\s*\()?([0-9]{1,3})%",
            footer,
            re.M | re.I,
        )
        if values and AGY_DOCTOR_CONTEXT_USED <= int(values[-1]) <= 100:
            warnings.append(
                f"agy context {values[-1]}% used; checkpoint and restart the reviewer"
            )
    return errors, warnings


def _read(*args: str, timeout: int = 10) -> str:
    return subprocess.run(
        args,
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=timeout,
    ).stdout


def weekly_quota() -> list[str]:
    harnesses = sorted(set(HARNESSES.values()))
    warnings = []
    try:
        payload = json.loads(
            _read(
                "mise",
                "run",
                "env:quota",
                "--harness",
                ",".join(harnesses),
                "--json",
                timeout=90,
            )
        )
        readings = {row["harness"]: row["quota"] for row in payload["readings"]}
        for name in harnesses:
            quota = readings.get(name, {})
            windows = [
                w
                for w in quota.get("windows", [])
                if "Weekly" in w["label"].split(" · ")
            ]
            if not quota.get("probe_ok") or not windows:
                warnings.append(f"{name} weekly quota unavailable; inspect env:quota")
                continue
            for window in windows:
                left = window["remaining_percent"]
                if left <= LOW_WEEKLY_LEFT:
                    warnings.append(
                        f"{name} {window['label']} quota {left:.1f}% left; check capacity before assigning reviews"
                    )
    except OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError:
        warnings.append("weekly quota unavailable; inspect mise run env:quota --json")
    return warnings


def check() -> tuple[list[str], list[str], str]:
    if not shutil.which("hc"):
        return [], ["Herdr hc unavailable; live tabs could not be inspected"], ""
    errors: list[str] = []
    warnings: list[str] = []
    count = 0
    try:
        rows = json.loads(_read("hc", "ls", "--json"))["terminals"]
        if not isinstance(rows, list):
            raise ValueError("expected terminal list")
        for row in rows:
            agent = row.get("agent")
            if row["state"] != "live" or agent not in HARNESSES:
                continue
            address = row["address"]
            if not isinstance(address, str) or not address or address.startswith("-"):
                raise ValueError("invalid terminal address")
            name = row["where"].rsplit(" / ", 1)[-1]
            label = f"{name} ({address})"
            local = "/" not in address
            count += 1
            try:
                screen = _read("hc", "read", address)
            except OSError, subprocess.SubprocessError:
                screen = ""
            if not screen.strip():
                errors.append(f"{label}: screen unavailable; inspect hc read")
            failed, advisory = tab_health(
                agent, row.get("cwd") if local else None, screen
            )
            errors.extend(f"{label}: {message}" for message in failed)
            warnings.extend(f"{label}: {message}" for message in advisory)
    except (
        OSError,
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
    ):
        errors.append("could not inspect Herdr terminal inventory; check hc ls --json")
    warnings.extend(weekly_quota())
    return errors, warnings, f"inspected {count} live agent tabs"
