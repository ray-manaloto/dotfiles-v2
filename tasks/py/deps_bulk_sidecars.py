"""Safely publish selected mise npm/aube and PyPI/uv lock sidecars."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import tempfile
import tomllib
import uuid
import warnings
from contextlib import suppress
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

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
                    rel = _relative_lock_path(info.get("path"), version, kind)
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
    if PurePosixPath(ref["path"]).parts[1] not in expected_directories:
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
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"cannot read npm sidecar manifest: {relative}/package.json"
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
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(
            f"cannot read npm sidecar lock: {relative}/aube-lock.yaml"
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
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"cannot read PyPI sidecar manifest: {relative}") from exc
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
        rf"^\s*{re.escape(package)}(?:\[[^]]+\])?\s*===?\s*{re.escape(version)}\s*(?:;.*)?$",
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
    lock_dependency = (
        any(
            isinstance(item, dict)
            and _normalized_distribution(str(item.get("name", ""))) == normalized
            for item in root_dependencies
        )
        if isinstance(root_dependencies, list)
        else False
    )
    metadata_dependency = (
        any(
            isinstance(item, dict)
            and _normalized_distribution(str(item.get("name", ""))) == normalized
            and item.get("specifier") == f"=={version}"
            for item in required
        )
        if isinstance(required, list)
        else False
    )
    if not lock_dependency or not metadata_dependency:
        raise ValueError(
            f"uv sidecar root dependency does not match {package}=={version}: {relative}"
        )
    if not any(
        isinstance(item, dict)
        and _normalized_distribution(str(item.get("name", ""))) == normalized
        and item.get("version") == version
        for item in packages
    ):
        raise ValueError(
            f"uv sidecar lock does not contain {package}=={version}: {relative}"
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


def publish_sidecars(
    target_config: Path,
    scratch_config: Path,
    selected_tools: set[str],
    *,
    repo_root: Path | None = None,
    owned_directories: list[tuple[str, int, int]] | None = None,
) -> tuple[list[str], list[str]]:
    """Copy selected lock sidecars from the resolved scratch config to the target.

    Lock entries are the authority for old/new version directories. Only sidecar
    files under those selected directories may differ between the scratch tree
    and the target. Digests in each selected lock entry are verified before any
    target mutation. New directories are staged before their lock is published;
    callers remove the returned obsolete directories only after replacing locks.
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

    # Build every new graph away from its published path. Claim each final
    # directory with atomic mkdir so a racing writer is never overwritten.
    created_dirs: list[str] = []
    if owned_directories is None:
        owned_directories = []
    owned_start = len(owned_directories)
    staging_root: Path | None = None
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
            if staging_root is None:
                staging_root = Path(
                    tempfile.mkdtemp(
                        prefix="deps-bulk-staged-",
                        dir=_retired_staging_parent(target_config),
                    )
                )
            staged = staging_root / str(len(created_dirs))
            _copy_directory(source, staged)
            destination.parent.mkdir(parents=True, exist_ok=True)
            # mkdir is an atomic no-replace claim. Block signals until its
            # filesystem identity is recorded so rollback can never delete a
            # competing writer's directory.
            previous_mask = signal.pthread_sigmask(
                signal.SIG_BLOCK,
                {signal.SIGTERM, signal.SIGINT, signal.SIGHUP},
            )
            try:
                destination.mkdir()
                identity = destination.stat(follow_symlinks=False)
                owned_directories.append((directory, identity.st_dev, identity.st_ino))
                created_dirs.append(directory)
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
            _copy_directory(staged, destination)
            shutil.rmtree(staged)
    except BaseException:
        for directory, device, inode in reversed(owned_directories[owned_start:]):
            path = _directory(target_config, directory)
            try:
                identity = path.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if (identity.st_dev, identity.st_ino) == (device, inode):
                shutil.rmtree(path)
        if staging_root is not None:
            with suppress(OSError):
                shutil.rmtree(staging_root)
        raise
    if staging_root is not None:
        with suppress(OSError):
            staging_root.rmdir()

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


