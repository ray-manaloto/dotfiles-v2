"""Safely publish selected mise npm/aube and PyPI/uv lock sidecars."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import sys
import tempfile
import tomllib
import warnings
from contextlib import suppress
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

_TASKS_PY = Path(__file__).resolve().parent
if str(_TASKS_PY) not in sys.path:
    sys.path.insert(0, str(_TASKS_PY))
import deps_bulk_cancel as cancellation  # noqa: E402

_LOCK_FILE = re.compile(r"mise(?:\.[A-Za-z0-9_-]+)?\.lock\Z")
_SHA256 = re.compile(r"sha256:([0-9a-f]{64})\Z")
_VERSION_DIR = re.compile(r"(?P<version>.+?)(?:~[0-9a-f]{8})?\Z")
_GIT_COMMIT = re.compile(r"[0-9a-f]{40}\Z")


def _requires_uv_sidecar(entry: dict[str, Any]) -> bool:
    """Only registry PyPI releases have uv graphs; Git pins are immutable refs."""
    backend = entry.get("backend")
    version = entry.get("version")
    return (
        isinstance(backend, str)
        and backend.startswith("pypi:")
        and not (isinstance(version, str) and _GIT_COMMIT.fullmatch(version))
    )


def _relative_lock_path(
    raw: Any, version: str, kind: str, lock_name: str = "mise.lock"
) -> PurePosixPath:
    if not isinstance(raw, str) or not raw or "\\" in raw:
        raise ValueError(f"invalid {kind}.path in mise lock: {raw!r}")
    path = PurePosixPath(raw)
    # mise.lock keeps sidecars at locks/<tool>/<version>; an env lock (mise.<env>.lock) at
    # locks/mise.<env>/<tool>/<version>, the directory named after that lock file.
    env_dir = lock_name.removesuffix(".lock")
    expected_parts = 3 if env_dir == "mise" else 4
    if (
        path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
        or len(path.parts) != expected_parts
        or path.parts[0] != "locks"
        or (expected_parts == 4 and path.parts[1] != env_dir)
    ):
        raise ValueError(
            f"{kind}.path must name a version directory under locks/: {raw!r}"
        )
    name = path.name
    version_match = _VERSION_DIR.fullmatch(name)
    valid_version = name == version or (
        version_match is not None and version_match["version"] == version
    )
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
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"cannot parse {lock_path.name}") from exc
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
                    if _requires_uv_sidecar(entry)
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
                    rel = _relative_lock_path(
                        info.get("path"), version, kind, lock_path.name
                    )
                    digest = info.get("digest")
                    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
                        raise ValueError(
                            f"{lock_path.name} has invalid {kind} digest for {tool}"
                        )
                    refs.append(
                        {
                            "tool": str(tool),
                            "backend": backend,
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


def _graph_manifest(
    directory: Path,
) -> tuple[dict[str, int], dict[str, tuple[bytes, int]]]:
    """Capture every directory and file below a sidecar graph without links."""
    directories: dict[str, int] = {".": directory.stat().st_mode & 0o777}
    files: dict[str, tuple[bytes, int]] = {}
    for current_name, dirnames, filenames in os.walk(directory, followlinks=False):
        current = Path(current_name)
        for name in sorted(dirnames):
            path = current / name
            info = path.stat(follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(
                    f"refusing linked or non-directory sidecar entry: {path}"
                )
            directories[path.relative_to(directory).as_posix()] = info.st_mode & 0o777
        for name in sorted(filenames):
            path = current / name
            info = path.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"refusing linked or non-file sidecar entry: {path}")
            files[path.relative_to(directory).as_posix()] = (
                path.read_bytes(),
                info.st_mode & 0o777,
            )
    return directories, files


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
    backend = ref.get("backend", ref["tool"])
    prefix = "npm:" if ref["kind"] == "aube" else "pypi:"
    package = backend.removeprefix(prefix)
    directory_prefix = "npm" if ref["kind"] == "aube" else "pypi"
    directory_package = package.lstrip("@").replace("/", "-")
    expected_directories = {f"{directory_prefix}-{directory_package}"}
    if ref["kind"] == "aube":
        expected_directories.add(directory_package)
    if PurePosixPath(ref["path"]).parts[-2] not in expected_directories:
        raise ValueError(
            f"{ref['kind']} sidecar directory does not match backend {backend}: {ref['path']}"
        )
    if ref["kind"] == "aube":
        _verify_npm_identity(
            path / "package.json",
            path / "aube-lock.yaml",
            package,
            ref["version"],
            ref["path"],
        )
    else:
        _verify_pypi_identity(
            path / "pyproject.toml",
            path / "uv.lock",
            package,
            ref["version"],
            ref["path"],
        )
    digest_file = path / ("aube-lock.yaml" if ref["kind"] == "aube" else "uv.lock")
    digest_match = _SHA256.fullmatch(ref["digest"])
    if digest_match is None:
        raise ValueError(f"invalid {ref['kind']} digest for {ref['tool']}")
    expected = digest_match[1]
    actual = hashlib.sha256(digest_file.read_bytes()).hexdigest()
    if actual != expected:
        raise ValueError(f"sidecar digest mismatch: {ref['path']}/{digest_file.name}")


def _verify_npm_identity(
    manifest_path: Path,
    lock_path: Path,
    package: str,
    version: str,
    relative: str,
) -> None:
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"cannot parse npm sidecar manifest: {relative}/package.json"
        ) from exc
    if not isinstance(manifest, dict):
        raise ValueError(f"invalid npm sidecar manifest: {relative}/package.json")
    matches = []
    for section in ("dependencies", "devDependencies", "optionalDependencies"):
        dependencies = manifest.get(section, {})
        if not isinstance(dependencies, dict):
            raise ValueError(f"invalid npm manifest {section}: {relative}/package.json")
        if package in dependencies:
            matches.append(dependencies[package])
    if matches != [version]:
        raise ValueError(
            f"npm sidecar manifest identity does not match {package}@{version}: {relative}"
        )
    try:
        lock_data = yaml.load(
            lock_path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader
        )
    except yaml.YAMLError as exc:
        raise ValueError(
            f"cannot parse npm sidecar lock: {relative}/aube-lock.yaml"
        ) from exc
    dependencies = _aube_root_dependencies(lock_data, relative)
    root_pin = dependencies.get(package)
    resolved_version_matches = root_pin is not None and (
        root_pin[1] == version or root_pin[1].startswith(f"{version}(")
    )
    if root_pin is None or root_pin[0] != version or not resolved_version_matches:
        raise ValueError(
            f"aube sidecar root dependency does not match {package}@{version}: {relative}"
        )
    packages = lock_data.get("packages") if isinstance(lock_data, dict) else None
    snapshots = lock_data.get("snapshots") if isinstance(lock_data, dict) else None
    package_version = root_pin[1].split("(", 1)[0]
    package_key = f"{package}@{package_version}"
    snapshot_key = f"{package}@{root_pin[1]}"
    if (
        not isinstance(packages, dict)
        or not isinstance(snapshots, dict)
        or not isinstance(packages.get(package_key), dict)
        or not isinstance(packages[package_key].get("resolution"), dict)
        or not isinstance(snapshots.get(snapshot_key), dict)
    ):
        raise ValueError(
            f"aube sidecar root dependency does not resolve to package and snapshot "
            f"records for {package}@{version}: {relative}"
        )


def _aube_root_dependencies(data: Any, relative: str) -> dict[str, tuple[str, str]]:
    """Read direct dependencies from the parsed aube lock root importer."""
    importers = data.get("importers") if isinstance(data, dict) else None
    root = importers.get(".") if isinstance(importers, dict) else None
    if not isinstance(root, dict):
        raise ValueError(f"aube sidecar lock has no root importer: {relative}")
    dependencies: dict[str, tuple[str, str]] = {}
    for section in ("dependencies", "devDependencies", "optionalDependencies"):
        entries = root.get(section, {})
        if not isinstance(entries, dict):
            raise ValueError(f"invalid aube root {section}: {relative}")
        for name, metadata in entries.items():
            if not isinstance(name, str) or not isinstance(metadata, dict):
                raise ValueError(f"invalid aube root dependency: {relative}")
            specifier = metadata.get("specifier")
            version = metadata.get("version")
            if not isinstance(specifier, str) or not isinstance(version, str):
                raise ValueError(f"invalid aube root dependency {name}: {relative}")
            if name in dependencies:
                raise ValueError(f"duplicate aube root dependency {name}: {relative}")
            dependencies[name] = (specifier, version)
    return dependencies


def _normalized_distribution(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


def _verify_pypi_identity(
    manifest_path: Path,
    lock_path: Path,
    package: str,
    version: str,
    relative: str,
) -> None:
    try:
        manifest = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
        lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"cannot parse PyPI sidecar manifest: {relative}") from exc
    project = manifest.get("project", {})
    dependencies = (
        project.get("dependencies", []) if isinstance(project, dict) else None
    )
    if not isinstance(dependencies, list) or any(
        not isinstance(item, str) for item in dependencies
    ):
        raise ValueError(
            f"invalid PyPI sidecar dependencies: {relative}/pyproject.toml"
        )
    normalized = _normalized_distribution(package)
    matching = []
    for dependency in dependencies:
        match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)", dependency)
        if match and _normalized_distribution(match.group(1)) == normalized:
            matching.append(dependency)
    exact_pin = re.compile(
        rf"^\s*{re.escape(package)}\s*===?\s*{re.escape(version)}\s*$",
        re.IGNORECASE,
    )
    if len(matching) != 1 or not exact_pin.fullmatch(matching[0]):
        raise ValueError(
            f"PyPI sidecar manifest identity does not match {package}=={version}: {relative}"
        )
    packages = lock.get("package", [])
    root_packages = (
        [
            isinstance(item, dict)
            and item.get("source") == {"virtual": "."}
            and _normalized_distribution(str(item.get("name", "")))
            == "mise-pypi-tool-environment"
            for item in packages
        ]
        if isinstance(packages, list)
        else []
    )
    if not isinstance(packages, list) or root_packages.count(True) != 1:
        raise ValueError(f"uv sidecar lock has no unique root package: {relative}")
    root = packages[root_packages.index(True)]
    root_dependencies = root.get("dependencies", [])
    metadata = root.get("metadata", {})
    required = metadata.get("requires-dist", []) if isinstance(metadata, dict) else None
    root_edges = (
        [
            item
            for item in root_dependencies
            if isinstance(item, dict)
            and _normalized_distribution(str(item.get("name", ""))) == normalized
        ]
        if isinstance(root_dependencies, list)
        else []
    )
    metadata_edges = (
        [
            item
            for item in required
            if isinstance(item, dict)
            and _normalized_distribution(str(item.get("name", ""))) == normalized
        ]
        if isinstance(required, list)
        else []
    )

    if len(root_edges) != 1 or len(metadata_edges) != 1:
        raise ValueError(
            f"uv sidecar root dependency edge is ambiguous for {package}: {relative}"
        )
    edge, requirement = root_edges[0], metadata_edges[0]
    if (
        requirement.get("specifier") != f"=={version}"
        or any(field in edge for field in ("marker", "extra", "extras"))
        or any(field in requirement for field in ("marker", "extra", "extras"))
    ):
        raise ValueError(
            f"uv sidecar root dependency does not match {package}=={version}: {relative}"
        )
    matching_records = [
        item
        for item in packages
        if isinstance(item, dict)
        and _normalized_distribution(str(item.get("name", ""))) == normalized
        and ("version" not in edge or item.get("version") == edge["version"])
        and ("source" not in edge or item.get("source") == edge["source"])
    ]
    if len(matching_records) != 1:
        raise ValueError(
            f"uv sidecar root dependency edge does not uniquely resolve {package}: {relative}"
        )
    record = matching_records[0]
    if record.get("version") != version:
        raise ValueError(
            f"uv sidecar root edge resolves to {package}=={record.get('version')}, "
            f"expected {version}: {relative}"
        )
    source = record.get("source")
    if not isinstance(source, dict) or source.get("virtual") == ".":
        raise ValueError(
            f"uv sidecar resolved package has invalid source for {package}=={version}: "
            f"{relative}"
        )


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


def _copy_directory_into_fd(source: Path, destination_fd: int) -> None:
    """Copy a validated graph through a pinned destination directory handle."""
    directory_flags = (
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    for entry in sorted(source.iterdir(), key=lambda path: path.name):
        if entry.is_symlink():
            raise ValueError(f"refusing symlink in sidecar source: {entry.name}")
        mode = entry.stat(follow_symlinks=False).st_mode
        if entry.is_dir():
            os.mkdir(entry.name, mode=mode & 0o777, dir_fd=destination_fd)
            child_fd = os.open(entry.name, directory_flags, dir_fd=destination_fd)
            try:
                _copy_directory_into_fd(entry, child_fd)
                os.fchmod(child_fd, mode & 0o777)
            finally:
                os.close(child_fd)
            continue
        if not entry.is_file():
            raise ValueError(f"refusing non-file in sidecar source: {entry.name}")
        source_fd = os.open(entry, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        destination_child_fd = -1
        try:
            source_stat = os.fstat(source_fd)
            destination_child_fd = os.open(
                entry.name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                source_stat.st_mode & 0o777,
                dir_fd=destination_fd,
            )
            with os.fdopen(source_fd, "rb") as input_stream:
                source_fd = -1
                with os.fdopen(destination_child_fd, "wb") as output_stream:
                    destination_child_fd = -1
                    shutil.copyfileobj(input_stream, output_stream)
                    output_stream.flush()
                    os.fchmod(output_stream.fileno(), source_stat.st_mode & 0o777)
        finally:
            if source_fd >= 0:
                os.close(source_fd)
            if destination_child_fd >= 0:
                os.close(destination_child_fd)


def _retired_staging_parent(config_dir: Path) -> Path:
    """Find an ignored same-filesystem staging parent for retired lock graphs."""
    config_root = config_dir.resolve(strict=True)
    for ancestor in (config_dir, *config_dir.parents):
        planning = ancestor / ".planning"
        if planning.is_dir() and not planning.is_symlink():
            candidate = planning.resolve(strict=True)
            if candidate.stat().st_dev == config_root.stat().st_dev:
                return candidate
        if (ancestor / ".git").exists():
            if planning.exists() or planning.is_symlink():
                raise ValueError("refusing unusable repository .planning staging path")
            planning.mkdir(mode=0o700)
            candidate = planning.resolve(strict=True)
            if candidate.stat().st_dev == config_root.stat().st_dev:
                return candidate
            planning.rmdir()
            raise ValueError("repository .planning is on a different filesystem")
    # Unit fixtures use standalone temporary directories without a repository
    # or ignored .planning area. Keeping their staging path beside the fixture
    # still guarantees same-filesystem rename semantics.
    return config_dir


def _rename_noreplace(
    source_parent_fd: int,
    source_name: str,
    destination_parent_fd: int,
    destination_name: str,
) -> None:
    """Atomically rename without replacing an existing destination."""
    source = os.fsencode(source_name)
    destination = os.fsencode(destination_name)
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin" and hasattr(libc, "renameatx_np"):
        renameatx = libc.renameatx_np
        renameatx.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        renameatx.restype = ctypes.c_int
        # Darwin's RENAME_EXCL.
        result = renameatx(
            source_parent_fd, source, destination_parent_fd, destination, 0x00000004
        )
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        renameat2 = libc.renameat2
        renameat2.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        renameat2.restype = ctypes.c_int
        # Linux's RENAME_NOREPLACE.
        result = renameat2(
            source_parent_fd, source, destination_parent_fd, destination, 0x00000001
        )
    else:
        raise OSError("filesystem does not provide atomic no-replace rename")
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination_name)


def publish_sidecars(
    target_config: Path,
    scratch_config: Path,
    selected_tools: set[str],
    *,
    repo_root: Path | None = None,
    owned_directories: list[tuple] | None = None,
    obsolete_directories: list[tuple] | None = None,
) -> tuple[list[str], list[str]]:
    """Copy selected lock sidecars from the resolved scratch config to the target.

    Lock entries are the authority for old/new version directories. Only sidecar
    files under those selected directories may differ between the scratch tree
    and the target. Digests in each selected lock entry are verified before any
    target mutation. New directories are atomically installed without replacement;
    callers prune captured obsolete identities only after replacing locks.
    """
    target_config = Path(target_config)
    scratch_config = Path(scratch_config)
    if repo_root is not None:
        _assert_repository_target(repo_root, target_config)
    if target_config.resolve(strict=False) == scratch_config.resolve(strict=False):
        raise ValueError("target and scratch mise config directories must differ")
    if not target_config.is_dir() or not scratch_config.is_dir():
        raise ValueError("target and scratch mise config directories must exist")
    if target_config.is_symlink() or scratch_config.is_symlink():
        raise ValueError("refusing linked mise config directory")
    if not selected_tools:
        return [], []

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

    if obsolete_directories is not None:
        for directory in sorted(delete_dirs):
            path = _directory(target_config, directory)
            try:
                identity = path.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if path.is_symlink() or not path.is_dir():
                raise ValueError(f"obsolete sidecar is not a directory: {directory}")
            obsolete_directories.append(
                (
                    directory,
                    identity.st_dev,
                    identity.st_ino,
                    _graph_manifest(path),
                )
            )

    # Never modify a directory still named by the old lock. Sidecars are
    # content-addressed and a changed digest at the same path would make an
    # interrupted publication break the currently published lock.
    for directory in old_dirs & new_dirs:
        old_content = {
            path: data for path, data in old_files.items() if _under(path, directory)
        }
        new_content = {
            path: data for path, data in new_files.items() if _under(path, directory)
        }
        if old_content != new_content:
            raise ValueError(
                f"refusing in-place change to sidecar still referenced by old lock: {directory}"
            )

    # A pre-existing path not referenced by the live lock may be residue from
    # an interrupted earlier run or local state. Reuse it only when it exactly
    # matches the verified scratch graph; reject every mismatch before copying
    # any selected sidecar.
    new_only_dirs = new_dirs - old_dirs
    for directory in sorted(new_only_dirs):
        destination = _directory(target_config, directory)
        if not destination.exists():
            continue
        existing_content = {
            path: data for path, data in old_files.items() if _under(path, directory)
        }
        planned_content = {
            path: data for path, data in new_files.items() if _under(path, directory)
        }
        if existing_content != planned_content:
            raise ValueError(
                f"refusing to overwrite pre-existing unreferenced sidecar: {directory}"
            )

    # Copy into a unique private sibling directory, then install with an atomic
    # no-replace rename. The live destination is never opened for writing.
    created_dirs: list[str] = []
    if owned_directories is None:
        owned_directories = []
    owned_start = len(owned_directories)
    directory_flags = (
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        for directory in sorted(new_dirs):
            source = _directory(scratch_config, directory)
            destination = _directory(target_config, directory)
            if directory in old_dirs:
                continue
            if destination.exists():
                for ref in new_selected:
                    if ref["path"] == directory:
                        _verify_sidecar(target_config, ref)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            parent_fd = -1
            stage_fd = -1
            graph_fd = -1
            stage_parent_fd = -1
            stage_root = None
            stage_identity = None
            graph_identity = None
            graph_name = "graph"
            previous_mask = signal.pthread_sigmask(
                signal.SIG_BLOCK,
                {signal.SIGTERM, signal.SIGINT, signal.SIGHUP},
            )
            try:
                stage_root = Path(
                    tempfile.mkdtemp(prefix=".deps-bulk-stage-", dir=destination.parent)
                )
                stage_identity = stage_root.stat(follow_symlinks=False)
                stage_parent_fd = os.open(destination.parent, directory_flags)
                stage_fd = os.open(stage_root, directory_flags)
                opened_stage = os.fstat(stage_fd)
                if (opened_stage.st_dev, opened_stage.st_ino) != (
                    stage_identity.st_dev,
                    stage_identity.st_ino,
                ):
                    raise ValueError("sidecar staging directory changed before copy")
                os.mkdir(graph_name, mode=0o700, dir_fd=stage_fd)
                graph_fd = os.open(graph_name, directory_flags, dir_fd=stage_fd)
                _copy_directory_into_fd(source, graph_fd)
                os.fchmod(graph_fd, source.stat().st_mode & 0o777)
                os.fsync(graph_fd)
                copied_manifest = _graph_manifest(stage_root / graph_name)
                identity = os.fstat(graph_fd)
                graph_identity = (identity.st_dev, identity.st_ino)
                current_stage_graph = os.stat(
                    graph_name, dir_fd=stage_fd, follow_symlinks=False
                )
                if (current_stage_graph.st_dev, current_stage_graph.st_ino) != (
                    identity.st_dev,
                    identity.st_ino,
                ):
                    raise ValueError(
                        f"sidecar staging graph changed during copy: {directory}"
                    )
                parent_fd = os.open(destination.parent, directory_flags)
                _rename_noreplace(stage_fd, graph_name, parent_fd, destination.name)
                current = os.stat(
                    destination.name, dir_fd=parent_fd, follow_symlinks=False
                )
                if (current.st_dev, current.st_ino) != (
                    identity.st_dev,
                    identity.st_ino,
                ):
                    raise ValueError(
                        f"sidecar destination changed during install: {directory}"
                    )
                owned_directories.append(
                    (
                        directory,
                        identity.st_dev,
                        identity.st_ino,
                        copied_manifest,
                    )
                )
                # Recheck the bytes actually installed, not just the scratch
                # source read during preflight. The ownership record must exist
                # first so a failed verification rolls this directory back.
                for ref in new_selected:
                    if ref["path"] == directory:
                        _verify_sidecar(target_config, ref)
                created_dirs.append(directory)
            finally:
                try:
                    if graph_fd >= 0:
                        os.close(graph_fd)
                    if parent_fd >= 0:
                        os.close(parent_fd)
                    if stage_fd >= 0:
                        try:
                            if graph_identity is None:
                                try:
                                    graph = os.stat(
                                        graph_name,
                                        dir_fd=stage_fd,
                                        follow_symlinks=False,
                                    )
                                except FileNotFoundError:
                                    graph = None
                                if graph is not None:
                                    graph_identity = (graph.st_dev, graph.st_ino)
                            if graph_identity is not None:
                                _remove_tree_at(stage_fd, graph_name, graph_identity)
                        finally:
                            os.close(stage_fd)
                    if stage_root is not None and stage_identity is not None:
                        if stage_parent_fd < 0:
                            try:
                                stage_parent_fd = os.open(
                                    stage_root.parent, directory_flags
                                )
                            except FileNotFoundError:
                                stage_parent_fd = -1
                        if stage_parent_fd >= 0:
                            try:
                                _remove_empty_directory_at(
                                    stage_parent_fd,
                                    stage_root.name,
                                    (stage_identity.st_dev, stage_identity.st_ino),
                                )
                            finally:
                                os.close(stage_parent_fd)
                    elif stage_parent_fd >= 0:
                        os.close(stage_parent_fd)
                finally:
                    signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
    except BaseException as publish_error:
        try:
            with cancellation.rollback_boundary():
                discard_staged_sidecars(
                    target_config,
                    owned_directories[owned_start:],
                )
        except cancellation.CancellationRequested as cleanup_cancellation:
            cleanup_cancellation.add_note(
                "sidecar staging rollback was interrupted; staged sidecars may remain"
            )
            raise cleanup_cancellation from publish_error
        except BaseException as cleanup_error:
            publish_error.add_note(
                "sidecar staging rollback failed "
                f"({type(cleanup_error).__name__}); staged sidecars may remain"
            )
        raise

    return sorted(delete_dirs), created_dirs


def _assert_repository_target(repo_root: Path, target: Path) -> None:
    """Reject linked components below the worktree before publishing sidecars."""
    lexical_root = Path(repo_root).absolute()
    lexical_target = Path(target).absolute()
    try:
        relative = lexical_target.relative_to(lexical_root)
    except ValueError as exc:
        raise ValueError("mise sidecar target is outside the worktree") from exc
    repository = lexical_root.resolve(strict=True)
    current = repository
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("refusing symlinked mise sidecar target ancestor")
        if not current.resolve(strict=False).is_relative_to(repository):
            raise ValueError("mise sidecar target resolves outside the worktree")


def _same_identity(info: os.stat_result, identity: tuple[int, int]) -> bool:
    return (info.st_dev, info.st_ino) == identity


def _clear_directory_fd(directory_fd: int) -> None:
    """Remove children through an already-open directory descriptor."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    for name in os.listdir(directory_fd):
        try:
            before = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(before.st_mode):
            try:
                child_fd = os.open(name, flags, dir_fd=directory_fd)
            except FileNotFoundError:
                continue
            try:
                opened = os.fstat(child_fd)
                identity = (before.st_dev, before.st_ino)
                if not _same_identity(opened, identity):
                    continue
                _clear_directory_fd(child_fd)
            finally:
                os.close(child_fd)
            try:
                current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if _same_identity(current, identity):
                os.rmdir(name, dir_fd=directory_fd)
            continue
        try:
            current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if _same_identity(current, (before.st_dev, before.st_ino)):
            os.unlink(name, dir_fd=directory_fd)


