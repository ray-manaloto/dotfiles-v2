"""Locate repository-managed mise declarations in low-to-high precedence order."""

import tomllib
from collections.abc import Iterable
from glob import glob
from pathlib import Path
from typing import Any


def global_config_paths(config_dir: Path, *, environments: bool = False) -> list[Path]:
    """Include role files only for callers inspecting declarations across all roles."""
    fragments = config_dir / "conf.d"
    paths = [
        *(fragments / name for name in sorted(glob("*.toml", root_dir=fragments))),
        *(fragments / name for name in sorted(glob("*/mise.toml", root_dir=fragments))),
        config_dir / "config.toml",
    ]
    if environments:
        paths.extend(sorted(config_dir.glob("config.*.toml")))
    return [path for path in paths if path.is_file()]


def project_config_paths(root: Path) -> list[Path]:
    """Project doctor declarations use flat fragments to preserve their working directory."""
    fragments = root / "mise/conf.d"
    paths = [
        *(fragments / name for name in sorted(glob("*.toml", root_dir=fragments))),
        root / "mise.toml",
    ]
    return [path for path in paths if path.is_file()]


def merged_config(paths: Iterable[Path]) -> dict[str, Any]:
    """Collect named declarations for repository checks, replacing each entry as a unit.

    Doctor entries are named under doctor.checks. Callers that need individual
    sources or nested bootstrap declarations should inspect the ordered files.
    """
    result: dict[str, Any] = {}
    for path in paths:
        with path.open("rb") as stream:
            config = tomllib.load(stream)
        for section, value in config.items():
            if section == "doctor" and isinstance(value, dict):
                doctor = result.setdefault("doctor", {})
                doctor.setdefault("checks", {}).update(value.get("checks", {}))
                doctor.update({k: v for k, v in value.items() if k != "checks"})
            elif isinstance(value, dict):
                result.setdefault(section, {}).update(value)
            else:
                result[section] = value
    return result


def global_config(config_dir: Path) -> dict[str, Any]:
    """Read declarations shared by all roles, including global fragments."""
    return merged_config(global_config_paths(config_dir))
