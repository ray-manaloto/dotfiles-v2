"""Reconcile mise candidates with every configured tool and committed lock."""

from __future__ import annotations

import json
import platform
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

CONFIG_RELATIVE = Path("unix/home/.config/mise")
_CONFIG_FILE = re.compile(r"config(?:\.([A-Za-z0-9_-]+))?\.toml\Z")
_LOCK_FILE = re.compile(r"mise(?:\.([A-Za-z0-9_-]+))?\.lock\Z")
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_IMMUTABLE_CPP_STANDARD = "pypi:ray-manaloto/cpp-standard#subdirectory=python/repo"


def _json_toml(path: Path) -> dict[str, Any]:
    try:
        value = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"cannot read mise inventory file {path.name}: {exc}") from exc
    return value


def _inventory(config_dir: Path) -> dict[str, dict[str, Any]]:
    """Read every configured request and committed lock without host filtering."""
    records: dict[str, dict[str, Any]] = {}
    for config in sorted(config_dir.glob("config*.toml")):
        match = _CONFIG_FILE.fullmatch(config.name)
        if match is None:
            continue
        if config.is_symlink() or not config.is_file():
            raise ValueError(f"refusing linked or non-file mise config: {config.name}")
        env_name = match[1] or ""
        document = _json_toml(config)
        tools = document.get("tools", {})
        if not isinstance(tools, dict):
            continue
        for raw_name, spec in tools.items():
            name = str(raw_name)
            request = (
                str(spec.get("version") or "")
                if isinstance(spec, dict)
                else str(spec or "")
            )
            os_scope = spec.get("os", []) if isinstance(spec, dict) else []
            if not isinstance(os_scope, list):
                os_scope = []
            records.setdefault(
                f"{env_name}\0{name}",
                {
                    "name": name,
                    "environment": env_name,
                    "request": request,
                    "location": str(CONFIG_RELATIVE / config.name),
                    "os": [str(value) for value in os_scope],
                    "config_file": config.name,
                    "lock_version": "",
                    "backend": "",
                    "lock_location": "",
                },
            )

    for lock in sorted(config_dir.glob("mise*.lock")):
        match = _LOCK_FILE.fullmatch(lock.name)
        if match is None or lock.is_symlink() or not lock.is_file():
            continue
        env_name = match[1] or ""
        document = _json_toml(lock)
        tools = document.get("tools", {})
        if not isinstance(tools, dict):
            continue
        for raw_name, entries in tools.items():
            if not isinstance(entries, list):
                continue
            name = str(raw_name)
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                key = f"{env_name}\0{name}"
                record = records.setdefault(
                    key,
                    {
                        "name": name,
                        "environment": env_name,
                        "request": "",
                        "location": str(CONFIG_RELATIVE / lock.name),
                        "os": [],
                        "config_file": "",
                        "lock_version": "",
                        "backend": "",
                        "lock_location": "",
                    },
                )
                version = entry.get("version")
                backend = entry.get("backend")
                if version and not record["lock_version"]:
                    record["lock_version"] = str(version)
                if backend and not record["backend"]:
                    record["backend"] = str(backend)
                record["lock_location"] = str(CONFIG_RELATIVE / lock.name)
    return records


def _major(old: str, new: str) -> bool:
    old_match = re.match(r"^v?(\d+)\.", old)
    new_match = re.match(r"^v?(\d+)\.", new)
    return bool(old_match and new_match and old_match[1] != new_match[1])


def _host_os() -> str:
    return "macos" if sys.platform == "darwin" else platform.system().lower()


def _is_host_only(record: dict[str, Any], host_os: str) -> bool:
    scopes = record.get("os", [])
    if scopes and not any(str(scope).split("/", 1)[0] == host_os for scope in scopes):
        return True
    return bool(
        host_os != "linux"
        and record.get("environment") in {"pc", "container"}
        and record.get("config_file")
    )


