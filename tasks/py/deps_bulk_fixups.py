"""Run the repository-specific fixups declared for `deps:bulk`."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

REGISTRY_PATH = Path("unix/home/.config/mise/assets/deps-bulk-fixups.json")
REGISTRY_SCHEMA_REFERENCE = "../../../../../schemas/deps_bulk_fixups.schema.json"
_TAILSCALE_FLOOR = (1, 104, 4)
_FIXUPS_REQUIRING_FILES = frozenset({"version_sync", "lockstep_note"})
_MISE_FLOOR_TARGETS = (
    Path("mise.toml"),
    Path("unix/home/.config/mise/config.toml"),
)
_IMPLEMENTATION_ROOT = Path(__file__).resolve().parents[2]
_GENERATED_LIB = _IMPLEMENTATION_ROOT / "unix/home/.config/mise/lib"
if str(_GENERATED_LIB) not in sys.path:
    sys.path.insert(0, str(_GENERATED_LIB))
from dotfiles_py.generated.deps_bulk_fixups_schema import (  # noqa: E402
    DepsBulkFixupRegistry,
)


def load_registry(repo_root: Path) -> dict[str, Any]:
    """Load the checked-in fixup registry and validate the runtime contract."""
    path = repo_root / REGISTRY_PATH
    try:
        registry = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot load dependency fixup registry: {path}") from exc
    if not isinstance(registry, dict) or registry.get("$schema_version") != 1:
        raise RuntimeError("Unsupported dependency fixup registry schema version")
    if registry.get("$schema") != REGISTRY_SCHEMA_REFERENCE:
        raise RuntimeError("Dependency fixup registry has an invalid schema reference")
    schema_path = (path.parent / REGISTRY_SCHEMA_REFERENCE).resolve()
    if schema_path != (repo_root / "schemas/deps_bulk_fixups.schema.json").resolve():
        raise RuntimeError(
            "Dependency fixup registry schema path escapes the repository"
        )
    if not schema_path.is_file():
        raise RuntimeError(f"Dependency fixup schema is missing: {schema_path}")
    fixups = registry.get("fixups")
    if not isinstance(fixups, dict):
        raise RuntimeError("Dependency fixup registry has no fixups object")
    for name, fixup in fixups.items():
        if (
            isinstance(fixup, dict)
            and fixup.get("kind") in _FIXUPS_REQUIRING_FILES
            and not fixup.get("files")
        ):
            raise RuntimeError(
                f"{fixup['kind']} fixup {name!r} requires at least one configured file"
            )
    try:
        DepsBulkFixupRegistry.model_validate(
            {key: value for key, value in registry.items() if key != "$schema"}
        )
    except Exception as exc:
        raise RuntimeError(f"Invalid dependency fixup registry: {path}") from exc
    return fixups


def apply(repo_root: Path, row: dict[str, Any]) -> list[str]:
    """Apply the registered special case for a dependency candidate, if present."""
    name = str(row.get("name") or "")
    fixups = load_registry(repo_root)
    fixup = fixups.get(name)
    if fixup is None:
        fixup = next(
            (
                candidate
                for candidate in fixups.values()
                if isinstance(candidate, dict) and name in candidate.get("aliases", [])
            ),
            None,
        )
    if fixup is None and name.startswith("pypi:"):
        fixup = fixups.get("pypi:*")
    if fixup is None:
        return []

    kind = fixup.get("kind")
    handlers = {
        "version_sync": _apply_version_sync,
        "mise_pypi_relock": _apply_mise_pypi_relock,
        "host_mise_floor_preflight": _apply_host_mise_preflight_note,
        "llvm_release_hashes": _apply_llvm_release_hashes,
        "lockstep_note": _apply_lockstep_note,
        "tailscale_asset_check": _apply_tailscale_asset_check,
    }
    handler = handlers.get(kind)
    if handler is None:
        raise RuntimeError(f"Unknown fixup kind for {name}: {kind!r}")
    return handler(repo_root, row, fixup)


def _apply_host_mise_preflight_note(
    _repo_root: Path, row: dict[str, Any], _fixup: dict[str, Any]
) -> list[str]:
    selected = row.get("new_pin") or row.get("new")
    return [f"Host mise preflight passed for selected version {selected}."]


def preflight(repo_root: Path, selected_rows: list[dict[str, Any]]) -> list[str]:
    """Require the host mise to meet every current and selected repository floor."""
    fixup = load_registry(repo_root).get("mise")
    if not isinstance(fixup, dict) or fixup.get("kind") != "host_mise_floor_preflight":
        raise RuntimeError("The host mise floor preflight is missing from the registry")
    import tomllib

    floors = []
    for relative_path in _MISE_FLOOR_TARGETS:
        path = _repo_file(repo_root, relative_path.as_posix())
        if not path.is_file():
            continue
        config = tomllib.loads(path.read_text(encoding="utf-8"))
        floor = str(config.get("min_version") or "")
        if not floor:
            raise RuntimeError(f"{relative_path} has no min_version")
        floors.append(floor)
    if not floors:
        raise RuntimeError("No current mise min_version was found")

    incoming = [
        str(row.get("new_pin") or row.get("new") or "")
        for row in selected_rows
        if row.get("name") == "mise" and (row.get("new_pin") or row.get("new"))
    ]
    required = max((*floors, *incoming), key=_version_tuple)
    mise = shutil.which("mise")
    if not mise:
        raise RuntimeError("mise is required on PATH for dependency bulk updates")
    result = subprocess.run(
        [mise, "--version"],
        cwd=repo_root,
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    match = re.search(r"\b(\d+\.\d+\.\d+)\b", result.stdout)
    if not match:
        raise RuntimeError(f"Cannot parse running mise version from {result.stdout!r}")
    running = match.group(1)
    if _version_tuple(running) < _version_tuple(required):
        raise RuntimeError(
            f"Running mise {running} is below required {required}. "
            f"Run `mise self-update {required}` before deps:bulk."
        )
    return [f"Host mise {running} satisfies the required floor {required}."]


def _version_tuple(version: str) -> tuple[int, ...]:
    if not re.fullmatch(r"\d+(?:\.\d+)*", version):
        raise RuntimeError(f"Invalid numeric mise version: {version!r}")
    try:
        return tuple(int(part) for part in version.split("."))
    except ValueError as exc:
        raise RuntimeError(f"Invalid numeric mise version: {version!r}") from exc


def _apply_version_sync(
    repo_root: Path, row: dict[str, Any], fixup: dict[str, Any]
) -> list[str]:
    files = _required_files(fixup, "version_sync")
    old = str(row.get("old") or "")
    new = str(row.get("new") or "")
    if not old or not new:
        raise RuntimeError("Version sync requires old and new versions")
    for target in files:
        path = _repo_file(repo_root, str(target["path"]))
        pattern = re.compile(str(target["pattern"]))
        content = path.read_text(encoding="utf-8")
        matches = list(pattern.finditer(content))
        if len(matches) != 1:
            raise RuntimeError(f"Expected one version pin in {target['path']}")
        current = matches[0].group(0)
        if current.endswith(f'"{new}"'):
            continue
        if not current.endswith(f'"{old}"'):
            raise RuntimeError(
                f"Unexpected version pin in {target['path']}: expected {old} or {new}"
            )
        updated = pattern.sub(lambda match: f'{match.group(1)}"{new}"', content)
        path.write_text(updated, encoding="utf-8")
    return ["Synchronized all three Ollama version pins."]


def _apply_mise_pypi_relock(
    _repo_root: Path, row: dict[str, Any], _fixup: dict[str, Any]
) -> list[str]:
    if not shutil.which("uv"):
        raise RuntimeError("uv must be on PATH for isolated mise PyPI relocking")
    return [
        f"Include {row.get('name')} in the isolated per-environment mise relock with uv on PATH."
    ]


def _apply_llvm_release_hashes(
    repo_root: Path, row: dict[str, Any], _fixup: dict[str, Any]
) -> list[str]:
    old = str(row.get("old") or "")
    new = str(row.get("new") or "")
    if not new:
        raise RuntimeError("LLVM fixup requires a new version")
    path = _repo_file(repo_root, "docker/ubuntu/Dockerfile")
    content = path.read_text(encoding="utf-8")
    content = _replace_arg(content, "LLVM_VER", old, new)
    hashes = {
        "LLVM_SHA256_AMD64": _sha256_url(
            f"https://github.com/llvm/llvm-project/releases/download/llvmorg-{new}/LLVM-{new}-Linux-X64.tar.zst"
        ),
        "LLVM_SHA256_ARM64": _sha256_url(
            f"https://github.com/llvm/llvm-project/releases/download/llvmorg-{new}/LLVM-{new}-Linux-ARM64.tar.zst"
        ),
        "LLVM_SRC_SHA256": _sha256_url(
            f"https://github.com/llvm/llvm-project/releases/download/llvmorg-{new}/llvm-project-{new}.src.tar.xz"
        ),
    }
    for name, digest in hashes.items():
        content = _replace_arg(content, name, None, digest)
    path.write_text(content, encoding="utf-8")
    return ["Computed LLVM amd64, arm64, and source release SHA-256 values."]


def _replace_arg(
    content: str, name: str, expected: str | None, replacement: str
) -> str:
    pattern = re.compile(rf"(?m)^(ARG {re.escape(name)}=)([^\s]+)$")
    matches = list(pattern.finditer(content))
    if len(matches) != 1:
        raise RuntimeError(f"Expected one Dockerfile ARG {name}")
    current = matches[0].group(2)
    if current == replacement:
        return content
    if expected is not None and current != expected:
        raise RuntimeError(
            f"Unexpected {name} value {current!r}, expected {expected!r}"
        )
    return pattern.sub(lambda match: f"{match.group(1)}{replacement}", content)


def _sha256_url(url: str) -> str:
    request = urllib.request.Request(
        url, headers={"User-Agent": "dotfiles-v2-deps-bulk"}
    )
    digest = hashlib.sha256()
    with urllib.request.urlopen(request, timeout=60) as response:
        while chunk := response.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _apply_lockstep_note(
    repo_root: Path, row: dict[str, Any], fixup: dict[str, Any]
) -> list[str]:
    files = _required_files(fixup, "lockstep_note")
    old = str(row.get("old") or "")
    new = str(row.get("new") or "")
    if not old or not new:
        raise RuntimeError("hk lockstep fixup requires old and new versions")
    for target in files:
        relative_path = str(target["path"])
        path = _repo_file(repo_root, relative_path)
        pattern = re.compile(str(target["pattern"]))
        content = path.read_text(encoding="utf-8")
        matches = list(pattern.finditer(content))
        if len(matches) != 1:
            raise RuntimeError(f"Expected one hk Builtins import in {relative_path}")
        match = matches[0]
        current = (match.group(2), match.group(4))
        if current == (new, new):
            continue
        if current != (old, old):
            raise RuntimeError(
                f"Unexpected hk Builtins versions in {relative_path}: expected {old} or {new}"
            )
        updated = pattern.sub(
            lambda found: f"{found.group(1)}{new}{found.group(3)}{new}{found.group(5)}",
            content,
        )
        path.write_text(updated, encoding="utf-8")
    return [
        f"Updated the Builtins import and coordinate hk {new} with knowledge-base-v2 hk-pin-match and its baseline."
    ]


def _required_files(fixup: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    files = fixup.get("files")
    if not isinstance(files, list) or not files:
        raise RuntimeError(f"{kind} fixup requires at least one configured file")
    return files


def _apply_tailscale_asset_check(
    _repo_root: Path, row: dict[str, Any], _fixup: dict[str, Any]
) -> list[str]:
    version = str(row.get("new") or "")
    parts = tuple(int(part) for part in version.split("."))
    if len(parts) != 3 or parts < _TAILSCALE_FLOOR:
        raise RuntimeError("Tailscale version must be numeric and >= 1.104.4")
    missing = []
    for arch in ("amd64", "arm64"):
        url = f"https://pkgs.tailscale.com/stable/tailscale_{version}_{arch}.tgz"
        request = urllib.request.Request(url, method="HEAD")
        try:
            with urllib.request.urlopen(request, timeout=20):
                pass
        except Exception as exc:
            missing.append(f"{arch} ({type(exc).__name__})")
    if missing:
        raise RuntimeError(
            f"Tailscale {version} stable asset check failed for {', '.join(missing)}"
        )
    return [f"Confirmed published amd64 and arm64 Tailscale {version} assets."]


def _repo_file(repo_root: Path, relative_path: str) -> Path:
    root = repo_root.resolve()
    path = (root / relative_path).resolve()
    if not path.is_relative_to(root):
        raise RuntimeError(f"Fixup path escapes the repository: {relative_path}")
    return path