def cleanup_old_sidecars(
    target_config: Path,
    directories: list[str],
) -> Path | None:
    """Retire obsolete graphs after replacement locks have been published.

    First move every obsolete graph out of its lock path. If any move fails,
    restore the moves already made and let the caller roll the lock publication
    back. Once all moves succeed the replacement lock graph is live; failure to
    remove a retired graph is only a cleanup warning and must not make the
    caller restore the old locks after their graphs have been retired.
    """
    referenced = {ref["path"] for ref in _lock_refs(target_config)}
    retired: list[tuple[Path, Path, Path]] = []
    staging_root: Path | None = None
    recovery_root: Path | None = None
    try:
        for directory in sorted(set(directories)):
            if directory in referenced:
                raise ValueError(
                    f"cannot remove sidecar still referenced by a published lock: {directory}"
                )
            path = _directory(target_config, directory)
            if not path.exists():
                continue
            # Keep the move on the same filesystem so this step is atomic.
            if staging_root is None:
                staging_parent = _retired_staging_parent(target_config)
                staging_root = Path(
                    tempfile.mkdtemp(
                        prefix="deps-bulk-retired-",
                        dir=staging_parent,
                    )
                )
                recovery_root = Path(
                    tempfile.mkdtemp(
                        prefix="deps-bulk-recovery-",
                        dir=staging_parent,
                    )
                )
            staged = staging_root / uuid.uuid4().hex
            assert recovery_root is not None
            backup = recovery_root / uuid.uuid4().hex
            shutil.copytree(path, backup, symlinks=False)
            retired.append((path, staged, backup))
            os.replace(path, staged)
    except BaseException as exc:
        restore_errors: list[OSError] = []
        for original, staged, _backup in reversed(retired):
            try:
                if staged.exists():
                    original.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(staged, original)
            except OSError as restore_exc:
                restore_errors.append(restore_exc)
        if staging_root is not None:
            with suppress(OSError):
                staging_root.rmdir()
        if recovery_root is not None and not restore_errors:
            with suppress(OSError):
                shutil.rmtree(recovery_root)
        if restore_errors:
            exc.add_note(
                "could not restore every retired sidecar: "
                + "; ".join(str(error) for error in restore_errors)
            )
        raise

    # All active old paths are now safely retired. Removing these private
    # staging directories cannot affect the newly published lock graph.
    if staging_root is not None:
        try:
            shutil.rmtree(staging_root)
        except (InterruptedError, KeyboardInterrupt) as exc:
            restore_errors: list[OSError] = []
            for original, _staged, backup in retired:
                try:
                    original.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(
                        backup,
                        original,
                        dirs_exist_ok=True,
                        symlinks=False,
                    )
                except OSError as restore_exc:
                    restore_errors.append(restore_exc)
            if restore_errors:
                exc.add_note(
                    "could not restore every retired sidecar: "
                    + "; ".join(str(error) for error in restore_errors)
                )
            elif recovery_root is not None:
                with suppress(OSError):
                    shutil.rmtree(recovery_root)
            raise
        except OSError:
            warnings.warn(
                "mise replacement locks were published, but an obsolete sidecar "
                "could not be fully removed",
                RuntimeWarning,
                stacklevel=2,
            )
    return recovery_root


def finalize_retired_sidecars(recovery_root: Path | None) -> None:
    """Discard old graph recovery copies after lock publication is committed."""
    if recovery_root is None:
        return
    try:
        shutil.rmtree(recovery_root)
    except InterruptedError, KeyboardInterrupt:
        raise
    except OSError:
        warnings.warn(
            "mise sidecar recovery copies could not be fully removed",
            RuntimeWarning,
            stacklevel=2,
        )


def discard_staged_sidecars(
    target_config: Path,
    owned_directories: list[tuple[str, int, int]],
) -> None:
    """Remove only caller-owned new graphs after restoring the old lock bytes."""
    referenced = {ref["path"] for ref in _lock_refs(target_config)}
    for directory, device, inode in reversed(owned_directories):
        if directory in referenced:
            raise ValueError(
                f"cannot discard sidecar still referenced by a published lock: {directory}"
            )
        path = _directory(target_config, directory)
        try:
            identity = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        if (identity.st_dev, identity.st_ino) == (device, inode):
            shutil.rmtree(path)