def _release_url(backend: str, name: str) -> str:
    source, separator, identifier = backend.partition(":")
    if not separator:
        return ""
    if source in {"github", "aqua", "asdf", "ubi"}:
        project = identifier.removeprefix("github.com/").split("[", 1)[0]
        if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", project):
            return f"https://github.com/{project}/releases"
    if source == "npm":
        package = identifier.split("[", 1)[0]
        if package and not any(char in package for char in " <>\r\n"):
            return f"https://www.npmjs.com/package/{package}"
    if source == "pypi":
        package = identifier.split("#", 1)[0]
        if package and not any(char in package for char in " <>\r\n"):
            return f"https://pypi.org/project/{package}/"
    if name.startswith("github:"):
        project = name.split(":", 1)[1]
        if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", project):
            return f"https://github.com/{project}/releases"
    return ""


def _query_environment(
    config_dir: Path,
    env_name: str,
    records: list[dict[str, Any]],
    mise_bin: str,
    isolated_config: Callable[
        [Path, str, str],
        AbstractContextManager[tuple[Path, dict[str, str]]],
    ],
) -> tuple[list[dict[str, Any]], str | None]:
    if not records:
        return [], None
    try:
        with isolated_config(config_dir, env_name, "deps-bulk-inventory-") as (
            scratch,
            env,
        ):
            for record in records:
                scopes = record.get("os", [])
                host_os = _host_os()
                if (
                    not scopes
                    or any(str(scope).split("/", 1)[0] == host_os for scope in scopes)
                    or not record.get("config_file")
                ):
                    continue
                config_path = scratch / str(record["config_file"])
                key = f"tools.{json.dumps(record['name'])}.os"
                command = [
                    mise_bin,
                    "config",
                    "set",
                    "--file",
                    str(config_path),
                    "--append",
                    key,
                    host_os,
                ]
                try:
                    process = subprocess.run(
                        command,
                        cwd=scratch,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    return [], f"cannot widen isolated mise OS selector: {exc}"
                if process.returncode:
                    detail = (process.stderr or process.stdout).strip().splitlines()
                    return [], (
                        "mise config set could not widen isolated OS selector: "
                        + " | ".join(detail[-3:])
                    )

            names = sorted({str(record["name"]) for record in records})
            rows: list[dict[str, Any]] = []
            for use_bump in (False, True):
                command = [mise_bin, "outdated", "--global"]
                if use_bump:
                    command.append("--bump")
                command.extend(names)
                command.append("--json")
                try:
                    process = subprocess.run(
                        command,
                        cwd=scratch,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=180,
                        check=False,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    return [], f"cannot run mise outdated inventory: {exc}"
                if process.returncode:
                    detail = (process.stderr or process.stdout).strip().splitlines()
                    return [], (
                        f"mise outdated inventory exited {process.returncode}: "
                        + " | ".join(detail[-3:])
                    )
                try:
                    payload = json.loads(process.stdout)
                except json.JSONDecodeError as exc:
                    return [], f"mise outdated inventory returned invalid JSON: {exc}"
                if not isinstance(payload, dict):
                    return [], "mise outdated inventory JSON must be an object"
                for name, item in payload.items():
                    if not isinstance(item, dict):
                        return [], f"mise outdated entry for {name} is not an object"
                    requested = str(item.get("requested") or "")
                    current = str(item.get("current") or "")
                    latest = str(item.get("latest") or "")
                    bump_request = str(item.get("bump") or "")
                    old = requested or current
                    if not latest or not old or old == latest:
                        continue
                    source = item.get("source")
                    location = (
                        str(source.get("path"))
                        if isinstance(source, dict) and source.get("path")
                        else ""
                    )
                    rows.append(
                        {
                            "name": str(name),
                            "source": "mise-tool",
                            "old": old,
                            "new": latest,
                            "requested": requested,
                            "current": current,
                            "request_after": bump_request if use_bump else "",
                            "environment": env_name,
                            "location": location,
                            "url": str(
                                item.get("url") or item.get("release_url") or ""
                            ),
                            "status": "candidate",
                            "major": _major(old, latest),
                            "requires_bump": use_bump,
                            "candidate_kind": "bump" if use_bump else "in-range",
                        }
                    )
            return rows, None
    except (OSError, ValueError) as exc:
        return [], str(exc)


def _immutable_observation(record: dict[str, Any]) -> dict[str, Any] | None:
    if record["name"] != _IMMUTABLE_CPP_STANDARD:
        return None
    version = str(record["lock_version"] or record["request"])
    if not _SHA.fullmatch(version):
        return None
    return {
        "name": _IMMUTABLE_CPP_STANDARD,
        "source": "mise-tool",
        "old": version,
        "new": version,
        "location": record["location"],
        "environment": record["environment"],
        "url": "https://github.com/ray-manaloto/cpp-standard/commits/" + version,
        "status": "observed",
        "source_status": "observed",
        "reason": "immutable git revision retained; do not replace with a mutable tag",
    }


def reconcile(
    root: Path,
    rows: list[dict[str, Any]],
    mise_bin: str,
    isolated_config: Callable[
        [Path, str, str],
        AbstractContextManager[tuple[Path, dict[str, str]]],
    ],
) -> list[dict[str, Any]]:
    """Add candidates omitted from the broad scan and enrich rows from lock backends.

    Queries use isolated HOME/config/data/cache/state directories. The exact git
    SHA pin for cpp-standard is deliberately emitted as an observation and never
    passed to an update query.
    """
    config_dir = Path(root) / CONFIG_RELATIVE
    if not config_dir.is_dir():
        return rows
    inventory = _inventory(config_dir)
    records = list(inventory.values())
    immutable_by_key = {
        (record["name"], record["environment"]): observation
        for record in records
        if (observation := _immutable_observation(record)) is not None
    }
    backends = {
        record["name"]: record["backend"] for record in records if record.get("backend")
    }
    for row in rows:
        immutable = immutable_by_key.get(
            (str(row.get("name", "")), str(row.get("environment", "")))
        )
        if immutable is not None:
            row.update(immutable)
        if not row.get("url"):
            backend = backends.get(str(row.get("name", "")), "")
            url = _release_url(backend, str(row.get("name", "")))
            if url:
                row["url"] = url

    existing = {
        (
            str(row.get("name", "")),
            str(row.get("environment", "")),
            str(row.get("candidate_kind", "")),
        )
        for row in rows
        if row.get("source") == "mise-tool"
        and row.get("status") in {"candidate", "selected", "applied"}
    }
    grouped: dict[str, list[dict[str, Any]]] = {}
    host_os = _host_os()
    for record in records:
        observation = _immutable_observation(record)
        if observation is not None:
            identity = (observation["name"], observation["environment"], "observed")
            if identity not in existing:
                rows.append(observation)
                existing.add(identity)
            continue
        env_name = str(record["environment"])
        if not record.get("config_file") or _is_host_only(record, host_os):
            grouped.setdefault(env_name, []).append(record)

    supplements: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    failed_environments = {
        str(row.get("environment", ""))
        for row in rows
        if row.get("source") == "mise-tool" and row.get("status") == "error"
    }
    for env_name, env_records in sorted(grouped.items()):
        if env_name in failed_environments:
            continue
        missing = [
            record
            for record in env_records
            if (record["name"], env_name, "") not in existing
            and (record["name"], env_name, "in-range") not in existing
            and (record["name"], env_name, "bump") not in existing
        ]
        if not missing:
            continue
        found, error = _query_environment(
            config_dir, env_name, missing, mise_bin, isolated_config
        )
        if error:
            errors.append(
                {
                    "name": "mise",
                    "source": "mise-tool",
                    "old": "",
                    "new": "",
                    "location": str(CONFIG_RELATIVE),
                    "environment": env_name,
                    "url": "",
                    "status": "error",
                    "source_status": "error",
                    "reason": error,
                }
            )
            continue
        by_name = {str(record["name"]): record for record in missing}
        for row in found:
            record = by_name.get(str(row["name"]))
            if record is None:
                continue
            row["location"] = record["location"]
            row["url"] = _release_url(str(record.get("backend") or ""), row["name"])
            identity = (row["name"], env_name, row["candidate_kind"])
            if identity not in existing:
                supplements.append(row)
                existing.add(identity)
    rows.extend(supplements)
    rows.extend(errors)
    return rows
