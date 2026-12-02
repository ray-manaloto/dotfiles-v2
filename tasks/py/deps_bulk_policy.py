"""Dependency selection policy and JSON5 Renovate configuration reader."""

# ruff: noqa: T201 -- this module prints the user-facing dry-run table.

from __future__ import annotations

import fnmatch
import json
import re
import shutil
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_VERSION_MAJOR = re.compile(r"^v?(\d+)(?:\.|$)", re.IGNORECASE)
_NODE_JSON5 = """
const { createRequire } = require('node:module');
const fs = require('node:fs');
const path = require('node:path');
const packageRoot = fs.realpathSync(path.resolve(path.dirname(process.argv[1]), '../renovate'));
const packageJson = path.join(packageRoot, 'package.json');
const requireFromRenovate = createRequire(packageJson);
const JSON5 = requireFromRenovate('json5');
let source = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => { source += chunk; });
process.stdin.on('end', () => {
  process.stdout.write(JSON.stringify(JSON5.parse(source)));
});
"""


def read_config(root: Path) -> dict[str, Any]:
    """Read the repository Renovate JSON5 file as a Python mapping."""
    path = Path(root) / ".github" / "renovate.json5"
    renovate = shutil.which("renovate")
    node = shutil.which("node")
    if not renovate or not node:
        raise RuntimeError(
            "reading renovate.json5 requires the locked Node Renovate tool and Node.js"
        )
    result = subprocess.run(
        [node, "-e", _NODE_JSON5, str(Path(renovate).resolve())],
        input=path.read_text(encoding="utf-8"),
        text=True,
        capture_output=True,
        check=True,
        timeout=15,
    )
    value = json.loads(result.stdout)
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON5 object")
    return value


def timestamp() -> str:
    """Return local `YYYYmmddTHHMMSS.NNNNNNNNN±HHMM` time."""
    return _format_timestamp(time.time_ns())


def _format_timestamp(ns: int) -> str:
    seconds, fraction = divmod(ns, 1_000_000_000)
    moment = datetime.fromtimestamp(seconds, tz=UTC).astimezone()
    return f"{moment:%Y%m%dT%H%M%S}.{fraction:09d}{moment:%z}"


def _hold_patterns(config: dict[str, Any]) -> list[str]:
    patterns = []
    for rule in config.get("packageRules", []):
        if not isinstance(rule, dict):
            continue
        description = str(rule.get("description", ""))
        held = (
            bool(rule.get("dependencyDashboardApproval"))
            or bool(re.match(r"HOLD\b", description, re.IGNORECASE))
            or "held deps out of the all-non-major group" in description.lower()
        )
        if held:
            for key in ("matchDepNames", "matchPackageNames"):
                values = rule.get(key, [])
                if isinstance(values, list):
                    patterns.extend(value for value in values if isinstance(value, str))
    return patterns


def _matches_hold(row: dict[str, Any], patterns: list[str]) -> str | None:
    names = [row.get("name"), row.get("package_name"), row.get("packageName")]
    names = [name.strip() for name in names if isinstance(name, str) and name.strip()]
    for pattern in patterns:
        for name in names:
            if fnmatch.fnmatchcase(name.casefold(), pattern.casefold()):
                return pattern
            if name.casefold().startswith(pattern.casefold() + ":"):
                return pattern
    return None


def _is_major_version(old: Any, new: Any) -> bool:
    old_match = _VERSION_MAJOR.match(str(old))
    new_match = _VERSION_MAJOR.match(str(new))
    if not (old_match and new_match):
        return False
    # Git revisions and numeric hashes are opaque references, even if a SHA
    # happens to begin with digits. Version updates need dotted version syntax.
    if not re.match(r"^v?\d+\.\d+", str(old), re.IGNORECASE):
        return False
    if not re.match(r"^v?\d+\.\d+", str(new), re.IGNORECASE):
        return False
    return old_match.group(1) != new_match.group(1)


def _is_major(row: dict[str, Any]) -> bool:
    if isinstance(row.get("major"), bool):
        return row["major"]
    if row.get("aggregate") and isinstance(row.get("members"), list):
        return any(
            member.get("source_status") in {"drifted", "skewed"}
            and _is_major_version(member.get("old"), member.get("new"))
            for member in row["members"]
            if isinstance(member, dict)
        )
    return _is_major_version(row.get("old"), row.get("new"))


def _member_names(row: dict[str, Any]) -> set[str]:
    members = row.get("members")
    if not isinstance(members, list):
        return set()
    return {
        member["name"].casefold()
        for member in members
        if isinstance(member, dict) and isinstance(member.get("name"), str)
    }


def _candidate_group(row: dict[str, Any]) -> tuple[str, str, str] | None:
    if row.get("candidate_kind") not in {"in-range", "bump"}:
        return None
    return (
        str(row.get("name", "")),
        str(row.get("environment", "")),
        str(row.get("location", "")),
    )


def _version_key(value: Any) -> tuple[int, ...]:
    match = re.match(r"^v?(\d+(?:\.\d+)+)", str(value), re.IGNORECASE)
    if not match:
        return ()
    return tuple(int(part) for part in match.group(1).split("."))


def _choose_candidate_rows(rows: list[dict[str, Any]]) -> None:
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("status") != "selected":
            continue
        group = _candidate_group(row)
        if group is not None:
            groups.setdefault(group, []).append(row)
    for candidates in groups.values():
        winner = max(
            candidates,
            key=lambda row: (
                _version_key(row.get("new")),
                row.get("candidate_kind") == "bump",
            ),
        )
        for row in candidates:
            if row is not winner:
                row.update(
                    status="skipped",
                    reason=f"superseded by {winner.get('candidate_kind')} candidate for the same tool and environment",
                )


