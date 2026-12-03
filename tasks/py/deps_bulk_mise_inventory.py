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
_VERSION_PARTS = re.compile(r"^[v=\s]*(\d+(?:\.\d+)*)(.*)$")
_DATE_VERSION = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_IMMUTABLE_CPP_STANDARD = "pypi:ray-manaloto/cpp-standard#subdirectory=python/repo"
_IMPLEMENTATION_ROOT = Path(__file__).resolve().parents[2]
_TASKS_PY = Path(__file__).resolve().parent
if str(_TASKS_PY) not in sys.path:
    sys.path.insert(0, str(_TASKS_PY))
import deps_bulk_cancel as cancellation  # noqa: E402
from deps_bulk_mise import _validated_global_config_paths  # noqa: E402

_GENERATED_LIB = _IMPLEMENTATION_ROOT / "unix/home/.config/mise/lib"
if str(_GENERATED_LIB) not in sys.path:
    sys.path.insert(0, str(_GENERATED_LIB))
from deps_audit.auditor import (  # noqa: E402
    _http_head_exists as _tailscale_http_head_exists,
)
from deps_audit.auditor import (  # noqa: E402
    _tailscale_channel,
    _tailscale_channel_latest,
    _tailscale_tarball_available,
)


def _json_toml(path: Path) -> dict[str, Any]:
    try:
        value = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"cannot read mise inventory file {path.name}: {exc}") from exc
    return value


