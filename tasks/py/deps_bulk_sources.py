"""Dependency discovery adapters for sources with existing repository tooling."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

_LIB = (
    Path(__file__).resolve().parents[1]
    / ".."
    / "unix"
    / "home"
    / ".config"
    / "mise"
    / "lib"
)
_COMMAND_TIMEOUT_SECONDS = 180
_UBUNTU_HOST_KEYRING = Path("/usr/share/keyrings/ubuntu-archive-keyring.gpg")


class ResolverInfrastructureError(RuntimeError):
    """A uv command could not run because its execution or transport failed."""


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["MISE_AUTO_INSTALL"] = "0"
    return env


def _uv_items(repo: Path) -> list[dict[str, Any]]:
    if str(_LIB.resolve()) not in sys.path:
        sys.path.insert(0, str(_LIB.resolve()))

    from deps_audit.auditor import audit_dependencies
    from dotfiles_py.generated.deps_audit_schema import DepsAuditSourceKind

    response = audit_dependencies(
        repo,
        offline=False,
        sources={DepsAuditSourceKind.UV_PACKAGE},
    )
    pyproject = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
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
            }
        )
    for _error in response.errors:
        rows.append(
            {
                "name": "uv discovery",
                "source": "uv-package",
                "old": None,
                "new": None,
                "location": "pyproject.toml",
                "url": None,
                "status": "error",
                "reason": "uv package audit could not complete",
            }
        )
    rows.extend(_uv_lock_items(repo, pyproject))
    return rows


def _uv_lock_items(repo: Path, pyproject: dict[str, Any]) -> list[dict[str, Any]]:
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
        command = ["uv", "lock", "--upgrade", "--no-progress"]
        try:
            process = subprocess.run(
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
                )
            ]
        if process.returncode:
            return [
                _error_row(
                    "uv-lock",
                    "uv lock discovery",
                    "uv.lock",
                    f"uv lock --upgrade exited {process.returncode}",
                )
            ]
        old_packages = _locked_versions(
            tomllib.loads(lockfile.read_text(encoding="utf-8"))
        )
        new_packages = _locked_versions(
            tomllib.loads((scratch / "uv.lock").read_text(encoding="utf-8"))
        )

    rows: list[dict[str, Any]] = []
    for name in sorted(old_packages.keys() | new_packages.keys()):
        if _normalize_name(name) in direct_names:
            continue
        old_versions = old_packages.get(name, set())
        new_versions = new_packages.get(name, set())
        if old_versions == new_versions:
            continue
        if not old_versions or not new_versions:
            rows.append(
                _error_row(
                    "uv-lock",
                    f"uv lock dependency {name}",
                    "uv.lock",
                    "uv resolver added or removed a package; review the lock change explicitly",
                )
            )
            continue
        old = ", ".join(sorted(old_versions)) or None
        new = ", ".join(sorted(new_versions)) or None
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
            }
        )
    return rows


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
    """Isolate uv's project, home, cache and managed installs while keeping transport."""
    env = _env()
    for key in tuple(env):
        if key.startswith("UV_"):
            env.pop(key)
    home = scratch / "home"
    home.mkdir(parents=True, exist_ok=True)
    env.update(
        {
            "HOME": str(home),
            "XDG_CACHE_HOME": str(scratch / "xdg-cache"),
            "UV_PROJECT": str(repo.resolve()),
            "UV_CACHE_DIR": str(scratch / "uv-cache"),
            "UV_PROJECT_ENVIRONMENT": str(scratch / ".venv"),
            "UV_PYTHON_INSTALL_DIR": str(scratch / "uv-python"),
            "UV_TOOL_DIR": str(scratch / "uv-tools"),
            "UV_NO_SYNC": "1",
            "UV_PYTHON_DOWNLOADS": "never",
            "MISE_DATA_DIR": str(scratch / "mise-data"),
            "MISE_CONFIG_DIR": str(scratch / "mise-config"),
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


def _validate_uv_transaction(
    repo: Path,
    before_records: dict[str, list[str]],
    before_metadata: dict[str, Any],
    selected: dict[str, tuple[str, set[str], str | None, str]],
) -> None:
    after_records, after_versions = _uv_lock_state(repo)
    normalized_selected = {
        _normalize_name(name): data for name, data in selected.items()
    }
    normalized_after = {
        _normalize_name(name): versions for name, versions in after_versions.items()
    }
    for normalized_name, (
        package,
        expected,
        group,
        extras,
    ) in normalized_selected.items():
        actual = normalized_after.get(normalized_name, set())
        if actual != expected:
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

    before = _record_map(before_records)
    after = _record_map(after_records)
    changed = {
        name
        for name in before.keys() | after.keys()
        if before.get(name) != after.get(name) and name not in normalized_selected
    }
    if changed:
        names = ", ".join(sorted(changed))
        raise RuntimeError(f"uv update changed collateral lock records: {names}")
    if _uv_lock_metadata(repo) != before_metadata:
        raise RuntimeError("uv update changed collateral lock metadata")


_NO_PROJECT_REQUIREMENT = object()


def apply_group(repo_root: Path, rows: list[dict[str, Any]]) -> None:
    """Apply selected uv updates as one lock transaction, then verify the final set."""
    root = repo_root.resolve()
    if not rows:
        return
    selected: dict[str, tuple[str, set[str], Any, str]] = {}
    direct_rows: list[tuple[str, str, str | None, str]] = []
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
            direct_rows.append((package, next(iter(expected)), group, extras))
        selected[package] = (package, expected, group, extras)
        upgrade_names.append(package)

    before_records, _before_versions = _uv_lock_state(root)
    before_metadata = _uv_lock_metadata(root)
    for package, version, group, extras in direct_rows:
        requirement = package + (f"[{extras}]" if extras else "") + f"=={version}"
        command = [
            "uv",
            "add",
            "--frozen",
            "--no-sync",
            "--no-install-project",
            "--bounds",
            "exact",
        ]
        if group:
            command.extend(["--group", group])
        command.append(requirement)
        _run_update(root, command)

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
    _validate_uv_transaction(root, before_records, before_metadata, selected)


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
    process, payload, strategy, strategy_note = _run_apt_check(repo, "direct")
    if payload is None:
        return [
            _error_row(
                "apt-pin",
                "apt-pin discovery",
                "apt-pin",
                strategy_note
                or f"mise deps:apt-pin check produced no JSON (exit {process.returncode})",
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
            or item.get("status")
            not in {"current", "updated", "drifted", "skewed", "error", "unavailable"}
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
        group = item.get("group") or "ubuntu"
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
        if isinstance(error, dict):
            rows.append(
                _error_row(
                    "apt-pin",
                    "apt-pin discovery",
                    "apt-pin",
                    str(
                        error.get("message")
                        or f"apt-pin check reported {error.get('code') or 'an error'}"
                    ),
                )
            )
        else:
            rows.append(
                _error_row(
                    "apt-pin",
                    "apt-pin discovery",
                    "apt-pin",
                    "apt-pin check returned a malformed error entry",
                )
            )
    if strategy == "container":
        resolver_status = "observed" if ubuntu_members else "unknown"
        rows.append(
            {
                "name": "apt-pin resolver",
                "source": "apt-pin",
                "old": None,
                "new": None,
                "location": "Ubuntu archive indexes",
                "url": None,
                "status": resolver_status,
                "source_status": resolver_status,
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


def _run_apt_check(
    repo: Path, resolver: str, *, group: str | None = None
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any] | None, str, str | None]:
    if resolver != "direct":
        process, payload = _run_apt_check_command(repo, resolver, group=group)
        return process, payload, resolver, None

    host_keyring = _UBUNTU_HOST_KEYRING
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
        process = subprocess.run(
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
        process = subprocess.run(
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
        process = subprocess.run(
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
        return None, f"gh command could not run ({type(exc).__name__})"
    if process.returncode:
        return (
            None,
            f"gh {' '.join(args[:2])} failed with exit code {process.returncode}",
        )
    try:
        return json.loads(process.stdout), None
    except json.JSONDecodeError:
        return None, "gh returned invalid JSON"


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
            _error_row("renovate-pr", "open Renovate PRs", "renovate-pr", error)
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

    issues, error = _gh_json(
        repo,
        [
            "issue",
            "list",
            "--state",
            "open",
            "--search",
            'in:title "Dependency Dashboard"',
            "--limit",
            "1000",
            "--json",
            "number,title,url,body",
        ],
    )
    if error:
        rows.append(
            _error_row(
                "renovate-dashboard",
                "dependency dashboard",
                "renovate-dashboard",
                error,
            )
        )
    elif not isinstance(issues, list):
        rows.append(
            _error_row(
                "renovate-dashboard",
                "dependency dashboard",
                "renovate-dashboard",
                "gh returned an invalid issue list",
            )
        )
    else:
        if len(issues) >= 1000:
            rows.append(
                _error_row(
                    "renovate-dashboard",
                    "dependency dashboard",
                    "renovate-dashboard",
                    "gh issue list reached the 1000-item limit; inventory may be truncated",
                )
            )
        for issue in issues:
            if (
                not isinstance(issue, dict)
                or not isinstance(issue.get("number"), int)
                or not isinstance(issue.get("title"), str)
                or not isinstance(issue.get("url"), str)
                or not isinstance(issue.get("body"), str)
            ):
                rows.append(
                    _error_row(
                        "renovate-dashboard",
                        "dependency dashboard",
                        "renovate-dashboard",
                        "gh returned a malformed dashboard issue",
                    )
                )
                continue
            if issue["title"].strip().casefold() != "dependency dashboard":
                rows.append(
                    _error_row(
                        "renovate-dashboard",
                        "dependency dashboard",
                        "renovate-dashboard",
                        "search result did not identify the Dependency Dashboard",
                    )
                )
                continue
            body = issue["body"]
            awaiting_approval = False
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
                if not entry or _DASHBOARD_CONTROL_ENTRY.match(entry):
                    continue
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
    return rows


_DASHBOARD_CHECKBOX = re.compile(r"^\s*-\s*\[([ xX])\]\s+(.+?)\s*$")
_DASHBOARD_HTML_COMMENT = re.compile(r"<!--.*?-->")
_DASHBOARD_CONTROL_COMMENT = re.compile(r"(?:manual job|rebase-all)", re.IGNORECASE)
_DASHBOARD_CONTROL_ENTRY = re.compile(
    r"(?:^|\b)(?:rebase(?:[- ]all)?|manual job)\b", re.IGNORECASE
)
_DASHBOARD_HOLD = re.compile(
    r"^(?:hold|held|keep current|do not update|skip(?: this)? update)\b",
    re.IGNORECASE,
)


def _error_row(source: str, name: str, location: str, reason: str) -> dict[str, Any]:
    return {
        "name": name,
        "source": source,
        "old": None,
        "new": None,
        "location": location,
        "url": None,
        "status": "error",
        "reason": reason,
    }


def discover(repo_root: Path) -> list[dict[str, Any]]:
    """Discover uv updates, apt pin changes, and existing Renovate work."""
    root = repo_root.resolve()
    rows: list[dict[str, Any]] = []
    try:
        rows.extend(_uv_items(root))
    except Exception as exc:
        rows.append(
            _error_row("uv-package", "uv discovery", "pyproject.toml", str(exc))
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
            ],
        )
        _verify_apt_row(root, row)
        return
    raise ValueError(f"source {source!r} is informational and cannot be applied")


def _run_ubuntu_apt_update(repo: Path, command: list[str]) -> None:
    host_keyring = _UBUNTU_HOST_KEYRING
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
            raise RuntimeError(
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
    except OSError:
        return None
    match = _APT_SNAPSHOT.search(content)
    return match["id"] if match else None


def _verify_apt_row(repo: Path, row: dict[str, Any]) -> None:
    group = row.get("group")
    process, payload, strategy, note = _run_apt_check(
        repo, "direct", group=group if isinstance(group, str) else None
    )
    if strategy != "direct" or payload is None:
        raise RuntimeError(
            "signed apt verification could not complete"
            + (f": {note}" if note else f" (exit {process.returncode})")
        )
    if process.returncode != 0:
        raise RuntimeError(
            f"signed apt verification exited {process.returncode}; selected group is not current"
        )
    errors = payload.get("errors", [])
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
                process = subprocess.run(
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
        process = subprocess.run(
            command,
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=_COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
    if process.returncode:
        if command[0] == "uv" and (
            process.returncode in {70, 75, 126, 127}
            or process.returncode < 0
            or re.search(
                r"(?i)(proxy|certificate|tls|timed?\s*out|connection|network|dns|name resolution)",
                process.stderr,
            )
        ):
            raise ResolverInfrastructureError(
                f"uv resolver infrastructure failed with exit code {process.returncode}"
            )
        raise RuntimeError(f"{command[0]} update exited {process.returncode}")
