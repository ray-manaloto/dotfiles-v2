"""Run the repository-specific fixups declared for `deps:bulk`."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REGISTRY_PATH = Path("unix/home/.config/mise/assets/deps-bulk-fixups.json")
REGISTRY_SCHEMA_REFERENCE = "../../../../../schemas/deps_bulk_fixups.schema.json"
_TAILSCALE_FLOOR = (1, 104, 4)
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_FIXUPS_REQUIRING_FILES = frozenset({"version_sync", "lockstep_note"})
_MISE_FLOOR_TARGETS = (
    Path("mise.toml"),
    Path("unix/home/.config/mise/config.toml"),
)
_IMPLEMENTATION_ROOT = Path(__file__).resolve().parents[2]
_TASKS_PY = Path(__file__).resolve().parent
if str(_TASKS_PY) not in sys.path:
    sys.path.insert(0, str(_TASKS_PY))
import deps_bulk_cancel as cancellation  # noqa: E402
import deps_bulk_floor  # noqa: E402

_GENERATED_LIB = _IMPLEMENTATION_ROOT / "unix/home/.config/mise/lib"
if str(_GENERATED_LIB) not in sys.path:
    sys.path.insert(0, str(_GENERATED_LIB))
from dotfiles_py.generated.deps_bulk_fixups_schema import (  # noqa: E402
    DepsBulkFixupRegistry,
)


def load_registry(repo_root: Path) -> dict[str, Any]:
    """Load the checked-in fixup registry and validate the runtime contract."""
    path = repo_root / REGISTRY_PATH
    registry_text = path.read_text(encoding="utf-8")
    try:
        registry = json.loads(registry_text)
    except json.JSONDecodeError as exc:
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
        if isinstance(fixup, dict) and any(
            key in fixup and fixup[key] is None for key in ("aliases", "files")
        ):
            raise RuntimeError(
                f"Dependency fixup {name!r} has a null aliases or files field"
            )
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
    alias_owners: dict[str, str] = {}
    for name, fixup in fixups.items():
        for alias in fixup.get("aliases", []):
            if alias in fixups:
                raise RuntimeError(
                    f"Dependency fixup alias {alias!r} conflicts with registry entry {alias!r}"
                )
            owner = alias_owners.get(alias)
            if owner is not None:
                raise RuntimeError(
                    f"Dependency fixup alias {alias!r} is declared by both {owner!r} and {name!r}"
                )
            alias_owners[alias] = name
    return fixups


def apply(
    repo_root: Path,
    row: dict[str, Any],
    *,
    on_write=None,
) -> list[str]:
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
    handlers: dict[str, Any] = {
        "version_sync": _apply_version_sync,
        "mise_pypi_relock": _apply_mise_pypi_relock,
        "host_mise_floor_preflight": _apply_host_mise_preflight_note,
        "llvm_release_hashes": _apply_llvm_release_hashes,
        "lockstep_note": _apply_lockstep_note,
        "tailscale_asset_check": _tailscale_note,
    }
    handler = handlers.get(kind)
    if handler is None:
        raise RuntimeError(f"Unknown fixup kind for {name}: {kind!r}")
    if kind in {"version_sync", "llvm_release_hashes", "lockstep_note"}:
        return handler(repo_root, row, fixup, on_write=on_write)
    return handler(repo_root, row, fixup)


def _write_text(repo_root: Path, relative_path: str, content: str, on_write) -> None:
    """Atomically replace one fixup file and record ownership before cancellation."""
    path = _repo_file(repo_root, relative_path)
    with cancellation.rollback_boundary():
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=".deps-bulk-fixup-",
                delete=False,
            ) as stream:
                temporary = Path(stream.name)
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, mode)
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        if on_write is not None:
            on_write(relative_path)


class PrerequisiteUnavailable(RuntimeError):
    """A prerequisite lookup failed because its upstream could not be read."""


def before_apply(repo_root: Path, row: dict[str, Any]) -> list[str]:
    """Run dependency-specific prerequisites before native apply or relock."""
    name = str(row.get("name") or "")
    fixups = load_registry(repo_root)
    fixup = fixups.get(name)
    if fixup is None:
        fixup = next(
            (
                item
                for item in fixups.values()
                if isinstance(item, dict) and name in item.get("aliases", [])
            ),
            None,
        )
    if fixup is None and name.startswith("pypi:"):
        fixup = fixups.get("pypi:*")
    if not isinstance(fixup, dict):
        return []
    kind = fixup.get("kind")
    if kind == "mise_pypi_relock":
        if not shutil.which("uv"):
            raise RuntimeError("uv must be on PATH before relocking a mise PyPI tool")
        return ["uv is available for isolated mise PyPI relocking."]
    if kind == "tailscale_asset_check":
        return _apply_tailscale_asset_check(repo_root, row, fixup)
    if kind == "lockstep_note":
        return _before_hk_apply(repo_root, row)
    return []


def _before_hk_apply(repo_root: Path, row: dict[str, Any]) -> list[str]:
    """Stop hk bumps until the in-repo baseline can match the selected pin."""
    new = str(row.get("new") or "")
    if not new:
        raise RuntimeError("hk prerequisite check requires a selected version")
    source = (_repo_file(repo_root, "tasks/py/doctor_checks.py")).read_text(
        encoding="utf-8"
    )
    match = re.search(
        r'^GATE_INERT_BASELINE_HK = "([0-9]+(?:\.[0-9]+){2})"$', source, re.MULTILINE
    )
    if not match:
        raise RuntimeError("Cannot read the committed hk inert baseline version")
    baseline = match.group(1)
    if new != baseline:
        raise RuntimeError(
            f"hk {new} is blocked before mutation: committed GATE_INERT_BASELINE_HK is {baseline}. "
            "Coordinate the knowledge-base-v2 hk-pin-match check, regenerate its accepted baseline, "
            "then update this repo's [tools].hk, hk.pkl import, and baseline together."
        )
    return [
        f"hk {new} matches the current inert baseline; coordinate the knowledge-base-v2 hk-pin-match check."
    ]


def _apply_host_mise_preflight_note(
    _repo_root: Path, row: dict[str, Any], _fixup: dict[str, Any]
) -> list[str]:
    selected = row.get("new_pin") or row.get("new")
    return [f"Host mise preflight passed for selected version {selected}."]


def _standalone_mise_path() -> Path:
    """Find the supported standalone binary selected by the current PATH."""
    return deps_bulk_floor.standalone_mise_path()


def _running_mise_version() -> str:
    """Read the standalone host version outside the candidate checkout."""
    try:
        result = cancellation.run(
            [str(_standalone_mise_path()), "--version"],
            cwd=Path("/"),
            check=True,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        # The host executable's error output can contain arbitrary environment
        # or config details. Keep the preflight diagnostic safe and actionable.
        raise RuntimeError("Could not read the standalone host mise version") from exc
    match = re.search(r"\b(\d+\.\d+\.\d+)\b", result.stdout)
    if not match:
        raise RuntimeError("Could not parse the standalone host mise version")
    return match.group(1)


def host_mise_floor_preflight(repo_root: Path) -> str:
    """Require the standalone host mise to satisfy this checkout's root floor."""
    import tomllib

    path = repo_root / "mise.toml"
    if not path.is_file():
        raise RuntimeError("The proposed checkout has no root mise.toml")
    config = tomllib.loads(path.read_text(encoding="utf-8"))
    required = str(config.get("min_version") or "")
    if not required:
        raise RuntimeError("The proposed checkout's mise.toml has no min_version")
    running = _running_mise_version()
    if _version_tuple(running) < _version_tuple(required):
        raise RuntimeError(
            f"Running mise {running} is below required {required}. "
            f"Run `mise self-update {required}` before deps:bulk."
        )
    return f"Host mise {running} satisfies the root floor {required}."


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
    running = _running_mise_version()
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
    repo_root: Path,
    row: dict[str, Any],
    fixup: dict[str, Any],
    *,
    on_write=None,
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
        _write_text(repo_root, str(target["path"]), updated, on_write)
    return [
        f"Synchronized {row.get('name', 'dependency')} version pins across {len(files)} configured files."
    ]


