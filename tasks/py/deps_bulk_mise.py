"""Mise tool discovery and updates for the deps:bulk task."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Generator
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any

CONFIG_RELATIVE = Path("unix/home/.config/mise")
_TASKS_PY = Path(__file__).resolve().parent
if str(_TASKS_PY) not in sys.path:
    sys.path.insert(0, str(_TASKS_PY))
import deps_bulk_cancel as cancellation  # noqa: E402
import deps_bulk_sources as source_classifiers  # noqa: E402

_GENERATED_LIB = Path(__file__).resolve().parents[2] / "unix/home/.config/mise/lib"
if str(_GENERATED_LIB) not in sys.path:
    sys.path.insert(0, str(_GENERATED_LIB))

from mise_config_files import global_config_paths  # noqa: E402


class MiseInfrastructureError(RuntimeError):
    """A mise resolver process could not complete because its runtime failed."""


class MiseManagedFilesDrift(RuntimeError):
    """Managed mise files changed while an isolated lock was being resolved."""

    def __init__(self, message: str, *, paths: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.paths = tuple(sorted(set(paths)))


class MiseFilesystemError(OSError):
    """A mise resolver could not continue because of a local filesystem failure."""


def _lock_failure(
    operation: str, name: str, result: subprocess.CompletedProcess[str]
) -> Exception:
    """Classify a failed native lock as candidate-specific or infrastructure."""
    detail = f"mise {operation} failed for {name} (exit {result.returncode})"
    diagnostic = f"{result.stdout or ''}\n{result.stderr or ''}"
    if source_classifiers._resolver_filesystem_failure(diagnostic):
        return MiseFilesystemError(detail)
    if (
        result.returncode in {70, 75, 126, 127}
        or result.returncode < 0
        or source_classifiers._resolver_infrastructure_failure(
            result.returncode, diagnostic
        )
    ):
        return MiseInfrastructureError(detail)
    return RuntimeError(detail)


_CHILD_ENV_ALLOWLIST = {
    "PATH",
    "MISE_GITHUB_TOKEN",
    "MISE_GITHUB_ENTERPRISE_TOKEN",
    "MISE_GITLAB_TOKEN",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "NODE_USE_ENV_PROXY",
    "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "CURL_CA_BUNDLE",
    "REQUESTS_CA_BUNDLE",
}


def _environments(config_dir: Path) -> list[str]:
    """Return declared environment configs and lock scopes, even if a config is malformed."""
    environments: set[str] = set()
    for config in config_dir.glob("config.*.toml"):
        match = re.fullmatch(r"config\.([A-Za-z0-9_-]+)\.toml", config.name)
        if match:
            environments.add(match.group(1))
    environments.update(
        lock.name[len("mise.") : -len(".lock")]
        for lock in config_dir.glob("mise.*.lock")
    )
    return ["", *sorted(environments)]


def _isolated_environment(
    config_dir: Path, env_name: str, prefix: str = "deps-bulk-mise-"
) -> tuple[tempfile.TemporaryDirectory[str], dict[str, str], Path]:
    """Copy config into a temporary HOME and disable installs for read-only discovery."""
    temp = tempfile.TemporaryDirectory(prefix=prefix)
    scratch_root = Path(temp.name)
    scratch_home = scratch_root / "home"
    scratch_config = scratch_home / ".config" / "mise"
    scratch_config.parent.mkdir(parents=True)
    shutil.copytree(
        config_dir,
        scratch_config,
        symlinks=True,
        ignore=shutil.ignore_patterns("assets", "apple-bin"),
    )
    if any(entry.is_symlink() for entry in scratch_config.rglob("*")):
        temp.cleanup()
        raise ValueError("mise config contains symlinks and cannot be isolated safely")

    data_dir = scratch_root / "data"
    cache_dir = scratch_root / "cache"
    state_dir = scratch_root / "state"
    system_config_dir = scratch_root / "system-config"
    for directory in (data_dir, cache_dir, state_dir, system_config_dir):
        directory.mkdir()
    child_env = {
        key: value for key, value in os.environ.items() if key in _CHILD_ENV_ALLOWLIST
    }
    child_env.update(
        HOME=str(scratch_home),
        XDG_CONFIG_HOME=str(scratch_home / ".config"),
        XDG_DATA_HOME=str(scratch_home / ".local" / "share"),
        XDG_CACHE_HOME=str(scratch_home / ".cache"),
        XDG_STATE_HOME=str(scratch_home / ".local" / "state"),
        MISE_DATA_DIR=str(data_dir),
        MISE_CACHE_DIR=str(cache_dir),
        MISE_STATE_DIR=str(state_dir),
        MISE_SYSTEM_CONFIG_DIR=str(system_config_dir),
        MISE_TRUSTED_CONFIG_PATHS=str(scratch_config),
        MISE_AUTO_INSTALL="0",
        MISE_NOT_FOUND_AUTO_INSTALL="0",
        MISE_YES="1",
    )
    if env_name:
        child_env["MISE_ENV"] = env_name
    return temp, child_env, scratch_config


def discover(root: Path, mise_bin: str = "mise") -> list[dict[str, Any]]:
    """Find outdated mise requests in the base config and each configured MISE_ENV.

    Each environment failure is represented as an error row so callers can keep
    candidates from other sources and environments.
    """
    config_dir = root / CONFIG_RELATIVE
    rows: list[dict[str, Any]] = []
    if not config_dir.is_dir():
        return [
            {
                "name": "mise",
                "source": "mise-tool",
                "old": "",
                "new": "",
                "location": str(CONFIG_RELATIVE),
                "environment": "",
                "status": "error",
                "reason": f"mise config directory is missing: {CONFIG_RELATIVE}",
            }
        ]

    try:
        rows.extend(_bootstrap_observations(config_dir))
    except (OSError, RuntimeError, ValueError) as exc:
        rows.append(_error_row("", str(exc)))
    for env_name in _environments(config_dir):
        try:
            temp, child_env, scratch_config = _isolated_environment(
                config_dir, env_name
            )
        except (OSError, shutil.Error, ValueError) as exc:
            rows.append(_error_row(env_name, str(exc)))
            continue
        try:
            payloads: dict[bool, dict[str, Any]] = {}
            for use_bump in (False, True):
                command = [mise_bin, "outdated", "--global"]
                if use_bump:
                    command.append("--bump")
                command.append("--json")
                try:
                    result = cancellation.run(
                        command,
                        cwd=scratch_config,
                        env=child_env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=180,
                        check=False,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    rows.append(
                        _error_row(
                            env_name,
                            f"cannot run mise outdated ({type(exc).__name__})",
                        )
                    )
                    continue
                if result.returncode != 0:
                    rows.append(
                        _error_row(
                            env_name,
                            f"mise outdated exited {result.returncode}",
                        )
                    )
                    continue
                try:
                    payload = json.loads(result.stdout)
                except json.JSONDecodeError as exc:
                    rows.append(
                        _error_row(
                            env_name, f"mise outdated returned invalid JSON: {exc}"
                        )
                    )
                    continue
                if not isinstance(payload, dict):
                    rows.append(
                        _error_row(env_name, "mise outdated JSON must be an object")
                    )
                    continue
                payloads[use_bump] = payload

            for use_bump, payload in payloads.items():
                for name, item in sorted(payload.items()):
                    if not isinstance(item, dict):
                        rows.append(
                            _error_row(
                                env_name,
                                f"mise outdated entry for {name} is not an object",
                            )
                        )
                        continue
                    try:
                        effective_config = _effective_config_path(
                            scratch_config, env_name, str(name)
                        )
                        relative = str(
                            CONFIG_RELATIVE
                            / effective_config.relative_to(scratch_config).as_posix()
                        )
                        owner_environment = _config_environment(
                            effective_config, scratch_config
                        )
                    except (OSError, ValueError, RuntimeError) as exc:
                        rows.append(_error_row(env_name, str(exc)))
                        continue
                    requested = _string_value(item.get("requested"))
                    current = _string_value(item.get("current"))
                    latest = _string_value(item.get("latest"))
                    bump_request = _string_value(item.get("bump"))
                    if not latest:
                        rows.append(
                            _error_row(
                                env_name,
                                f"mise outdated entry for {name} has no latest version",
                            )
                        )
                        continue
                    old = requested or current
                    if not old:
                        rows.append(
                            _error_row(
                                env_name,
                                f"mise outdated entry for {name} has no requested or current version",
                            )
                        )
                        continue
                    if _same_version(old, latest):
                        continue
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
                            "environment": owner_environment,
                            "location": relative,
                            "url": str(item.get("url") or ""),
                            "status": "candidate",
                            "major": _is_major_version(old, latest),
                            "requires_bump": use_bump,
                            "candidate_kind": "bump" if use_bump else "in-range",
                        }
                    )
        finally:
            temp.cleanup()
    unique: dict[tuple[str, ...], dict[str, Any]] = {}
    for row in rows:
        if row.get("status") == "error":
            unique[
                ("error", str(row.get("environment")), str(row.get("reason")), "")
            ] = row
            continue
        key = (
            str(row.get("name")),
            str(row.get("location")),
            str(row.get("new")),
            str(row.get("environment", "")),
        )
        prior = unique.get(key)
        if prior is None or (
            row.get("environment") == prior.get("environment")
            and prior.get("requires_bump")
            and not row.get("requires_bump")
        ):
            unique[key] = row
    result = list(unique.values())
    try:
        import deps_bulk_mise_inventory
    except ModuleNotFoundError:
        import importlib.util

        inventory_path = Path(__file__).with_name("deps_bulk_mise_inventory.py")
        spec = importlib.util.spec_from_file_location(
            "deps_bulk_mise_inventory", inventory_path
        )
        if spec is None or spec.loader is None:
            raise RuntimeError("mise inventory reconciler is unavailable") from None
        deps_bulk_mise_inventory = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(deps_bulk_mise_inventory)
    return deps_bulk_mise_inventory.reconcile(root, result, mise_bin, _isolated_config)


def _error_row(env_name: str, reason: str) -> dict[str, Any]:
    return {
        "name": "mise",
        "source": "mise-tool",
        "old": "",
        "new": "",
        "location": str(CONFIG_RELATIVE),
        "environment": env_name,
        "url": "",
        "status": "error",
        "reason": reason,
    }


def _bootstrap_observations(config_dir: Path) -> list[dict[str, Any]]:
    """Report bootstrap packages that are outside the pinned [tools] inventory."""
    rows: list[dict[str, Any]] = []
    for config in _validated_global_config_paths(config_dir, environments=True):
        if config.is_symlink() or not config.is_file():
            continue
        match = re.fullmatch(r"config(?:\.([A-Za-z0-9_-]+))?\.toml", config.name)
        env_name = match.group(1) or "" if match and config.parent == config_dir else ""
        try:
            document = tomllib.loads(config.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError:
            # The native `mise outdated` call for this declared environment
            # reports malformed configuration as an error row.
            continue
        bootstrap = document.get("bootstrap", {})
        if not isinstance(bootstrap, dict):
            continue
        packages = bootstrap.get("packages", {})
        if not isinstance(packages, dict):
            continue
        for name, request in sorted(packages.items()):
            version = _string_value(request)
            rows.append(
                {
                    "name": str(name),
                    "source": "mise-tool",
                    "old": version,
                    "new": version,
                    "config_request": version,
                    "resolved_version": "",
                    "bump_request": "",
                    "environment": env_name,
                    "location": str(CONFIG_RELATIVE / config.relative_to(config_dir)),
                    "url": "",
                    "status": "observed",
                    "source_status": "observed",
                    "reason": (
                        "managed by mise bootstrap.packages; this request is not a "
                        "pinned [tools] version that deps:bulk can update"
                    ),
                }
            )
    return rows


def _string_value(value: Any) -> str:
    return str(value) if value is not None else ""


_VERSION_PARTS = re.compile(r"^[v=\s]*([0-9]+(?:\.[0-9]+)*)(.*)$")
_DATE_VERSION = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _is_major_version(old: str, new: str) -> bool:
    if _DATE_VERSION.fullmatch(old) and _DATE_VERSION.fullmatch(new):
        return False
    old_match = _VERSION_PARTS.fullmatch(old)
    new_match = _VERSION_PARTS.fullmatch(new)
    if old_match and new_match:
        return (
            old_match.group(1).split(".", 1)[0] != new_match.group(1).split(".", 1)[0]
        )
    return old != new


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


def _request_targets(row: dict[str, Any]) -> tuple[str, str, str]:
    """Return the config selector and exact lock version for one row."""
    resolved_version = row.get("resolved_version") or row.get("new")
    if not isinstance(resolved_version, str) or not resolved_version:
        raise ValueError("mise candidate has no exact target version")
    explicit_config_request = row.get("config_request")
    config_request = str(explicit_config_request or row.get("old") or "")
    bump_request = str(row.get("bump_request") or row.get("request_after") or "")
    target_request = (
        bump_request
        if row.get("candidate_kind") == "bump" and bump_request
        else config_request
        if explicit_config_request
        else resolved_version
    )
    if not target_request:
        raise ValueError("mise candidate has no config request selector")
    return config_request, target_request, resolved_version


def apply(root: Path, row: dict[str, Any], mise_bin: str = "mise") -> None:
    """Apply one exact request with mise lock, without installing the tool."""
    if row.get("source") != "mise-tool" or row.get("status") == "error":
        raise ValueError("apply expects a successful mise-tool candidate row")
    name = row.get("name")
    if not isinstance(name, str) or not name:
        raise ValueError("mise candidate has no tool name")
    env_name = row.get("environment", "")
    relative_config = _config_relative_for_row(row)
    config_request, target_request, resolved_version = _request_targets(row)
    command = [mise_bin, "lock", "--global", f"{name}@{target_request}"]
    config_dir = root / CONFIG_RELATIVE
    _assert_repository_config_path(root, CONFIG_RELATIVE)
    if not config_dir.is_dir():
        raise RuntimeError(f"mise config directory is missing: {CONFIG_RELATIVE}")
    with _isolated_config(config_dir, env_name, "deps-bulk-apply-") as (
        scratch_config,
        child_env,
    ):
        scratch_pin = scratch_config / relative_config
        before = _managed_config_files(scratch_config)
        current_request = _requested_version(scratch_pin, name)
        tailscale_urls = None
        if name == "http:tailscale":
            tailscale_urls = _tailscale_target_urls(
                scratch_pin,
                name,
                current_request,
                resolved_version,
            )
        if current_request != target_request:
            if current_request != config_request:
                raise RuntimeError(
                    f"Unexpected {name} request {current_request!r}; "
                    f"expected {config_request!r} or {target_request!r}"
                )
            _set_tool_request(
                mise_bin,
                scratch_pin,
                name,
                target_request,
                current_request,
                child_env,
            )
        if tailscale_urls is not None:
            _set_tailscale_urls(mise_bin, scratch_pin, name, tailscale_urls, child_env)
        try:
            result = cancellation.run(
                command,
                cwd=scratch_config,
                env=child_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise MiseInfrastructureError(
                f"mise lock failed for {name} ({type(exc).__name__})"
            ) from exc
        if result.returncode != 0:
            raise _lock_failure("lock", name, result)
        after = _managed_config_files(scratch_config)
        if _requested_version(scratch_pin, name) != target_request:
            raise RuntimeError(f"mise config did not retain {name}@{target_request}")
        _assert_locked_version(
            scratch_config, str(env_name or ""), name, resolved_version
        )
        _publish_lock_changes(
            config_dir,
            scratch_config,
            before,
            after,
            {name: resolved_version},
            selected_requests={name: target_request},
            planned_scopes={str(env_name or "")},
            repo_root=root,
            owned_paths=row.setdefault("owned_paths", []),
            mutation_ledger=row.get("_bulk_mutation_ledger"),
        )


_CONFIG_FILE = re.compile(r"config(?:\.[A-Za-z0-9_-]+)?\.toml\Z")
_LOCK_FILE = re.compile(r"mise(?:\.[A-Za-z0-9_-]+)?\.lock\Z")


def _validated_global_config_paths(
    config_dir: Path, *, environments: bool = False
) -> list[Path]:
    """Fail closed on malformed supported config paths before using shared discovery."""
    fragments = config_dir / "conf.d"
    if fragments.is_symlink():
        raise ValueError("mise conf.d directory must not be a symlink")
    if fragments.exists() and not fragments.is_dir():
        raise ValueError("mise conf.d path must be a directory")
    if fragments.is_dir():
        for child in sorted(fragments.iterdir()):
            if child.name.startswith("."):
                continue
            if child.is_symlink():
                if child.suffix == ".toml" or child.is_dir() or not child.is_file():
                    raise ValueError(
                        f"mise conf.d entry must not be a symlink: {child.name}"
                    )
                continue
            if child.is_dir():
                fragment = child / "mise.toml"
                if fragment.is_symlink() or (
                    fragment.exists() and not fragment.is_file()
                ):
                    raise ValueError(
                        f"mise config fragment must be a regular file: {fragment}"
                    )
                unsupported = sorted(
                    path.name
                    for path in child.iterdir()
                    if path.name.startswith("mise.")
                    and path.name != "mise.toml"
                    and path.suffix == ".toml"
                )
                if unsupported:
                    raise ValueError(
                        "environment-specific mise fragments are unsupported in "
                        f"conf.d/{child.name}: {', '.join(unsupported)}"
                    )
            elif child.suffix == ".toml" and not child.is_file():
                raise ValueError(f"mise flat fragment must be a regular file: {child}")
    for path in config_dir.glob("config*.toml"):
        if not _CONFIG_FILE.fullmatch(path.name):
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"mise config must be a regular file: {path.name}")
    return [
        path
        for path in global_config_paths(config_dir, environments=environments)
        if path.parent != config_dir or _CONFIG_FILE.fullmatch(path.name)
    ]


def _managed_config_files(config_dir: Path) -> dict[Path, bytes]:
    config_paths = set(_validated_global_config_paths(config_dir, environments=True))
    lock_paths = {
        path
        for path in config_dir.iterdir()
        if path.is_file() and _LOCK_FILE.fullmatch(path.name)
    }
    return {
        path.relative_to(config_dir): path.read_bytes()
        for path in config_paths | lock_paths
    }


def _assert_managed_snapshot(config_dir: Path, expected: dict[Path, bytes]) -> None:
    """Reject publication if managed config or lock bytes drifted since copy."""
    actual = _managed_config_files(config_dir)
    if actual == expected:
        return
    changed = sorted(
        path
        for path in expected.keys() | actual.keys()
        if expected.get(path) != actual.get(path)
    )
    raise MiseManagedFilesDrift(
        "managed mise files changed during isolated lock operation: "
        + ", ".join(map(str, changed)),
        paths=tuple((CONFIG_RELATIVE / path).as_posix() for path in changed),
    )


def _config_relative_for_row(row: dict[str, Any]) -> Path:
    raw = row.get("location")
    location = Path(str(raw)) if raw else CONFIG_RELATIVE / "config.toml"
    try:
        relative = location.relative_to(CONFIG_RELATIVE)
    except ValueError as exc:
        raise ValueError(f"unexpected mise config location: {location}") from exc
    if not _is_global_config_relative(relative):
        raise ValueError(f"unexpected mise config location: {location}")
    return relative


def _is_global_config_relative(relative: Path) -> bool:
    """Accept only top-level global configs and mise's supported conf.d layouts."""
    if not relative.parts:
        return False
    if relative.parent == Path("."):
        return bool(_CONFIG_FILE.fullmatch(relative.name))
    if relative.parts[0] != "conf.d":
        return False
    return (
        len(relative.parts) == 2
        and not relative.name.startswith(".")
        and relative.suffix == ".toml"
    ) or (
        len(relative.parts) == 3
        and not relative.parts[1].startswith(".")
        and relative.parts[-1] == "mise.toml"
        and relative.parts[1] not in {"", ".", ".."}
    )