def _inventory(config_dir: Path) -> dict[str, dict[str, Any]]:
    """Read every configured request and committed lock without host filtering."""
    records: dict[str, dict[str, Any]] = {}
    for config in _validated_global_config_paths(config_dir, environments=True):
        relative_config = config.relative_to(config_dir)
        match = (
            _CONFIG_FILE.fullmatch(config.name)
            if relative_config.parent == Path(".")
            else None
        )
        if config.is_symlink() or not config.is_file():
            raise ValueError(
                f"refusing linked or non-file mise config: {relative_config}"
            )
        env_name = match[1] or "" if match else ""
        document = _json_toml(config)
        tools = document.get("tools", {})
        if not isinstance(tools, dict):
            raise ValueError(f"invalid tools table in {config.name}")
        for raw_name, spec in tools.items():
            name = str(raw_name)
            if isinstance(spec, dict):
                request_value = spec.get("version", "")
                if not isinstance(request_value, str):
                    raise ValueError(
                        f"invalid version request for {name} in {config.name}"
                    )
                request = request_value
            elif isinstance(spec, str):
                request = spec
            else:
                raise ValueError(f"invalid tool request for {name} in {config.name}")
            os_scope = spec.get("os", []) if isinstance(spec, dict) else []
            if isinstance(os_scope, str):
                os_scope = [os_scope]
            if not isinstance(os_scope, list) or any(
                not isinstance(value, str) for value in os_scope
            ):
                raise ValueError(f"invalid os restriction for {name} in {config.name}")
            platform_scope = spec.get("platforms", {}) if isinstance(spec, dict) else {}
            if not isinstance(platform_scope, dict) or any(
                not isinstance(value, str) for value in platform_scope
            ):
                raise ValueError(
                    f"invalid platform asset override for {name} in {config.name}"
                )
            arch_scope = spec.get("arch", []) if isinstance(spec, dict) else []
            if isinstance(arch_scope, str):
                arch_scope = [arch_scope]
            if not isinstance(arch_scope, list) or any(
                not isinstance(value, str) for value in arch_scope
            ):
                raise ValueError(
                    f"invalid arch restriction for {name} in {config.name}"
                )
            records[f"{env_name}\0{name}"] = {
                "name": name,
                "environment": env_name,
                "request": request,
                "location": str(CONFIG_RELATIVE / relative_config),
                "os": [str(value) for value in os_scope],
                "arch": [str(value) for value in arch_scope],
                "platform_sources": {
                    str(platform): {
                        key: str(platform_spec[key])
                        for key in ("url", "checksum_url")
                        if isinstance(platform_spec, dict)
                        and isinstance(platform_spec.get(key), str)
                    }
                    for platform, platform_spec in (
                        spec.get("platforms", {}).items()
                        if isinstance(spec, dict)
                        and isinstance(spec.get("platforms"), dict)
                        else []
                    )
                },
                "config_file": relative_config.as_posix(),
                "lock_version": "",
                "backend": "",
                "lock_location": "",
            }

    for lock in sorted(config_dir.glob("mise*.lock")):
        match = _LOCK_FILE.fullmatch(lock.name)
        if match is None or lock.is_symlink() or not lock.is_file():
            continue
        env_name = match[1] or ""
        document = _json_toml(lock)
        tools = document.get("tools", {})
        if not isinstance(tools, dict):
            raise ValueError(f"invalid tools table in {lock.name}")
        for raw_name, entries in tools.items():
            if not isinstance(entries, list):
                raise ValueError(
                    f"invalid tool entry for {raw_name} in {lock.name}: expected an array"
                )
            name = str(raw_name)
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError(
                        f"invalid lock record for {name} in {lock.name}: expected an object"
                    )
                key = f"{env_name}\0{name}"
                inherited = records.get(f"\0{name}") if env_name else None
                record = records.setdefault(
                    key,
                    {
                        **inherited,
                        "environment": env_name,
                        "lock_version": "",
                        "backend": "",
                        "lock_location": "",
                    }
                    if inherited is not None
                    else {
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
    # vcpkg and several GitHub releases use calendar dates as their versions.
    if _DATE_VERSION.fullmatch(old) and _DATE_VERSION.fullmatch(new):
        return False
    old_match = re.match(r"^v?(\d+)\.", old)
    new_match = re.match(r"^v?(\d+)\.", new)
    if old_match and new_match:
        return old_match[1] != new_match[1]
    return not _same_version(old, new)


def _numeric_version(value: str) -> tuple[int, ...]:
    match = re.fullmatch(r"\d+(?:\.\d+)+", value)
    if match is None:
        return ()
    return tuple(int(part) for part in value.split("."))


def _same_version(old: str, new: str) -> bool:
    """Compare numeric versions while preserving date and prerelease suffixes."""
    old_match = _VERSION_PARTS.fullmatch(old)
    new_match = _VERSION_PARTS.fullmatch(new)
    if not old_match or not new_match:
        return old == new
    if old_match.group(2) != new_match.group(2):
        return False
    old_parts = tuple(int(part) for part in old_match.group(1).split("."))
    new_parts = tuple(int(part) for part in new_match.group(1).split("."))
    width = max(len(old_parts), len(new_parts))
    return old_parts + (0,) * (width - len(old_parts)) == new_parts + (0,) * (
        width - len(new_parts)
    )


def _host_os() -> str:
    return "macos" if sys.platform == "darwin" else platform.system().lower()


def _host_arch() -> str:
    machine = platform.machine().lower()
    if machine in {"aarch64", "arm64"}:
        return "arm64"
    if machine in {"x86_64", "amd64"}:
        return "x64"
    return machine


def _is_host_only(record: dict[str, Any], host_os: str) -> bool:
    scopes = record.get("os", [])
    host_arch = _host_arch()

    def matches(scope: str) -> bool:
        normalized = _normalize_platform(scope)
        host_platform = _normalize_platform(f"{host_os}/{host_arch}")
        return normalized in (host_platform, host_os)

    if scopes and not any(matches(str(scope)) for scope in scopes):
        return True
    arch_scopes = {_normalize_platform(str(value)) for value in record.get("arch", [])}
    if arch_scopes and host_arch not in arch_scopes:
        return True
    return bool(
        host_os != "linux"
        and record.get("environment") in {"pc", "container"}
        and record.get("config_file")
    )


def _normalize_platform(value: str) -> str:
    normalized = value.lower().replace("/", "-").replace("darwin", "macos")
    return normalized.replace("amd64", "x64").replace("aarch64", "arm64")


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


def tailscale_urls(channel: str, version: str) -> dict[str, dict[str, str]]:
    """Build the canonical archive and checksum URLs for supported channels."""
    if channel not in {"stable", "release-candidate", "unstable"}:
        raise ValueError(f"unsupported Tailscale channel: {channel}")
    return {
        "linux-arm64": {
            "url": f"https://pkgs.tailscale.com/{channel}/tailscale_{version}_arm64.tgz",
            "checksum_url": f"https://pkgs.tailscale.com/{channel}/tailscale_{version}_arm64.tgz.sha256",
        },
        "linux-x64": {
            "url": f"https://pkgs.tailscale.com/{channel}/tailscale_{version}_amd64.tgz",
            "checksum_url": f"https://pkgs.tailscale.com/{channel}/tailscale_{version}_amd64.tgz.sha256",
        },
    }


def tailscale_channel_from_spec(spec: dict[str, Any]) -> str | None:
    """Validate archive/checksum URLs with deps_audit's channel parser."""
    channel = _tailscale_channel(spec)
    if channel is None:
        return None
    expected = {"linux-arm64": "arm64", "linux-x64": "amd64"}
    sources = spec.get("platforms", {})
    if not isinstance(sources, dict) or set(sources) != set(expected):
        return None
    for platform_name, arch in expected.items():
        source = sources.get(platform_name)
        if not isinstance(source, dict):
            return None
        archive = (
            f"https://pkgs.tailscale.com/{channel}/tailscale_"
            f"{spec.get('version')}_{arch}.tgz"
        )
        if (
            source.get("url") != archive
            or source.get("checksum_url") != f"{archive}.sha256"
        ):
            return None
    return channel


def _tailscale_source_channel(record: dict[str, Any]) -> str | None:
    """Validate the configured archive and checksum URLs for both Linux arches."""
    return tailscale_channel_from_spec(
        {
            "version": record.get("request"),
            "platforms": record.get("platform_sources", {}),
        }
    )


def _tailscale_candidate(record: dict[str, Any]) -> dict[str, Any]:
    """Use deps_audit's native channel inventory for the exact HTTP backend pin."""
    old = str(record.get("request") or "")
    base = {
        "name": str(record["name"]),
        "source": "mise-tool",
        "old": old,
        "new": old,
        "config_request": old,
        "resolved_version": old,
        "environment": str(record.get("environment") or ""),
        "location": str(record.get("location") or ""),
        "url": "",
        "candidate_kind": "in-range",
        "requires_bump": False,
        "major": False,
    }
    channel = _tailscale_source_channel(record)
    if channel is None:
        return {
            **base,
            "status": "unknown",
            "source_status": "unknown",
            "reason": "Tailscale config must have matching archive and .sha256 URLs for both Linux architectures and one channel",
        }
    base["url"] = f"https://pkgs.tailscale.com/{channel}/"
    latest = _tailscale_channel_latest(channel)
    if latest is None:
        return {
            **base,
            "status": "unknown",
            "source_status": "unknown",
            "reason": f"could not read {channel} Tailscale listing with both platform archives",
        }
    archive_status = _tailscale_tarball_available(latest, channel)
    if archive_status is None:
        return {
            **base,
            "status": "unknown",
            "source_status": "unknown",
            "reason": f"could not verify both {channel} Tailscale platform archives",
        }
    if not archive_status:
        return {
            **base,
            "status": "held",
            "source_status": "held",
            "reason": f"upstream pkgs.tailscale.com {channel} archive unavailable for {latest}; held at {old}",
        }
    checksum_urls = [
        fields["checksum_url"] for fields in tailscale_urls(channel, latest).values()
    ]
    checksum_results = [_tailscale_http_head_exists(url) for url in checksum_urls]
    if any(result is None for result in checksum_results):
        return {
            **base,
            "status": "unknown",
            "source_status": "unknown",
            "reason": f"could not verify both {channel} Tailscale checksum sidecars",
        }
    if not all(checksum_results):
        return {
            **base,
            "status": "held",
            "source_status": "held",
            "reason": f"upstream pkgs.tailscale.com {channel} checksum sidecar unavailable for {latest}; held at {old}",
        }
    if _same_version(old, latest):
        return {
            **base,
            "status": "current",
            "source_status": "current",
            "reason": "Tailscale pin matches its configured channel",
        }
    old_version = _numeric_version(old)
    latest_version = _numeric_version(latest)
    if not old_version or not latest_version:
        return {
            **base,
            "status": "unknown",
            "source_status": "unknown",
            "reason": "Tailscale configured and channel versions must be numeric dotted versions",
        }
    if old_version > latest_version:
        return {
            **base,
            "status": "current",
            "source_status": "current",
            "reason": f"configured channel archive {latest} is older than pinned {old}",
        }
    return {
        **base,
        "new": latest,
        "resolved_version": latest,
        "bump_request": latest,
        "request_after": latest,
        "candidate_kind": "bump",
        "requires_bump": True,
        "major": _major(old, latest),
        "status": "candidate",
    }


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
                host_os = _host_os()
                if not _is_host_only(record, host_os) or not record.get("config_file"):
                    continue
                config_path = scratch / str(record["config_file"])
                key_prefix = f"tools.{json.dumps(record['name'])}"
                arch_scopes = record.get("arch", [])
                if arch_scopes and _host_arch() not in {
                    _normalize_platform(str(value)) for value in arch_scopes
                }:
                    arch_key = f"{key_prefix}.arch"
                    arch_command = [
                        mise_bin,
                        "config",
                        "set",
                        "--file",
                        str(config_path),
                        "--append",
                        arch_key,
                        _host_arch(),
                    ]
                    try:
                        arch_process = cancellation.run(
                            arch_command,
                            cwd=scratch,
                            env=env,
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            timeout=30,
                            check=False,
                        )
                    except (OSError, subprocess.SubprocessError) as exc:
                        return (
                            [],
                            f"cannot widen isolated mise arch selector ({type(exc).__name__})",
                        )
                    if arch_process.returncode:
                        return (
                            [],
                            "mise config set could not widen isolated arch selector",
                        )
                # `platforms` is a map of per-platform source overrides in mise.
                # It does not limit the resolver to those platforms. The isolated
                # query below uses the native host while preserving that map.
                os_key = f"{key_prefix}.os"
                os_value = f"{host_os}/{_host_arch()}"
                command = [
                    mise_bin,
                    "config",
                    "set",
                    "--file",
                    str(config_path),
                    "--append",
                    os_key,
                    os_value,
                ]
                try:
                    process = cancellation.run(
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
                    return [], (
                        f"cannot widen isolated mise OS selector ({type(exc).__name__})"
                    )
                if process.returncode:
                    return [], (
                        "mise config set could not widen isolated OS selector: "
                        f"exit {process.returncode}"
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
                    process = cancellation.run(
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
                    return [], (
                        f"cannot run mise outdated inventory ({type(exc).__name__})"
                    )
                if process.returncode:
                    return [], (f"mise outdated inventory exited {process.returncode}")
                try:
                    payload = json.loads(process.stdout)
                except json.JSONDecodeError as exc:
                    return [], f"mise outdated inventory returned invalid JSON: {exc}"
                if not isinstance(payload, dict):
                    return [], "mise outdated inventory JSON must be an object"
                for name, item in payload.items():
                    if not isinstance(item, dict):
                        return [], f"mise outdated entry for {name} is not an object"
                    for field in ("requested", "current", "latest", "bump"):
                        value = item.get(field)
                        if value is not None and not isinstance(value, str):
                            return (
                                [],
                                f"mise outdated entry for {name} has invalid {field}",
                            )
                    requested = item.get("requested") or ""
                    current = item.get("current") or ""
                    latest = item.get("latest") or ""
                    bump_request = item.get("bump") or ""
                    old = requested or current
                    if not latest or not old:
                        return (
                            [],
                            f"mise outdated entry for {name} is missing old or latest",
                        )
                    if _same_version(old, latest):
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
                            "config_request": requested or current,
                            "resolved_version": latest,
                            "bump_request": bump_request if use_bump else "",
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
    if (
        _is_shared_config_file(str(record.get("config_file") or ""))
        and record["environment"]
    ):
        return None
    version = str(record["request"] or record["lock_version"])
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


def _is_shared_config_file(config_file: str) -> bool:
    """Whether a config declaration applies to every mise environment."""
    path = Path(config_file)
    return config_file == "config.toml" or path.parts[:1] == ("conf.d",)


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
    try:
        inventory = _inventory(config_dir)
    except ValueError as exc:
        rows.append(
            {
                "name": "mise inventory",
                "source": "mise-tool",
                "old": "",
                "new": "",
                "location": str(CONFIG_RELATIVE),
                "environment": "",
                "url": "",
                "status": "error",
                "source_status": "error",
                "reason": str(exc),
            }
        )
        return rows
    records = list(inventory.values())
    tailscale_records = [
        record
        for record in records
        if record.get("name") == "http:tailscale" and record.get("config_file")
    ]
    if tailscale_records:
        tailscale_locations = {
            (str(record["environment"]), str(record["location"]))
            for record in tailscale_records
        }
        rows[:] = [
            row
            for row in rows
            if not (
                row.get("source") == "mise-tool"
                and row.get("name") == "http:tailscale"
                and any(
                    str(row.get("environment", "")) == environment
                    and (
                        not row.get("location") or str(row.get("location")) == location
                    )
                    for environment, location in tailscale_locations
                )
            )
        ]
        failed = {
            str(row.get("environment", ""))
            for row in rows
            if row.get("source") == "mise-tool" and row.get("status") == "error"
        }
        for record in tailscale_records:
            if str(record["environment"]) in failed:
                rows.append(
                    {
                        "name": "http:tailscale",
                        "source": "mise-tool",
                        "old": record["request"],
                        "new": "",
                        "location": record["location"],
                        "environment": record["environment"],
                        "url": "",
                        "status": "unknown",
                        "source_status": "unknown",
                        "reason": "mise environment inventory failed; Tailscale candidate is not safe to select",
                    }
                )
                continue
            try:
                rows.append(_tailscale_candidate(record))
            except (OSError, ValueError, RuntimeError) as exc:
                rows.append(
                    {
                        "name": "http:tailscale",
                        "source": "mise-tool",
                        "old": record["request"],
                        "new": "",
                        "location": record["location"],
                        "environment": record["environment"],
                        "url": "",
                        "status": "unknown",
                        "source_status": "unknown",
                        "reason": f"Tailscale channel inventory failed ({type(exc).__name__})",
                    }
                )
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
    existing.update(
        (
            str(row.get("name", "")),
            str(row.get("environment", "")),
            "observed",
        )
        for row in rows
        if row.get("source") == "mise-tool" and row.get("status") == "observed"
    )
    existing.update(
        (
            str(row.get("name", "")),
            str(row.get("environment", "")),
            str(row.get("candidate_kind", "")),
        )
        for row in rows
        if row.get("source") == "mise-tool"
        and row.get("name") == "http:tailscale"
        and row.get("status") in {"current", "held", "unknown"}
    )
    grouped: dict[str, list[dict[str, Any]]] = {}
    host_os = _host_os()
    for record in records:
        if record.get("name") == "http:tailscale":
            continue
        observation = _immutable_observation(record)
        if observation is not None:
            identity = (observation["name"], observation["environment"], "observed")
            if identity not in existing:
                rows.append(observation)
                existing.add(identity)
            continue
        env_name = str(record["environment"])
        if env_name and _is_shared_config_file(str(record.get("config_file") or "")):
            # Only supplement an inherited request when the owner-level scan did
            # not produce it; the row remains attached to the base config owner.
            pass
        if not record.get("config_file"):
            identity = (record["name"], env_name, "observed")
            if identity not in existing:
                rows.append(
                    {
                        "name": record["name"],
                        "source": "mise-tool",
                        "old": record["request"] or record["lock_version"],
                        "new": record["request"] or record["lock_version"],
                        "location": record["lock_location"],
                        "environment": env_name,
                        "url": "",
                        "status": "observed",
                        "source_status": "observed",
                        "reason": "lock-only mise request has no config owner and cannot be updated",
                    }
                )
                existing.add(identity)
        elif _is_host_only(record, host_os):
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
            if all(
                (record["name"], owner_env, kind) not in existing
                for owner_env in (
                    {"", env_name}
                    if _is_shared_config_file(str(record.get("config_file") or ""))
                    and env_name
                    else {env_name}
                )
                for kind in ("", "in-range", "bump")
            )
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
            if _is_shared_config_file(str(record.get("config_file") or "")):
                # The base file owns this inherited request. relock() expands
                # the owner to all lock scopes that inherit it.
                row["environment"] = ""
            row["location"] = record["location"]
            row["url"] = _release_url(str(record.get("backend") or ""), row["name"])
            identity = (row["name"], row["environment"], row["candidate_kind"])
            if identity not in existing:
                supplements.append(row)
                existing.add(identity)
    rows.extend(supplements)
    rows.extend(errors)
    return rows