def _apply_mise_pypi_relock(
    _repo_root: Path, row: dict[str, Any], _fixup: dict[str, Any]
) -> list[str]:
    return [
        f"Include {row.get('name')} in the isolated per-environment mise relock with uv on PATH."
    ]


def _apply_llvm_release_hashes(
    repo_root: Path,
    row: dict[str, Any],
    _fixup: dict[str, Any],
    *,
    on_write=None,
) -> list[str]:
    old = str(row.get("old") or "")
    new = str(row.get("new") or "")
    if not new:
        raise RuntimeError("LLVM fixup requires a new version")
    path = _repo_file(repo_root, "docker/ubuntu/Dockerfile")
    content = path.read_text(encoding="utf-8")
    content = _replace_arg(content, "LLVM_VER", old, new)
    release = _github_json(f"repos/llvm/llvm-project/releases/tags/llvmorg-{new}")
    if not isinstance(release, dict) or release.get("tag_name") != f"llvmorg-{new}":
        raise RuntimeError(f"LLVM release metadata does not identify llvmorg-{new}")
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise RuntimeError(f"LLVM release llvmorg-{new} has no valid asset list")
    by_name = {
        asset.get("name"): asset.get("digest")
        for asset in assets
        if isinstance(asset, dict)
    }
    expected = {
        "LLVM_SHA256_AMD64": f"LLVM-{new}-Linux-X64.tar.zst",
        "LLVM_SHA256_ARM64": f"LLVM-{new}-Linux-ARM64.tar.zst",
        "LLVM_SRC_SHA256": f"llvm-project-{new}.src.tar.xz",
    }
    hashes = {}
    for arg, asset_name in expected.items():
        digest = by_name.get(asset_name)
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise RuntimeError(
                f"LLVM release metadata has no published SHA-256 for {asset_name}"
            )
        hashes[arg] = digest.removeprefix("sha256:")
    for name, digest in hashes.items():
        content = _replace_arg(content, name, None, digest)
    _write_text(repo_root, "docker/ubuntu/Dockerfile", content, on_write)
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


