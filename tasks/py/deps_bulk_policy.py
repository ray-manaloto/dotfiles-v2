"""Dependency selection policy and JSON5 Renovate configuration reader."""

# ruff: noqa: T201 -- this module prints the user-facing dry-run table.

from __future__ import annotations

import fnmatch
import json
import re
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

_APT_ARCH_VERSION = re.compile(r"(?:^|[,;]\s*)(amd64|arm64)=([^,;\s]+)", re.IGNORECASE)
_TASKS_PY = Path(__file__).resolve().parent
if str(_TASKS_PY) not in sys.path:
    sys.path.insert(0, str(_TASKS_PY))
import deps_bulk_cancel as cancellation  # noqa: E402

_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
_URL_IN_TEXT = re.compile(r"https?://[^\s<>\"'\x00-\x1f]+", re.IGNORECASE)
_ABSOLUTE_PATH = re.compile(
    r"(?<![\w])(?:~(?:[/\\][^\s,;:'\"<>]*)?|\$HOME(?:[/\\][^\s,;:'\"<>]*)?|"
    r"/(?:[^\s,;:'\"<>]+)|[A-Za-z]:\\[^\s,;:'\"<>]+)"
)
_SECRET_VALUE = re.compile(
    r"(?i)\b(?:authorization|token|password|passwd|secret|api[_-]?key)\b\s*[:=]\s*[^\s,;]+|"
    r"\bBearer\s+[A-Za-z0-9._~+/=-]+|\b(?:gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{12,}|sk-[A-Za-z0-9_-]{12,})"
)
_SAFE_RELEASE_HOSTS = frozenset(
    {
        "github.com",
        "www.github.com",
        "pypi.org",
        "www.npmjs.com",
        "npmjs.com",
        "packages.ubuntu.com",
        "crates.io",
        "hub.docker.com",
        "gitlab.com",
        "go.dev",
        "rubygems.org",
        "www.nuget.org",
        "nuget.org",
    }
)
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
    executable = Path(renovate).resolve()
    if Path(renovate).parent.name == "shims" or executable.name == "mise":
        hint = "Renovate resolves to a shim. Run mise install, then check mise which renovate."
        try:
            lookup = cancellation.run(
                ["mise", "which", "renovate"],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise RuntimeError(hint) from error
        candidate = Path(lookup.stdout.strip())
        executable = candidate.resolve()
        if (
            not candidate.is_absolute()
            or candidate.parent.name == "shims"
            or executable.name == "mise"
            or not executable.is_file()
        ):
            raise RuntimeError(hint)
    result = cancellation.run(
        [node, "-e", _NODE_JSON5, str(executable)],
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


def _approval_rules(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Return only rules that actually require dashboard approval.

    Descriptions and group-separation rules are explanatory text, not policy.
    Keep all Renovate match dimensions together so a rule's manager, datasource,
    package, dependency, and update-type scope is not flattened away.
    """
    return [
        rule
        for rule in config.get("packageRules", [])
        if isinstance(rule, dict) and rule.get("dependencyDashboardApproval") is True
    ]


def _row_names(row: dict[str, Any], *, include_members: bool = True) -> set[str]:
    """Return dependency names and common source aliases for policy matching."""
    names: set[str] = set()
    for key in (
        "name",
        "package",
        "package_name",
        "packageName",
        "dep_name",
        "depName",
    ):
        value = row.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        name = value.strip().casefold()
        names.add(name)
        # Discovery adapters commonly prefix names with a manager or datasource
        # (``apt:ubuntu``), or suffix a package with its pinned version
        # (``ubuntu:26.10``). Expose the package side of either form.
        if ":" in name:
            prefix, suffix = name.split(":", 1)
            names.add(prefix if re.match(r"\d", suffix) else suffix)
    if include_members:
        members = row.get("members")
        if isinstance(members, list):
            for member in members:
                if isinstance(member, dict):
                    names.update(_row_names(member))
    return names


def _row_identity(row: dict[str, Any]) -> tuple[str, ...]:
    return tuple(
        str(row.get(key, "")).casefold()
        for key in ("source", "name", "environment", "location")
    )


def _row_aliases(row: dict[str, Any]) -> set[str]:
    """Return explicit names and conventional manager/package aliases."""
    aliases = _row_names(row, include_members=False)
    package = row.get("package_name") or row.get("package") or row.get("packageName")
    if isinstance(package, str) and package.strip():
        package = package.strip().casefold()
        aliases.add(package)
        if "/" in package:
            aliases.add(package.rsplit("/", 1)[-1])
    for key in ("name", "dep_name", "depName"):
        value = row.get(key)
        if not isinstance(value, str):
            continue
        normalized = value.strip().casefold()
        # `github:owner/repo` has an unambiguous conventional shorthand when
        # that shorthand identifies only one dependency in this inventory.
        if normalized.startswith("github:") and "/" in normalized:
            aliases.add(normalized.split(":", 1)[1].rsplit("/", 1)[-1])
    return aliases


def _uv_policy_name(value: str) -> str:
    target = value.strip()
    if ":" in target:
        prefix, suffix = target.split(":", 1)
        if prefix.casefold() in {"uv-lock", "uv-package"}:
            target = suffix
    return re.sub(r"[-_.]+", "-", target).casefold()


def _policy_aliases(row: dict[str, Any]) -> set[str]:
    aliases = _row_aliases(row)
    if row.get("source") in {"uv-package", "uv-lock"}:
        return {_uv_policy_name(alias) for alias in aliases}
    return aliases


def _pattern_matches(name: str, pattern: str) -> bool:
    """Match Renovate exact, glob, and slash-delimited regex pattern forms."""
    if pattern.startswith("/") and pattern.endswith("/") and len(pattern) > 2:
        try:
            return re.search(pattern[1:-1], name, re.IGNORECASE) is not None
        except re.error:
            return False
    return fnmatch.fnmatchcase(name.casefold(), pattern.casefold())


def _source_managers(row: dict[str, Any]) -> set[str]:
    manager = row.get("manager")
    if isinstance(manager, str) and manager:
        return {manager.casefold()}
    source = str(row.get("source", "")).casefold()
    if source in {"mise", "mise-tool"}:
        return {"mise"}
    if source == "uv-package":
        return {"pep621", "uv"}
    if source == "uv-lock":
        return {"pep621", "uv", "pip_requirements"}
    return set()


def _matches_rule_dimension(
    rule: dict[str, Any], key: str, candidates: set[str]
) -> bool:
    patterns = rule.get(key)
    if patterns is None:
        return True
    if not isinstance(patterns, list) or not all(
        isinstance(pattern, str) for pattern in patterns
    ):
        return False
    return any(
        _pattern_matches(candidate.casefold(), pattern)
        for candidate in candidates
        for pattern in patterns
    )


def _approval_rule_matches(rule: dict[str, Any], row: dict[str, Any]) -> bool:
    aliases = _row_aliases(row)
    dep_names = {
        str(row[key]).casefold()
        for key in ("name", "dep_name", "depName")
        if isinstance(row.get(key), str)
    } | aliases
    package_names = {
        str(row[key]).casefold()
        for key in ("package", "package_name", "packageName")
        if isinstance(row.get(key), str)
    } | aliases
    datasources = {
        str(row[key]).casefold()
        for key in ("datasource", "data_source")
        if isinstance(row.get(key), str)
    }
    update_types = {value for value in (_update_type(row),) if value}
    dimensions = (
        ("matchManagers", _source_managers(row)),
        ("matchDatasources", datasources),
        ("matchDepNames", dep_names),
        ("matchPackageNames", package_names),
        ("matchUpdateTypes", update_types),
    )
    return all(
        _matches_rule_dimension(rule, key, candidates) for key, candidates in dimensions
    )


def _unique_only_aliases(rows: list[dict[str, Any]]) -> dict[str, set[tuple[str, ...]]]:
    identities: dict[str, set[tuple[str, ...]]] = {}
    for row in rows:
        identity = _row_identity(row)
        for alias in _policy_aliases(row):
            identities.setdefault(alias, set()).add(identity)
    return identities


def _apt_arch_versions(value: Any) -> dict[str, str]:
    return {
        architecture.casefold(): version
        for architecture, version in _APT_ARCH_VERSION.findall(str(value))
    }


def _version_major(value: str, *, apt_version: bool = False) -> int | None:
    """Extract upstream major; Debian epoch changes are not major updates."""
    text = value.strip()
    epoch_match = re.match(r"^(\d+):(.*)$", text)
    if epoch_match:
        text = epoch_match.group(2)
    match = re.match(r"^v?(\d+)(?:\.(\d+))?", text, re.IGNORECASE)
    if not match:
        return None
    # A lone leading integer is a valid APT version, but otherwise could be a
    # numeric Git reference. Generic versions need a dotted form for confidence.
    if not apt_version and not match.group(2):
        return None
    return int(match.group(1))


def _is_major_version(old: Any, new: Any) -> bool:
    old_text, new_text = str(old), str(new)
    old_arches, new_arches = _apt_arch_versions(old_text), _apt_arch_versions(new_text)
    if old_arches or new_arches:
        return any(
            _major_pair(old_arches[architecture], new_arches[architecture], apt=True)
            for architecture in old_arches.keys() & new_arches.keys()
        )
    old_major = _version_major(old_text)
    new_major = _version_major(new_text)
    return old_major is not None and new_major is not None and old_major != new_major


def _major_pair(old: Any, new: Any, *, apt: bool = False) -> bool:
    old_major = _version_major(str(old), apt_version=apt)
    new_major = _version_major(str(new), apt_version=apt)
    return old_major is not None and new_major is not None and old_major != new_major


def _version_set(value: Any) -> set[str]:
    return {part.strip() for part in str(value or "").split(",") if part.strip()}


def _update_type(row: dict[str, Any]) -> str | None:
    update_type = row.get("update_type") or row.get("updateType")
    if isinstance(update_type, str) and update_type:
        return update_type.casefold()
    if _is_major(row):
        return "major"
    old, new = (
        _version_major(str(row.get("old") or "")),
        _version_major(str(row.get("new") or "")),
    )
    if old is not None and new is not None and old != new:
        return "major"
    old_match = re.match(r"^\d+(?:\.(\d+))?(?:\.(\d+))?", str(row.get("old") or ""))
    new_match = re.match(r"^\d+(?:\.(\d+))?(?:\.(\d+))?", str(row.get("new") or ""))
    if not old_match or not new_match:
        return None
    old_minor, old_patch = (int(x or 0) for x in old_match.groups())
    new_minor, new_patch = (int(x or 0) for x in new_match.groups())
    if old_minor != new_minor:
        return "minor"
    if old_patch != new_patch:
        return "patch"
    return None


def _is_major(row: dict[str, Any]) -> bool:
    if row.get("aggregate") and isinstance(row.get("members"), list):
        members = [member for member in row["members"] if isinstance(member, dict)]
        if members:
            return any(
                _is_major(member)
                for member in members
                if member.get("source_status", member.get("status"))
                in {None, "outdated", "drifted", "skewed"}
            )
    source = row.get("source")
    if source == "uv-lock":
        # The display columns flatten records from distinct PEP 508 markers and
        # package sources. Compare like with like; if the adapters cannot prove
        # that the relevant records align, require explicit opt-in.
        old_records = row.get("version_records_old")
        new_records = row.get("version_records_new")
        if isinstance(old_records, list) and isinstance(new_records, list):

            def identity(record: Any) -> tuple[str, str, str] | None:
                if not isinstance(record, dict):
                    return None
                marker = record.get("marker")
                source_id = record.get("source_id")
                requires_python = record.get("requires_python")
                if not all(
                    value is None or isinstance(value, str)
                    for value in (marker, source_id, requires_python)
                ):
                    return None
                if not isinstance(source_id, str) or not source_id:
                    return None
                return (marker or "", source_id or "", requires_python or "")

            old_by_identity = {identity(item): item for item in old_records}
            new_by_identity = {identity(item): item for item in new_records}
            if (
                old_records
                and new_records
                and len(old_by_identity) == len(old_records)
                and len(new_by_identity) == len(new_records)
                and None not in old_by_identity
                and None not in new_by_identity
                and old_by_identity.keys() == new_by_identity.keys()
            ):
                for key in old_by_identity:
                    old_version = old_by_identity[key].get("version")
                    new_version = new_by_identity[key].get("version")
                    if not isinstance(old_version, str) or not isinstance(
                        new_version, str
                    ):
                        return True
                    if old_version == new_version:
                        continue
                    old_major = _version_major(old_version)
                    new_major = _version_major(new_version)
                    if old_major is None or new_major is None:
                        return True
                    if old_major != new_major:
                        return True
                return False
            # A missing, duplicate, or unmatched identity means the update set
            # changed in a way this selector cannot safely classify.
            return True
        # Legacy rows without marker/source records cannot establish that all
        # variants retained their majors.
        return True
    if source == "mise-tool":
        if isinstance(row.get("major"), bool):
            return row["major"]
        semantics = str(row.get("version_semantics") or "").casefold()
        old, new = str(row.get("old") or ""), str(row.get("new") or "")
        if old == new:
            return False
        if semantics in {"calendar", "date", "calendar-date"}:
            return False
        old_major, new_major = _version_major(old), _version_major(new)
        if old_major is None or new_major is None:
            return True
        return old_major != new_major
    if isinstance(row.get("major"), bool) and row["major"]:
        return True
    # An adapter's `major: false` is not authoritative when it describes only
    # the first member of a multi-target row.
    return _is_major_version(row.get("old"), row.get("new"))


def _member_names(row: dict[str, Any]) -> set[str]:
    members = row.get("members")
    if not isinstance(members, list):
        return set()
    names: set[str] = set()
    for member in members:
        if isinstance(member, dict):
            names.update(_row_names(member))
    return names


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
                row.get("candidate_kind") == "in-range",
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
    approval_rules = _approval_rules(config)
    only_names = {name.casefold() for name in only}
    exclude_names = {name.casefold() for name in exclude}
    uv_only_names = {_uv_policy_name(name) for name in only}
    uv_exclude_names = {_uv_policy_name(name) for name in exclude}
    aliases = _unique_only_aliases(rows)
    planned = []
    for original in rows:
        row = dict(original)
        name = str(row.get("name", ""))
        is_uv = row.get("source") in {"uv-package", "uv-lock"}
        normalized = _uv_policy_name(name) if is_uv else name.casefold()
        selection_only_names = uv_only_names if is_uv else only_names
        selection_exclude_names = uv_exclude_names if is_uv else exclude_names
        row_aliases = _policy_aliases(row)
        explicit_aliases = {
            alias for alias in row_aliases if len(aliases.get(alias, set())) == 1
        }
        explicit = normalized in selection_only_names or bool(
            explicit_aliases.intersection(selection_only_names)
        )
        members = _member_names(row)
        if is_uv:
            members = {_uv_policy_name(member) for member in members}
        matched_exclusions = members.intersection(selection_exclude_names)
        matched_only_members = members.intersection(selection_only_names)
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
        elif normalized in selection_exclude_names or row_aliases.intersection(
            selection_exclude_names
        ):
            row.update(status="skipped", reason="excluded by --exclude")
        elif matched_exclusions:
            names = ", ".join(sorted(matched_exclusions))
            row.update(
                status="skipped",
                reason=f"indivisible aggregate excluded by member: {names}",
            )
        elif selection_only_names and not explicit:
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
            held_rule = next(
                (rule for rule in approval_rules if _approval_rule_matches(rule, row)),
                None,
            )
            if held_rule is not None and not include_held and not explicit:
                held_names = (
                    ", ".join(
                        sorted(
                            pattern
                            for key in ("matchDepNames", "matchPackageNames")
                            for pattern in held_rule.get(key, [])
                            if isinstance(pattern, str)
                        )
                    )
                    or "matching Renovate rule"
                )
                row.update(
                    status="skipped", reason=f"held by Renovate approval: {held_names}"
                )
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

    def clipped(value: Any, width: int) -> str:
        text = _clean_public_text(value, limit=width + 1)
        if len(text) <= width:
            return text
        return text[: max(0, width - 1)] + "…"

    values = [
        [clipped(row.get(column, ""), max_widths[column]) for column in columns]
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
        members = row.get("members")
        if isinstance(members, list):
            locations_by_name: dict[str, set[str]] = {}
            for member in members:
                if not isinstance(member, dict):
                    continue
                member_name = str(member.get("name", "")).casefold()
                location = member.get("location")
                if member_name and isinstance(location, str) and location:
                    locations_by_name.setdefault(member_name, set()).add(location)
            for member in members:
                if not isinstance(member, dict):
                    continue
                member_name = _clean_public_text(member.get("name", ""), limit=200)
                old = _clean_public_text(member.get("old", ""), limit=400)
                new = _clean_public_text(member.get("new", ""), limit=400)
                locations = locations_by_name.get(member_name.casefold(), set())
                location = member.get("location")
                suffix = (
                    f"  [{_clean_public_text(location, limit=200)}]"
                    if len(locations) > 1 and isinstance(location, str) and location
                    else ""
                )
                print(f"    member: {member_name}  {old} → {new}{suffix}")
        reason = row.get("reason")
        if reason and row.get("status") != "selected":
            print(f"  reason: {clipped(safe_reason(reason), 160)}")
    if not rows:
        print("No dependency updates discovered.")


def _clean_public_text(value: Any, *, limit: int = 500) -> str:
    """Remove control sequences, credentials, URLs and host-local paths."""
    if not isinstance(value, str):
        return ""
    # Authorization material can appear as HTTP text, escaped byte-string
    # output, or structured header tuples. Do not try to parse credentials:
    # discard the entire value whenever the header name survives ANSI removal.
    if "authorization" in _ANSI_ESCAPE.sub("", value).casefold():
        return "[diagnostic omitted]"
    # Redact URLs before removing terminal escapes so an escape sequence
    # cannot concatenate a URL with a following credential-like diagnostic.
    text = _URL_IN_TEXT.sub("[link omitted]", value)
    text = _ANSI_ESCAPE.sub("", text)
    text = "".join(
        char if char in "\t " or char.isprintable() else " " for char in text
    )
    text = _SECRET_VALUE.sub("[secret omitted]", text)
    text = _ABSOLUTE_PATH.sub("[path omitted]", text)
    text = " ".join(text.split())
    return text[:limit]


def safe_reason(value: Any) -> str | None:
    """Return a bounded, display-safe reason with credential-like details removed."""
    text = _clean_public_text(value)
    return text or None


def safe_url(value: Any) -> str | None:
    """Allow known public release hosts; discard credentials and query data."""
    if not isinstance(value, str) or any(
        ord(char) < 32 or char.isspace() for char in value
    ):
        return None
    try:
        parsed = urlsplit(value)
        hostname = (parsed.hostname or "").casefold().rstrip(".")
        if (
            parsed.scheme.casefold() != "https"
            or hostname not in _SAFE_RELEASE_HOSTS
            or parsed.username is not None
            or parsed.password is not None
            or not parsed.path.startswith("/")
        ):
            return None
        port = parsed.port
    except ValueError:
        return None
    netloc = hostname + (f":{port}" if port and port != 443 else "")
    safe_path = parsed.path
    if (
        len(safe_path) > 500
        or _SECRET_VALUE.search(safe_path)
        or not all(char.isprintable() for char in safe_path)
    ):
        return None
    return urlunsplit(("https", netloc, safe_path, "", ""))


_PUBLIC_ROW_FIELDS = (
    "name",
    "source",
    "old",
    "new",
    "location",
    "url",
    "status",
    "reason",
    "source_status",
    "major",
    "candidate_kind",
    "environment",
    "manager",
    "datasource",
    "package_name",
    "update_type",
    "config_request",
    "resolved_version",
    "bump_request",
    "snapshot_current",
    "snapshot_target",
    "verification",
    "version_semantics",
    "version_records_old",
    "version_records_new",
    "required_group",
    "required_by",
    "pin_sites",
    "error_code",
)

_ERROR_CODES = frozenset(
    {
        "ERR_SUBPROCESS_FAILED",
        "ERR_IO_FAILURE",
        "ERR_PRECONDITION_FAILED",
        "ERR_INVALID_INPUT",
    }
)


def _public_version_records(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    records = []
    for record in value:
        if not isinstance(record, dict) or not isinstance(record.get("version"), str):
            continue
        records.append(
            {
                key: _clean_public_text(record[key], limit=500)
                if isinstance(record.get(key), str)
                else None
                for key in ("version", "source_id", "requires_python", "marker")
                if key in record
            }
        )
    return records


def _public_string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    cleaned = [
        cleaned
        for item in value
        if isinstance(item, str)
        if (cleaned := _clean_public_text(item, limit=200))
    ]
    return list(dict.fromkeys(cleaned))


def _validate_summary(summary: dict[str, Any]) -> None:
    """Validate public output with generated models and preserve schema nullability."""
    generated_lib = Path(__file__).resolve().parents[2] / "unix/home/.config/mise/lib"
    if str(generated_lib) not in sys.path:
        sys.path.insert(0, str(generated_lib))
    from dotfiles_py.generated.deps_bulk_schema import DepsBulkSummary

    DepsBulkSummary.model_validate(summary)
    non_nullable_arrays = (
        "members",
        "version_records_old",
        "version_records_new",
        "required_by",
        "pin_sites",
    )
    non_nullable_item_fields = ("candidate_kind", "required_group", "error_code")
    for index, item in enumerate(summary["items"]):
        for field in non_nullable_arrays:
            if field in item and item[field] is None:
                raise ValueError(f"items[{index}].{field} cannot be null")
        for field in non_nullable_item_fields:
            if field in item and item[field] is None:
                raise ValueError(f"items[{index}].{field} cannot be null")
        if item.get("members"):
            for member_index, member in enumerate(item["members"]):
                for field in non_nullable_arrays[1:4]:
                    if field in member and member[field] is None:
                        raise ValueError(
                            f"items[{index}].members[{member_index}].{field} cannot be null"
                        )
                for field in ("required_group", "error_code"):
                    if field in member and member[field] is None:
                        raise ValueError(
                            f"items[{index}].members[{member_index}].{field} cannot be null"
                        )
    if "execution" in summary and summary["execution"] is None:
        raise ValueError("execution cannot be null")


def _public_pin_sites(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    sites = []
    for site in value:
        if not isinstance(site, dict):
            continue
        path = site.get("path")
        datasource = site.get("datasource")
        old_pin = site.get("old_pin")
        target_pin = site.get("target_pin")
        if not all(
            isinstance(item, str) and item
            for item in (path, datasource, old_pin, target_pin)
        ):
            continue
        sites.append(
            {
                "path": _clean_public_text(path, limit=500),
                "datasource": _clean_public_text(datasource, limit=100),
                "old_pin": _clean_public_text(old_pin, limit=500),
                "target_pin": _clean_public_text(target_pin, limit=500),
            }
        )
    return sites


def _public_member(
    member: dict[str, Any], *, include_pin_sites: bool = False
) -> dict[str, Any]:
    public: dict[str, Any] = {}
    for key in _PUBLIC_ROW_FIELDS:
        if key not in member:
            continue
        if key == "pin_sites" and not include_pin_sites:
            continue
        value = member[key]
        if key == "url":
            public[key] = safe_url(value)
        elif key == "reason":
            public[key] = safe_reason(value)
        elif key == "pin_sites":
            public[key] = _public_pin_sites(value)
        elif key == "error_code":
            if value in _ERROR_CODES:
                public[key] = value
        elif key in {"version_records_old", "version_records_new"}:
            public[key] = _public_version_records(value)
        elif key == "required_by":
            public[key] = _public_string_list(value)
        elif isinstance(value, str):
            public[key] = _clean_public_text(value)
        elif value is None or isinstance(value, bool):
            public[key] = value
    return public


def public_row(row: dict[str, Any]) -> dict[str, Any]:
    """Project arbitrary adapter data into the safe, schema-owned public shape."""
    public = _public_member(row, include_pin_sites=True)
    members = row.get("members")
    if isinstance(members, list):
        public["members"] = [
            _public_member(member) for member in members if isinstance(member, dict)
        ]
    return public


def write_summary(
    path: Path,
    rows: list[dict[str, Any]],
    started: str,
    *,
    run_error: str | None = None,
    run_error_code: str | None = None,
    execution: dict[str, Any] | None = None,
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
                "reason": safe_reason(run_error),
                "error_code": run_error_code,
            }
        )
    error_codes = {
        "error": "ERR_SUBPROCESS_FAILED",
        "failed": "ERR_SUBPROCESS_FAILED",
        "unknown": "ERR_PRECONDITION_FAILED",
    }
    summary = {
        "timestamp": _format_timestamp(finished_ns),
        "timestamp_unix_ns": finished_ns,
        "started_at": started,
        "finished_at": _format_timestamp(finished_ns),
        "complete": not incomplete,
        "run_error": safe_reason(run_error),
        "items": [public_row(row) for row in rows],
        "errors": [
            {
                "code": row.get("error_code")
                if row.get("error_code") in _ERROR_CODES
                else error_codes[row["status"]],
                "message": safe_reason(
                    row.get("reason") or row.get("name") or row["status"]
                )
                or "Dependency source reported an incomplete result",
                "detail": {
                    "name": _clean_public_text(row.get("name", "")),
                    "source": _clean_public_text(row.get("source", "")),
                },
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
    if execution is not None:
        allowed = {
            "phase",
            "base",
            "head",
            "branch",
            "index_tree",
            "gate",
            "ship",
        }
        summary["execution"] = {
            key: _clean_public_text(execution[key], limit=160)
            if isinstance(execution.get(key), str)
            else None
            for key in allowed
        }
    _validate_summary(summary)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    temporary.replace(target)
    return summary
