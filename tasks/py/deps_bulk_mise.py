"""Mise tool discovery and updates for the deps:bulk task."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
from collections.abc import Generator
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any

CONFIG_RELATIVE = Path("unix/home/.config/mise")


def _environments(config_dir: Path) -> list[str]:
    """Return the configured environments that have tools or committed locks."""
    environments: set[str] = set()
    for config in config_dir.glob("config.*.toml"):
        environment = config.name[len("config.") : -len(".toml")]
        try:
            document = tomllib.loads(config.read_text(encoding="utf-8"))
        except OSError, tomllib.TOMLDecodeError:
            continue
        if document.get("tools"):
            environments.add(environment)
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
    for directory in (data_dir, cache_dir, state_dir):
        directory.mkdir()
    child_env = {
        key: value
        for key, value in os.environ.items()
        if key
        in {
            "PATH",
            "MISE_GITHUB_TOKEN",
            "MISE_GITHUB_ENTERPRISE_TOKEN",
            "MISE_GITLAB_TOKEN",
        }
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
                    result = subprocess.run(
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
                        _error_row(env_name, f"cannot run mise outdated: {exc}")
                    )
                    continue
                if result.returncode != 0:
                    detail = (result.stderr or result.stdout).strip().splitlines()
                    rows.append(
                        _error_row(
                            env_name,
                            f"mise outdated exited {result.returncode}: {' | '.join(detail[-3:])}",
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
                    source = item.get("source", {})
                    relative = _config_location(source, config_dir, scratch_config)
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
                            "requested": requested,
                            "current": current,
                            "request_after": bump_request if use_bump else "",
                            "environment": env_name,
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
        )
        prior = unique.get(key)
        if prior is None or (
            row.get("environment") == prior.get("environment")
            and row.get("requires_bump")
            and not prior.get("requires_bump")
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


def _string_value(value: Any) -> str:
    return str(value) if value is not None else ""


_VERSION_PREFIX = re.compile(r"^[v=\s]*(\d+)")
_VERSION_PARTS = re.compile(r"^[v=\s]*([0-9]+(?:\.[0-9]+)*)")


def _is_major_version(old: str, new: str) -> bool:
    old_match = _VERSION_PREFIX.match(old)
    new_match = _VERSION_PREFIX.match(new)
    return bool(old_match and new_match and old_match.group(1) != new_match.group(1))


def _same_version(old: str, new: str) -> bool:
    old_match = _VERSION_PARTS.match(old)
    new_match = _VERSION_PARTS.match(new)
    if not old_match or not new_match:
        return old == new
    old_parts = tuple(int(part) for part in old_match.group(1).split("."))
    new_parts = tuple(int(part) for part in new_match.group(1).split("."))
    width = max(len(old_parts), len(new_parts))
    return old_parts + (0,) * (width - len(old_parts)) == new_parts + (0,) * (
        width - len(new_parts)
    )


def _config_location(source: Any, config_dir: Path, scratch_config: Path) -> str:
    if not isinstance(source, dict) or not isinstance(source.get("path"), str):
        return str(CONFIG_RELATIVE / "config.toml")
    source_path = Path(source["path"])
    try:
        relative = source_path.relative_to(scratch_config)
    except ValueError:
        return str(CONFIG_RELATIVE / "config.toml")
    return str((CONFIG_RELATIVE / relative).as_posix())


def apply(root: Path, row: dict[str, Any], mise_bin: str = "mise") -> None:
    """Apply one exact request with mise lock, without installing the tool."""
    if row.get("source") != "mise-tool" or row.get("status") == "error":
        raise ValueError("apply expects a successful mise-tool candidate row")
    name = row.get("name")
    if not isinstance(name, str) or not name:
        raise ValueError("mise candidate has no tool name")
    env_name = row.get("environment", "")
    relative_config = _config_relative_for_row(row)
    version = row.get("new")
    if not isinstance(version, str) or not version:
        raise ValueError("mise candidate has no exact target version")
    command = [mise_bin, "lock", "--global", f"{name}@{version}"]
    config_dir = root / CONFIG_RELATIVE
    if not config_dir.is_dir():
        raise RuntimeError(f"mise config directory is missing: {CONFIG_RELATIVE}")
    with _isolated_config(config_dir, env_name, "deps-bulk-apply-") as (
        scratch_config,
        child_env,
    ):
        scratch_pin = scratch_config / relative_config
        before = _managed_config_files(scratch_config)
        old_request = str(row.get("old") or "")
        current_request = _requested_version(scratch_pin, name)
        if current_request != version:
            if current_request != old_request:
                raise RuntimeError(
                    f"Unexpected {name} request {current_request!r}; "
                    f"expected {old_request!r} or {version!r}"
                )
            _set_tool_request(
                mise_bin, scratch_pin, name, version, current_request, child_env
            )
        result = subprocess.run(
            command,
            cwd=scratch_config,
            env=child_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip().splitlines()
            raise RuntimeError(
                f"mise lock exited {result.returncode} for {name}: {' | '.join(detail[-3:])}"
            )
        after = _managed_config_files(scratch_config)
        if _requested_version(scratch_pin, name) != version:
            raise RuntimeError(f"mise config did not retain {name}@{version}")
        _assert_locked_version(scratch_config, str(env_name or ""), name, version)
        _publish_lock_changes(
            config_dir, scratch_config, before, after, {name: version}
        )


_CONFIG_FILE = re.compile(r"config(?:\.[A-Za-z0-9_-]+)?\.toml\Z")
_LOCK_FILE = re.compile(r"mise(?:\.[A-Za-z0-9_-]+)?\.lock\Z")


def _managed_config_files(config_dir: Path) -> dict[Path, bytes]:
    return {
        path.relative_to(config_dir): path.read_bytes()
        for path in config_dir.iterdir()
        if path.is_file()
        and (_CONFIG_FILE.fullmatch(path.name) or _LOCK_FILE.fullmatch(path.name))
    }


def _config_relative_for_row(row: dict[str, Any]) -> Path:
    raw = row.get("location")
    location = Path(str(raw)) if raw else CONFIG_RELATIVE / "config.toml"
    try:
        relative = location.relative_to(CONFIG_RELATIVE)
    except ValueError as exc:
        raise ValueError(f"unexpected mise config location: {location}") from exc
    if not _CONFIG_FILE.fullmatch(relative.name) or relative.parent != Path("."):
        raise ValueError(f"unexpected mise config location: {location}")
    return relative


def _requested_version(config_path: Path, tool: str) -> str:
    try:
        document = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RuntimeError(
            f"cannot read mise pin in {config_path.name}: {exc}"
        ) from exc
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
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RuntimeError(
            f"cannot read mise pin in {config_path.name}: {exc}"
        ) from exc
    tool_value = document.get("tools", {}).get(tool)
    if isinstance(tool_value, dict):
        if tool_value.get("version") != current:
            raise RuntimeError(f"unexpected {tool} version field in {config_path.name}")
        key = f"tools.{json.dumps(tool)}.version"
    else:
        key = f"tools.{json.dumps(tool)}"
    try:
        result = subprocess.run(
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
        raise RuntimeError(f"mise config set failed for {tool}: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise RuntimeError(
            f"mise config set failed for {tool}: {' | '.join(detail[-3:])}"
        )
    if _requested_version(config_path, tool) != version:
        raise RuntimeError(f"mise config set did not update {tool} to {version}")


def _effective_config_path(config_dir: Path, env_name: str, tool: str) -> Path:
    env_config = config_dir / f"config.{env_name}.toml" if env_name else None
    if env_config and env_config.is_file():
        try:
            env_tools = tomllib.loads(env_config.read_text(encoding="utf-8")).get(
                "tools", {}
            )
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise RuntimeError(
                f"cannot inspect mise environment config {env_config.name}: {exc}"
            ) from exc
        if tool in env_tools:
            return env_config
    return config_dir / "config.toml"


def _lock_owners(config_dir: Path, tool: str) -> set[str]:
    owners: set[str] = set()
    for lock_path in config_dir.glob("mise*.lock"):
        if not _LOCK_FILE.fullmatch(lock_path.name):
            continue
        try:
            document = tomllib.loads(lock_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise RuntimeError(f"cannot inspect {lock_path.name}: {exc}") from exc
        if tool in document.get("tools", {}):
            owners.add(
                lock_path.name[len("mise.") : -len(".lock")]
                if lock_path.name.startswith("mise.")
                else ""
            )
    return owners


def _assert_locked_version(
    config_dir: Path, env_name: str, tool: str, expected: str
) -> None:
    lock_path = config_dir / (f"mise.{env_name}.lock" if env_name else "mise.lock")
    try:
        document = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RuntimeError(f"cannot verify {lock_path.name}: {exc}") from exc
    entry = document.get("tools", {}).get(tool)
    entries = entry if isinstance(entry, list) else [entry]
    versions = {
        item.get("version")
        for item in entries
        if isinstance(item, dict) and isinstance(item.get("version"), str)
    }
    if expected not in versions:
        raise RuntimeError(f"{lock_path.name} does not lock {tool}@{expected}")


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


def _publish_lock_changes(
    config_dir: Path,
    scratch_config: Path,
    before: dict[Path, bytes],
    after: dict[Path, bytes],
    selected_versions: dict[str, str],
) -> None:
    """Publish only selected config/lock changes and their immutable sidecars."""
    selected_tools = set(selected_versions)
    changed = {
        relative: content
        for relative, content in after.items()
        if before.get(relative) != content
    }
    unexpected = [
        relative
        for relative in changed
        if not (
            _CONFIG_FILE.fullmatch(relative.name) or _LOCK_FILE.fullmatch(relative.name)
        )
    ]
    if unexpected:
        raise RuntimeError(
            "mise lock changed unmanaged files: " + ", ".join(map(str, unexpected))
        )
    for relative, content in changed.items():
        if _CONFIG_FILE.fullmatch(relative.name):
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
            for name, version in selected_versions.items():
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
            old_doc = (
                tomllib.loads(before[relative].decode("utf-8"))
                if relative in before
                else {}
            )
            new_doc = tomllib.loads(content.decode("utf-8"))
            old_tools = old_doc.get("tools", {})
            new_tools = new_doc.get("tools", {})
            changed_tools = {
                name
                for name in old_tools.keys() | new_tools.keys()
                if old_tools.get(name) != new_tools.get(name)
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
                versions = {
                    item.get("version")
                    for item in entries
                    if isinstance(item, dict) and isinstance(item.get("version"), str)
                }
                if selected_versions[tool] not in versions:
                    raise RuntimeError(
                        f"mise lock {relative.name} does not contain "
                        f"{tool}@{selected_versions[tool]}"
                    )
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
        deps_bulk_sidecars.publish_sidecars(config_dir, scratch_config, selected_tools)
    for relative, content in changed.items():
        destination = config_dir / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)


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
        else:
            tools[tool] = "<selected-version>"
    return projected


def relock(root: Path, rows: list[dict[str, Any]], mise_bin: str = "mise") -> None:
    """Reconcile selected exact versions using targeted, non-installing locks."""
    selected_rows = [
        row
        for row in rows
        if row.get("status") in {"selected", "candidate", "applied"}
        and row.get("source") == "mise-tool"
    ]
    if not selected_rows:
        return
    config_dir = root / CONFIG_RELATIVE
    scopes: dict[tuple[str, str], set[str]] = {}
    for row in selected_rows:
        name = str(row["name"])
        version = str(row.get("new") or "")
        if not version:
            continue
        location = Path(str(row.get("location") or CONFIG_RELATIVE / "config.toml"))
        if location.parent != CONFIG_RELATIVE:
            raise RuntimeError(f"unexpected mise config location: {location}")
        match = re.fullmatch(r"config(?:\.([A-Za-z0-9_-]+))?\.toml", location.name)
        if not match:
            raise RuntimeError(f"unexpected mise config location: {location}")
        owner_env = match.group(1)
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
                    except (OSError, tomllib.TOMLDecodeError) as exc:
                        raise RuntimeError(
                            f"cannot inspect mise environment config {override.name}: {exc}"
                        ) from exc
                    if name in overridden_tools:
                        continue
            scopes.setdefault((env_name, name), set()).add(version)

    with _isolated_config(config_dir, "", "deps-bulk-relock-") as (
        scratch_config,
        child_env,
    ):
        for (env_name, tool), versions in sorted(scopes.items()):
            if len(versions) != 1:
                raise RuntimeError(
                    f"selected rows disagree on the exact {tool} version for "
                    f"{env_name or 'default'}: {', '.join(sorted(versions))}"
                )
            child_env.pop("MISE_ENV", None)
            if env_name:
                child_env["MISE_ENV"] = env_name
            version = next(iter(versions))
            before = _managed_config_files(scratch_config)
            try:
                process = subprocess.run(
                    [mise_bin, "lock", "--global", f"{tool}@{version}"],
                    cwd=scratch_config,
                    env=child_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=300,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise RuntimeError(
                    f"mise targeted lock failed for {tool}: {exc}"
                ) from exc
            if process.returncode != 0:
                detail = (process.stderr or process.stdout).strip().splitlines()
                raise RuntimeError(
                    f"mise targeted lock failed for {tool}: {' | '.join(detail[-3:])}"
                )
            after = _managed_config_files(scratch_config)
            pin_path = _effective_config_path(scratch_config, env_name, tool)
            if _requested_version(pin_path, tool) != version:
                raise RuntimeError(
                    f"mise config did not retain {tool}@{version} in {pin_path.name}"
                )
            _assert_locked_version(scratch_config, env_name, tool, version)
            _publish_lock_changes(
                config_dir, scratch_config, before, after, {tool: version}
            )