def _github_json(path: str) -> Any:
    try:
        result = cancellation.run(
            ["gh", "api", path],
            check=True,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=35,
        )
        return json.loads(result.stdout)
    except subprocess.CalledProcessError as exc:
        if "404" in str(exc.stderr):
            return None
        raise PrerequisiteUnavailable("GitHub release metadata lookup failed") from exc
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        raise PrerequisiteUnavailable("GitHub release metadata lookup failed") from exc


def _apply_lockstep_note(
    repo_root: Path,
    row: dict[str, Any],
    fixup: dict[str, Any],
    *,
    on_write=None,
) -> list[str]:
    files = _required_files(fixup, "lockstep_note")
    old = str(row.get("old") or "")
    new = str(row.get("new") or "")
    if not old or not new:
        raise RuntimeError("hk lockstep fixup requires old and new versions")
    hk_scheme = False
    rewritten = False
    for target in files:
        relative_path = str(target["path"])
        path = _repo_file(repo_root, relative_path)
        content = path.read_text(encoding="utf-8")
        # `hk:/Builtins.pkl` is served by the running hk, so the import carries no version
        # to rewrite; the [tools].hk pin and GATE_INERT_BASELINE_HK move together instead.
        if re.search(
            r'^import\s+"hk:/Builtins\.pkl"\s*(?://.*)?$', content, re.MULTILINE
        ):
            hk_scheme = True
            continue
        pattern = re.compile(str(target["pattern"]))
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
        _write_text(repo_root, relative_path, updated, on_write)
        rewritten = True
    if hk_scheme:
        return [
            f"hk.pkl imports hk:/Builtins.pkl; bumped hk to {new} and coordinate knowledge-base-v2 hk-pin-match and its baseline."
        ]
    if not rewritten:
        return [
            f"hk.pkl Builtins import is already hk {new}; coordinate knowledge-base-v2 hk-pin-match and its baseline."
        ]
    return [
        f"Updated the Builtins import and coordinate hk {new} with knowledge-base-v2 hk-pin-match and its baseline."
    ]