def _config_environment(config_path: Path, config_dir: Path) -> str:
    """Return the environment only for a top-level environment config file."""
    if config_path.parent != config_dir:
        return ""
    match = re.fullmatch(r"config\.([A-Za-z0-9_-]+)\.toml", config_path.name)
    return match.group(1) if match else ""


def _requested_version(config_path: Path, tool: str) -> str:
    try:
        document = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise MiseFilesystemError(
            f"cannot read mise pin in {config_path.name} ({type(exc).__name__})"
        ) from exc
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError(f"cannot parse mise pin in {config_path.name}") from exc
    tools = document.get("tools", {})
    if not isinstance(tools, dict) or tool not in tools:
        raise RuntimeError(f"{tool} is missing from [tools] in {config_path.name}")
    value = tools[tool]
    version = value.get("version") if isinstance(value, dict) else value
    if not isinstance(version, str):
        raise RuntimeError(
            f"{tool} has no string version request in {config_path.name}"
        )
    return version


def _set_tool_request(
    mise_bin: str,
    config_path: Path,
    tool: str,
    version: str,
    current: str,
    child_env: dict[str, str],
) -> None:
    """Use mise's config editor to change only the selected version field."""
    try:
        document = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise MiseFilesystemError(
            f"cannot read mise pin in {config_path.name} ({type(exc).__name__})"
        ) from exc
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError(f"cannot parse mise pin in {config_path.name}") from exc
    tool_value = document.get("tools", {}).get(tool)
    if isinstance(tool_value, dict):
        if tool_value.get("version") != current:
            raise RuntimeError(f"unexpected {tool} version field in {config_path.name}")
        key = f"tools.{json.dumps(tool)}.version"
    else:
        key = f"tools.{json.dumps(tool)}"
    try:
        result = cancellation.run(
            [
                mise_bin,
                "config",
                "set",
                "--file",
                str(config_path),
                "--type",
                "string",
                key,
                version,
            ],
            cwd=config_path.parent,
            env=child_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise MiseInfrastructureError(
            f"mise config set failed for {tool} ({type(exc).__name__})"
        ) from exc
    if result.returncode != 0:
        raise _lock_failure("config set", tool, result)
    if _requested_version(config_path, tool) != version:
        raise RuntimeError(f"mise config set did not update {tool} to {version}")


def _tailscale_target_urls(
    config_path: Path,
    tool: str,
    current_version: str,
    target_version: str,
) -> dict[str, dict[str, str]]:
    """Bind the selected Tailscale version to the configured channel in scratch."""
    if tool != "http:tailscale":
        raise RuntimeError("Tailscale URL rewrite requires the http backend")
    try:
        document = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise MiseFilesystemError(
            f"cannot read http:tailscale config ({type(exc).__name__})"
        ) from exc
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError(
            "cannot parse http:tailscale config in isolated resolver"
        ) from exc
    tools = document.get("tools", {})
    spec = tools.get(tool) if isinstance(tools, dict) else None
    if not isinstance(spec, dict) or spec.get("version") != current_version:
        raise RuntimeError("http:tailscale config changed during isolated resolution")
    if not re.fullmatch(r"\d+\.\d+\.\d+", target_version):
        raise RuntimeError("Tailscale target must be a numeric x.y.z version")
    channel = _tailscale_inventory_helpers().tailscale_channel_from_spec(spec)
    if channel is None:
        raise RuntimeError(
            "http:tailscale archive URLs do not define one valid channel"
        )
    configured_platforms = spec.get("platforms", {})
    expected_arches = {"linux-arm64": "arm64", "linux-x64": "amd64"}
    if not isinstance(configured_platforms, dict) or set(configured_platforms) != set(
        expected_arches
    ):
        raise RuntimeError("http:tailscale must configure linux-arm64 and linux-x64")
    if target_version != current_version:
        old_urls = _tailscale_inventory_helpers().tailscale_urls(
            channel, current_version
        )
        for platform, fields in old_urls.items():
            configured = configured_platforms.get(platform)
            if not isinstance(configured, dict) or any(
                configured.get(field) != value for field, value in fields.items()
            ):
                raise RuntimeError(
                    f"http:tailscale {platform} URLs drifted before relock"
                )
    return _tailscale_inventory_helpers().tailscale_urls(channel, target_version)


def _tailscale_inventory_helpers():
    """Reuse the canonical Tailscale channel and URL helpers from inventory."""
    import deps_bulk_mise_inventory

    return deps_bulk_mise_inventory


def _set_tailscale_urls(
    mise_bin: str,
    config_path: Path,
    tool: str,
    platform_urls: dict[str, dict[str, str]],
    child_env: dict[str, str],
) -> None:
    for platform, fields in platform_urls.items():
        for field, value in fields.items():
            key = f"tools.{json.dumps(tool)}.platforms.{json.dumps(platform)}.{field}"
            try:
                result = cancellation.run(
                    [
                        mise_bin,
                        "config",
                        "set",
                        "--file",
                        str(config_path),
                        "--type",
                        "string",
                        key,
                        value,
                    ],
                    cwd=config_path.parent,
                    env=child_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise MiseInfrastructureError(
                    f"mise config set failed for http:tailscale ({type(exc).__name__})"
                ) from exc
            if result.returncode:
                raise _lock_failure("config set", "http:tailscale", result)
    document = tomllib.loads(config_path.read_text(encoding="utf-8"))
    tools = document.get("tools", {})
    spec = tools.get(tool) if isinstance(tools, dict) else None
    actual = spec.get("platforms", {}) if isinstance(spec, dict) else {}
    if any(
        not isinstance(actual.get(platform), dict)
        or any(actual[platform].get(field) != value for field, value in fields.items())
        for platform, fields in platform_urls.items()
    ):
        raise RuntimeError("mise config did not update Tailscale archive/checksum URLs")


def _effective_config_path(config_dir: Path, env_name: str, tool: str) -> Path:
    env_config = config_dir / f"config.{env_name}.toml" if env_name else None
    if env_config and env_config.is_file():
        try:
            env_tools = tomllib.loads(env_config.read_text(encoding="utf-8")).get(
                "tools", {}
            )
        except OSError as exc:
            raise MiseFilesystemError(
                f"cannot inspect mise environment config {env_config.name} ({type(exc).__name__})"
            ) from exc
        except tomllib.TOMLDecodeError as exc:
            raise RuntimeError(
                f"cannot parse mise environment config {env_config.name}"
            ) from exc
        if isinstance(env_tools, dict) and tool in env_tools:
            return env_config
    return _effective_global_config_path(
        config_dir, _validated_global_config_paths(config_dir), tool
    )


def _effective_global_config_path(
    config_dir: Path, paths: list[Path], tool: str
) -> Path:
    """Find the last global config that declares a tool in mise load order."""
    effective = next(
        (
            path
            for path in paths
            if path.name == "config.toml" and path.parent == config_dir
        ),
        None,
    )
    for path in paths:
        try:
            tools = tomllib.loads(path.read_text(encoding="utf-8")).get("tools", {})
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise RuntimeError(f"cannot inspect mise config {path.name}") from exc
        if isinstance(tools, dict) and tool in tools:
            effective = path
    if effective is None:
        raise RuntimeError(f"no global mise config found for {tool}")
    return effective


def _lock_owners(config_dir: Path, tool: str) -> set[str]:
    """Return environment locks that inherit ``tool`` from config.toml.

    An environment lock may contain a tool that is locally overridden by that
    environment's config. Such a lock is not an owner of the default pin and
    must not be selected when the default pin changes.
    """
    owners: set[str] = set()
    for lock_path in sorted(config_dir.glob("mise*.lock")):
        if not _LOCK_FILE.fullmatch(lock_path.name):
            continue
        if lock_path.is_symlink() or not lock_path.is_file():
            raise RuntimeError(
                f"cannot inspect linked or non-file lock {lock_path.name}"
            )
        try:
            document = tomllib.loads(lock_path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise MiseFilesystemError(
                f"cannot inspect {lock_path.name} ({type(exc).__name__})"
            ) from exc
        except tomllib.TOMLDecodeError as exc:
            raise RuntimeError(f"cannot parse {lock_path.name}") from exc
        tools = document.get("tools", {})
        if not isinstance(tools, dict):
            raise RuntimeError(
                f"cannot inspect malformed tools table in {lock_path.name}"
            )
        if tool not in tools:
            continue
        env_name = (
            lock_path.name[len("mise.") : -len(".lock")]
            if lock_path.name.startswith("mise.")
            else ""
        )
        if env_name:
            env_config = config_dir / f"config.{env_name}.toml"
            if env_config.is_symlink():
                raise RuntimeError(f"cannot inspect linked config {env_config.name}")
            if env_config.exists():
                try:
                    env_tools = tomllib.loads(
                        env_config.read_text(encoding="utf-8")
                    ).get("tools", {})
                except OSError as exc:
                    raise MiseFilesystemError(
                        f"cannot inspect {env_config.name} ({type(exc).__name__})"
                    ) from exc
                except tomllib.TOMLDecodeError as exc:
                    raise RuntimeError(f"cannot parse {env_config.name}") from exc
                if not isinstance(env_tools, dict):
                    raise RuntimeError(
                        f"cannot inspect malformed tools table in {env_config.name}"
                    )
                if tool in env_tools:
                    continue
        owners.add(env_name)
    return owners


def _assert_locked_version(
    config_dir: Path, env_name: str, tool: str, expected: str
) -> None:
    lock_path = config_dir / (f"mise.{env_name}.lock" if env_name else "mise.lock")
    try:
        document = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise MiseFilesystemError(
            f"cannot verify {lock_path.name} ({type(exc).__name__})"
        ) from exc
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError(f"cannot parse {lock_path.name}") from exc
    tools = document.get("tools", {})
    if not isinstance(tools, dict) or tool not in tools:
        raise RuntimeError(f"{lock_path.name} does not lock {tool}@{expected}")
    entry = tools[tool]
    entries = entry if isinstance(entry, list) else [entry]
    if not entries or any(not isinstance(item, dict) for item in entries):
        raise RuntimeError(f"{lock_path.name} has malformed entries for {tool}")
    config_path = _effective_config_path(config_dir, env_name, tool)
    request = _requested_version(config_path, tool)
    selected_indices = _selected_lock_indices(entries, request, lock_path.name, tool)
    selected_entries = [entries[index] for index in selected_indices]
    if any(item.get("version") != expected for item in selected_entries):
        raise RuntimeError(f"{lock_path.name} does not lock {tool}@{expected}")
    if tool == "http:tailscale":
        _assert_tailscale_lock(selected_entries, config_path, lock_path.name, expected)
    expected_platforms = _expected_platforms(config_dir, env_name, tool)
    if expected_platforms is not None:
        backend = selected_entries[0].get("backend", "")
        sidecar_backend = backend.startswith(("npm:", "pypi:"))
        platform_records = [
            (_lock_platforms(item, lock_path.name, tool), item)
            for item in selected_entries
        ]
        platform_names = [
            _normalize_platform(platform)
            for platforms, _ in platform_records
            for platform in platforms
        ]
        if len(platform_names) != len(set(platform_names)):
            raise RuntimeError(
                f"{lock_path.name} has duplicate platform partitions for {tool}"
            )
        actual_platforms = {
            _platform_family(platform)
            for platforms, _ in platform_records
            for platform in platforms
        }
        missing = expected_platforms - actual_platforms
        unexpected = actual_platforms - expected_platforms
        if not sidecar_backend and (missing or unexpected):
            details = []
            if missing:
                details.append("missing " + ", ".join(sorted(missing)))
            if unexpected:
                details.append("unexpected " + ", ".join(sorted(unexpected)))
            raise RuntimeError(
                f"{lock_path.name} platform coverage for {tool} is incomplete: "
                + "; ".join(details)
            )
        if not isinstance(backend, str) or not backend:
            raise RuntimeError(f"{lock_path.name} has no backend metadata for {tool}")
        if not sidecar_backend:
            for platforms, _ in platform_records:
                for platform, metadata in platforms.items():
                    if _platform_family(platform) in expected_platforms:
                        _assert_platform_artifact(
                            lock_path.name, tool, backend, platform, metadata
                        )
    backend = selected_entries[0].get("backend", "")
    required_sidecar = (
        "aube"
        if backend.startswith("npm:")
        else "uv"
        if backend.startswith("pypi:")
        else None
    )
    if required_sidecar and any(
        required_sidecar not in selected for selected in selected_entries
    ):
        raise RuntimeError(
            f"{lock_path.name} is missing required {required_sidecar} sidecar metadata for {tool}"
        )


def _assert_tailscale_lock(
    entries: list[dict[str, Any]],
    config_path: Path,
    lock_name: str,
    version: str,
) -> None:
    expected = _tailscale_target_urls(config_path, "http:tailscale", version, version)
    platforms: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if entry.get("backend") != "http:tailscale":
            raise RuntimeError(f"{lock_name} has the wrong backend for http:tailscale")
        for name, metadata in _lock_platforms(
            entry, lock_name, "http:tailscale"
        ).items():
            if name in platforms:
                raise RuntimeError(f"{lock_name} duplicates Tailscale platform {name}")
            platforms[name] = metadata
    if set(platforms) != set(expected):
        raise RuntimeError(
            f"{lock_name} has incomplete http:tailscale platform coverage"
        )
    for platform, expected_fields in expected.items():
        actual = platforms[platform]
        if actual.get("url") != expected_fields["url"]:
            raise RuntimeError(
                f"{lock_name} has the wrong Tailscale archive URL for {platform}"
            )
        checksum = actual.get("checksum")
        if not isinstance(checksum, str) or not re.fullmatch(
            r"sha256:[0-9a-f]{64}", checksum
        ):
            raise RuntimeError(
                f"{lock_name} has no valid Tailscale SHA-256 for {platform}"
            )


def _selected_lock_indices(
    entries: list[dict[str, Any]], request: str, lock_name: str, tool: str
) -> list[int]:
    """Select every partition for the exact configured specifier."""
    matches: list[int] = []
    for index, entry in enumerate(entries):
        if "specifiers" not in entry:
            continue
        specifiers = entry["specifiers"]
        if (
            isinstance(specifiers, list)
            and specifiers
            and all(isinstance(value, str) and value for value in specifiers)
        ):
            if request in specifiers:
                matches.append(index)
        elif isinstance(specifiers, str) and specifiers:
            if specifiers == request:
                matches.append(index)
        else:
            raise RuntimeError(
                f"{lock_name} has malformed explicit specifiers for {tool}"
            )
    if not matches and len(entries) == 1 and "specifiers" not in entries[0]:
        return [0]
    if not matches:
        raise RuntimeError(
            f"{lock_name} cannot identify the configured {tool}@{request} lock record"
        )
    return matches


def _selected_lock_index(
    entries: list[dict[str, Any]], request: str, lock_name: str, tool: str
) -> int:
    """Return the unique record where a caller needs one platform partition."""
    matches = _selected_lock_indices(entries, request, lock_name, tool)
    if len(matches) != 1:
        raise RuntimeError(
            f"{lock_name} has multiple platform partitions for {tool}@{request}"
        )
    return matches[0]


def _assert_platform_artifact(
    lock_name: str,
    tool: str,
    backend: str,
    platform: str,
    metadata: Any,
) -> None:
    if not isinstance(metadata, dict):
        raise RuntimeError(
            f"{lock_name} is missing {backend} artifact metadata for {tool} on {platform}"
        )
    checksum = metadata.get("checksum")
    url = metadata.get("url")
    if (
        not isinstance(checksum, str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", checksum)
        or not isinstance(url, str)
        or not url.startswith("https://")
    ):
        raise RuntimeError(
            f"{lock_name} has incomplete {backend} artifact metadata for {tool} on {platform}"
        )


def _lock_platforms(entry: dict[str, Any], lock_name: str, tool: str) -> dict[str, Any]:
    """Read mise's flattened `platforms.NAME` keys and nested fixture form."""
    raw = entry.get("platforms", {})
    if not isinstance(raw, dict):
        raise RuntimeError(f"{lock_name} has malformed platforms for {tool}")
    platforms = dict(raw)
    for key, metadata in entry.items():
        if not key.startswith("platforms."):
            continue
        platform = key.removeprefix("platforms.")
        if not platform or platform in platforms:
            raise RuntimeError(f"{lock_name} has malformed platforms for {tool}")
        platforms[platform] = metadata
    if any(not isinstance(metadata, dict) for metadata in platforms.values()):
        raise RuntimeError(f"{lock_name} has malformed platforms for {tool}")
    return platforms


def _expected_platforms(config_dir: Path, env_name: str, tool: str) -> set[str] | None:
    """Return the configured lockfile platform set narrowed by tool options.

    ``None`` means this mise config does not declare lockfile platforms, so the
    lock's platform set cannot be inferred from the plan.
    """
    config_paths = _validated_global_config_paths(config_dir)
    env_config = config_dir / f"config.{env_name}.toml" if env_name else None
    if env_config and env_config.is_file():
        config_paths.append(env_config)
    platform_value: Any = None
    for path in config_paths:
        try:
            config_data = tomllib.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise MiseFilesystemError(
                f"cannot inspect {path.name} ({type(exc).__name__})"
            ) from exc
        except tomllib.TOMLDecodeError as exc:
            raise RuntimeError(f"cannot parse {path.name}") from exc
        settings = config_data.get("settings", {})
        if settings is not None and not isinstance(settings, dict):
            raise RuntimeError(f"settings table is malformed in {path.name}")
        if isinstance(settings, dict) and "lockfile_platforms" in settings:
            platform_value = settings["lockfile_platforms"]
            if not isinstance(platform_value, list) or any(
                not isinstance(value, str) for value in platform_value
            ):
                raise RuntimeError(
                    f"lockfile_platforms must be an array of platform names in {path.name}"
                )
    if platform_value is None:
        return None
    requested_platforms = {_normalize_platform(value) for value in platform_value}
    config_path = _effective_config_path(config_dir, env_name, tool)
    try:
        tools = tomllib.loads(config_path.read_text(encoding="utf-8")).get("tools", {})
    except OSError as exc:
        raise MiseFilesystemError(
            f"cannot inspect {config_path.name} ({type(exc).__name__})"
        ) from exc
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError(f"cannot parse {config_path.name}") from exc
    if not isinstance(tools, dict) or tool not in tools:
        raise RuntimeError(f"{tool} is missing from [tools] in {config_path.name}")
    value = tools[tool]
    options = value if isinstance(value, dict) else {}
    os_value = options.get("os")
    if isinstance(os_value, str):
        os_values = [os_value]
    elif isinstance(os_value, list) and all(isinstance(v, str) for v in os_value):
        os_values = os_value
    elif os_value is None:
        os_values = []
    else:
        raise RuntimeError(f"invalid os restriction for {tool} in {config_path.name}")
    os_platforms = {
        (
            _normalize_os(value.split("/", 1)[0]),
            _normalize_arch(value.split("/", 1)[1]) if "/" in value else None,
        )
        for value in os_values
    }
    arch_value = options.get("arch")
    if isinstance(arch_value, str):
        allowed_arch = {_normalize_arch(arch_value)}
    elif isinstance(arch_value, list) and all(isinstance(v, str) for v in arch_value):
        allowed_arch = {_normalize_arch(value) for value in arch_value}
    elif arch_value is None:
        allowed_arch = set()
    else:
        raise RuntimeError(f"invalid arch restriction for {tool} in {config_path.name}")

    def allowed(platform: str) -> bool:
        os_name, arch = platform.split("-", 1)
        os_matches = not os_platforms or any(
            candidate_os == os_name
            and (candidate_arch is None or candidate_arch == arch)
            for candidate_os, candidate_arch in os_platforms
        )
        return os_matches and (not allowed_arch or arch in allowed_arch)

    return {platform for platform in requested_platforms if allowed(platform)}


def _normalize_os(value: str) -> str:
    normalized = value.lower().replace("darwin", "macos").split("/", 1)[0]
    return normalized


def _normalize_arch(value: str) -> str:
    normalized = value.lower().replace("amd64", "x64").replace("aarch64", "arm64")
    return normalized


def _normalize_platform(value: str) -> str:
    normalized = value.lower().replace("/", "-").replace("darwin", "macos")
    normalized = normalized.replace("amd64", "x64").replace("aarch64", "arm64")
    return normalized


def _platform_family(value: str) -> str:
    normalized = _normalize_platform(value)
    while re.search(r"-(?:musl|baseline)$", normalized):
        normalized = re.sub(r"-(?:musl|baseline)$", "", normalized)
    return normalized


@contextmanager
def _isolated_config(
    config_dir: Path, env_name: str, prefix: str
) -> Generator[tuple[Path, dict[str, str]]]:
    """Yield a disposable config and HOME without copying unrelated assets."""
    temp, child_env, scratch_config = _isolated_environment(
        config_dir, env_name, prefix
    )
    with temp:
        yield scratch_config, child_env


def _canonical_lock_entries(entries: Any) -> Any:
    """Order-insensitive view of one tool's lock records.

    mise orders the records of a multi-version tool by its own rules and
    reorders them between releases (python 3.15/3.14/3.13 became 3.13/3.14/3.15
    under 2026.12.4). A reorder is not a change to an unselected tool.
    """
    if not isinstance(entries, list):
        return entries
    return sorted(
        entries, key=lambda item: json.dumps(item, sort_keys=True, default=str)
    )


def _publish_lock_changes(
    config_dir: Path,
    scratch_config: Path,
    before: dict[Path, bytes],
    after: dict[Path, bytes],
    selected_versions: dict[str, str],
    selected_requests: dict[str, str] | None = None,
    planned_scopes: set[str] | None = None,
    repo_root: Path | None = None,
    owned_paths: list[str] | None = None,
    mutation_ledger: Any | None = None,
) -> None:
    """Publish only selected config/lock changes and their immutable sidecars."""
    selected_tools = set(selected_versions)
    changed = {
        relative: content
        for relative, content in after.items()
        if before.get(relative) != content
    }
    # Record every intended destination and selected sidecar file before the
    # first live write. A later gate may leave the trial lock malformed, so
    # rollback must not need to parse that trial lock to discover ownership.
    if owned_paths is not None and repo_root is not None:
        for relative in changed:
            path = (CONFIG_RELATIVE / relative).as_posix()
            if path not in owned_paths:
                owned_paths.append(path)
        try:
            import deps_bulk_sidecars
        except ModuleNotFoundError:
            import importlib.util

            sidecar_path = Path(__file__).with_name("deps_bulk_sidecars.py")
            spec = importlib.util.spec_from_file_location(
                "deps_bulk_sidecars", sidecar_path
            )
            if spec is not None and spec.loader is not None:
                deps_bulk_sidecars = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(deps_bulk_sidecars)
            else:
                deps_bulk_sidecars = None
        if deps_bulk_sidecars is not None:
            for source_dir in (config_dir, scratch_config):
                try:
                    refs = deps_bulk_sidecars._lock_refs(source_dir)
                except (
                    OSError,
                    ValueError,
                    TypeError,
                    KeyError,
                    tomllib.TOMLDecodeError,
                ):
                    continue
                for ref in refs:
                    if ref.get("tool") not in selected_tools:
                        continue
                    relative_dir = Path(ref["path"])
                    sidecar_dir = source_dir / relative_dir
                    if not sidecar_dir.is_dir() or sidecar_dir.is_symlink():
                        continue
                    for path in sidecar_dir.rglob("*"):
                        if path.is_file() and not path.is_symlink():
                            repo_path = (
                                CONFIG_RELATIVE
                                / relative_dir
                                / path.relative_to(sidecar_dir)
                            ).as_posix()
                            if repo_path not in owned_paths:
                                owned_paths.append(repo_path)
    removed = sorted(before.keys() - after.keys())
    if removed:
        raise RuntimeError(
            "mise lock removed managed files: " + ", ".join(map(str, removed))
        )
    unexpected = [
        relative
        for relative in changed
        if not (
            _is_global_config_relative(relative) or _LOCK_FILE.fullmatch(relative.name)
        )
    ]
    if unexpected:
        raise RuntimeError(
            "mise lock changed unmanaged files: " + ", ".join(map(str, unexpected))
        )
    for relative, content in changed.items():
        if _is_global_config_relative(relative):
            old_doc = (
                tomllib.loads(before[relative].decode("utf-8"))
                if relative in before
                else {}
            )
            new_doc = tomllib.loads(content.decode("utf-8"))
            if _config_projection(old_doc, selected_versions) != _config_projection(
                new_doc, selected_versions
            ):
                raise RuntimeError(
                    f"mise config changed beyond selected version fields in {relative.name}"
                )
            requested_values = selected_requests or selected_versions
            for name, version in requested_values.items():
                new_tools = new_doc.get("tools", {})
                if name not in new_tools:
                    continue
                value = new_tools[name]
                actual = value.get("version") if isinstance(value, dict) else value
                if actual != version:
                    raise RuntimeError(
                        f"mise config does not request {name}@{version} in {relative.name}"
                    )
        elif _LOCK_FILE.fullmatch(relative.name):
            scope = (
                relative.name[len("mise.") : -len(".lock")]
                if relative.name.startswith("mise.")
                else ""
            )
            if planned_scopes is not None and scope not in planned_scopes:
                raise RuntimeError(
                    f"mise lock changed unplanned scope {scope or 'default'} in {relative.name}"
                )
            old_doc = (
                tomllib.loads(before[relative].decode("utf-8"))
                if relative in before
                else {}
            )
            new_doc = tomllib.loads(content.decode("utf-8"))
            old_tools = old_doc.get("tools", {})
            new_tools = new_doc.get("tools", {})
            if not isinstance(old_tools, dict) or not isinstance(new_tools, dict):
                raise RuntimeError(
                    f"mise lock has malformed tools table in {relative.name}"
                )
            new_metadata = {
                key: value for key, value in new_doc.items() if key != "tools"
            }
            old_metadata = {
                key: value for key, value in old_doc.items() if key != "tools"
            }
            metadata_changed = (
                old_metadata != new_metadata
                if relative in before
                else new_metadata != {"lockfile_version": 5}
            )
            if metadata_changed:
                raise RuntimeError(
                    f"mise lock changed metadata outside [tools] in {relative.name}"
                )
            changed_tools = {
                name
                for name in old_tools.keys() | new_tools.keys()
                if _canonical_lock_entries(old_tools.get(name))
                != _canonical_lock_entries(new_tools.get(name))
            }
            unexpected_tools = changed_tools - selected_tools
            if unexpected_tools:
                raise RuntimeError(
                    f"mise lock changed unselected tools in {relative.name}: "
                    + ", ".join(sorted(unexpected_tools))
                )
            for tool in changed_tools & selected_tools:
                entry = new_tools[tool]
                entries = entry if isinstance(entry, list) else [entry]
                if any(not isinstance(item, dict) for item in entries):
                    raise RuntimeError(
                        f"mise lock has malformed entries for {tool} in {relative.name}"
                    )
                requested_values = selected_requests or selected_versions
                target_request = requested_values[tool]
                new_selected_indices = _selected_lock_indices(
                    entries, target_request, relative.name, tool
                )
                if any(
                    entries[index].get("version") != selected_versions[tool]
                    for index in new_selected_indices
                ):
                    raise RuntimeError(
                        f"mise lock {relative.name} does not contain "
                        f"{tool}@{selected_versions[tool]}"
                    )
                old_entries = old_tools.get(tool)
                old_entries = (
                    old_entries if isinstance(old_entries, list) else [old_entries]
                )
                new_entries = entry if isinstance(entry, list) else [entry]
                if old_entries and all(isinstance(item, dict) for item in old_entries):
                    old_config = _config_for_lock(relative, before, tool)
                    old_request = _request_from_files(before, old_config, tool)
                    if old_request is not None:
                        old_selected_indices = set(
                            _selected_lock_indices(
                                old_entries, old_request, relative.name, tool
                            )
                        )
                    elif len(old_entries) == 1:
                        old_selected_indices = {0}
                    else:
                        raise RuntimeError(
                            f"cannot identify previous {tool} lock record in {relative.name}"
                        )
                    old_unselected = [
                        item
                        for index, item in enumerate(old_entries)
                        if index not in old_selected_indices
                    ]
                    new_unselected = [
                        item
                        for index, item in enumerate(entries)
                        if index not in new_selected_indices
                    ]
                    if _canonical_lock_entries(
                        old_unselected
                    ) != _canonical_lock_entries(new_unselected):
                        raise RuntimeError(
                            f"mise lock changed unselected {tool} records in {relative.name}"
                        )
                    old_backends = {item.get("backend") for item in old_entries}
                    new_backends = {
                        item.get("backend")
                        for item in new_entries
                        if isinstance(item, dict)
                    }
                    if old_backends != new_backends:
                        raise RuntimeError(
                            f"mise lock changed backend metadata for {tool} in {relative.name}"
                        )
                    old_options = {str(item.get("options")) for item in old_entries}
                    new_options = {
                        str(item.get("options"))
                        for item in new_entries
                        if isinstance(item, dict)
                    }
                    if old_options != new_options:
                        raise RuntimeError(
                            f"mise lock changed options metadata for {tool} in {relative.name}"
                        )
    obsolete_sidecars: list[tuple] = []
    owned_sidecars: list[tuple] = []
    sidecar_publisher: Any | None = None
    # Check managed bytes before staging any sidecar. A later check catches
    # edits made while sidecars were copied.
    _assert_managed_snapshot(config_dir, before)
    if changed:
        try:
            import deps_bulk_sidecars
        except ModuleNotFoundError:
            import importlib.util

            sidecar_path = Path(__file__).with_name("deps_bulk_sidecars.py")
            spec = importlib.util.spec_from_file_location(
                "deps_bulk_sidecars", sidecar_path
            )
            if spec is None or spec.loader is None:
                raise RuntimeError("mise sidecar publisher is unavailable") from None
            deps_bulk_sidecars = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(deps_bulk_sidecars)
        sidecar_publisher = deps_bulk_sidecars
    try:
        with cancellation.cancellation_boundary():
            # Keep one SIGTERM handler and rollback owner across the entire
            # sidecar-plus-lock publication window.
            if sidecar_publisher is not None:
                _obsolete_sidecar_names, _created_sidecar_names = (
                    sidecar_publisher.publish_sidecars(
                        config_dir,
                        scratch_config,
                        selected_tools,
                        repo_root=repo_root,
                        owned_directories=owned_sidecars,
                        obsolete_directories=obsolete_sidecars,
                    )
                )
            # The resolver ran against a disposable copy. Refuse to publish
            # over edits made to the live config while it was running.
            _assert_managed_snapshot(config_dir, before)
            for relative, content in changed.items():
                destination = config_dir / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                original = before.get(relative)
                try:
                    current = destination.read_bytes()
                except FileNotFoundError:
                    current = None
                if current != original:
                    raise MiseManagedFilesDrift(
                        f"managed mise file changed before publication: {relative}",
                        paths=((CONFIG_RELATIVE / relative).as_posix(),),
                    )
                _atomic_write(destination, content)
    except BaseException as publish_error:
        if mutation_ledger is not None:
            mutation_ledger.record_sidecars(owned_sidecars)
        restore_errors: list[BaseException] = []
        try:
            with cancellation.rollback_boundary():
                for relative in reversed(list(changed)):
                    destination = config_dir / relative
                    try:
                        try:
                            current = destination.read_bytes()
                        except FileNotFoundError:
                            current = None
                        original = before.get(relative)
                        if current == original:
                            continue
                        if current != changed[relative]:
                            conflicting_path = (CONFIG_RELATIVE / relative).as_posix()
                            conflict = MiseManagedFilesDrift(
                                f"managed mise file changed since lock publication: {relative}",
                                paths=(conflicting_path,),
                            )
                            if isinstance(
                                publish_error, cancellation.CancellationRequested
                            ):
                                cancellation.add_preserved_paths(
                                    publish_error, (conflicting_path,)
                                )
                            else:
                                restore_errors.append(conflict)
                            continue
                        if relative in before:
                            _atomic_write(destination, before[relative])
                        else:
                            destination.unlink(missing_ok=True)
                    except cancellation.CancellationRequested:
                        raise
                    except BaseException as restore_error:
                        restore_errors.append(restore_error)
                if sidecar_publisher is not None:
                    try:
                        sidecar_publisher.discard_staged_sidecars(
                            config_dir, owned_sidecars
                        )
                    except cancellation.CancellationRequested:
                        raise
                    except BaseException as cleanup_error:
                        restore_errors.append(cleanup_error)
        except cancellation.CancellationRequested as rollback_cancel:
            if isinstance(publish_error, MiseManagedFilesDrift):
                cancellation.add_preserved_paths(rollback_cancel, publish_error.paths)
            for restore_error in restore_errors:
                if isinstance(restore_error, MiseManagedFilesDrift):
                    cancellation.add_preserved_paths(
                        rollback_cancel, restore_error.paths
                    )
            if restore_errors:
                rollback_cancel.add_note(
                    "publication rollback cleanup failed: "
                    + "; ".join(str(error) for error in restore_errors)
                )
            if isinstance(publish_error, cancellation.CancellationRequested):
                cancellation.add_preserved_paths(
                    publish_error, rollback_cancel.preserve_paths
                )
                publish_error.add_note(
                    "additional cancellation arrived during publication rollback"
                )
                raise publish_error from None
            rollback_cancel.add_note(
                "publication rollback was interrupted after "
                f"{type(publish_error).__name__}"
            )
            raise rollback_cancel from publish_error
        if restore_errors:
            publish_error.add_note(
                "publication rollback was incomplete: "
                + "; ".join(str(error) for error in restore_errors)
            )
        conflicting_paths = {
            path
            for error in restore_errors
            if isinstance(error, MiseManagedFilesDrift)
            for path in error.paths
        }
        if conflicting_paths:
            if isinstance(publish_error, MiseManagedFilesDrift):
                publish_error.paths = tuple(
                    sorted(set(publish_error.paths) | conflicting_paths)
                )
            else:
                raise MiseManagedFilesDrift(
                    "concurrent managed mise edits prevented publication rollback",
                    paths=tuple(sorted(conflicting_paths)),
                ) from publish_error
        raise
    # Record actual published managed bytes before cleanup can deliver a
    # deferred termination signal. A successfully moved old graph is separately
    # registered by the caller-owned retirement list for compare-safe rollback.
    if mutation_ledger is not None and repo_root is not None:
        mutation_ledger.record_sidecars(owned_sidecars)
        mutation_ledger.record(
            repo_root,
            [(CONFIG_RELATIVE / relative).as_posix() for relative in changed],
        )
    # Retire old graphs only after the lock transaction has committed. An
    # interrupted or failed cleanup leaves an unreferenced graph behind.
    if sidecar_publisher is not None:
        retired_sidecars = (
            mutation_ledger.retired_sidecars if mutation_ledger is not None else []
        )
        sidecar_publisher.prune_obsolete_sidecars(
            config_dir,
            obsolete_sidecars,
            retired_directories=retired_sidecars,
        )


def _assert_repository_config_path(root: Path, relative: Path) -> None:
    """Reject linked config ancestors that could redirect a worktree write."""
    repository = Path(root).resolve(strict=True)
    current = repository
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("refusing symlinked mise config path component")
        resolved = current.resolve(strict=False)
        if not resolved.is_relative_to(repository):
            raise ValueError("mise config path resolves outside the worktree")


def _atomic_write(path: Path, content: bytes) -> None:
    """Replace a managed file atomically so an interrupted publish stays readable."""
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".deps-bulk-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, path.stat().st_mode & 0o777 if path.exists() else 0o644)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _config_projection(
    document: dict[str, Any], selected_versions: dict[str, str]
) -> dict[str, Any]:
    projected = deepcopy(document)
    tools = projected.get("tools", {})
    if not isinstance(tools, dict):
        return projected
    for tool in selected_versions:
        if tool not in tools:
            continue
        value = tools[tool]
        if isinstance(value, dict):
            value["version"] = "<selected-version>"
            if tool == "http:tailscale":
                platforms = value.get("platforms", {})
                if isinstance(platforms, dict):
                    for platform in platforms.values():
                        if isinstance(platform, dict):
                            for field in ("url", "checksum_url"):
                                if field in platform:
                                    platform[field] = "<selected-tailscale-artifact>"
        else:
            tools[tool] = "<selected-version>"
    return projected


def _config_for_lock(lock_path: Path, files: dict[Path, bytes], tool: str) -> Path:
    env_name = (
        lock_path.name[len("mise.") : -len(".lock")]
        if lock_path.name.startswith("mise.")
        else ""
    )
    env_scoped = Path(f"config.{env_name}.toml") if env_name else None
    if env_scoped is not None and env_scoped in files:
        env_tools = tomllib.loads(files[env_scoped].decode("utf-8")).get("tools", {})
        if isinstance(env_tools, dict) and tool in env_tools:
            return env_scoped
    flat_fragments = sorted(
        path
        for path in files
        if path.parts[:1] == ("conf.d",)
        and len(path.parts) == 2
        and path.suffix == ".toml"
    )
    topic_fragments = sorted(
        path
        for path in files
        if path.parts[:1] == ("conf.d",)
        and len(path.parts) == 3
        and path.parts[-1] == "mise.toml"
    )
    paths = [
        *flat_fragments,
        *topic_fragments,
        Path("config.toml"),
    ]
    effective = Path("config.toml") if Path("config.toml") in files else None
    for path in paths:
        content = files.get(path)
        if content is None:
            continue
        tools = tomllib.loads(content.decode("utf-8")).get("tools", {})
        if isinstance(tools, dict) and tool in tools:
            effective = path
    if effective is None:
        raise RuntimeError(f"cannot identify previous {tool} config")
    return effective


def _request_from_files(
    files: dict[Path, bytes], config_path: Path, tool: str
) -> str | None:
    content = files.get(config_path)
    if content is None:
        return None
    document = tomllib.loads(content.decode("utf-8"))
    tools = document.get("tools", {})
    if not isinstance(tools, dict) or tool not in tools:
        return None
    value = tools[tool]
    request = value.get("version") if isinstance(value, dict) else value
    return request if isinstance(request, str) else None


def relock(root: Path, rows: list[dict[str, Any]], mise_bin: str = "mise") -> None:
    """Reconcile selected requests and verify exact resolved lock versions."""
    selected_rows = [
        row
        for row in rows
        if row.get("status") in {"selected", "candidate", "applied"}
        and row.get("source") == "mise-tool"
    ]
    if not selected_rows:
        return
    config_dir = root / CONFIG_RELATIVE
    _assert_repository_config_path(root, CONFIG_RELATIVE)
    scopes: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for row in selected_rows:
        name = str(row["name"])
        _, target_request, resolved_version = _request_targets(row)
        relative_config = _config_relative_for_row(row)
        match = (
            re.fullmatch(r"config\.([A-Za-z0-9_-]+)\.toml", relative_config.name)
            if relative_config.parent == Path(".")
            else None
        )
        owner_env = match.group(1) if match else ""
        owning_envs = {str(row.get("environment") or "")}
        if not owner_env:
            owning_envs.update(_lock_owners(config_dir, name))
        else:
            owning_envs = {owner_env}
        for env_name in owning_envs:
            if not owner_env and env_name:
                override = config_dir / f"config.{env_name}.toml"
                if override.is_file():
                    try:
                        overridden_tools = tomllib.loads(
                            override.read_text(encoding="utf-8")
                        ).get("tools", {})
                    except OSError as exc:
                        raise MiseFilesystemError(
                            f"cannot inspect mise environment config {override.name} ({type(exc).__name__})"
                        ) from exc
                    except tomllib.TOMLDecodeError as exc:
                        raise RuntimeError(
                            f"cannot parse mise environment config {override.name}"
                        ) from exc
                    if not isinstance(overridden_tools, dict):
                        raise RuntimeError(
                            f"cannot inspect malformed tools table in {override.name}"
                        )
                    if name in overridden_tools:
                        continue
            scopes.setdefault((env_name, name), set()).add(
                (target_request, resolved_version)
            )

    with _isolated_config(config_dir, "", "deps-bulk-relock-") as (
        scratch_config,
        child_env,
    ):
        for (env_name, tool), targets in sorted(scopes.items()):
            if len(targets) != 1:
                raise RuntimeError(
                    f"selected rows disagree on the request or resolved {tool} "
                    f"target for {env_name or 'default'}: "
                    f"{', '.join(map(str, sorted(targets)))}"
                )
            child_env.pop("MISE_ENV", None)
            if env_name:
                child_env["MISE_ENV"] = env_name
            target_request, resolved_version = next(iter(targets))
            before = _managed_config_files(scratch_config)
            try:
                process = cancellation.run(
                    [mise_bin, "lock", "--global", f"{tool}@{target_request}"],
                    cwd=scratch_config,
                    env=child_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=300,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise MiseInfrastructureError(
                    f"mise targeted lock failed for {tool} ({type(exc).__name__})"
                ) from exc
            if process.returncode != 0:
                raise _lock_failure("targeted lock", tool, process)
            after = _managed_config_files(scratch_config)
            pin_path = _effective_config_path(scratch_config, env_name, tool)
            if _requested_version(pin_path, tool) != target_request:
                raise RuntimeError(
                    f"mise config did not retain {tool}@{target_request} in {pin_path.name}"
                )
            _assert_locked_version(scratch_config, env_name, tool, resolved_version)
            _publish_lock_changes(
                config_dir,
                scratch_config,
                before,
                after,
                {tool: resolved_version},
                selected_requests={tool: target_request},
                planned_scopes={env_name},
                repo_root=root,
                owned_paths=_relock_owned_paths(selected_rows, tool),
                mutation_ledger=next(
                    (
                        row.get("_bulk_mutation_ledger")
                        for row in selected_rows
                        if row.get("_bulk_mutation_ledger") is not None
                    ),
                    None,
                ),
            )


def _relock_owned_paths(rows: list[dict[str, Any]], tool: str) -> list[str]:
    """Share a mutable ownership list across rows before publishing a relock."""
    matching = [row for row in rows if row.get("name") == tool]
    if not matching:
        return []
    ownership = matching[0].setdefault("owned_paths", [])
    if not isinstance(ownership, list):
        ownership = []
        matching[0]["owned_paths"] = ownership
    for row in matching[1:]:
        row["owned_paths"] = ownership
    return ownership