def plan(
    root: Path,
    rows: list[dict[str, Any]],
    only: list[str],
    exclude: list[str],
    include_majors: bool,
    include_held: bool,
) -> list[dict[str, Any]]:
    """Return rows with stable selection statuses and reasons."""
    config = read_config(root)
    held_patterns = _hold_patterns(config)
    only_names = {name.casefold() for name in only}
    exclude_names = {name.casefold() for name in exclude}
    planned = []
    for original in rows:
        row = dict(original)
        name = str(row.get("name", ""))
        normalized = name.casefold()
        explicit = normalized in only_names
        members = _member_names(row)
        matched_exclusions = members.intersection(exclude_names)
        matched_only_members = members.intersection(only_names)
        # Keep the adapter's source status authoritative. Adapters may expose a
        # normalized `status` for table display while retaining an upstream
        # error/unknown result in `source_status`; policy filters must never
        # turn an incomplete inventory result into a skip or selection.
        source_status = str(row.get("source_status", row.get("status", "outdated")))
        if source_status in {"drifted", "skewed"}:
            source_status = "outdated"
        elif source_status == "unavailable":
            source_status = "unknown"
        if source_status in {"error", "failed", "unknown"}:
            row["status"] = source_status
            row.setdefault(
                "reason", "source did not produce a complete inventory result"
            )
        elif source_status == "current":
            row["status"] = source_status
            row.setdefault("reason", "dependency is current")
        elif source_status in {"observed", "approved", "held"}:
            row["status"] = source_status
            row.setdefault("reason", "read-only Renovate dashboard observation")
        elif normalized in exclude_names:
            row.update(status="skipped", reason="excluded by --exclude")
        elif matched_exclusions:
            names = ", ".join(sorted(matched_exclusions))
            row.update(
                status="skipped",
                reason=f"indivisible aggregate excluded by member: {names}",
            )
        elif only_names and not explicit:
            if matched_only_members:
                row.update(
                    status="skipped",
                    reason=f"indivisible aggregate; use --only {name} to select the whole group",
                )
            else:
                row.update(status="skipped", reason="not named by --only")
        elif not row.get("old") or not row.get("new"):
            row.update(
                status="error", reason="discovery row is missing an old or new version"
            )
        elif not include_majors and _is_major(row):
            row.update(
                status="skipped", reason="major updates require --include-majors"
            )
        else:
            held = _matches_hold(row, held_patterns)
            if held and not include_held and not explicit:
                row.update(status="skipped", reason=f"held by Renovate policy: {held}")
            else:
                row.update(status="selected", reason="selected by dependency policy")
        planned.append(row)
    _choose_candidate_rows(planned)
    return planned


def print_plan(rows: list[dict[str, Any]]) -> None:
    """Print the discovery and policy decision table."""
    columns = ("name", "old", "new", "source", "status", "location")
    max_widths = {
        "name": 36,
        "old": 28,
        "new": 28,
        "source": 16,
        "status": 14,
        "location": 42,
    }
    values = [
        [
            str(row.get(column, "")).replace("\n", " ")[: max_widths[column]]
            for column in columns
        ]
        for row in rows
    ]
    widths = (
        [
            max(len(column), *(len(row[index]) for row in values))
            for index, column in enumerate(columns)
        ]
        if values
        else [len(column) for column in columns]
    )
    print(
        "  ".join(column.ljust(widths[index]) for index, column in enumerate(columns))
    )
    print("  ".join("-" * width for width in widths))
    for row, values_row in zip(rows, values, strict=True):
        print(
            "  ".join(
                value.ljust(widths[index]) for index, value in enumerate(values_row)
            )
        )
        reason = row.get("reason")
        if reason and row.get("status") != "selected":
            print(f"  reason: {str(reason).replace(chr(10), ' ')[:160]}")
    if not rows:
        print("No dependency updates discovered.")


def _public_row(row: dict[str, Any]) -> dict[str, Any]:
    keys = ("name", "source", "old", "new", "location", "url", "status", "reason")
    return {key: row.get(key) for key in keys if key in row}


def write_summary(
    path: Path,
    rows: list[dict[str, Any]],
    started: str,
    *,
    run_error: str | None = None,
) -> dict[str, Any]:
    """Write the machine-readable run summary and return its public contents."""
    finished_ns = time.time_ns()
    incomplete = [
        row for row in rows if row.get("status") in {"error", "failed", "unknown"}
    ]
    if run_error:
        incomplete.append(
            {
                "name": "deps:bulk",
                "source": "coordinator",
                "status": "error",
                "reason": run_error,
            }
        )
    error_codes = {
        "error": "ERR_INVALID_INPUT",
        "failed": "ERR_SUBPROCESS_FAILED",
        "unknown": "ERR_UNKNOWN",
    }
    summary = {
        "timestamp": _format_timestamp(finished_ns),
        "timestamp_unix_ns": finished_ns,
        "started_at": started,
        "finished_at": _format_timestamp(finished_ns),
        "complete": not incomplete,
        "run_error": run_error,
        "items": [_public_row(row) for row in rows],
        "errors": [
            {
                "code": error_codes[row["status"]],
                "message": str(row.get("reason") or row.get("name") or row["status"]),
                "detail": {"name": row.get("name"), "source": row.get("source")},
            }
            for row in incomplete
        ],
        "returns": [
            {
                "code": "RET_PARTIAL" if incomplete else "RET_OK",
                "message": "Dependency inventory is incomplete"
                if incomplete
                else "Dependency inventory is complete",
                "detail": {"items": len(rows)},
            }
        ],
    }
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    temporary.replace(target)
    return summary
