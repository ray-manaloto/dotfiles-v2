"""Dependency discovery adapters for sources with existing repository tooling."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

_TASKS_PY = Path(__file__).resolve().parent
if str(_TASKS_PY) not in sys.path:
    sys.path.insert(0, str(_TASKS_PY))
import deps_bulk_cancel as cancellation  # noqa: E402

_LIB = (
    Path(__file__).resolve().parents[1]
    / ".."
    / "unix"
    / "home"
    / ".config"
    / "mise"
    / "lib"
)
_GENERATED_LIB = _LIB.resolve()
if str(_GENERATED_LIB) not in sys.path:
    sys.path.insert(0, str(_GENERATED_LIB))
from dotfiles_py.generated.deps_apt_pin_schema import AptPinResponse  # noqa: E402

_COMMAND_TIMEOUT_SECONDS = 180
_UBUNTU_HOST_KEYRING = Path("/usr/share/keyrings/ubuntu-archive-keyring.gpg")
_RESOLVER_TRANSPORT_FAILURE = re.compile(
    r"(?ix)\b(?:"
    r"temporary\s+failure\s+resolving\s+['\"]?(?:[\w-]+\.)+[a-z]{2,}['\"]?(?=$|[\s:;,.)\]])"
    r"|temporary\s+failure\s+in\s+name\s+resolution"
    r"|(?:could\s+not|failed\s+to)\s+resolve\s+(?:host|hostname|name)(?=$|[\s:.,;)\]])"
    r"|name\s+or\s+service\s+not\s+known"
    r"|dns\s+(?:lookup|resolution)\s+(?:failed|error)"
    r"|network\s+is\s+unreachable"
    r"|no\s+route\s+to\s+host"
    r"|(?:connect|connection)\s+(?:refused|reset|aborted|failed|timed?\s*out|timeout)"
    r"|(?:tls|ssl)\s+(?:handshake|connection)\s+(?:failed|error|timed?\s*out|timeout)"
    r"|certificate\s+verify\s+failed"
    r"|invalid\s+peer\s+certificate:\s*unknownissuer"
    r"|unable\s+to\s+get\s+local\s+issuer\s+certificate"
    r"|dns\s+error:\s*failed\s+to\s+lookup\s+address\s+information"
    r"|client\s+error\s*\(connect\)"
    r"|proxy\s+(?:error|connect\s+failed|connection\s+failed|unreachable|timed?\s*out)"
    r"|request\s+timed?\s*out"
    r"|network\s+(?:timed?\s*out|timeout)(?=$|[\s:.,;])"
    r"|failed\s+to\s+download\s+distribution\s+due\s+to\s+network\s+timeout"
    r"|timed?\s*out\s+(?:while|after)\s+(?:connecting|waiting|reading)"
    r"|too\s+many\s+requests"
    r"|rate\s+limit\s+exceeded"
    r")"
)
_TRANSIENT_HTTP_STATUS = re.compile(
    r"(?im)(?:^\s*|[:(]\s*)HTTP(?:/\d(?:\.\d)?)?\s+"
    r"(?:408|425|429|5\d\d)\b|"
    r"\bstatus(?:\s+code)?\s*[:=]\s*(?:408|425|429|5\d\d)\b|"
    r"\bHTTP\s+status\s+(?:client|server)\s+error\s*\(\s*"
    r"(?:408|425|429|5\d\d)\b"
)
_RESOLVER_FILESYSTEM_FAILURE = re.compile(
    r"(?ix)(?:"
    r"(?:no\s+space\s+left\s+on\s+device|disk\s+is\s+full)"
    r"|(?:permission\s+denied|read-only\s+file\s+system)"
    r"|(?:input/output\s+error|i/o\s+error|os\s+error\s+(?:5|13|28)|"
    r"errno\s+(?:5|13|28)|(?:error|errno|code)\s*[:=]\s*E(?:IO|ACCESS|NOSPC)\b)"
    r"|(?:failed\s+to\s+(?:create|write|initialize|init)\s+(?:cache|directory|file))"
    r")"
)


class ResolverInfrastructureError(RuntimeError):
    """A uv command could not run because its execution or transport failed."""


class ResolverFilesystemError(OSError):
    """A resolver could not continue because of a local filesystem failure."""


class _TypedSourceError(str):
    """A source adapter error that keeps its public operational category."""

    error_code: str

    def __new__(cls, message: str, error_code: str):
        instance = super().__new__(cls, message)
        instance.error_code = error_code
        return instance


def _exception_error_code(exc: BaseException) -> str:
    if isinstance(exc, subprocess.SubprocessError):
        return "ERR_SUBPROCESS_FAILED"
    if isinstance(exc, OSError):
        return "ERR_IO_FAILURE"
    if isinstance(exc, ResolverInfrastructureError):
        return "ERR_SUBPROCESS_FAILED"
    return "ERR_PRECONDITION_FAILED"


def _audit_error_code(error: Any) -> str:
    code = getattr(error, "code", None)
    code = getattr(code, "value", code)
    return {
        "ERR_COMMAND_FAILED": "ERR_SUBPROCESS_FAILED",
        "ERR_NETWORK_FAILED": "ERR_SUBPROCESS_FAILED",
        "ERR_IO_FAILURE": "ERR_IO_FAILURE",
        "ERR_INVALID_INPUT": "ERR_PRECONDITION_FAILED",
        "ERR_CONFIG_PARSE": "ERR_PRECONDITION_FAILED",
        "ERR_UNKNOWN": "ERR_PRECONDITION_FAILED",
    }.get(code, "ERR_PRECONDITION_FAILED")


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["MISE_AUTO_INSTALL"] = "0"
    return env


def _uv_items(
    repo: Path,
    *,
    only: list[str] | None = None,
    exclude: list[str] | None = None,
) -> list[dict[str, Any]]:
    if str(_LIB.resolve()) not in sys.path:
        sys.path.insert(0, str(_LIB.resolve()))

    from deps_audit.auditor import audit_dependencies
    from dotfiles_py.generated.deps_audit_schema import DepsAuditSourceKind

    pyproject = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    dependencies = _direct_uv_names(pyproject)
    selected_names: set[str] | None = None
    if only or exclude:
        selected_names = dependencies
        if only:
            requested = {_normalize_name(_uv_selection_name(name)) for name in only}
            selected_names = selected_names & requested
        selected_names -= {
            _normalize_name(_uv_selection_name(name)) for name in exclude or []
        }
    response = audit_dependencies(
        repo,
        offline=False,
        sources={DepsAuditSourceKind.UV_PACKAGE},
        uv_package_names=selected_names,
    )
    requirements: dict[str, tuple[str | None, str]] = {}
    for dependency in pyproject.get("project", {}).get("dependencies", []):
        match = _REQUIREMENT.match(dependency)
        if match:
            requirements.setdefault(
                _normalize_name(match.group("name")),
                (None, match.group("extras") or ""),
            )
    for group, dependencies in pyproject.get("dependency-groups", {}).items():
        for dependency in dependencies:
            if not isinstance(dependency, str):
                continue
            match = _REQUIREMENT.match(dependency)
            if match:
                requirements.setdefault(
                    _normalize_name(match.group("name")),
                    (group, match.group("extras") or ""),
                )

    rows: list[dict[str, Any]] = []
    for item in response.items:
        status = item.status.value
        if status == "current":
            continue
        group, extras = requirements.get(_normalize_name(item.name), (None, ""))
        rows.append(
            {
                "name": item.name,
                "source": "uv-package",
                "old": item.current_version,
                "new": item.latest_version,
                "location": "pyproject.toml",
                "url": item.release_url,
                "status": status,
                "source_status": status,
                "group": group,
                "extras": extras,
                **(
                    {
                        "error_code": _audit_error_code(response.errors[0])
                        if response.errors
                        else "ERR_PRECONDITION_FAILED"
                    }
                    if status == "error"
                    else {}
                ),
            }
        )
    for _error in response.errors:
        rows.append(
            _error_row(
                "uv-package",
                "uv discovery",
                "pyproject.toml",
                "uv package audit could not complete",
                error_code=_audit_error_code(_error),
            )
        )
    return rows


def _uv_selection_name(value: str) -> str:
    target = value.strip()
    if ":" in target:
        prefix, suffix = target.split(":", 1)
        if prefix.casefold() in {"uv-lock", "uv-package"}:
            target = suffix
    return target


def _plan_uv_closure(
    repo: Path,
    rows: list[dict[str, Any]],
    *,
    only: list[str],
    exclude: list[str],
    include_majors: bool,
    include_held: bool,
) -> list[dict[str, Any]]:
    """Apply normal policy while allowing an explicitly selected held member."""
    from deps_bulk_policy import plan

    normalized_exclude = [_normalize_name(_uv_selection_name(name)) for name in exclude]
    ordinary = plan(repo, rows, [], normalized_exclude, include_majors, include_held)
    if not only:
        return ordinary
    normalized_only = [_normalize_name(_uv_selection_name(name)) for name in only]
    explicit = plan(
        repo,
        rows,
        normalized_only,
        normalized_exclude,
        include_majors,
        include_held,
    )
    return [
        fallback
        if selected.get("status") == "skipped"
        and selected.get("reason") == "not named by --only"
        else selected
        for selected, fallback in zip(explicit, ordinary, strict=True)
    ]


def _uv_row_targets(
    row: dict[str, Any],
) -> dict[str, dict[tuple[Any, ...], tuple[Any, Any]]]:
    package = _normalize_name(str(row.get("name") or ""))
    if not package:
        return {}
    old_records = row.get("version_records_old")
    new_records = row.get("version_records_new")
    if isinstance(old_records, list) and isinstance(new_records, list):
        old_by_identity = {
            _uv_record_identity(record): record.get("version")
            for record in old_records
            if isinstance(record, dict)
        }
        new_by_identity = {
            _uv_record_identity(record): record.get("version")
            for record in new_records
            if isinstance(record, dict)
        }
        return {
            package: {
                identity: (old_by_identity.get(identity), version)
                for identity, version in new_by_identity.items()
            }
        }
    return {
        package: {
            (None, None, None): (row.get("old"), row.get("new")),
        }
    }


def _uv_closures_overlap(
    left: tuple[dict[str, Any], list[dict[str, Any]]],
    right: tuple[dict[str, Any], list[dict[str, Any]]],
) -> bool:
    left_names = set().union(
        *(_uv_row_targets(row).keys() for row in [left[0], *left[1]])
    )
    right_names = set().union(
        *(_uv_row_targets(row).keys() for row in [right[0], *right[1]])
    )
    return bool(left_names & right_names)


def _uv_closures_conflict(
    left: tuple[dict[str, Any], list[dict[str, Any]]],
    right: tuple[dict[str, Any], list[dict[str, Any]]],
) -> bool:
    left_rows = [left[0], *left[1]]
    right_rows = [right[0], *right[1]]
    left_targets: dict[tuple[str, tuple[Any, ...]], tuple[Any, Any]] = {}
    for row in left_rows:
        for package, records in _uv_row_targets(row).items():
            left_targets.update(
                ((package, identity), versions)
                for identity, versions in records.items()
            )
    for row in right_rows:
        for package, records in _uv_row_targets(row).items():
            for identity, versions in records.items():
                if (package, identity) in left_targets and left_targets[
                    (package, identity)
                ] != versions:
                    return True
    return False


def _merge_uv_lock_rows(
    rows: list[dict[str, Any]], *, group: str, required_by: set[str]
) -> dict[str, Any]:
    merged = dict(rows[0])
    old_records: dict[tuple[Any, ...], dict[str, Any]] = {}
    new_records: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in rows:
        old = row.get("version_records_old")
        new = row.get("version_records_new")
        if isinstance(old, list) and isinstance(new, list):
            for before, after in zip(old, new, strict=True):
                if not isinstance(before, dict) or not isinstance(after, dict):
                    continue
                identity = _uv_record_identity(before)
                old_records[identity] = dict(before)
                new_records[identity] = dict(after)
        else:
            identity = (None, None, None)
            old_records.setdefault(identity, {"version": row.get("old")})
            new_records.setdefault(identity, {"version": row.get("new")})
    if old_records and new_records:
        merged["version_records_old"] = sorted(
            old_records.values(), key=lambda record: json.dumps(record, sort_keys=True)
        )
        merged["version_records_new"] = sorted(
            new_records.values(), key=lambda record: json.dumps(record, sort_keys=True)
        )
        merged["old"] = ", ".join(
            sorted({str(record["version"]) for record in old_records.values()})
        )
        merged["new"] = ", ".join(
            sorted({str(record["version"]) for record in new_records.values()})
        )
    else:
        merged["old"] = rows[0].get("old")
        merged["new"] = rows[0].get("new")
    merged.update(
        status="selected",
        source_status="outdated",
        required_group=group,
        required_by=sorted(required_by),
    )
    return merged


def resolve_uv_closures(
    repo: Path,
    rows: list[dict[str, Any]],
    *,
    only: list[str],
    exclude: list[str],
    include_majors: bool,
    include_held: bool,
) -> None:
    """Discover independent lock updates, then resolve selected direct closures."""
    if not (repo / "pyproject.toml").is_file() or not (repo / "uv.lock").is_file():
        return
    try:
        pyproject = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
        if only or exclude:
            independent = []
            direct_names = _direct_uv_names(pyproject)
            lock_data = tomllib.loads((repo / "uv.lock").read_text(encoding="utf-8"))
            lock_names = {
                _normalize_name(str(package.get("name")))
                for package in lock_data.get("package", [])
                if isinstance(package, dict) and isinstance(package.get("name"), str)
            }
            excluded_names = {
                _normalize_name(_uv_selection_name(name)) for name in exclude
            }
            requested_names = {
                _normalize_name(_uv_selection_name(name)) for name in only
            }
            scoped_names = {
                name
                for name in lock_names
                if name not in direct_names
                and name not in excluded_names
                and (not only or name in requested_names)
            }
            independent_groups: list[list[dict[str, Any]]] = []
            for target in sorted(scoped_names):
                scoped_rows = _uv_lock_items(repo, pyproject, upgrade_packages=[target])
                scoped_errors = [
                    item for item in scoped_rows if item.get("status") == "error"
                ]
                if scoped_errors:
                    error = scoped_errors[0]
                    candidate_specific = (
                        error.get("error_code") == "ERR_PRECONDITION_FAILED"
                        and "uv lock --upgrade exited " in str(error.get("reason"))
                    )
                    if not candidate_specific:
                        rows.extend(scoped_errors)
                        continue
                    rows.append(
                        {
                            "name": f"uv lock dependency {target}",
                            "source": "uv-lock",
                            "old": None,
                            "new": None,
                            "location": "uv.lock",
                            "url": f"https://pypi.org/project/{target}/",
                            "status": "dropped",
                            "source_status": "outdated",
                            "reason": error.get("reason"),
                        }
                    )
                    continue
                if not scoped_rows:
                    continue
                group = "uv-closure-" + hashlib.sha256(target.encode()).hexdigest()[:16]
                for item in scoped_rows:
                    item["required_group"] = group
                    item["required_by"] = [target]
                planned = _plan_uv_closure(
                    repo,
                    scoped_rows,
                    only=only,
                    exclude=exclude,
                    include_majors=include_majors,
                    include_held=include_held,
                )
                blocked = next(
                    (item for item in planned if item.get("status") != "selected"),
                    None,
                )
                if blocked is not None:
                    rows.append(
                        {
                            "name": f"uv lock dependency {target}",
                            "source": "uv-lock",
                            "old": None,
                            "new": None,
                            "location": "uv.lock",
                            "url": f"https://pypi.org/project/{target}/",
                            "status": "dropped",
                            "source_status": "outdated",
                            "reason": (
                                f"required uv dependency {blocked['name']} is blocked by "
                                f"policy: {blocked.get('reason', blocked['status'])}"
                            ),
                        }
                    )
                    continue
                independent_groups.append(planned)
            independent = [item for group in independent_groups for item in group]
        else:
            independent = _uv_lock_items(repo, pyproject)
    except Exception as exc:
        rows.append(
            _error_row(
                "uv-lock",
                "uv lock discovery",
                "uv.lock",
                f"uv lock discovery could not read or parse project files ({type(exc).__name__})",
                error_code=_exception_error_code(exc),
            )
        )
        return
    if independent and (only or exclude):
        rows.extend(independent)
    elif independent:
        from deps_bulk_policy import plan

        rows.extend(
            plan(
                repo,
                independent,
                only,
                exclude,
                include_majors,
                include_held,
            )
        )
    candidates = [
        row
        for row in rows
        if row.get("source") == "uv-package" and row.get("status") == "selected"
    ]
    scoped_selected = [
        row
        for row in rows
        if row.get("source") == "uv-lock"
        and row.get("status") == "selected"
        and isinstance(row.get("required_group"), str)
    ]
    if not candidates and not scoped_selected:
        return
    closures: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    # Scoped lock-only resolutions are already policy checked. Keep their rows
    # available for conflict grouping with direct candidate closures.
    if scoped_selected:
        grouped_scoped: dict[str, list[dict[str, Any]]] = {}
        for item in scoped_selected:
            group = item.get("required_group")
            if isinstance(group, str):
                grouped_scoped.setdefault(group, []).append(item)
        for group, items in grouped_scoped.items():
            required_by = items[0].get("required_by", [])
            root_name = (
                _normalize_name(str(required_by[0]))
                if isinstance(required_by, list) and required_by
                else ""
            )
            root = next(
                (
                    item
                    for item in items
                    if _normalize_name(str(item.get("package_name") or item["name"]))
                    == root_name
                ),
                items[0],
            )
            root["required_group"] = group
            root["_uv_candidate_root"] = True
            closures.append((root, [item for item in items if item is not root]))
    for candidate in candidates:
        group = (
            "uv-closure-"
            + hashlib.sha256(
                f"{_normalize_name(candidate['name'])}={candidate['new']}".encode()
            ).hexdigest()[:16]
        )
        candidate["required_group"] = group
        try:
            closure = _uv_lock_items(repo, pyproject, direct_updates=[candidate])
        except Exception as exc:
            error = _error_row(
                "uv-lock",
                "uv lock discovery",
                "uv.lock",
                f"uv direct candidate closure could not read or parse project files ({type(exc).__name__})",
                error_code=_exception_error_code(exc),
            )
            candidate.update(status="error", reason=error["reason"])
            rows.append(error)
            continue
        errors = [item for item in closure if item.get("status") == "error"]
        if errors:
            error = errors[0]
            candidate_specific = error.get("error_code") == "ERR_PRECONDITION_FAILED"
            candidate.update(
                status="dropped" if candidate_specific else "error",
                reason=error.get(
                    "reason", "uv candidate closure could not be resolved"
                ),
                **(
                    {}
                    if candidate_specific
                    else {
                        "error_code": error.get("error_code", "ERR_SUBPROCESS_FAILED")
                    }
                ),
            )
            continue
        if closure:
            closure = _plan_uv_closure(
                repo,
                closure,
                only=only,
                exclude=exclude,
                include_majors=include_majors,
                include_held=include_held,
            )
            blocked = next(
                (item for item in closure if item.get("status") != "selected"),
                None,
            )
            if blocked is not None:
                candidate.update(
                    status="dropped",
                    reason=(
                        f"required uv dependency {blocked['name']} is blocked by "
                        f"policy: {blocked.get('reason', blocked['status'])}"
                    ),
                )
                continue
        closures.append((candidate, closure))

    # Merge overlapping compatible closures, but keep conflicting targets in
    # separate required groups so the coordinator can trial each alternative.
    clusters: list[list[tuple[dict[str, Any], list[dict[str, Any]]]]] = []
    for closure_set in sorted(closures, key=lambda pair: str(pair[0].get("name", ""))):
        merge_indexes: list[int] = []
        for index, cluster in enumerate(clusters):
            if not any(_uv_closures_overlap(closure_set, member) for member in cluster):
                continue
            if any(_uv_closures_conflict(closure_set, member) for member in cluster):
                continue
            if any(
                _uv_closures_conflict(member, existing)
                for selected_index in merge_indexes
                for member in cluster
                for existing in clusters[selected_index]
            ):
                continue
            merge_indexes.append(index)
        if not merge_indexes:
            clusters.append([closure_set])
            continue
        merged = [closure_set]
        for index in reversed(merge_indexes):
            merged.extend(clusters.pop(index))
        clusters.append(merged)

    resolved: list[dict[str, Any]] = []
    for cluster in clusters:
        roots = sorted(
            {
                f"{_normalize_name(str(candidate.get('name') or ''))}={candidate.get('new')}"
                for candidate, _closure in cluster
            }
        )
        group = (
            "uv-closure-" + hashlib.sha256("\0".join(roots).encode()).hexdigest()[:16]
        )
        lock_rows: dict[str, list[dict[str, Any]]] = {}
        lock_owners: dict[str, set[str]] = {}
        for candidate, closure in cluster:
            candidate["required_group"] = group
            members = (
                [candidate] if candidate.get("source") == "uv-lock" else []
            ) + closure
            owner_name = str(candidate.get("name") or "")
            for item in members:
                if item.get("source") != "uv-lock":
                    continue
                normalized = _normalize_name(str(item.get("name") or ""))
                if not normalized:
                    continue
                lock_rows.setdefault(normalized, []).append(item)
                lock_owners.setdefault(normalized, set()).add(owner_name)
        for normalized, related in sorted(lock_rows.items()):
            merged = _merge_uv_lock_rows(
                related,
                group=group,
                required_by=lock_owners[normalized],
            )
            resolved.append(merged)

    closure_names = {_normalize_name(str(row.get("name") or "")) for row in resolved}
    rows[:] = [
        row
        for row in rows
        if not (
            row.get("source") == "uv-lock"
            and row.get("status") == "selected"
            and _normalize_name(str(row.get("name") or "")) in closure_names
        )
    ]
    rows.extend(resolved)


def _uv_lock_items(
    repo: Path,
    pyproject: dict[str, Any],
    *,
    direct_updates: list[dict[str, Any]] | None = None,
    upgrade_packages: list[str] | None = None,
) -> list[dict[str, Any]]:
    lockfile = repo / "uv.lock"
    if not lockfile.is_file():
        return []
    direct_names = _direct_uv_names(pyproject)
    with tempfile.TemporaryDirectory(prefix="deps-bulk-uv-") as temporary:
        scratch = Path(temporary)
        for filename in ("pyproject.toml", "uv.lock"):
            source = repo / filename
            (scratch / filename).write_bytes(source.read_bytes())
        env = _uv_env(scratch, scratch)
        updates = direct_updates or []
        for row in updates:
            package = row.get("name")
            version = row.get("new")
            if not isinstance(package, str) or not isinstance(version, str):
                continue
            if not re.fullmatch(r"\d[\w.+!-]*", version):
                return [
                    _error_row(
                        "uv-lock",
                        "uv lock discovery",
                        "uv.lock",
                        f"uv direct candidate for {package} is not an exact version",
                        error_code="ERR_PRECONDITION_FAILED",
                    )
                ]
            requirement = package
            extras = row.get("extras")
            if isinstance(extras, str) and extras:
                requirement += f"[{extras}]"
            requirement += f"=={version}"
            command = [
                "uv",
                "add",
                "--no-sync",
                "--bounds",
                "exact",
            ]
            group = row.get("group")
            if isinstance(group, str) and group:
                command.extend(["--group", group])
            command.append(requirement)
            try:
                process = cancellation.run(
                    command,
                    cwd=scratch,
                    env=env,
                    capture_output=True,
                    text=True,
                    stdin=subprocess.DEVNULL,
                    timeout=_COMMAND_TIMEOUT_SECONDS,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return [
                    _error_row(
                        "uv-lock",
                        "uv lock discovery",
                        "uv.lock",
                        f"uv direct candidate closure could not run ({type(exc).__name__})",
                        error_code="ERR_SUBPROCESS_FAILED",
                    )
                ]
            if process.returncode:
                return [
                    _error_row(
                        "uv-lock",
                        "uv lock discovery",
                        "uv.lock",
                        f"uv direct candidate closure exited {process.returncode}",
                        error_code=_resolver_error_code(
                            process.returncode, process.stderr
                        ),
                    )
                ]
        command = ["uv", "lock", "--no-progress"]
        if not updates:
            if upgrade_packages:
                for package in upgrade_packages:
                    command.extend(["--upgrade-package", package])
            else:
                command.insert(2, "--upgrade")
        else:
            for row in updates:
                package = row.get("name")
                if isinstance(package, str) and package:
                    command.extend(["--upgrade-package", package])
        try:
            process = cancellation.run(
                command,
                cwd=scratch,
                env=env,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=_COMMAND_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return [
                _error_row(
                    "uv-lock",
                    "uv lock discovery",
                    "uv.lock",
                    f"uv lock --upgrade could not run ({type(exc).__name__})",
                    error_code="ERR_SUBPROCESS_FAILED",
                )
            ]
        if process.returncode:
            return [
                _error_row(
                    "uv-lock",
                    "uv lock discovery",
                    "uv.lock",
                    f"uv lock --upgrade exited {process.returncode}",
                    error_code=_resolver_error_code(process.returncode, process.stderr),
                )
            ]
        old_packages = _locked_records(
            tomllib.loads(lockfile.read_text(encoding="utf-8"))
        )
        new_packages = _locked_records(
            tomllib.loads((scratch / "uv.lock").read_text(encoding="utf-8"))
        )

    rows: list[dict[str, Any]] = []
    for name in sorted(old_packages.keys() | new_packages.keys()):
        if _normalize_name(name) in direct_names:
            continue
        old_records = old_packages.get(_normalize_name(name), [])
        new_records = new_packages.get(_normalize_name(name), [])
        old_by_identity = {
            _uv_record_identity(record): record for record in old_records
        }
        new_by_identity = {
            _uv_record_identity(record): record for record in new_records
        }
        if (
            not old_records
            or not new_records
            or len(old_by_identity) != len(old_records)
            or len(new_by_identity) != len(new_records)
            or old_by_identity.keys() != new_by_identity.keys()
        ):
            rows.append(
                _error_row(
                    "uv-lock",
                    f"uv lock dependency {name}",
                    "uv.lock",
                    "uv resolver changed package source or marker identities; review the lock change explicitly",
                )
            )
            continue
        changed_records = [
            (old_by_identity[key], new_by_identity[key])
            for key in old_by_identity
            if old_by_identity[key]["version"] != new_by_identity[key]["version"]
        ]
        if not changed_records:
            continue
        old_versions = {before["version"] for before, _after in changed_records}
        new_versions = {after["version"] for _before, after in changed_records}
        old = ", ".join(sorted(old_versions)) or None
        new = ", ".join(sorted(new_versions)) or None
        old_public = [_public_uv_record(before) for before, _after in changed_records]
        new_public = [_public_uv_record(after) for _before, after in changed_records]
        required_by = sorted(
            str(name)
            for name in (
                [row.get("name") for row in updates]
                if updates
                else upgrade_packages or []
            )
            if isinstance(name, str)
        )
        closure = (
            updates[0].get("required_group")
            if updates
            else "uv-closure-"
            + hashlib.sha256("\0".join(required_by).encode()).hexdigest()[:16]
            if required_by
            else None
        )
        rows.append(
            {
                "name": name,
                "source": "uv-lock",
                "old": old,
                "new": new,
                "location": "uv.lock",
                "url": f"https://pypi.org/project/{name}/",
                "status": "outdated",
                "source_status": "outdated",
                "package_name": name,
                "version_records_old": old_public,
                "version_records_new": new_public,
                **(
                    {"required_group": closure, "required_by": required_by}
                    if required_by and isinstance(closure, str)
                    else {}
                ),
            }
        )
    return rows


def _locked_records(lockfile: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Return marker and source aware records for uv lock packages."""
    packages: dict[str, list[dict[str, Any]]] = {}
    for package in lockfile.get("package", []):
        if not isinstance(package, dict):
            continue
        name = package.get("name")
        version = package.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            continue
        packages.setdefault(_normalize_name(name), []).append(
            {
                "version": version,
                "marker": package.get("marker")
                if isinstance(package.get("marker"), str)
                else None,
                "source_id": _uv_source_id(package.get("source")),
                "requires_python": package.get("requires-python")
                if isinstance(package.get("requires-python"), str)
                else None,
            }
        )
    return packages


