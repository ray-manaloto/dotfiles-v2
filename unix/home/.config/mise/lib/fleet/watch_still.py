"""Detect unexplained stops from local Herdr status and live waiting reasons."""

from __future__ import annotations

import json
import re
import subprocess
from collections import defaultdict
from functools import cache
from pathlib import Path

from dotfiles_py.generated.env_quota_schema import EnvQuotaResponse
from dotfiles_py.generated.fleet_watch_event_schema import WatchEventKind as Kind
from dotfiles_py.generated.fleet_watch_parking_schema import (
    FleetWatchParking,
    WaitForOwner,
    WaitForPR,
    WaitForQuota,
    WaitUntil,
)
from fleet.tab_health import claude_exhausted

STOPPED = {"idle", "done", "stopped", "error", "blocked"}


def directory() -> Path:
    return Path.home() / ".local/state/dotfiles-v2/fleet-watch"


def parking(error) -> FleetWatchParking:
    """One invalid reason must not disable the other exclusions or hide a stop."""
    try:
        data = json.loads((directory() / "parked.json").read_bytes())
        if not isinstance(data, dict):
            raise ValueError
    except FileNotFoundError:
        return FleetWatchParking()
    except (OSError, ValueError):
        error("Invalid or unreadable fleet watch parking")
        return FleetWatchParking()
    policy = FleetWatchParking()
    for field in ("others", "parked"):
        entries = data.pop(field, [])
        if not isinstance(entries, list):
            error(f"Invalid {field} list in fleet watch parking")
            continue
        for entry in entries:
            try:
                valid = FleetWatchParking.model_validate({field: [entry]})
            except ValueError:
                error(f"Invalid {field} entry in fleet watch parking")
                continue
            policy.others.extend(valid.others)
            policy.parked.extend(valid.parked)
    if data:
        error("Unknown field in fleet watch parking")
    return policy


def findings(tabs, host, now, command, emit, error) -> None:
    policy = parking(error)
    reasons = defaultdict(list)
    for entry in policy.parked:
        reasons[entry.tab].append(entry.reason)

    @cache
    def exhausted(tool: str) -> bool | None:
        """None when this host cannot read the allowance."""
        try:
            if tool == "claude":
                return claude_exhausted(now)
            report = EnvQuotaResponse.model_validate_json(
                command("mise", "run", "-q", "env:quota", "--json", "--harness", tool)
            )
            if (
                report.errors
                or not report.readings
                or any(
                    row.harness != tool or not row.quota.probe_ok or not row.quota.fresh
                    for row in report.readings
                )
            ):
                raise ValueError
            return all(
                row.quota.percent_left is not None and 0 <= row.quota.percent_left < 5
                for row in report.readings
            )
        except (OSError, ValueError, OverflowError, subprocess.SubprocessError):
            return None

    @cache
    def is_open(pr: str) -> bool:
        repo, number = pr.split("#")
        try:
            state = command(
                "gh",
                "pr",
                "view",
                number,
                "-R",
                repo,
                "--json",
                "state",
                "--jq",
                ".state",
            )
            if state in {"OPEN", "MERGED", "CLOSED"}:
                return state == "OPEN"
        except (OSError, subprocess.SubprocessError):
            pass
        error("Could not verify a parked session PR")
        return False

    def holds(reason) -> bool:
        if isinstance(reason, WaitForPR):
            return is_open(reason.pr)
        if isinstance(reason, WaitForQuota):
            used_up = exhausted(reason.quota.value)
            if used_up is None:
                error("Could not verify the parked session allowance")
            return bool(used_up)
        if isinstance(reason, WaitForOwner):
            return (
                reason.owner.strip().casefold().rstrip(".!") != "finished"
                and 0 <= now - reason.at < 86400
            )
        return (
            isinstance(reason, WaitUntil)
            and reason.why.strip().casefold().rstrip(".!") != "finished"
            and now < reason.until <= now + 6 * 3600
        )

    for tab in tabs:
        key = f"{host}/{tab.address}"
        if (
            tab.status not in STOPPED
            or (tab.wait_seconds is not None and tab.wait_seconds < 900)
            or not re.fullmatch(r"t[a-z0-9]+", tab.address)
            or key in policy.others
            or any(holds(reason) for reason in reasons[key])
            or (tab.agent == "antigravity" and exhausted("agy"))
        ):
            continue
        if tab.wait_seconds is None:
            error(f"Missing status time for stopped tab {tab.address}")
            continue
        emit(
            Kind.STANDS_STILL,
            tab.address,
            f"{tab.status} for {tab.wait_seconds // 60} min",
        )
