"""Safely publish selected mise npm/aube and PyPI/uv lock sidecars."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
import tomllib
from pathlib import Path, PurePosixPath
from typing import Any

_LOCK_FILE = re.compile(r"mise(?:\.[A-Za-z0-9_-]+)?\.lock\Z")
_SHA256 = re.compile(r"sha256:([0-9a-f]{64})\Z")
_VERSION_DIR = re.compile(r"(?P<version>.+?)(?:~[0-9a-f]{8})?\Z")


def _relative_lock_path(raw: Any, version: str, kind: str) -> PurePosixPath:
    if not isinstance(raw, str) or not raw or "\\" in raw:
        raise ValueError(f"invalid {kind}.path in mise lock: {raw!r}")
    path = PurePosixPath(raw)
    if (
        path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
        or len(path.parts) != 3
        or path.parts[0] != "locks"
    ):
        raise ValueError(
            f"{kind}.path must name a version directory under locks/: {raw!r}"
        )
    name = path.name
    version_match = _VERSION_DIR.fullmatch(name)
    valid_version = version_match is not None and version_match["version"] == version
    if not version or not valid_version:
        raise ValueError(
            f"{kind}.path version directory does not match lock entry {version!r}: {raw!r}"
        )
    return path


def _lock_refs(config_dir: Path) -> list[dict[str, str]]:
    refs: list[dict[str, str]] = []
    for lock_path in sorted(config_dir.glob("mise*.lock")):
        if not _LOCK_FILE.fullmatch(lock_path.name):
            continue
        if lock_path.is_symlink() or not lock_path.is_file():
            raise ValueError(f"refusing linked or non-file mise lock: {lock_path.name}")
        try:
            lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ValueError(f"cannot read {lock_path.name}: {exc}") from exc
        tools = lock.get("tools", {})
        if not isinstance(tools, dict):
            raise ValueError(f"{lock_path.name} has no tools table")
        for tool, entries in tools.items():
            entries = entries if isinstance(entries, list) else [entries]
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError(
                        f"{lock_path.name} has invalid lock entry for {tool}"
                    )
                version = str(entry.get("version", ""))
                backend = entry.get("backend", str(tool))
                if not isinstance(backend, str):
                    raise ValueError(
                        f"{lock_path.name} has invalid backend metadata for {tool}"
                    )
                required_kind = (
                    "aube"
                    if backend.startswith("npm:")
                    else "uv"
                    if backend.startswith("pypi:")
                    else None
                )
                if required_kind and required_kind not in entry:
                    raise ValueError(
                        f"{lock_path.name} is missing required {required_kind} "
                        f"sidecar metadata for {tool}"
                    )
                for kind in ("aube", "uv"):
                    info = entry.get(kind)
                    if info is None:
                        continue
                    if not isinstance(info, dict):
                        raise ValueError(
                            f"{lock_path.name} has invalid {kind} metadata for {tool}"
                        )
                    rel = _relative_lock_path(info.get("path"), version, kind)
                    digest = info.get("digest")
                    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
                        raise ValueError(
                            f"{lock_path.name} has invalid {kind} digest for {tool}"
                        )
                    refs.append(
                        {
                            "tool": str(tool),
                            "kind": kind,
                            "path": rel.as_posix(),
                            "version": version,
                            "digest": digest,
                            "lock": lock_path.name,
                        }
                    )
    return refs


def _directory(config_dir: Path, relative: str) -> Path:
    root = config_dir.resolve(strict=False)
    path = config_dir.joinpath(*PurePosixPath(relative).parts)
    current = config_dir
    for part in PurePosixPath(relative).parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"refusing symlink in sidecar path: {relative}")
    resolved = path.resolve(strict=False)
    if not resolved.is_relative_to(root):
        raise ValueError(f"sidecar path escapes mise config: {relative}")
    return path


def _snapshot(config_dir: Path) -> dict[str, tuple[bytes, int]]:
    locks = config_dir / "locks"
    if locks.is_symlink():
        raise ValueError("refusing linked locks directory")
    if not locks.exists():
        return {}
    if not locks.is_dir():
        raise ValueError("locks path is not a directory")
    files: dict[str, tuple[bytes, int]] = {}
    for directory, dirnames, filenames in os.walk(locks, followlinks=False):
        current = Path(directory)
        for name in dirnames:
            if (current / name).is_symlink():
                raise ValueError(
                    f"refusing symlink in locks/: {(current / name).relative_to(config_dir)}"
                )
        for name in filenames:
            path = current / name
            if path.is_symlink() or not path.is_file():
                raise ValueError(
                    f"refusing linked or non-file sidecar: {path.relative_to(config_dir)}"
                )
            files[path.relative_to(config_dir).as_posix()] = (
                path.read_bytes(),
                path.stat().st_mode & 0o777,
            )
    return files


def _verify_sidecar(config_dir: Path, ref: dict[str, str]) -> None:
    path = _directory(config_dir, ref["path"])
    if not path.is_dir():
        raise ValueError(f"missing {ref['kind']} sidecar directory: {ref['path']}")
    required = (
        ("aube-lock.yaml", "package.json")
        if ref["kind"] == "aube"
        else ("uv.lock", "pyproject.toml")
    )
    for name in required:
        file = path / name
        if file.is_symlink() or not file.is_file():
            raise ValueError(f"missing or linked sidecar file: {ref['path']}/{name}")
    digest_file = path / ("aube-lock.yaml" if ref["kind"] == "aube" else "uv.lock")
    digest_match = _SHA256.fullmatch(ref["digest"])
    if digest_match is None:
        raise ValueError(f"invalid {ref['kind']} digest for {ref['tool']}")
    expected = digest_match[1]
    actual = hashlib.sha256(digest_file.read_bytes()).hexdigest()
    if actual != expected:
        raise ValueError(f"sidecar digest mismatch: {ref['path']}/{digest_file.name}")


def _under(relative: str, directory: str) -> bool:
    return relative == directory or relative.startswith(directory.rstrip("/") + "/")


def _copy_directory(source: Path, destination: Path) -> None:
    source_files = {
        path.relative_to(source) for path in source.rglob("*") if path.is_file()
    }
    destination_files = (
        {
            path.relative_to(destination)
            for path in destination.rglob("*")
            if path.is_file()
        }
        if destination.exists()
        else set()
    )
    for relative in sorted(destination_files - source_files, reverse=True):
        (destination / relative).unlink()
    for relative in sorted(source_files):
        src = source / relative
        dst = destination / relative
        dst.parent.mkdir(parents=True, exist_ok=True)
        temp: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=dst.parent, prefix=".deps-bulk-", delete=False
            ) as stream:
                temp = Path(stream.name)
                stream.write(src.read_bytes())
            os.chmod(temp, src.stat().st_mode & 0o777)
            os.replace(temp, dst)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)


def publish_sidecars(
    target_config: Path, scratch_config: Path, selected_tools: set[str]
) -> None:
    """Copy selected lock sidecars from the resolved scratch config to the target.

    Lock entries are the authority for old/new version directories. Only sidecar
    files under those selected directories may differ between the scratch tree
    and the target. Digests in each selected lock entry are verified before any
    target mutation. Old selected directories are removed only after no new lock
    references them.
    """
    target_config = Path(target_config)
    scratch_config = Path(scratch_config)
    if target_config.resolve(strict=False) == scratch_config.resolve(strict=False):
        raise ValueError("target and scratch mise config directories must differ")
    if not target_config.is_dir() or not scratch_config.is_dir():
        raise ValueError("target and scratch mise config directories must exist")
    if target_config.is_symlink() or scratch_config.is_symlink():
        raise ValueError("refusing linked mise config directory")
    if not selected_tools:
        return

    old_refs = _lock_refs(target_config)
    new_refs = _lock_refs(scratch_config)
    old_selected = [ref for ref in old_refs if ref["tool"] in selected_tools]
    new_selected = [ref for ref in new_refs if ref["tool"] in selected_tools]
    for ref in old_selected:
        _verify_sidecar(target_config, ref)
    for ref in new_selected:
        _verify_sidecar(scratch_config, ref)

    old_files = _snapshot(target_config)
    new_files = _snapshot(scratch_config)
    old_dirs = {ref["path"] for ref in old_selected}
    new_dirs = {ref["path"] for ref in new_selected}
    selected_dirs = old_dirs | new_dirs
    changed_files = {
        path
        for path in old_files.keys() | new_files.keys()
        if old_files.get(path) != new_files.get(path)
    }
    unauthorized = sorted(
        path
        for path in changed_files
        if not any(_under(path, directory) for directory in selected_dirs)
    )
    if unauthorized:
        raise ValueError(
            "scratch relock changed unselected sidecar files: "
            + ", ".join(unauthorized)
        )

    old_owners: dict[str, set[str]] = {}
    new_owners: dict[str, set[str]] = {}
    for ref in old_refs:
        old_owners.setdefault(ref["path"], set()).add(ref["tool"])
    for ref in new_refs:
        new_owners.setdefault(ref["path"], set()).add(ref["tool"])
    for directory in selected_dirs:
        if any(_under(path, directory) for path in changed_files):
            owners = (
                old_owners.get(directory, set()) | new_owners.get(directory, set())
            ) - selected_tools
            if owners:
                raise ValueError(
                    f"selected sidecar {directory} is also referenced by unselected tool(s): "
                    + ", ".join(sorted(owners))
                )

    referenced_after = {ref["path"] for ref in new_refs}
    delete_dirs = old_dirs - referenced_after
    for directory in delete_dirs:
        owners = old_owners.get(directory, set()) - selected_tools
        if owners:
            raise ValueError(
                f"cannot delete selected sidecar {directory}; it was also referenced by "
                + ", ".join(sorted(owners))
            )

    # Stage all updates only after the complete plan and every digest passed.
    for directory in sorted(new_dirs):
        source = _directory(scratch_config, directory)
        destination = _directory(target_config, directory)
        _copy_directory(source, destination)

    for directory in sorted(delete_dirs):
        path = _directory(target_config, directory)
        if path.exists():
            shutil.rmtree(path)