def _uv_source_id(source: Any) -> str | None:
    if not isinstance(source, dict) or not source:
        return None
    canonical = json.dumps(source, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _uv_record_identity(record: dict[str, Any]) -> tuple[Any, ...]:
    return (
        record.get("marker"),
        record.get("source_id"),
        record.get("requires_python"),
    )


def _public_uv_record(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": record["version"],
        "marker": record.get("marker"),
        "source_id": record.get("source_id"),
        "requires_python": record.get("requires_python"),
    }


def _direct_uv_names(pyproject: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    dependencies: list[Any] = []
    project = pyproject.get("project")
    if isinstance(project, dict):
        dependencies.extend(project.get("dependencies", []))
    groups = pyproject.get("dependency-groups")
    if isinstance(groups, dict):
        for group in groups.values():
            if isinstance(group, list):
                dependencies.extend(group)
    for dependency in dependencies:
        if not isinstance(dependency, str):
            continue
        match = _REQUIREMENT.match(dependency)
        if match:
            names.add(_normalize_name(match.group("name")))
    return names


def _locked_versions(lockfile: dict[str, Any]) -> dict[str, set[str]]:
    packages: dict[str, set[str]] = {}
    for package in lockfile.get("package", []):
        if not isinstance(package, dict):
            continue
        name = package.get("name")
        version = package.get("version")
        if isinstance(name, str) and isinstance(version, str):
            packages.setdefault(name, set()).add(version)
    return packages


def _lock_records(lockfile: dict[str, Any]) -> dict[str, list[str]]:
    """Return complete, order-independent package records from a uv lock."""
    packages: dict[str, list[str]] = {}
    for package in lockfile.get("package", []):
        if not isinstance(package, dict) or not isinstance(package.get("name"), str):
            continue
        packages.setdefault(package["name"], []).append(
            json.dumps(package, sort_keys=True, separators=(",", ":"))
        )
    return {name: sorted(records) for name, records in packages.items()}


def _uv_lock_state(repo: Path) -> tuple[dict[str, list[str]], dict[str, set[str]]]:
    lockfile = repo / "uv.lock"
    if not lockfile.is_file():
        raise RuntimeError("uv update cannot be isolated because uv.lock is missing")
    data = tomllib.loads(lockfile.read_text(encoding="utf-8"))
    return _lock_records(data), _locked_versions(data)


def _uv_lock_metadata(repo: Path) -> dict[str, Any]:
    data = tomllib.loads((repo / "uv.lock").read_text(encoding="utf-8"))
    return {key: value for key, value in data.items() if key != "package"}


def _uv_lock_snapshot(repo: Path) -> dict[str, set[str]]:
    lockfile = repo / "uv.lock"
    if not lockfile.is_file():
        raise RuntimeError("uv update cannot be isolated because uv.lock is missing")
    return _locked_versions(tomllib.loads(lockfile.read_text(encoding="utf-8")))


def _uv_env(repo: Path, scratch: Path) -> dict[str, str]:
    """Isolate resolver config while retaining explicit registry and transport inputs."""
    env = _env()
    uv_passthrough = {
        key: env[key]
        for key in (
            "UV_DEFAULT_INDEX",
            "UV_EXTRA_INDEX_URL",
            "UV_FIND_LINKS",
            "UV_INDEX",
            "UV_INDEX_URL",
            "UV_NATIVE_TLS",
        )
        if key in env
    }
    for key in tuple(env):
        if key.startswith("UV_"):
            env.pop(key)
    env.update(uv_passthrough)
    home = scratch / "home"
    home.mkdir(parents=True, exist_ok=True)
    env.update(
        {
            "HOME": str(home),
            "XDG_CACHE_HOME": str(scratch / "xdg-cache"),
            "XDG_CONFIG_HOME": str(scratch / "xdg-config"),
            "UV_PROJECT": str(repo.resolve()),
            "UV_CACHE_DIR": str(scratch / "uv-cache"),
            "UV_PROJECT_ENVIRONMENT": str(scratch / ".venv"),
            "UV_PYTHON_INSTALL_DIR": str(scratch / "uv-python"),
            "UV_TOOL_DIR": str(scratch / "uv-tools"),
            "UV_NO_SYNC": "1",
            "UV_PYTHON_DOWNLOADS": "never",
            "MISE_DATA_DIR": str(scratch / "mise-data"),
            "MISE_CONFIG_DIR": str(scratch / "mise-config"),
            "MISE_SYSTEM_CONFIG_DIR": str(scratch / "mise-system-config"),
        }
    )
    return env


def _uv_project_has_exact_requirement(
    repo: Path, package: str, version: str, group: str | None, extras: str
) -> bool:
    pyproject = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    if group is None:
        dependencies = pyproject.get("project", {}).get("dependencies", [])
    else:
        dependencies = pyproject.get("dependency-groups", {}).get(group, [])
    for dependency in dependencies:
        if not isinstance(dependency, str):
            continue
        match = _REQUIREMENT.match(dependency)
        if (
            match
            and _normalize_name(match.group("name")) == _normalize_name(package)
            and _normalize_name(match.group("extras") or "") == _normalize_name(extras)
            and match.group("version") == version
        ):
            return True
    return False


def _verify_uv_apply(
    repo: Path,
    before: dict[str, set[str]],
    package: str,
    expected_versions: set[str],
    *,
    project_version: str | None = None,
    group: str | None = None,
    extras: str = "",
) -> None:
    after = _uv_lock_snapshot(repo)
    normalized_package = _normalize_name(package)
    actual_versions = {
        name: versions
        for name, versions in after.items()
        if _normalize_name(name) == normalized_package
    }
    actual = set().union(*actual_versions.values()) if actual_versions else set()
    if actual != expected_versions:
        raise RuntimeError(
            f"uv update did not resolve {package} to the selected version"
        )
    if project_version is not None and not _uv_project_has_exact_requirement(
        repo, package, project_version, group, extras
    ):
        raise RuntimeError(
            f"uv update did not record the exact selected version for {package}"
        )

    changed = {
        name
        for name in before.keys() | after.keys()
        if before.get(name, set()) != after.get(name, set())
        and _normalize_name(name) != normalized_package
    }
    if changed:
        names = ", ".join(sorted(changed))
        raise RuntimeError(f"uv update changed collateral lock packages: {names}")


def _record_map(records: dict[str, list[str]]) -> dict[str, list[str]]:
    normalized: dict[str, list[str]] = {}
    for name, values in records.items():
        normalized.setdefault(_normalize_name(name), []).extend(values)
    return {name: sorted(values) for name, values in normalized.items()}


def _selected_uv_project(
    before: dict[str, Any],
    selected: dict[str, tuple[str, set[str], Any, str, str | None]],
) -> dict[str, Any]:
    """Return the exact pyproject value expected after selected direct updates."""
    expected = json.loads(json.dumps(before))
    for package, versions, group, extras, old_version in selected.values():
        if group is _NO_PROJECT_REQUIREMENT:
            continue
        if len(versions) != 1 or not old_version:
            raise RuntimeError(
                f"uv direct update has an ambiguous requirement for {package}"
            )
        dependencies = (
            expected.setdefault("project", {}).setdefault("dependencies", [])
            if group is None
            else expected.setdefault("dependency-groups", {}).setdefault(group, [])
        )
        matches: list[tuple[int, re.Match[str]]] = []
        for index, dependency in enumerate(dependencies):
            if not isinstance(dependency, str):
                continue
            match = _REQUIREMENT.match(dependency)
            if (
                match
                and _normalize_name(match.group("name")) == _normalize_name(package)
                and _normalize_name(match.group("extras") or "")
                == _normalize_name(extras)
                and match.group("version") == old_version
            ):
                matches.append((index, match))
        if len(matches) != 1:
            raise RuntimeError(
                f"uv project has no unique exact old requirement for {package}"
            )
        index, match = matches[0]
        dependency = dependencies[index]
        dependencies[index] = (
            dependency[: match.start("version")]
            + next(iter(versions))
            + dependency[match.end("version") :]
        )
    return expected


def _expected_virtual_record(
    before_record: dict[str, Any],
    selected: dict[str, tuple[str, set[str], Any, str, str | None]],
    before_pyproject: dict[str, Any],
) -> dict[str, Any]:
    expected = json.loads(json.dumps(before_record))
    for package, versions, group, extras, old_version in selected.values():
        if group is _NO_PROJECT_REQUIREMENT:
            continue
        if len(versions) != 1 or not old_version:
            raise RuntimeError(f"uv virtual requirement is ambiguous for {package}")
        metadata = expected.get("metadata", {})
        if group is None:
            groups: list[list[Any]] = [metadata.get("requires-dist", [])]
        else:
            requires_dev = metadata.get("requires-dev", {})
            if not isinstance(requires_dev, dict):
                raise RuntimeError(
                    "uv virtual project development metadata is malformed"
                )
            affected = _dependency_groups_including(before_pyproject, str(group))
            groups = [
                entries
                for name, entries in requires_dev.items()
                if name in affected and isinstance(entries, list)
            ]
        for entries in groups:
            matches = [
                entry
                for entry in entries
                if isinstance(entry, dict)
                and _normalize_name(str(entry.get("name") or ""))
                == _normalize_name(package)
                and _normalize_name(",".join(entry.get("extras", [])))
                == _normalize_name(extras)
                and entry.get("specifier") == f"=={old_version}"
            ]
            if len(matches) != 1:
                raise RuntimeError(
                    f"uv lock virtual metadata has no unique exact old requirement for {package}"
                )
            matches[0]["specifier"] = f"=={next(iter(versions))}"
    return expected


def _dependency_groups_including(
    pyproject: dict[str, Any], selected_group: str
) -> set[str]:
    """Return groups that include the selected group, directly or transitively."""
    definitions = pyproject.get("dependency-groups", {})
    if not isinstance(definitions, dict):
        return {selected_group}
    includes: dict[str, set[str]] = {}
    for name, entries in definitions.items():
        if not isinstance(name, str) or not isinstance(entries, list):
            continue
        includes[name] = {
            entry["include-group"]
            for entry in entries
            if isinstance(entry, dict) and isinstance(entry.get("include-group"), str)
        }
    affected = {selected_group}
    changed = True
    while changed:
        changed = False
        for name, included in includes.items():
            if name not in affected and included.intersection(affected):
                affected.add(name)
                changed = True
    return affected


def _virtual_record(repo: Path, project_name: str) -> dict[str, Any]:
    data = tomllib.loads((repo / "uv.lock").read_text(encoding="utf-8"))
    matches = [
        package
        for package in data.get("package", [])
        if isinstance(package, dict)
        and _normalize_name(str(package.get("name") or "")) == project_name
        and isinstance(package.get("source"), dict)
        and package["source"].get("virtual") == "."
    ]
    if len(matches) != 1:
        raise RuntimeError("uv lock has no unique virtual project record")
    return matches[0]


def _validate_uv_transaction(
    repo: Path,
    before_records: dict[str, list[str]],
    before_metadata: dict[str, Any],
    before_pyproject: dict[str, Any],
    selected: dict[str, tuple[str, set[str], Any, str, str | None]],
    selected_rows: list[dict[str, Any]],
) -> None:
    after_records, after_versions = _uv_lock_state(repo)
    normalized_selected = {
        _normalize_name(name): data for name, data in selected.items()
    }
    normalized_after = {
        _normalize_name(name): versions for name, versions in after_versions.items()
    }
    lock_selected = {
        _normalize_name(str(row.get("name") or ""))
        for row in selected_rows
        if row.get("source") == "uv-lock"
    }
    for normalized_name, (
        package,
        expected,
        group,
        extras,
        _old_version,
    ) in normalized_selected.items():
        actual = normalized_after.get(normalized_name, set())
        if actual != expected and normalized_name not in lock_selected:
            raise RuntimeError(
                f"uv update did not resolve {package} to the selected version set"
            )
        if (
            group is not _NO_PROJECT_REQUIREMENT
            and not _uv_project_has_exact_requirement(
                repo,
                package,
                next(iter(expected)) if len(expected) == 1 else "",
                group,
                extras,
            )
        ):
            raise RuntimeError(
                f"uv update did not record the exact selected version for {package}"
            )

    expected_project = _selected_uv_project(before_pyproject, selected)
    actual_project = tomllib.loads(
        (repo / "pyproject.toml").read_text(encoding="utf-8")
    )
    if actual_project != expected_project:
        raise RuntimeError("uv update changed unselected project requirements")

    before = _record_map(before_records)
    after = _record_map(after_records)
    _validate_selected_lock_records(before, after, selected_rows)
    changed = {
        name
        for name in before.keys() | after.keys()
        if before.get(name) != after.get(name) and name not in normalized_selected
    }
    project_name = _normalize_name(
        str(before_pyproject.get("project", {}).get("name") or "")
    )
    if project_name in changed:
        expected_virtual = _expected_virtual_record(
            _virtual_record_from_records(before_records, project_name),
            selected,
            before_pyproject,
        )
        actual_virtual = _virtual_record(repo, project_name)
        if actual_virtual != expected_virtual:
            raise RuntimeError(
                "uv update changed unrelated virtual project lock metadata"
            )
        changed.remove(project_name)
    if changed:
        names = ", ".join(sorted(changed))
        raise RuntimeError(f"uv update changed collateral lock records: {names}")
    if _uv_lock_metadata(repo) != before_metadata:
        raise RuntimeError("uv update changed collateral lock metadata")


def _identity_from_public_record(record: dict[str, Any]) -> tuple[Any, ...]:
    return (
        record.get("marker"),
        record.get("source_id"),
        record.get("requires_python"),
    )


def _identity_from_lock_record(record: dict[str, Any]) -> tuple[Any, ...]:
    return (
        record.get("marker"),
        _uv_source_id(record.get("source")),
        record.get("requires-python"),
    )


def _validate_selected_lock_records(
    before: dict[str, list[str]],
    after: dict[str, list[str]],
    selected_rows: list[dict[str, Any]],
) -> None:
    for row in selected_rows:
        if row.get("source") != "uv-lock":
            continue
        package = _normalize_name(str(row.get("name") or ""))
        old_records = row.get("version_records_old")
        new_records = row.get("version_records_new")
        original = [json.loads(value) for value in before.get(package, [])]
        actual = [json.loads(value) for value in after.get(package, [])]
        original_by_identity = {
            _identity_from_lock_record(item): item for item in original
        }
        actual_by_identity = {_identity_from_lock_record(item): item for item in actual}
        if (
            len(original_by_identity) != len(original)
            or len(actual_by_identity) != len(actual)
            or original_by_identity.keys() != actual_by_identity.keys()
        ):
            raise RuntimeError(
                f"uv update changed marker or source identities for {package}"
            )
        if not isinstance(old_records, list) or not isinstance(new_records, list):
            expected_versions = {
                part.strip()
                for part in str(row.get("new") or "").split(",")
                if part.strip()
            }
            actual_versions = {
                str(item.get("version")) for item in actual if item.get("version")
            }
            if not expected_versions or not expected_versions.issubset(actual_versions):
                raise RuntimeError(
                    f"uv update did not resolve the selected lock versions for {package}"
                )
            continue
        planned_old = {
            _identity_from_public_record(item): item.get("version")
            for item in old_records
            if isinstance(item, dict)
        }
        planned_new = {
            _identity_from_public_record(item): item.get("version")
            for item in new_records
            if isinstance(item, dict)
        }
        if (
            len(planned_old) != len(old_records)
            or len(planned_new) != len(new_records)
            or not planned_old
            or planned_old.keys() != planned_new.keys()
            or any(not isinstance(value, str) for value in planned_old.values())
            or any(not isinstance(value, str) for value in planned_new.values())
        ):
            raise RuntimeError(f"uv lock plan has invalid marker records for {package}")
        for identity, original_record in original_by_identity.items():
            planned_version = planned_new.get(identity)
            expected_version = planned_version or original_record.get("version")
            if planned_version is not None and original_record.get(
                "version"
            ) != planned_old.get(identity):
                raise RuntimeError(
                    f"uv lock plan no longer matches the source records for {package}"
                )
            if actual_by_identity[identity].get("version") != expected_version:
                raise RuntimeError(
                    f"uv update did not preserve planned marker records for {package}"
                )


def _virtual_record_from_records(
    records: dict[str, list[str]], project_name: str
) -> dict[str, Any]:
    matches: list[dict[str, Any]] = []
    for name, package_records in records.items():
        if _normalize_name(name) != project_name:
            continue
        for record in package_records:
            package = json.loads(record)
            source = package.get("source")
            if isinstance(source, dict) and source.get("virtual") == ".":
                matches.append(package)
    if len(matches) != 1:
        raise RuntimeError("uv lock has no unique virtual project record")
    return matches[0]


_NO_PROJECT_REQUIREMENT = object()


def apply_group(
    repo_root: Path,
    rows: list[dict[str, Any]],
    *,
    mutation_ledger: Any | None = None,
) -> None:
    """Apply selected uv updates as one lock transaction, then verify the final set."""
    root = repo_root.resolve()
    if not rows:
        return
    selected: dict[str, tuple[str, set[str], Any, str, str | None]] = {}
    direct_rows: list[tuple[str, str, str | None, str, str]] = []
    upgrade_names: list[str] = []
    for row in rows:
        source = row.get("source")
        package = str(row.get("name") or "")
        status = row.get("status")
        source_status = row.get("source_status", status)
        if (
            source not in {"uv-package", "uv-lock"}
            or not package
            or status not in {"outdated", "selected"}
            or source_status != "outdated"
        ):
            raise ValueError(f"uv row is not an actionable update: {package or row}")
        normalized = _normalize_name(package)
        if normalized in selected:
            raise ValueError(f"duplicate uv update selected for {package}")
        version = str(row.get("new") or "")
        expected = {part.strip() for part in version.split(",") if part.strip()}
        if not expected:
            raise ValueError(f"uv update has no selected version: {package}")
        group: Any = _NO_PROJECT_REQUIREMENT
        extras = ""
        if source == "uv-package":
            if len(expected) != 1:
                raise ValueError(
                    f"uv package update has multiple target versions: {package}"
                )
            group = str(row["group"]) if row.get("group") else None
            extras = str(row.get("extras") or "")
            old_version = str(row.get("old") or "")
            direct_rows.append(
                (package, next(iter(expected)), group, extras, old_version)
            )
        else:
            old_version = None
        selected[package] = (package, expected, group, extras, old_version)
        upgrade_names.append(package)

    before_records, _before_versions = _uv_lock_state(root)
    before_metadata = _uv_lock_metadata(root)
    before_pyproject = tomllib.loads(
        (root / "pyproject.toml").read_text(encoding="utf-8")
    )
    for package, version, group, extras, _old_version in direct_rows:
        requirement = package + (f"[{extras}]" if extras else "") + f"=={version}"
        command = [
            "uv",
            "add",
            "--no-sync",
            "--bounds",
            "exact",
        ]
        if group:
            command.extend(["--group", group])
        command.append(requirement)
        _run_update(root, command)
        if mutation_ledger is not None:
            mutation_ledger.record(root, {"pyproject.toml", "uv.lock"})

    _run_update(
        root,
        [
            "uv",
            "lock",
            *[
                part
                for package in upgrade_names
                for part in ("--upgrade-package", package)
            ],
        ],
    )
    if mutation_ledger is not None:
        mutation_ledger.record(root, {"uv.lock"})
    _validate_uv_transaction(
        root, before_records, before_metadata, before_pyproject, selected, rows
    )


_REQUIREMENT = re.compile(
    r"^(?P<name>[A-Za-z0-9_.-]+)(?:\[(?P<extras>[A-Za-z0-9_,.-]+)\])?\s*==\s*(?P<version>[^\s;,]+)"
)


def _normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _json_payload(stdout: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    for offset, character in enumerate(stdout):
        if character != "{":
            continue
        try:
            payload, _ = decoder.raw_decode(stdout, offset)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and ("items" in payload or "errors" in payload):
            return payload
    return None


def _apt_items(repo: Path) -> list[dict[str, Any]]:
    try:
        process, payload, strategy, strategy_note = _run_apt_check(repo, "direct")
    except Exception as exc:
        return [
            _error_row(
                "apt-pin",
                "apt-pin discovery",
                "apt-pin",
                f"apt-pin discovery failed ({type(exc).__name__})",
                error_code=_exception_error_code(exc),
            )
        ]
    if payload is None:
        return [
            _error_row(
                "apt-pin",
                "apt-pin discovery",
                "apt-pin",
                strategy_note
                or f"mise deps:apt-pin check produced no JSON (exit {process.returncode})",
                error_code=_resolver_error_code(process.returncode, process.stderr),
            )
        ]

    rows: list[dict[str, Any]] = []
    items = payload.get("items")
    errors = payload.get("errors")
    if not isinstance(items, list) or not isinstance(errors, list):
        return [
            _error_row(
                "apt-pin",
                "apt-pin discovery",
                "apt-pin",
                "apt-pin check returned an invalid response shape",
            )
        ]
    malformed = False
    ubuntu_members: list[dict[str, Any]] = []
    for item in items:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("file_path"), str)
            or not item["file_path"]
            or not isinstance(item.get("package"), str)
            or not item["package"]
            or not isinstance(item.get("status"), str)
            or item.get("status")
            not in {"current", "updated", "drifted", "skewed", "error", "unavailable"}
            or not isinstance(item.get("action"), str)
            or item.get("action")
            not in {
                "unchanged",
                "update",
                "convert-latest",
                "split-arch",
                "collapse-arch",
            }
        ):
            malformed = True
            continue
        status = item["status"]
        action = item["action"]
        raw_group = item.get("group")
        if raw_group is not None and not isinstance(raw_group, str):
            malformed = True
            continue
        group = raw_group or "ubuntu"
        if group not in {"ubuntu", "llvm"}:
            malformed = True
            continue
        if (
            group != "ubuntu"
            and item.get("action") not in {"update", "split-arch", "collapse-arch"}
            and status not in {"drifted", "skewed", "unavailable", "error"}
        ):
            continue
        old = _join_arches(item.get("current_amd64"), item.get("current_arm64"))
        new = _join_arches(item.get("candidate_amd64"), item.get("candidate_arm64"))
        member = {
            "name": f"apt:{item.get('package', '')}",
            "old": old,
            "new": new,
            "location": item.get("file_path"),
            "package": item.get("package"),
            "url": _apt_url(group, item.get("package")),
            "source_status": status,
        }
        if group == "ubuntu":
            ubuntu_members.append(member)
        elif action in {"update", "split-arch", "collapse-arch"} or status in {
            "drifted",
            "skewed",
            "unavailable",
            "error",
        }:
            rows.append(
                {
                    **member,
                    "source": "apt-pin",
                    "url": _apt_url(group, item.get("package")),
                    "status": status,
                    "source_status": status,
                    "group": group,
                    "verification": strategy,
                    "note": strategy_note,
                }
            )
    if malformed:
        rows.append(
            _error_row(
                "apt-pin",
                "apt-pin discovery",
                "apt-pin",
                "apt-pin check contained a malformed item; results may be incomplete",
            )
        )
    ubuntu_changed = any(
        member["source_status"] in {"drifted", "skewed", "unavailable", "error"}
        or member.get("new") != member.get("old")
        for member in ubuntu_members
    )
    if ubuntu_members and ubuntu_changed:
        incomplete = strategy == "container" or any(
            member["source_status"] in {"unavailable", "error"}
            for member in ubuntu_members
        )
        has_drift = any(
            member["source_status"] in {"drifted", "skewed"}
            for member in ubuntu_members
        )
        aggregate_status = (
            "unknown" if incomplete else "drifted" if has_drift else "outdated"
        )
        aggregate_reason = None
        if strategy == "container":
            aggregate_reason = (
                "container resolver supplied candidate versions but did not validate "
                "APT::Snapshot; exact Ubuntu pin discovery is incomplete"
            )
        elif any(
            member["source_status"] in {"unavailable", "error"}
            for member in ubuntu_members
        ):
            aggregate_reason = "at least one Ubuntu pin is unavailable; the aggregate cannot be applied"
        snapshot = payload.get("snapshot")
        if isinstance(snapshot, dict):
            snapshot_current = snapshot.get("current")
            snapshot_target = snapshot.get("target")
        else:
            snapshot_current = snapshot_target = None
        rows.append(
            {
                "name": "apt:ubuntu",
                "source": "apt-pin",
                "old": _format_apt_members(ubuntu_members, "old"),
                "new": _format_apt_members(ubuntu_members, "new"),
                "location": "Ubuntu apt pin group",
                "url": _apt_url("ubuntu", ubuntu_members[0].get("package")),
                "status": aggregate_status,
                "source_status": aggregate_status,
                "group": "ubuntu",
                "aggregate": True,
                "members": ubuntu_members,
                "snapshot_current": snapshot_current,
                "snapshot_target": snapshot_target,
                "verification": strategy,
                "note": strategy_note,
                "reason": aggregate_reason,
            }
        )
    for error in errors:
        if isinstance(error, dict) and isinstance(error.get("code"), str):
            error_code = _apt_structured_error_code(error.get("code"))
            rows.append(
                _error_row(
                    "apt-pin",
                    "apt-pin discovery",
                    "apt-pin",
                    str(
                        error.get("message")
                        or f"apt-pin check reported {error.get('code') or 'an error'}"
                    ),
                    error_code=error_code,
                )
            )
        else:
            rows.append(
                _error_row(
                    "apt-pin",
                    "apt-pin discovery",
                    "apt-pin",
                    "apt-pin check returned a malformed error entry",
                    error_code="ERR_INVALID_INPUT",
                )
            )
    if strategy == "container":
        rows.append(
            {
                "name": "apt-pin resolver",
                "source": "apt-pin",
                "old": None,
                "new": None,
                "location": "Ubuntu archive indexes",
                "url": None,
                "status": "unknown",
                "source_status": "unknown",
                "verification": strategy,
                "note": strategy_note,
                "reason": (
                    "read-only apt-pin resolver observation; container results do not "
                    "validate APT::Snapshot; exact discovery is incomplete"
                ),
            }
        )
    if process.returncode not in {0, 1} or (
        process.returncode == 1
        and not any(
            row.get("status") not in {"error", "unknown", "observed"} for row in rows
        )
    ):
        rows.append(
            _error_row(
                "apt-pin", "apt-pin discovery", "apt-pin", f"exit {process.returncode}"
            )
        )
    return rows


def _ubuntu_host_keyring() -> Path:
    override = os.environ.get("DEPS_APT_PIN_KEYRING_UBUNTU")
    if not override:
        return _UBUNTU_HOST_KEYRING
    ring = Path(override)
    if not ring.is_absolute() or not ring.is_file():
        raise ResolverInfrastructureError(
            "DEPS_APT_PIN_KEYRING_UBUNTU must name an existing absolute keyring file"
        )
    return ring


def _run_apt_check(
    repo: Path, resolver: str, *, group: str | None = None
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any] | None, str, str | None]:
    if resolver != "direct":
        process, payload = _run_apt_check_command(repo, resolver, group=group)
        return process, payload, resolver, None

    host_keyring = _ubuntu_host_keyring()
    if host_keyring.is_file():
        process, payload = _run_apt_check_command(
            repo, "direct", host_keyring, group=group
        )
        missing_keyring = _missing_ubuntu_keyring(payload)
        if not missing_keyring:
            return process, payload, "direct", None
        extraction_error = "host Ubuntu archive keyring was rejected as unavailable"
    else:
        extraction_error = None

    # Keep the copied key only for the exact signed resolver invocation. The
    # direct resolver verifies Release signatures against this file before it
    # trusts package-index bytes.
    with tempfile.TemporaryDirectory(prefix="deps-bulk-apt-") as temporary:
        keyring = Path(temporary) / "ubuntu-archive-keyring.gpg"
        if extraction_error is None:
            extraction_error = _extract_ubuntu_keyring(repo, keyring)
        if extraction_error is None:
            process, payload = _run_apt_check_command(
                repo, "direct", keyring, group=group
            )
            if not _missing_ubuntu_keyring(payload):
                return process, payload, "direct", None
            extraction_error = "extracted Ubuntu archive keyring was not accepted"

    fallback, fallback_payload, _, _ = _run_apt_check(repo, "container", group=group)
    if fallback_payload is not None and fallback.returncode == 0:
        note = (
            "Container resolver supplied candidate versions but did not validate "
            "APT::Snapshot or move the snapshot. Exact Ubuntu pin discovery is "
            f"incomplete because {extraction_error}. Applying Ubuntu pins requires "
            "the signed direct resolver."
        )
        return fallback, fallback_payload, "container", note
    return (
        fallback,
        fallback_payload,
        "container",
        (
            "The signed direct resolver could not run because "
            f"{extraction_error}; the container resolver also did not complete."
        ),
    )