def _remove_tree_at(
    parent_fd: int, name: str, expected_identity: tuple[int, int]
) -> bool:
    """Clear and remove only the directory opened with the expected identity."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(before.st_mode) or not _same_identity(
        before, expected_identity
    ):
        return False
    try:
        directory_fd = os.open(name, flags, dir_fd=parent_fd)
    except FileNotFoundError:
        return False
    try:
        if not _same_identity(os.fstat(directory_fd), expected_identity):
            return False
        _clear_directory_fd(directory_fd)
    finally:
        os.close(directory_fd)
    return _remove_empty_directory_at(parent_fd, name, expected_identity)


def _remove_empty_directory_at(
    parent_fd: int, name: str, expected_identity: tuple[int, int]
) -> bool:
    """Remove an empty entry only while its parent still names the owner inode."""
    try:
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(current.st_mode) or not _same_identity(
        current, expected_identity
    ):
        return False
    os.rmdir(name, dir_fd=parent_fd)
    return True


def _remove_owned_sidecar(
    target_config: Path,
    directory: str,
    device: int,
    inode: int,
    *,
    prefix: str,
    retired_directories: list[tuple] | None = None,
    expected_manifest=None,
) -> bool:
    """Quarantine by atomic rename, verify identity, then remove the graph."""
    path = _directory(target_config, directory)
    try:
        current = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return True
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f"sidecar is no longer a directory: {directory}")
    if (current.st_dev, current.st_ino) != (device, inode):
        return False
    if expected_manifest is not None and _graph_manifest(path) != expected_manifest:
        return False

    quarantine = Path(
        tempfile.mkdtemp(prefix=prefix, dir=_retired_staging_parent(target_config))
    )
    quarantine_identity = quarantine.stat(follow_symlinks=False)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    parent_fd = quarantine_fd = quarantine_parent_fd = -1
    try:
        quarantine_parent_fd = os.open(quarantine.parent, flags)
        parent_fd = os.open(path.parent, flags)
        quarantine_fd = os.open(quarantine, flags)
        if not _same_identity(
            os.fstat(quarantine_fd),
            (quarantine_identity.st_dev, quarantine_identity.st_ino),
        ):
            return False
        previous_mask = signal.pthread_sigmask(
            signal.SIG_BLOCK,
            {signal.SIGTERM, signal.SIGINT, signal.SIGHUP},
        )
        try:
            _rename_noreplace(parent_fd, path.name, quarantine_fd, "graph")
            moved = os.stat("graph", dir_fd=quarantine_fd, follow_symlinks=False)
            if (moved.st_dev, moved.st_ino) != (device, inode):
                _rename_noreplace(quarantine_fd, "graph", parent_fd, path.name)
                return False
            if retired_directories is not None:
                identity = (directory, device, inode, expected_manifest)
                if identity not in retired_directories:
                    retired_directories.append(identity)
        except FileNotFoundError:
            return False
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        # The verified graph has left its tracked path. Cleanup failure leaves
        # only that graph in the private ignored quarantine for later recovery.
        if expected_manifest is not None:
            quarantined = Path(quarantine) / "graph"
            if _graph_manifest(quarantined) != expected_manifest:
                _rename_noreplace(quarantine_fd, "graph", parent_fd, path.name)
                if retired_directories is not None:
                    with suppress(ValueError):
                        retired_directories.remove(
                            (directory, device, inode, expected_manifest)
                        )
                return False
        return _remove_tree_at(quarantine_fd, "graph", (device, inode))
    finally:
        if quarantine_fd >= 0:
            os.close(quarantine_fd)
        if parent_fd >= 0:
            os.close(parent_fd)
        if quarantine_parent_fd >= 0:
            with suppress(OSError):
                _remove_empty_directory_at(
                    quarantine_parent_fd,
                    quarantine.name,
                    (quarantine_identity.st_dev, quarantine_identity.st_ino),
                )
            os.close(quarantine_parent_fd)


def prune_obsolete_sidecars(
    target_config: Path,
    directories: list[tuple],
    *,
    retired_directories: list[tuple] | None = None,
) -> None:
    """Best-effort prune old graphs after lock publication has committed."""
    referenced = {ref["path"] for ref in _lock_refs(target_config)}
    for item in directories:
        directory, device, inode = item[:3]
        expected_manifest = item[3] if len(item) > 3 else None
        if expected_manifest is None:
            warnings.warn(
                "mise obsolete sidecar has no captured graph manifest and was "
                f"retained: {directory}",
                RuntimeWarning,
                stacklevel=2,
            )
            continue
        if directory in referenced:
            warnings.warn(
                f"mise obsolete sidecar remains referenced and was retained: {directory}",
                RuntimeWarning,
                stacklevel=2,
            )
            continue
        try:
            removed = _remove_owned_sidecar(
                target_config,
                directory,
                device,
                inode,
                prefix="deps-bulk-retired-",
                retired_directories=retired_directories,
                expected_manifest=expected_manifest,
            )
            if not removed:
                warnings.warn(
                    f"mise obsolete sidecar changed during trial and was preserved: {directory}",
                    RuntimeWarning,
                    stacklevel=2,
                )
        except (InterruptedError, KeyboardInterrupt):
            raise
        except OSError as exc:
            warnings.warn(
                f"mise replacement locks were published, but obsolete sidecar "
                f"cleanup failed for {directory}: {exc}",
                RuntimeWarning,
                stacklevel=2,
            )


def discard_staged_sidecars(
    target_config: Path,
    owned_directories: list[tuple],
    *,
    keep_referenced: bool = False,
) -> list[tuple]:
    """Remove only caller-owned new graphs after restoring the old lock bytes.

    With ``keep_referenced``, a graph that a live lock still names is kept and
    returned instead of raising: the rollback restored a snapshot that already
    uses it, or had to preserve the lock that does.
    """
    referenced = {ref["path"] for ref in _lock_refs(target_config)}
    kept: list[tuple] = []
    for item in reversed(owned_directories):
        directory, device, inode = item[:3]
        expected_manifest = item[3] if len(item) > 3 else None
        if directory in referenced:
            if keep_referenced:
                kept.append(item)
                continue
            raise ValueError(
                f"cannot discard sidecar still referenced by a published lock: {directory}"
            )
        _directory(target_config, directory)
        try:
            removed = _remove_owned_sidecar(
                target_config,
                directory,
                device,
                inode,
                prefix="deps-bulk-rollback-",
                expected_manifest=expected_manifest,
            )
            if not removed:
                raise ValueError(
                    f"sidecar changed since publication and was preserved: {directory}"
                )
        except FileNotFoundError:
            continue
    kept.reverse()
    return kept
