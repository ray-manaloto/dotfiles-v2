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
    ParkedTab,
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
        entries = data.pop("parked", [])
        policy = FleetWatchParking.model_validate(data)
    except FileNotFoundError:
        return FleetWatchParking()
    except (OSError, ValueError):
        error("Invalid or unreadable fleet watch parking")
        return FleetWatchParking()
    if not isinstance(entries, list):
        error("Invalid parked session list")
        return policy
    for entry in entries:
        try:
            policy.parked.append(ParkedTab.model_validate(entry))
        except ValueError:
            error("Invalid parked session reason")
    return policy


def findings(tabs, host, now, command, emit, error) -> None:
    policy = parking(error)
    reasons = defaultdict(list)
    for entry in policy.parked:
        reasons[entry.tab].append(entry.reason)

    @cache
    def exhausted(tool: str) -> bool:
        try:
            if tool == "claude":
                return claude_exhausted(now)
            report = EnvQuotaResponse.model_validate_json(
                command("mise", "run", "-q", "env:quota", "--json", "--harness", tool)
            )
            return (
                bool(report.readings)
                and not report.errors
                and all(
                    row.harness == tool
                    and row.quota.probe_ok
                    and row.quota.fresh
                    and row.quota.percent_left is not None
                    and 0 <= row.quota.percent_left < 5
                    for row in report.readings
                )
            )
        except (OSError, ValueError, OverflowError, subprocess.SubprocessError):
            error("Could not verify the parked session allowance")
            return False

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
            return exhausted(reason.quota.value)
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
            or tab.wait_seconds is None
            or tab.wait_seconds < 900
            or not re.fullmatch(r"t[a-z0-9]+", tab.address)
            or key in policy.others
            or any(holds(reason) for reason in reasons[key])
            or (tab.agent == "antigravity" and exhausted("agy"))
        ):
            continue
        emit(
            Kind.STANDS_STILL,
            tab.address,
            f"{tab.status} for {tab.wait_seconds // 60} min",
        )