def _run_apt_check_command(
    repo: Path,
    resolver: str,
    keyring: Path | None = None,
    *,
    group: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any] | None]:
    command = ["mise", "run", "deps:apt-pin", "--check", "--json", "--repo", str(repo)]
    if resolver != "direct":
        command.extend(["--resolver", resolver])
    if group:
        command.extend(["--group", group])
    env = _env()
    if keyring is not None:
        env["DEPS_APT_PIN_KEYRING_UBUNTU"] = str(keyring)
    try:
        process = cancellation.run(
            command,
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=_COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
    except OSError as exc:
        failure = subprocess.CompletedProcess(command, 127, "", str(exc))
        return failure, None
    except subprocess.SubprocessError as exc:
        failure = subprocess.CompletedProcess(command, 1, "", str(exc))
        return failure, None
    return process, _json_payload(process.stdout)


def _missing_ubuntu_keyring(payload: dict[str, Any] | None) -> bool:
    return bool(
        payload
        and any(
            "keyring" in str(error.get("message", "")).lower()
            and (
                "not an existing absolute path" in str(error.get("message", ""))
                or "no keyring" in str(error.get("message", "")).lower()
            )
            for error in payload.get("errors", [])
            if isinstance(error, dict)
        )
    )


def _extract_ubuntu_keyring(repo: Path, destination: Path) -> str | None:
    dockerfile = repo / "docker" / "ubuntu" / "Dockerfile"
    try:
        source = dockerfile.read_text(encoding="utf-8")
    except OSError:
        return "the pinned Ubuntu Dockerfile could not be read"
    image_match = re.search(
        r"^FROM\s+(ubuntu:\S+@sha256:[0-9a-f]{64})\s+AS\s+development\s*$",
        source,
        re.MULTILINE,
    )
    if not image_match:
        return "the digest-pinned Ubuntu development image was not found"
    env = _env()
    env.pop("DOCKER_HOST", None)
    try:
        process = cancellation.run(
            [
                "docker",
                "--context",
                "desktop-linux",
                "run",
                "--rm",
                "-e",
                "container=docker",
                image_match.group(1),
                "cat",
                "/usr/share/keyrings/ubuntu-archive-keyring.gpg",
            ],
            cwd=repo,
            env=env,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"pinned Ubuntu image keyring extraction failed ({type(exc).__name__})"
    if process.returncode or not process.stdout:
        return f"pinned Ubuntu image keyring extraction exited {process.returncode}"
    destination.write_bytes(process.stdout)
    destination.chmod(0o600)
    return None


def _format_apt_members(members: list[dict[str, Any]], field: str) -> str:
    entries = [f"{member['name']}: {member[field] or '?'}" for member in members]
    return "; ".join(entries)


def _join_arches(amd64: Any, arm64: Any) -> str | None:
    values = [f"amd64={amd64}" if amd64 else None, f"arm64={arm64}" if arm64 else None]
    joined = ", ".join(value for value in values if value)
    return joined or None


def _apt_url(group: str, package: Any) -> str:
    if group == "llvm":
        return "https://github.com/llvm/llvm-project/releases"
    if isinstance(package, str) and re.fullmatch(r"[A-Za-z0-9+.-]+", package):
        return f"https://packages.ubuntu.com/stonking/{package}"
    return "https://packages.ubuntu.com/stonking/"


def _gh_json(repo: Path, args: list[str]) -> tuple[Any | None, str | None]:
    try:
        process = cancellation.run(
            ["gh", *args],
            cwd=repo,
            env=_env(),
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, _TypedSourceError(
            f"gh command could not run ({type(exc).__name__})",
            "ERR_SUBPROCESS_FAILED",
        )
    if process.returncode:
        return (
            None,
            _TypedSourceError(
                f"gh {' '.join(args[:2])} failed with exit code {process.returncode}",
                _resolver_error_code(process.returncode, process.stderr),
            ),
        )
    try:
        return json.loads(process.stdout), None
    except json.JSONDecodeError:
        return None, _TypedSourceError(
            "gh returned invalid JSON", "ERR_PRECONDITION_FAILED"
        )


def _renovate_rows(repo: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    prs, error = _gh_json(
        repo,
        [
            "pr",
            "list",
            "--state",
            "open",
            "--search",
            "author:app/renovate",
            "--limit",
            "1000",
            "--json",
            "number,title,url,body,headRefName",
        ],
    )
    if error:
        rows.append(
            _error_row(
                "renovate-pr",
                "open Renovate PRs",
                "renovate-pr",
                error,
                error_code=getattr(error, "error_code", "ERR_PRECONDITION_FAILED"),
            )
        )
    elif not isinstance(prs, list):
        rows.append(
            _error_row(
                "renovate-pr",
                "open Renovate PRs",
                "renovate-pr",
                "gh returned an invalid PR list",
            )
        )
    else:
        if len(prs) >= 1000:
            rows.append(
                _error_row(
                    "renovate-pr",
                    "open Renovate PRs",
                    "renovate-pr",
                    "gh PR list reached the 1000-item limit; inventory may be truncated",
                )
            )
        for pr in prs:
            if (
                not isinstance(pr, dict)
                or not isinstance(pr.get("number"), int)
                or not isinstance(pr.get("title"), str)
                or not isinstance(pr.get("url"), str)
                or not isinstance(pr.get("headRefName"), str)
            ):
                rows.append(
                    _error_row(
                        "renovate-pr",
                        "open Renovate PRs",
                        "renovate-pr",
                        "gh returned a malformed Renovate PR entry",
                    )
                )
                continue
            title = pr.get("title")
            readable_title = " ".join(title.split()) if isinstance(title, str) else ""
            rows.append(
                {
                    "name": f"Renovate PR #{pr.get('number', '?')}",
                    "source": "renovate-pr",
                    "old": None,
                    "new": None,
                    "location": pr.get("headRefName"),
                    "url": pr.get("url"),
                    "status": "observed",
                    "title": readable_title or None,
                    "reason": (
                        f"read-only Renovate PR observation: {readable_title}"
                        if readable_title
                        else "read-only Renovate PR observation"
                    ),
                }
            )

    issue, error = _gh_json(
        repo,
        [
            "issue",
            "view",
            str(_DASHBOARD_ISSUE_NUMBER),
            "--json",
            "number,title,url,body,state",
        ],
    )
    if error:
        rows.append(
            _error_row(
                "renovate-dashboard",
                "dependency dashboard",
                "renovate-dashboard",
                error,
                error_code=getattr(error, "error_code", "ERR_PRECONDITION_FAILED"),
            )
        )
    elif not isinstance(issue, dict):
        rows.append(
            _error_row(
                "renovate-dashboard",
                "dependency dashboard",
                "renovate-dashboard",
                "gh returned no definitive dashboard issue record",
            )
        )
    else:
        if (
            issue.get("number") != _DASHBOARD_ISSUE_NUMBER
            or not isinstance(issue.get("title"), str)
            or issue.get("title", "").strip().casefold() != "dependency dashboard"
            or issue.get("url") != _DASHBOARD_ISSUE_URL
            or issue.get("state") != "OPEN"
            or not isinstance(issue.get("body"), str)
        ):
            rows.append(
                _error_row(
                    "renovate-dashboard",
                    "dependency dashboard",
                    "renovate-dashboard",
                    "gh issue view did not confirm the canonical open Dependency Dashboard #279",
                )
            )
        else:
            body = issue["body"]
            awaiting_approval = False
            dependency_entries = 0
            for line in body.splitlines():
                heading = re.match(r"^\s*#{1,6}\s+(.+?)\s*#*\s*$", line)
                if heading:
                    awaiting_approval = (
                        heading.group(1).strip().casefold() == "awaiting approval"
                    )
                    continue
                comments = _DASHBOARD_HTML_COMMENT.findall(line)
                if any(
                    _DASHBOARD_CONTROL_COMMENT.fullmatch(comment[4:-3].strip())
                    for comment in comments
                ):
                    continue
                match = _DASHBOARD_CHECKBOX.match(line.strip())
                if not match:
                    continue
                checked, entry = match.groups()
                entry = _DASHBOARD_HTML_COMMENT.sub("", entry).strip()
                if not entry:
                    continue
                if _DASHBOARD_CONTROL_ENTRY.match(entry):
                    continue
                dependency_entries += 1
                explicit_hold = bool(_DASHBOARD_HOLD.match(entry))
                is_hold = explicit_hold or awaiting_approval
                rows.append(
                    {
                        "name": entry,
                        "source": "renovate-dashboard",
                        "old": None,
                        "new": None,
                        "location": f"issue #{issue.get('number', '?')}",
                        "url": issue.get("url"),
                        "status": (
                            "approved"
                            if checked.lower() == "x"
                            else "held"
                            if is_hold
                            else "observed"
                        ),
                        "reason": (
                            "unchecked dashboard item explicitly marked as a hold"
                            if explicit_hold and checked.lower() != "x"
                            else "unchecked item is awaiting Dependency Dashboard approval"
                            if awaiting_approval and checked.lower() != "x"
                            else None
                        ),
                    }
                )
            explicitly_empty = bool(
                re.search(
                    r"(?im)^\s*(?:no pending updates|no dependency updates|there are no dependency updates)\s*[.!]?\s*$",
                    body,
                )
            )
            if dependency_entries == 0 and not explicitly_empty:
                rows.append(
                    _error_row(
                        "renovate-dashboard",
                        "dependency dashboard",
                        "renovate-dashboard",
                        "canonical Dependency Dashboard #279 contained no definitive checklist entries",
                    )
                )
    return rows


_DASHBOARD_CHECKBOX = re.compile(r"^\s*-\s*\[([ xX])\]\s+(.+?)\s*$")
_DASHBOARD_ISSUE_NUMBER = 279
_DASHBOARD_ISSUE_URL = "https://github.com/ray-manaloto/dotfiles-v2/issues/279"
_DASHBOARD_HTML_COMMENT = re.compile(r"<!--.*?-->")
_DASHBOARD_CONTROL_COMMENT = re.compile(r"(?:manual job|rebase-all)", re.IGNORECASE)
_DASHBOARD_CONTROL_ENTRY = re.compile(
    r"(?:^|\b)(?:rebase(?:[- ]all)?|manual job)\b", re.IGNORECASE
)
_DASHBOARD_HOLD = re.compile(
    r"^(?:hold|held|keep current|do not update|skip(?: this)? update)\b",
    re.IGNORECASE,
)


def _resolver_error_code(returncode: int, stderr: str) -> str:
    if _resolver_filesystem_failure(stderr):
        return "ERR_IO_FAILURE"
    if _resolver_infrastructure_failure(returncode, stderr) or re.search(
        r"(?i)(FileNotFoundError|PermissionError|No such file or directory|cannot execute)",
        stderr,
    ):
        return "ERR_SUBPROCESS_FAILED"
    return "ERR_PRECONDITION_FAILED"


def _apt_structured_error_code(value: Any) -> str:
    code = value.value if hasattr(value, "value") else value
    return {
        "ERR_DOCKER_FAILED": "ERR_SUBPROCESS_FAILED",
        "ERR_RESOLVE_FAILED": "ERR_SUBPROCESS_FAILED",
        "ERR_INDEX_FAILED": "ERR_SUBPROCESS_FAILED",
        "ERR_PACKAGE_UNAVAILABLE": "ERR_PRECONDITION_FAILED",
        "ERR_IO_FAILURE": "ERR_IO_FAILURE",
        "ERR_CONFIG_PARSE": "ERR_PRECONDITION_FAILED",
        "ERR_INVALID_INPUT": "ERR_PRECONDITION_FAILED",
        "ERR_KEY_FINGERPRINT": "ERR_PRECONDITION_FAILED",
        "ERR_DOWNGRADE_REFUSED": "ERR_PRECONDITION_FAILED",
        "ERR_SNAPSHOT_STALE": "ERR_PRECONDITION_FAILED",
        "ERR_UNKNOWN": "ERR_PRECONDITION_FAILED",
    }.get(code, "ERR_PRECONDITION_FAILED")


def _apt_payload_infrastructure_failure(payload: dict[str, Any] | None) -> bool:
    if payload is None:
        return False
    errors = payload.get("errors")
    if not isinstance(errors, list):
        return False
    return any(
        isinstance(error, dict)
        and isinstance(error.get("code"), str)
        and _apt_structured_error_code(error["code"])
        in {"ERR_SUBPROCESS_FAILED", "ERR_IO_FAILURE"}
        for error in errors
    )


def _valid_apt_update_payload(payload: dict[str, Any] | None, returncode: int) -> bool:
    """Require the native deps:apt-pin response envelope before classifying an update."""
    if payload is None:
        return False
    try:
        response = AptPinResponse.model_validate(payload)
    except ValueError:
        return False
    return response.command == "deps:apt-pin" and response.rc == returncode


def _apt_payload_io_failure(payload: dict[str, Any]) -> bool:
    errors = payload.get("errors")
    return isinstance(errors, list) and any(
        isinstance(error, dict) and error.get("code") == "ERR_IO_FAILURE"
        for error in errors
    )


def _error_row(
    source: str,
    name: str,
    location: str,
    reason: str,
    *,
    error_code: str = "ERR_PRECONDITION_FAILED",
) -> dict[str, Any]:
    return {
        "name": name,
        "source": source,
        "old": None,
        "new": None,
        "location": location,
        "url": None,
        "status": "error",
        "reason": reason,
        "error_code": error_code,
    }


def discover(
    repo_root: Path,
    *,
    only: list[str] | None = None,
    exclude: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Discover uv updates, apt pin changes, and existing Renovate work."""
    root = repo_root.resolve()
    rows: list[dict[str, Any]] = []
    try:
        rows.extend(_uv_items(root, only=only, exclude=exclude))
    except Exception as exc:
        rows.append(
            _error_row(
                "uv-package",
                "uv discovery",
                "pyproject.toml",
                str(exc),
                error_code=_exception_error_code(exc),
            )
        )
    rows.extend(_apt_items(root))
    rows.extend(_renovate_rows(root))
    return rows


def apply(repo_root: Path, row: dict[str, Any]) -> None:
    """Apply one supported update through the source's existing tool."""
    root = repo_root.resolve()
    source = row.get("source")
    if source in {"uv-package", "uv-lock"}:
        apply_group(root, [row])
        return
    if source == "apt-pin":
        source_status = row.get("source_status", row.get("status"))
        if row.get("status") not in {
            "drifted",
            "skewed",
            "unavailable",
            "selected",
        } or source_status not in {"drifted", "skewed", "unavailable"}:
            raise ValueError(f"apt row is not an actionable update: {row.get('name')}")
        group = row.get("group")
        if group == "ubuntu":
            if row.get("aggregate") is not True:
                raise ValueError(
                    "Ubuntu apt pins require an explicit aggregate apt:ubuntu selection"
                )
            expected_snapshot = row.get("snapshot_current")
            if not isinstance(expected_snapshot, str) or not expected_snapshot:
                raise RuntimeError(
                    "Ubuntu apt plan is missing its signed snapshot identity"
                )
            if _apt_snapshot_id(root) != expected_snapshot:
                raise RuntimeError("Ubuntu APT::Snapshot changed since discovery")
            _run_ubuntu_apt_update(
                root,
                [
                    "mise",
                    "run",
                    "deps:apt-pin",
                    "--group",
                    "ubuntu",
                    "--repo",
                    str(root),
                    "--json",
                ],
            )
            _verify_apt_row(root, row)
            return
        package = str(row.get("package") or "")
        location = str(row.get("location") or "")
        if not package or not location:
            raise ValueError("apt pin row is missing its package or file path")
        _run_update(
            root,
            [
                "mise",
                "run",
                "deps:apt-pin",
                "--group",
                "llvm",
                "--package",
                package,
                "--file",
                location,
                "--repo",
                str(root),
                "--json",
            ],
        )
        _verify_apt_row(root, row)
        return
    raise ValueError(f"source {source!r} is informational and cannot be applied")


def _run_ubuntu_apt_update(repo: Path, command: list[str]) -> None:
    host_keyring = _ubuntu_host_keyring()
    if host_keyring.is_file():
        _run_update(
            repo,
            command,
            env_overrides={"DEPS_APT_PIN_KEYRING_UBUNTU": str(host_keyring)},
        )
        return

    with tempfile.TemporaryDirectory(prefix="deps-bulk-apt-apply-") as temporary:
        keyring = Path(temporary) / "ubuntu-archive-keyring.gpg"
        extraction_error = _extract_ubuntu_keyring(repo, keyring)
        if extraction_error:
            raise ResolverInfrastructureError(
                f"signed Ubuntu apt update cannot run: {extraction_error}"
            )
        _run_update(
            repo,
            command,
            env_overrides={"DEPS_APT_PIN_KEYRING_UBUNTU": str(keyring)},
        )


def _parse_arches(value: Any) -> dict[str, str]:
    if not isinstance(value, str):
        return {}
    versions: dict[str, str] = {}
    for part in value.split(","):
        match = re.fullmatch(r"\s*(amd64|arm64)=(.*?)\s*", part)
        if match and match.group(2):
            versions[match.group(1)] = match.group(2)
    return versions


_APT_SNAPSHOT = re.compile(
    r'^APT::Snapshot "(?P<id>[0-9]{8}T[0-9]{6}Z)";$', re.MULTILINE
)


def _apt_snapshot_id(repo: Path) -> str | None:
    path = repo / "unix/home/.config/mise/assets/container/apt-snapshot.conf"
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    match = _APT_SNAPSHOT.search(content)
    return match["id"] if match else None


def _verify_apt_row(repo: Path, row: dict[str, Any]) -> None:
    group = row.get("group")
    process, payload, strategy, note = _run_apt_check(
        repo, "direct", group=group if isinstance(group, str) else None
    )
    if strategy != "direct" or payload is None:
        raise ResolverInfrastructureError(
            "signed apt verification could not complete"
            + (f": {note}" if note else f" (exit {process.returncode})")
        )
    errors = payload.get("errors", [])
    if _apt_payload_io_failure(payload):
        raise ResolverFilesystemError(
            "signed apt verification reported a structured I/O failure"
        )
    if _apt_payload_infrastructure_failure(payload):
        raise ResolverInfrastructureError(
            "signed apt verification reported an infrastructure failure"
        )
    if process.returncode != 0:
        if _resolver_infrastructure_failure(process.returncode, process.stderr):
            raise ResolverInfrastructureError(
                f"signed apt resolver infrastructure failed with exit code {process.returncode}"
            )
        raise RuntimeError(
            f"signed apt verification exited {process.returncode}; selected group is not current"
        )
    if errors:
        raise RuntimeError("signed apt verification reported errors")
    snapshot = payload.get("snapshot")
    if group == "ubuntu":
        expected_snapshot = row.get("snapshot_target")
        if (
            not isinstance(snapshot, dict)
            or not isinstance(expected_snapshot, str)
            or snapshot.get("current") != expected_snapshot
            or _apt_snapshot_id(repo) != expected_snapshot
        ):
            raise RuntimeError(
                "signed apt verification did not confirm the planned snapshot"
            )
    members = row.get("members")
    if not isinstance(members, list):
        members = [row]
    observed = {
        (item.get("file_path"), item.get("package")): item
        for item in payload.get("items", [])
        if isinstance(item, dict)
        and isinstance(item.get("file_path"), str)
        and isinstance(item.get("package"), str)
    }
    expected_keys: set[tuple[str, str]] = set()
    for member in members:
        if not isinstance(member, dict):
            raise RuntimeError("selected apt update has an invalid aggregate member")
        package = str(member.get("package") or "")
        location = str(member.get("location") or "")
        expected = _parse_arches(member.get("new"))
        if package and location:
            expected_keys.add((location, package))
        actual_item = observed.get((location, package))
        if not package or not location or not expected or actual_item is None:
            raise RuntimeError(
                "signed apt verification did not return the selected package and file"
            )
        actual = {
            arch: str(actual_item.get(f"current_{arch}"))
            for arch in expected
            if actual_item.get(f"current_{arch}") is not None
        }
        if actual != expected or actual_item.get("status") != "current":
            raise RuntimeError(
                "signed apt verification did not confirm selected versions for "
                f"{package} in {location}"
            )
    if group == "ubuntu" and set(observed) != expected_keys:
        raise RuntimeError("signed apt verification found an unplanned Ubuntu pin set")


def _run_update(
    repo: Path, command: list[str], *, env_overrides: dict[str, str] | None = None
) -> None:
    env = _env()
    if env_overrides:
        env.update(env_overrides)
    if command[0] == "uv":
        with tempfile.TemporaryDirectory(prefix="deps-bulk-uv-apply-") as temporary:
            env = _uv_env(repo, Path(temporary))
            try:
                process = cancellation.run(
                    command,
                    cwd=repo,
                    env=env,
                    capture_output=True,
                    text=True,
                    stdin=subprocess.DEVNULL,
                    timeout=_COMMAND_TIMEOUT_SECONDS,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ResolverInfrastructureError(
                    f"uv resolver infrastructure failed ({type(exc).__name__})"
                ) from exc
    else:
        try:
            process = cancellation.run(
                command,
                cwd=repo,
                env=env,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=_COMMAND_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            if command[:3] == ["mise", "run", "deps:apt-pin"]:
                raise ResolverInfrastructureError(
                    f"apt-pin resolver infrastructure failed ({type(exc).__name__})"
                ) from exc
            raise
    apt_update = command[:3] == ["mise", "run", "deps:apt-pin"]
    if apt_update:
        payload = _json_payload(process.stdout or "")
        if not _valid_apt_update_payload(payload, process.returncode):
            raise ResolverInfrastructureError(
                "apt-pin update produced a missing or malformed structured response"
            )
        assert payload is not None
        if _apt_payload_io_failure(payload):
            raise ResolverFilesystemError(
                "apt-pin update reported a structured I/O failure"
            )
        if _apt_payload_infrastructure_failure(payload):
            raise ResolverInfrastructureError(
                "apt-pin update reported a structured infrastructure failure"
            )
    if process.returncode:
        if command[0] == "uv" and _resolver_filesystem_failure(
            f"{process.stdout or ''}\n{process.stderr or ''}"
        ):
            raise ResolverFilesystemError(
                f"uv resolver filesystem failure with exit code {process.returncode}"
            )
        if command[0] == "uv" and _resolver_infrastructure_failure(
            process.returncode, process.stderr
        ):
            raise ResolverInfrastructureError(
                f"uv resolver infrastructure failed with exit code {process.returncode}"
            )
        if command[:3] == [
            "mise",
            "run",
            "deps:apt-pin",
        ] and _resolver_infrastructure_failure(process.returncode, process.stderr):
            raise ResolverInfrastructureError(
                f"apt-pin resolver infrastructure failed with exit code {process.returncode}"
            )
        raise RuntimeError(f"{command[0]} update exited {process.returncode}")


def _resolver_infrastructure_failure(returncode: int, stderr: str) -> bool:
    return bool(
        returncode in {70, 75, 126, 127}
        or returncode < 0
        or _RESOLVER_TRANSPORT_FAILURE.search(stderr)
        or _TRANSIENT_HTTP_STATUS.search(stderr)
    )


def _resolver_filesystem_failure(stderr: str) -> bool:
    return bool(_RESOLVER_FILESYSTEM_FAILURE.search(stderr))
