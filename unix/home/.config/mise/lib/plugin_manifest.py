"""Manifest lookup and typed JSON fields for plugin and mirror checks."""

import json
from pathlib import Path

SHADOW_NOTE = (
    'Default {component}/ folder is ignored because the manifest sets "{component}"'
)


def read_object(path: Path, key: str = "", *, optional_key: bool = False) -> dict:
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        if path.is_symlink():
            raise
        return {}
    if key and isinstance(data, dict):
        data = data.get(key, {} if optional_key else None)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: {key or 'manifest'} must be an object")
    return data


def load(root: Path, harness: str = "claude") -> dict:
    path = root / f".{harness}-plugin/plugin.json"
    try:
        path.lstat()
    except FileNotFoundError:
        path = root / "plugin.json"
    return read_object(path)
