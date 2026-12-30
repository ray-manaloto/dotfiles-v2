"""Locate repository-managed mise declarations in low-to-high precedence order."""

import os
import tomllib
from collections.abc import Iterable
from pathlib import Path
from stat import S_ISDIR, S_ISLNK, S_ISREG
from typing import Any, NoReturn


def _raise_path_error(path: Path, exc: OSError) -> NoReturn:
    raise type(exc)(f"{path}: {exc}") from exc


def _is_config_file(path: Path) -> bool:
    """Return whether a candidate is a file, surfacing broken/unreadable links."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        _raise_path_error(path, exc)

    if S_ISLNK(info.st_mode):
        try:
            info = path.stat()
        except OSError as exc:
            _raise_path_error(path, exc)
    return S_ISREG(info.st_mode)


def _entries(directory: Path) -> list[Path]:
    try:
        with os.scandir(directory) as entries:
            return [Path(entry.path) for entry in entries]
    except OSError as exc:
        _raise_path_error(directory, exc)


def _fragment_files(directory: Path, *, folders: bool) -> list[Path]:
    if not _path_exists(directory):
        return []
    result: list[Path] = []
    for entry in _entries(directory):
        name = entry.name
        if name.startswith("."):
            continue
        if not folders:
            if name.endswith(".toml") and _is_config_file(entry):
                result.append(entry)
            continue
        try:
            info = entry.stat()
        except OSError as exc:
            _raise_path_error(entry, exc)
        if S_ISDIR(info.st_mode):
            nested = entry / "mise.toml"
            if _is_config_file(nested):
                result.append(nested)
    return sorted(result)


def _optional_file(path: Path) -> list[Path]:
    return [path] if _is_config_file(path) else []


def _path_exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        _raise_path_error(path, exc)
    return True


def global_config_paths(config_dir: Path, *, environments: bool = False) -> list[Path]:
    """Include role files only for callers inspecting declarations across all roles."""
    fragments = config_dir / "conf.d"
    paths = [
        *_fragment_files(fragments, folders=False),
        *_fragment_files(fragments, folders=True),
        *_optional_file(config_dir / "config.toml"),
    ]
    if environments and _path_exists(config_dir):
        paths.extend(
            path
            for path in sorted(_entries(config_dir))
            if path.name.startswith("config.")
            and path.name.endswith(".toml")
            and len(path.name) > len("config..toml")
            and _is_config_file(path)
        )
    return paths


def dotfile_source(config_dir: Path, config_file: Path, source: str) -> Path:
    """Keep a managed source under its explicit config root or its declaring directory."""
    prefix = "{{ mise_config_dir }}/"
    root = config_dir if source.startswith(prefix) else config_file.parent
    relative = Path(source.removeprefix(prefix))
    path = root / relative
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or not path.resolve().is_relative_to(root.resolve())
    ):
        raise ValueError("dotfile source escapes its directory")
    return path


def project_config_paths(root: Path) -> list[Path]:
    """Project doctor declarations use flat fragments to preserve their working directory."""
    fragments = root / "mise/conf.d"
    paths = [
        *_fragment_files(fragments, folders=False),
        *_optional_file(root / "mise.toml"),
    ]
    return paths


def _merge_settings(target: dict[str, Any], source: dict[str, Any]) -> None:
    for name, value in source.items():
        existing = target.get(name)
        if isinstance(existing, dict) and isinstance(value, dict):
            _merge_settings(existing, value)
        else:
            target[name] = value


def merged_config(paths: Iterable[Path]) -> dict[str, Any]:
    """Collect named declarations for repository checks, replacing each entry as a unit.

    Nested settings merge by key. Doctor entries are named under doctor.checks.
    Inspect the ordered files for individual sources or nested bootstrap declarations.
    """
    result: dict[str, Any] = {}
    for path in paths:
        try:
            with path.open("rb") as stream:
                config = tomllib.load(stream)
        except tomllib.TOMLDecodeError as exc:
            raise tomllib.TOMLDecodeError(
                f"{path}: {exc.msg}", exc.doc, exc.pos
            ) from exc
        except UnicodeDecodeError as exc:
            raise UnicodeDecodeError(
                exc.encoding, exc.object, exc.start, exc.end, f"{path}: {exc.reason}"
            ) from exc
        except OSError as exc:
            _raise_path_error(path, exc)
        for section in (
            "settings",
            "doctor",
            "tools",
            "vars",
            "alias",
            "tasks",
            "task_config",
            "plugins",
            "dotfiles",
            "dotfile_groups",
            "bootstrap",
        ):
            if section in config and not isinstance(config[section], dict):
                raise ValueError(f"{path}: expected [{section}] to be a TOML table")
        for name, value in config.get("dotfiles", {}).items():
            if not isinstance(value, (str, dict)):
                raise ValueError(
                    f"{path}: expected [dotfiles.{name}] to be a source string or TOML table"
                )
        for name, value in config.get("dotfile_groups", {}).items():
            if not isinstance(value, dict):
                raise ValueError(
                    f"{path}: expected [dotfile_groups.{name}] to be a TOML table"
                )
        doctor_value = config.get("doctor")
        if (
            doctor_value is not None
            and "checks" in doctor_value
            and not isinstance(doctor_value["checks"], dict)
        ):
            raise ValueError(f"{path}: expected [doctor.checks] to be a TOML table")
        if doctor_value is not None:
            for check_name, check_value in doctor_value.get("checks", {}).items():
                if not isinstance(check_value, dict):
                    raise ValueError(
                        f"{path}: expected [doctor.checks.{check_name}] to be a TOML table"
                    )
        for section, value in config.items():
            if section == "settings":
                previous = result.get(section)
                if isinstance(previous, dict) and isinstance(value, dict):
                    _merge_settings(previous, value)
                else:
                    result[section] = value
            elif section == "doctor":
                doctor = result.setdefault("doctor", {})
                doctor.setdefault("checks", {}).update(value.get("checks", {}))
                doctor.update({k: v for k, v in value.items() if k != "checks"})
            elif isinstance(value, dict):
                previous = result.get(section)
                if isinstance(previous, dict):
                    previous.update(value)
                else:
                    result[section] = value
            else:
                result[section] = value
    return result


def global_config(config_dir: Path) -> dict[str, Any]:
    """Read declarations shared by all roles, including global fragments."""
    return merged_config(global_config_paths(config_dir))


def project_config(root: Path) -> dict[str, Any]:
    """Read the project's doctor declarations from mise.toml and mise/conf.d fragments."""
    return merged_config(project_config_paths(root))


def declaration_paths(root: Path) -> list[Path]:
    """All managed project and global declarations, before overrides hide entries."""
    return project_config_paths(root) + global_config_paths(
        root / "unix/home/.config/mise", environments=True
    )


def check_doctor_names(root: Path) -> None:
    seen: dict[str, Path] = {}
    paths = declaration_paths(root)
    for required in ("mise.toml", "unix/home/.config/mise/config.toml"):
        if root / required not in paths:
            raise ValueError(f"missing {required}")
    for path in paths:
        for name in merged_config([path]).get("doctor", {}).get("checks", {}):
            if name in seen:
                raise ValueError(
                    f"duplicate doctor check {name}: {seen[name]} and {path}"
                )
            seen[name] = path


if __name__ == "__main__":
    try:
        check_doctor_names(Path("."))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"doctor-check-names-unique: {exc}") from exc