def _required_files(fixup: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    files = fixup.get("files")
    if not isinstance(files, list) or not files:
        raise RuntimeError(f"{kind} fixup requires at least one configured file")
    return files


def _apply_tailscale_asset_check(
    repo_root: Path, row: dict[str, Any], _fixup: dict[str, Any]
) -> list[str]:
    version = str(row.get("new") or "")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise RuntimeError("Tailscale version must be a numeric x.y.z release")
    parts = tuple(int(part) for part in version.split("."))
    if len(parts) != 3 or parts < _TAILSCALE_FLOOR:
        raise RuntimeError("Tailscale version must be numeric and >= 1.104.4")
    if str(row.get("name") or "") == "http:tailscale":
        channel = _tailscale_config_channel(repo_root, row)
        urls = _tailscale_inventory_helpers().tailscale_urls(channel, version)
        _check_tailscale_urls(urls)
        return [
            f"Confirmed Tailscale {channel} archive and checksum URLs for amd64/arm64 v{version}."
        ]
    release = _github_json(f"repos/tailscale/tailscale/releases/tags/v{version}")
    if release is None:
        raise RuntimeError(f"Tailscale v{version} is not a published GitHub release")
    if (
        not isinstance(release, dict)
        or release.get("tag_name") != f"v{version}"
        or release.get("draft") is not False
        or release.get("prerelease") is not False
    ):
        raise RuntimeError(
            f"Tailscale v{version} is not a published stable GitHub release"
        )
    missing = []
    for arch in ("amd64", "arm64"):
        url = f"https://pkgs.tailscale.com/stable/tailscale_{version}_{arch}.tgz"
        request = urllib.request.Request(url, method="HEAD")
        try:
            with urllib.request.urlopen(request, timeout=20):
                pass
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                missing.append(arch)
            else:
                raise PrerequisiteUnavailable(
                    f"Tailscale {arch} package lookup returned HTTP {exc.code}"
                ) from exc
        except (OSError, TimeoutError) as exc:
            raise PrerequisiteUnavailable(
                f"Tailscale {arch} package lookup failed"
            ) from exc
    if missing:
        raise RuntimeError(
            f"Tailscale v{version} stable package is missing for {', '.join(missing)}"
        )
    return [
        f"Confirmed stable Tailscale GitHub release v{version} and amd64/arm64 package assets."
    ]


def _tailscale_note(
    repo_root: Path, row: dict[str, Any], _fixup: dict[str, Any]
) -> list[str]:
    if str(row.get("name") or "") == "http:tailscale":
        channel = _tailscale_config_channel(
            repo_root, row, configured_version=str(row.get("new") or "")
        )
        return [
            f"Tailscale {channel} v{row.get('new')} passed archive and checksum checks."
        ]
    return [f"Tailscale {row.get('new')} passed its pre-apply release check."]


def _tailscale_inventory_helpers():
    """Reuse the canonical Tailscale channel and URL helpers from inventory."""
    import deps_bulk_mise_inventory

    return deps_bulk_mise_inventory


def _tailscale_config_channel(
    repo_root: Path,
    row: dict[str, Any],
    *,
    configured_version: str | None = None,
) -> str:
    relative = str(row.get("location") or "")
    if not relative:
        raise RuntimeError("http:tailscale candidate has no owning config location")
    config_path = _repo_file(repo_root, relative)
    config_text = config_path.read_text(encoding="utf-8")
    try:
        document = tomllib.loads(config_text)
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError("cannot parse http:tailscale owning config") from exc
    tools = document.get("tools", {})
    spec = tools.get("http:tailscale") if isinstance(tools, dict) else None
    if not isinstance(spec, dict):
        raise RuntimeError("http:tailscale is missing from its owning config")
    old = str(configured_version or row.get("old") or "")
    if spec.get("version") != old:
        raise RuntimeError("http:tailscale config changed since candidate discovery")
    channel = _tailscale_inventory_helpers().tailscale_channel_from_spec(spec)
    if channel is None:
        raise RuntimeError(
            "http:tailscale requires matching archive and .sha256 URLs for linux-x64 and linux-arm64 on one stable, release-candidate, or unstable channel"
        )
    expected = _tailscale_inventory_helpers().tailscale_urls(channel, old)
    platforms = spec.get("platforms", {})
    for platform, fields in expected.items():
        configured = platforms.get(platform) if isinstance(platforms, dict) else None
        if not isinstance(configured, dict) or any(
            configured.get(field) != value for field, value in fields.items()
        ):
            raise RuntimeError(
                f"http:tailscale {platform} archive/checksum URLs do not match channel {channel} and pin {old}"
            )
    return channel


def _check_tailscale_urls(platform_urls: dict[str, dict[str, str]]) -> None:
    urls = [
        field_url for fields in platform_urls.values() for field_url in fields.values()
    ]
    for url in urls:
        request = urllib.request.Request(url, method="HEAD")
        try:
            with urllib.request.urlopen(request, timeout=20):
                pass
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise RuntimeError(
                    f"Tailscale asset is missing: {url.rsplit('/', 1)[-1]}"
                ) from exc
            raise PrerequisiteUnavailable(
                f"Tailscale asset lookup returned HTTP {exc.code}"
            ) from exc
        except (OSError, TimeoutError) as exc:
            raise PrerequisiteUnavailable("Tailscale asset lookup failed") from exc


def _repo_file(repo_root: Path, relative_path: str) -> Path:
    root = repo_root.resolve()
    path = (root / relative_path).resolve()
    if not path.is_relative_to(root):
        raise RuntimeError(f"Fixup path escapes the repository: {relative_path}")
    return path
