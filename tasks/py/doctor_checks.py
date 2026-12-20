#!/usr/bin/env python3
"""Fast deterministic project & Option A host checks for `mise doctor project` and `hk.pkl`."""

from __future__ import annotations

import argparse
import ast
import contextlib
import difflib
import fnmatch
import hashlib
import http.client
import importlib
import importlib.util
import json
import os
import platform
import pwd
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from functools import cmp_to_key
from pathlib import Path, PurePosixPath
from pprint import pformat
from types import ModuleType
from typing import Any


def _mise_config_files() -> ModuleType:
    """Load managed config readers only for checks that inspect mise config files."""
    lib_dir = Path(__file__).resolve().parents[2] / "unix/home/.config/mise/lib"
    sys.path.insert(0, str(lib_dir))
    try:
        return importlib.import_module("mise_config_files")
    finally:
        sys.path.remove(str(lib_dir))


FORBIDDEN_PROJECT_RUNTIME_DEPS = frozenset(
    {
        "ruff",
        "ty",
        "uv",
        "hk",
        "pkl",
        "agnix",
        "betterleaks",
        "tombi",
        "datamodel-code-generator",
        "pytest",
        "pytest-xdist",
        "pytest-cov",
        "dirty-equals",
    }
)

ALLOWED_DOTFILES_MERGE_RELATIVE: frozenset[str] = frozenset()
EXPECTED_PROGRAMS: dict[str, list[str]] = {
    "antigravity": ["agy"],
    "codex": ["codex", "--no-daemon"],
    "opencode": ["opencode", "--standalone"],
}
COMPILED_BINARY_MAGICS = (
    b"\x7fELF",
    b"\xfe\xed\xfa\xce",
    b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
)
BINARY_HARDEN_SKIP_DIRS = frozenset(
    {"site-packages", "node_modules", ".venv", ".git", "__pycache__"}
)
# vcpkg's own scratch (build trees, staged packages, source downloads) sits beside the installed
# tool. It is skipped only directly under a vcpkg root, marked by a `.vcpkg-root` file, so a
# `packages/` or `downloads/` folder anywhere else under installs/ is still checked.
VCPKG_SCRATCH_DIRS = frozenset({"buildtrees", "packages", "downloads"})


def _live_host_skipped() -> bool:
    """True when live-host probes must not run: CI runners, or pre-push repo scope.

    The pre-push hook sets DOTFILES_DOCTOR_SCOPE=repo so a push depends only on the
    branch; committed-file assertions in each check still run in that scope.
    """
    return (
        bool(os.environ.get("CI")) or os.environ.get("DOTFILES_DOCTOR_SCOPE") == "repo"
    )


def _skip_reason(what: str) -> str:
    scope = "CI" if os.environ.get("CI") else "DOTFILES_DOCTOR_SCOPE=repo"
    return f"{scope}: {what}"


def _git_tracked(repo_root: Path, *patterns: str) -> list[Path]:
    cmd = ["git", "-C", str(repo_root), "ls-files", "--", *patterns]
    out = subprocess.check_output(cmd, text=True)
    return [repo_root / line for line in out.splitlines() if line.strip()]


def _pkg_name(req: str) -> str:
    base = re.split(r"[<>=!~;\[\s]", req.strip(), maxsplit=1)[0].lower()
    return re.sub(r"[-_.]+", "-", base)


def _main_checkout_root(repo_root: Path) -> Path:
    try:
        common_raw = subprocess.check_output(
            ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
        ).strip()
    except (OSError, subprocess.SubprocessError):  # fmt: skip
        return repo_root.resolve(strict=False)
    if not common_raw:
        return repo_root.resolve(strict=False)
    common_path = Path(common_raw)
    if not common_path.is_absolute():
        common_path = repo_root / common_path
    common_resolved = common_path.resolve(strict=False)
    if common_resolved.name == ".git":
        return common_resolved.parent
    return repo_root.resolve(strict=False)


def check_no_project_tools(repo_root: Path) -> list[str]:
    """Verify root/project mise TOMLs declare zero `[tools]` and `pyproject.toml` stays slim."""
    errors: list[str] = []
    mise_tomls = _git_tracked(
        repo_root,
        "mise.toml",
        "mise.*.toml",
        ".mise.toml",
        ".mise.*.toml",
        "mise/**/mise*.toml",
        "mise/conf.d/*.toml",
    )
    for path in mise_tomls:
        if not path.is_file():
            continue
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        rel = path.relative_to(repo_root).as_posix()
        if data.get("tools"):
            errors.append(f"{rel}: project mise config must not declare [tools]")
        if data.get("tool_alias"):
            errors.append(f"{rel}: project mise config must not declare [tool_alias]")

    for forbidden_root_file in ("mise.lock", ".tool-versions", "package.json"):
        if (repo_root / forbidden_root_file).exists():
            errors.append(
                f"Forbidden root tool/node manifest present: {forbidden_root_file}"
            )

    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        py_data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        if py_data.get("tool", {}).get("uv", {}).get("package") is not False:
            errors.append("pyproject.toml: [tool.uv].package must be false")
        runtime_deps = py_data.get("project", {}).get("dependencies", [])
        for dep in runtime_deps:
            name = _pkg_name(str(dep))
            if name in FORBIDDEN_PROJECT_RUNTIME_DEPS:
                errors.append(
                    f"pyproject.toml: dev/lint/global CLI tool `{name}` must not be in [project].dependencies"
                )
    return errors


def _current_mise_os() -> str:
    sys_name = platform.system().lower()
    return "macos" if sys_name == "darwin" else sys_name


def _tool_os_list(spec: Any) -> list[str] | None:
    if isinstance(spec, dict):
        os_val = spec.get("os")
        if isinstance(os_val, list):
            return [str(x).lower() for x in os_val]
        if isinstance(os_val, str):
            return [os_val.lower()]
    return None


def _tool_version(spec: Any) -> str | None:
    if isinstance(spec, str):
        return spec
    if isinstance(spec, dict):
        ver = spec.get("version")
        return str(ver) if ver is not None else None
    return None


def _is_npm_or_aube_lock_entries(tool_name: str, entries: list[dict[str, Any]]) -> bool:
    return tool_name.startswith("npm:") or any(
        str(e.get("backend", "")).startswith("npm:") or isinstance(e.get("aube"), dict)
        for e in entries
    )


def _normalize_registry_entries(
    raw_reg_map: Mapping[str, Any],
) -> tuple[dict[str, tuple[str, list[str]]], dict[str, list[str]]]:
    reg_map: dict[str, tuple[str, list[str]]] = {}
    short_to_backends: dict[str, list[str]] = {}
    for backend, val in raw_reg_map.items():
        items: list[tuple[str, list[str]]]
        if isinstance(val, tuple) and len(val) == 2 and isinstance(val[0], str):
            items = [(val[0], list(val[1]))]
        elif isinstance(val, list):
            items = [(str(s), list(b)) for s, b in val]
        else:
            continue
        backend_norm = str(backend).split("[", 1)[0].lower()
        for short, backends in items:
            if backend_norm:
                reg_map.setdefault(backend_norm, (short, backends))
            short_to_backends.setdefault(short.lower(), backends)
    return reg_map, short_to_backends


def check_mise_lock_integrity(repo_root: Path) -> list[str]:
    """Verify `unix/home/.config/mise/{config*.toml,mise*.lock,locks/**}` parity and permissions."""
    errors: list[str] = []
    cfg_path = repo_root / "unix" / "home" / ".config" / "mise" / "config.toml"
    lock_path = repo_root / "unix" / "home" / ".config" / "mise" / "mise.lock"
    locks_dir = repo_root / "unix" / "home" / ".config" / "mise" / "locks"

    if not cfg_path.is_file():
        return ["mise.lock missing required unix/home/.config/mise/config.toml"]
    try:
        cfg = _mise_config_files().global_config(cfg_path.parent)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError) as exc:  # fmt: skip
        return [f"mise.lock cannot read global mise config: {exc}"]
    lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    platforms = [str(p) for p in cfg.get("settings", {}).get("lockfile_platforms", [])]
    tools_cfg = cfg.get("tools", {})
    tools_lock = lock.get("tools", {})

    short_to_backends: dict[str, list[str]] = {}
    try:
        _, short_to_backends = _normalize_registry_entries(_load_mise_registry_map())
    except (OSError, subprocess.SubprocessError):  # fmt: skip
        short_to_backends = {}

    def _is_canonical_npm_tool(
        name: str, entry_dicts: list[dict[str, Any]] | None = None
    ) -> bool:
        base = name.split("[", 1)[0].lower()
        if base.startswith("npm:"):
            return True
        if entry_dicts and _is_npm_or_aube_lock_entries(name, entry_dicts):
            return True
        backends = short_to_backends.get(base, [])
        return bool(backends and backends[0].lower().startswith("npm:"))

    resolved_root = repo_root.resolve(strict=False)
    mise_cfg_root = resolved_root / "unix" / "home" / ".config" / "mise"
    referenced_aube_dirs: set[Path] = set()
    npm_lock_unresolved = False
    for tool_name, spec in tools_cfg.items():
        want_ver = _tool_version(spec)
        entries = tools_lock.get(tool_name)
        if not isinstance(entries, list) or not entries:
            errors.append(f"mise.lock missing entry for [tools].{tool_name!r}")
            if _is_canonical_npm_tool(tool_name):
                npm_lock_unresolved = True
            continue
        entry_dicts = [e for e in entries if isinstance(e, dict)]
        if not entry_dicts:
            errors.append(f"mise.lock invalid entries for [tools].{tool_name!r}")
            if _is_canonical_npm_tool(tool_name):
                npm_lock_unresolved = True
            continue
        if want_ver:
            matching = [e for e in entry_dicts if str(e.get("version", "")) == want_ver]
            if not matching:
                got_vers = ", ".join(str(e.get("version", "")) for e in entry_dicts)
                errors.append(
                    f"mise.lock version mismatch for {tool_name}: config={want_ver}, lock=[{got_vers}]"
                )
                if _is_canonical_npm_tool(tool_name, entry_dicts):
                    npm_lock_unresolved = True
                continue
        else:
            matching = entry_dicts
        if _is_canonical_npm_tool(tool_name, matching):
            aube_rel: str | None = None
            for entry in matching:
                aube_info = entry.get("aube")
                cand = aube_info.get("path") if isinstance(aube_info, dict) else None
                if isinstance(cand, str) and cand:
                    aube_rel = cand
                    break
            if not aube_rel:
                errors.append(f"mise.lock missing aube.path for {tool_name}@{want_ver}")
                npm_lock_unresolved = True
                continue
            aube_dir = (mise_cfg_root / aube_rel).resolve(strict=False)
            if not aube_dir.is_relative_to(resolved_root):
                errors.append(
                    f"mise.lock aube.path escapes repository root for {tool_name}@{want_ver}: {aube_rel!r}"
                )
                npm_lock_unresolved = True
                continue
            referenced_aube_dirs.add(aube_dir)
            if not aube_dir.is_dir():
                errors.append(
                    f"Missing npm lock directory {aube_dir.relative_to(resolved_root)} referenced by mise.lock"
                )
                continue
            for required_file in ("package.json", "aube-lock.yaml"):
                fpath = aube_dir / required_file
                if not fpath.is_file():
                    errors.append(f"Missing {fpath.relative_to(resolved_root)}")
        elif any(isinstance(e.get("uv"), dict) for e in matching):
            # pypi tools lock a uv dependency graph (locks/<tool>/<ver>~<hash>/{pyproject.toml,uv.lock})
            # instead of per-platform download URLs.
            uv_rel = next(
                (
                    str(e["uv"].get("path"))
                    for e in matching
                    if isinstance(e.get("uv"), dict) and e["uv"].get("path")
                ),
                "",
            )
            uv_dir = (mise_cfg_root / uv_rel).resolve(strict=False)
            if not uv_rel or not uv_dir.is_relative_to(resolved_root):
                errors.append(
                    f"mise.lock invalid uv.path for {tool_name}@{want_ver}: {uv_rel!r}"
                )
                continue
            referenced_aube_dirs.add(uv_dir)
            for required_file in ("pyproject.toml", "uv.lock"):
                fpath = uv_dir / required_file
                if not fpath.is_file():
                    errors.append(f"Missing {fpath.relative_to(resolved_root)}")
        elif any(
            tool_name == "rust" and str(e.get("backend", "")) == "core:rust"
            for e in matching
        ):
            # core:rust installs via rustup-init; mise records only version+options,
            # with no per-platform downloads to pin. Scoped to that exact configured
            # tool with a matching lock backend; version parity above still applies
            # and mise-lock-fresh catches drift from `mise lock`.
            pass
        elif not (
            re.fullmatch(r"pypi:[\w.-]+/[\w.-]+#subdirectory=.+", tool_name)
            and re.fullmatch(r"[0-9a-f]{40}", want_ver or "")
            and any(entry.get("backend") == tool_name for entry in matching)
        ):
            # mise writes only a version for commit-pinned PyPI Git subdirectory sources.
            allowed_os = _tool_os_list(spec)
            for plat in platforms:
                plat_os, _, plat_arch = plat.partition("-")
                plat_os = "macos" if plat_os == "macos" else "linux"
                # An os entry is a bare OS or an "os/arch" pair such as macos/arm64.
                if allowed_os and not {plat_os, f"{plat_os}/{plat_arch}"} & set(
                    allowed_os
                ):
                    continue
                plat_key = f"platforms.{plat}"
                if not any(plat_key in entry for entry in matching):
                    errors.append(
                        f"mise.lock missing {plat_key} for {tool_name} ({want_ver})"
                    )

    for orphan_lock_tool in sorted(set(tools_lock) - set(tools_cfg)):
        errors.append(
            f"mise.lock has orphaned tool entry not in config.toml: {orphan_lock_tool!r}"
        )

    if lock_path.is_file():
        lock_mode = lock_path.stat().st_mode & 0o777
        if (lock_mode & 0o044) != 0o044:
            errors.append(
                f"Non-secret mise.lock has restrictive mode {oct(lock_mode)} (expected world-readable 0644)"
            )

    # locks/mise.<env>/ holds an env lock's sidecars only while that lock exists; any other locks/ entry is a package.
    env_lock_namespaces = {
        p.name.removesuffix(".lock") for p in mise_cfg_root.glob("mise.*.lock")
    }
    for env_lock in sorted(mise_cfg_root.glob("mise.*.lock")):
        env_mode = env_lock.stat().st_mode & 0o777
        if (env_mode & 0o044) != 0o044:
            errors.append(
                f"Non-secret {env_lock.name} has restrictive mode {oct(env_mode)} (expected world-readable 0644)"
            )
        try:
            env_lock_data = tomllib.loads(env_lock.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:  # fmt: skip
            errors.append(f"Invalid TOML in {env_lock.name}: {exc}")
            continue
        env_name = env_lock.name[len("mise.") : -len(".lock")]
        env_cfg = mise_cfg_root / f"config.{env_name}.toml"
        if env_cfg.is_file():
            env_cfg_tools = tomllib.loads(env_cfg.read_text(encoding="utf-8")).get(
                "tools", {}
            )
            env_lock_tools = env_lock_data.get("tools", {})
            # npm tools in an env lock keep their aube sidecars under locks/mise.<env>/<tool>/<version>.
            for tname, entries in env_lock_tools.items():
                for entry in entries if isinstance(entries, list) else []:
                    aube_info = entry.get("aube") if isinstance(entry, dict) else None
                    rel = aube_info.get("path") if isinstance(aube_info, dict) else None
                    if not isinstance(rel, str) or not rel:
                        if isinstance(entry, dict) and str(
                            entry.get("backend", tname)
                        ).startswith("npm:"):
                            errors.append(
                                f"{env_lock.name} missing aube.path for {tname}"
                            )
                        continue
                    # The publisher (deps_bulk_sidecars) refuses a linked path component or file: so does this check,
                    # before resolving, so a link never stands in for a referenced sidecar.
                    linked = [
                        str(Path(*Path(rel).parts[: i + 1]))
                        for i in range(len(Path(rel).parts))
                        if (
                            mise_cfg_root / Path(*Path(rel).parts[: i + 1])
                        ).is_symlink()
                    ]
                    if linked:
                        errors.append(
                            f"{env_lock.name} aube.path for {tname} goes through a link: {linked[0]!r}"
                        )
                        continue
                    env_aube = (mise_cfg_root / rel).resolve(strict=False)
                    if not env_aube.is_relative_to(resolved_root):
                        errors.append(
                            f"{env_lock.name} aube.path escapes repository root for {tname}: {rel!r}"
                        )
                        continue
                    rel_parts = Path(rel).parts
                    if (
                        len(rel_parts) != 4
                        or any(part in {"", ".", ".."} for part in rel_parts)
                        or rel_parts[0] != "locks"
                        or rel_parts[1] != env_lock.name.removesuffix(".lock")
                    ):
                        errors.append(
                            f"{env_lock.name} aube.path for {tname} must be locks/{env_lock.name.removesuffix('.lock')}/<tool>/<version>: {rel!r}"
                        )
                        continue
                    referenced_aube_dirs.add(env_aube)
                    for required_file in ("package.json", "aube-lock.yaml"):
                        required = env_aube / required_file
                        if required.is_symlink() or not required.is_file():
                            errors.append(
                                f"Missing or linked {required.relative_to(resolved_root)} referenced by {env_lock.name}"
                            )
            for tname, tspec in env_cfg_tools.items():
                if (
                    not isinstance(env_lock_tools.get(tname), list)
                    or not env_lock_tools[tname]
                ):
                    errors.append(
                        f"{env_lock.name} missing entry for [tools].{tname!r}"
                    )
                    continue
                want = _tool_version(tspec)
                if want and not any(
                    isinstance(e, dict) and str(e.get("version", "")) == want
                    for e in env_lock_tools[tname]
                ):
                    errors.append(
                        f"{env_lock.name} version mismatch for {tname}: config={want}"
                    )

    if locks_dir.is_dir():
        for file_path in sorted(locks_dir.rglob("*")):
            if file_path.is_file():
                mode = file_path.stat().st_mode & 0o777
                if (mode & 0o044) != 0o044:
                    errors.append(
                        f"Non-secret lockfile has restrictive mode {oct(mode)} (expected world-readable 0644): "
                        f"{file_path.resolve(strict=False).relative_to(resolved_root)}"
                    )
        if not npm_lock_unresolved:
            # locks/<tool>/<version> for mise.lock; locks/mise.<env>/<tool>/<version> for an env lock.
            pkg_dirs = [
                nested
                for top in sorted(locks_dir.iterdir())
                if top.is_dir()
                for nested in (
                    sorted(top.iterdir()) if top.name in env_lock_namespaces else [top]
                )
            ]
            for pkg_dir in pkg_dirs:
                if not pkg_dir.is_dir():
                    continue
                for ver_dir in sorted(pkg_dir.iterdir()):
                    if (
                        ver_dir.is_dir()
                        and ver_dir.resolve(strict=False) not in referenced_aube_dirs
                    ):
                        errors.append(
                            f"Unreferenced npm lock directory in locks/: {ver_dir.resolve(strict=False).relative_to(resolved_root)}"
                        )
    return errors


def mise_lock_envs(cfg_dir: Path) -> list[str]:
    """Environments whose lock `mise lock --global` writes beside `config.toml` (`mise.<env>.lock`).

    An env is relocked when `config.<env>.toml` declares tools or a `mise.<env>.lock` is committed
    (a lock whose config lost its tools still has to be pruned). Read from the files, never hardcoded,
    so a new env config is covered by the relock workflow and `mise-lock-fresh` without an edit.
    """
    envs: set[str] = set()
    for config in cfg_dir.glob("config.*.toml"):
        env = config.name[len("config.") : -len(".toml")]
        try:
            tools = tomllib.loads(config.read_text(encoding="utf-8")).get("tools")
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            tools = {}
        if tools:
            envs.add(env)
    for lock in cfg_dir.glob("mise.*.lock"):
        envs.add(lock.name[len("mise.") : -len(".lock")])
    return sorted(e for e in envs if re.fullmatch(r"[A-Za-z0-9_-]+", e))


_MISE_LOCK_NAME = re.compile(r"mise(\.[A-Za-z0-9_-]+)?\.lock")


def _read_mise_locks(cfg_dir: Path) -> dict[str, bytes]:
    return {
        p.name: p.read_bytes()
        for p in cfg_dir.iterdir()
        if p.is_file() and _MISE_LOCK_NAME.fullmatch(p.name)
    }


def check_mise_lock_fresh(repo_root: Path, mise_bin: str = "mise") -> list[str]:
    """Regenerate every lock with `mise lock --global` in an isolated scratch copy and require no diff.

    `mise lock --check` accepts any entry order, but `mise install` and `mise lock` rewrite
    multi-version tools (two `python` requests) in mise's canonical order, so a committed lock in
    another order turns into an uncommitted rewrite on every host sync.

    The scratch copy is the isolated HOME's `~/.config/mise`: only there does mise treat the
    directory as the global config and write the env locks (`mise.container.lock`, `mise.pc.lock`)
    next to `mise.lock`; `MISE_CONFIG_DIR`/`MISE_GLOBAL_CONFIG_FILE` pointing at the copy writes the
    base lock only. One run per env from `mise_lock_envs`, because `MISE_ENV` selects the env lock.
    A lock mise would newly create for an env also counts as drift.

    Needs network: `MISE_OFFLINE=1 mise lock` fails (it cannot fetch the aube release list), so
    a lookup failure or timeout fails closed.
    """
    cfg_dir = repo_root / "unix" / "home" / ".config" / "mise"
    lock_path = cfg_dir / "mise.lock"
    if not lock_path.is_file():
        return ["mise-lock-fresh: unix/home/.config/mise/mise.lock is missing"]
    with tempfile.TemporaryDirectory(prefix="mise-lock-fresh-") as tmp:
        root = Path(tmp)
        for sub in ("data", "cache", "state"):
            (root / sub).mkdir()
        scratch = root / "home" / ".config" / "mise"
        scratch.parent.mkdir(parents=True)
        try:
            shutil.copytree(
                cfg_dir,
                scratch,
                symlinks=True,
                ignore=shutil.ignore_patterns("apple-bin"),
            )
            for entry in scratch.rglob("*"):
                if entry.is_symlink():
                    return [
                        f"mise-lock-fresh: symlink in scratch config: {entry.relative_to(scratch)}"
                    ]
            committed = _read_mise_locks(scratch)
            envs = mise_lock_envs(scratch)
        except (OSError, shutil.Error) as exc:  # fmt: skip
            return [f"mise-lock-fresh: cannot copy {cfg_dir} to scratch: {exc}"]
        keep = {
            "MISE_GITHUB_TOKEN",
            "MISE_GITHUB_ENTERPRISE_TOKEN",
            "MISE_GITLAB_TOKEN",
        }
        base_env = {
            k: v
            for k, v in os.environ.items()
            if k in keep or not k.startswith("MISE_")
        }
        base_env.update(
            HOME=str(root / "home"),
            XDG_CONFIG_HOME=str(root / "home" / ".config"),
            XDG_DATA_HOME=str(root / "home" / ".local" / "share"),
            XDG_CACHE_HOME=str(root / "home" / ".cache"),
            XDG_STATE_HOME=str(root / "home" / ".local" / "state"),
            MISE_DATA_DIR=str(root / "data"),
            MISE_CACHE_DIR=str(root / "cache"),
            MISE_STATE_DIR=str(root / "state"),
            MISE_TRUSTED_CONFIG_PATHS=str(scratch),
            MISE_YES="1",
            MISE_AUTO_INSTALL="0",
            MISE_NOT_FOUND_AUTO_INSTALL="0",
        )
        deadline = time.monotonic() + 300
        for env_name in ["", *envs]:
            env = dict(base_env)
            if env_name:
                env["MISE_ENV"] = env_name
            label = f"MISE_ENV={env_name} " if env_name else ""
            try:
                proc = subprocess.run(
                    [mise_bin, "lock", "--global"],
                    cwd=scratch,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=max(1.0, deadline - time.monotonic()),
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:  # fmt: skip
                return [
                    f"mise-lock-fresh: cannot run `{label}mise lock --global`: {exc}"
                ]
            if proc.returncode != 0:
                tail = "\n".join((proc.stderr or proc.stdout).strip().splitlines()[-5:])
                return [
                    f"mise-lock-fresh: `{label}mise lock --global` exited {proc.returncode}:\n{tail}"
                ]
        try:
            fresh = _read_mise_locks(scratch)
        except OSError:
            return ["mise-lock-fresh: cannot read the relocked scratch config"]
    if "mise.lock" not in fresh:
        return ["mise-lock-fresh: mise lock wrote no mise.lock"]
    errors: list[str] = []
    for name in sorted(fresh):
        env_hint = "" if name == "mise.lock" else name[len("mise.") : -len(".lock")]
        env_prefix = f"MISE_ENV={env_hint} " if env_hint else ""
        if name not in committed:
            errors.append(
                f"mise-lock-fresh: `{env_prefix}mise lock --global` writes {name}, which is not committed; "
                "relock with the isolated per-env loop and commit it"
            )
            continue
        if fresh[name] == committed[name]:
            continue
        diff = list(
            difflib.unified_diff(
                committed[name].decode("utf-8", "replace").splitlines(),
                fresh[name].decode("utf-8", "replace").splitlines(),
                f"committed {name}",
                f"fresh {name}",
                lineterm="",
                n=1,
            )
        )
        shown = "\n".join(diff[:40]) or (
            "Lock bytes differ despite identical displayed lines. Check line endings and the final newline."
        )
        more = f"\n... {len(diff) - 40} more diff lines" if len(diff) > 40 else ""
        errors.append(
            f"mise-lock-fresh: committed {name} differs from an isolated `{env_prefix}mise lock --global` "
            "(mise would rewrite it on the next install/sync); regenerate it with "
            f"`{env_prefix}mise lock --global` run in an isolated HOME whose .config/mise is this directory:\n"
            f"{shown}{more}"
        )
    return errors


def _is_dotfiles_v2_mise_cutover(
    home: Path | None = None, *, repo_root: Path | None = None
) -> tuple[bool, Path]:
    base_home = home or Path.home()
    host_mise = base_home / ".config" / "mise"
    if not host_mise.is_symlink():
        return False, host_mise
    if not host_mise.is_dir():
        return False, host_mise.resolve(strict=False)
    try:
        resolved = host_mise.resolve(strict=True)
    except OSError:
        return False, host_mise.resolve(strict=False)
    if repo_root is not None:
        main_root = _main_checkout_root(repo_root)
        expected = (main_root / "unix" / "home" / ".config" / "mise").resolve(
            strict=False
        )
        return resolved == expected, resolved
    is_v2 = (
        len(resolved.parts) >= 4
        and resolved.parts[-4:] == ("unix", "home", ".config", "mise")
        and any("dotfiles-v2" in part for part in resolved.parts)
    )
    return is_v2, resolved


def _is_legacy_dotfiles_target(target: Path) -> bool:
    for part in target.parts:
        if part == "dotfiles" or (
            part.startswith(("dotfiles.", "dotfiles-legacy"))
            and "dotfiles-v2" not in part
        ):
            return True
    return False


_SKIP_MANAGED_DIR_NAMES = frozenset(
    {
        ".git",
        ".tmp",
        ".venv",
        "__pycache__",
        "archived_sessions",
        "cache",
        "Cache",
        "log",
        "logs",
        "node_modules",
        "sessions",
        "sqlite",
        "tmp",
        "worktrees",
    }
)


def _iter_managed_entries(root_item: Path, *, max_depth: int = 3) -> list[Path]:
    items = [root_item]
    if not root_item.is_dir() or root_item.is_symlink():
        return items

    def _walk(cur: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            children = sorted(cur.iterdir())
        except OSError:
            return
        for child in children:
            items.append(child)
            if (
                child.name not in _SKIP_MANAGED_DIR_NAMES
                and child.is_dir()
                and not child.is_symlink()
                and depth < max_depth
            ):
                _walk(child, depth + 1)

    _walk(root_item, 1)
    return items


def check_host_option_a(
    repo_root: Path, *, strict_host: bool = False
) -> tuple[list[str], str]:
    """Run Option A host checks (pre-cutover aware until `~/.config/mise` points to dotfiles-v2)."""
    if _live_host_skipped():
        return [], _skip_reason("skipped live host Option A checks")

    home = Path.home()
    is_cutover, resolved_mise = _is_dotfiles_v2_mise_cutover(home, repo_root=repo_root)
    if not is_cutover and not strict_host:
        return [], (
            f"PRE-CUTOVER: ~/.config/mise ({resolved_mise}) does not yet symlink to dotfiles-v2; "
            "strict Option A host checks deferred until Issue #9 cutover"
        )

    errors: list[str] = []
    mise_dir = repo_root / "unix" / "home" / ".config" / "mise"
    if not (mise_dir / "config.toml").is_file():
        return [
            "host-mise-parity: missing required unix/home/.config/mise/config.toml"
        ], ""
    expected_mise = (
        _main_checkout_root(repo_root) / "unix" / "home" / ".config" / "mise"
    ).resolve(strict=False)
    if not is_cutover:
        errors.append(
            f"host-mise-parity: ~/.config/mise must be an existing symlink to {expected_mise} (got {resolved_mise})"
        )

    try:
        cfg = _mise_config_files().global_config(mise_dir)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError) as exc:  # fmt: skip
        return [f"host-mise-parity: cannot read global mise config: {exc}"], ""
    cur_os = _current_mise_os()
    try:
        ls_raw = subprocess.check_output(
            ["mise", "-C", str(home), "ls", "--json"],
            text=True,
            timeout=10,
        )
        ls_data = json.loads(ls_raw)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        errors.append(f"host-mise-parity: failed to run `mise -C ~ ls --json`: {exc}")
        ls_data = {}

    worktree_ls_data: dict[str, Any] = {}
    if repo_root.resolve(strict=False) != _main_checkout_root(repo_root).resolve(
        strict=False
    ):
        try:
            wt_raw = subprocess.check_output(
                [
                    "mise",
                    "-C",
                    str(repo_root / "unix" / "home" / ".config" / "mise"),
                    "ls",
                    "--json",
                ],
                text=True,
                timeout=10,
            )
            parsed_wt = json.loads(wt_raw)
            if isinstance(parsed_wt, dict):
                worktree_ls_data = parsed_wt
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):  # fmt: skip
            worktree_ls_data = {}

    disabled = []
    if "pc" in os.environ.get("MISE_ENV", "").split(","):
        try:
            disabled = tomllib.loads((mise_dir / "config.pc.toml").read_text())[
                "settings"
            ]["disable_tools"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            errors.append(f"host-mise-parity: cannot read pc disabled tools: {exc}")
    if isinstance(ls_data, dict):
        for tool_name, spec in cfg.get("tools", {}).items():
            if tool_name in disabled:
                sys.stdout.write(
                    f"host-option-a: {tool_name} not applicable (disabled by config.pc.toml)\n"
                )
                continue
            allowed_os = _tool_os_list(spec)
            if allowed_os and cur_os not in allowed_os:
                continue
            want_ver = _tool_version(spec)
            entries = ls_data.get(tool_name)
            active = [
                e
                for e in (entries if isinstance(entries, list) else [])
                if isinstance(e, dict)
                and e.get("active") is True
                and (
                    not want_ver
                    or str(e.get("requested_version") or e.get("version")) == want_ver
                )
            ]
            if not active and worktree_ls_data:
                wt_entries = worktree_ls_data.get(tool_name)
                active = [
                    e
                    for e in (wt_entries if isinstance(wt_entries, list) else [])
                    if isinstance(e, dict)
                    and e.get("installed") is True
                    and (
                        not want_ver
                        or str(e.get("requested_version") or e.get("version"))
                        == want_ver
                    )
                ]
            if not entries and not active:
                errors.append(
                    f"host-mise-parity: missing global tool {tool_name}@{want_ver}"
                )
                continue
            if not active:
                errors.append(
                    f"host-mise-parity: global tool {tool_name}@{want_ver} not active in `mise -C ~ ls --json`"
                )

    # no-legacy-symlinks + orphan check (bounded depth across managed trees)
    scan_roots = (
        home / ".config" / "mise",
        home / ".agents" / "AGENTS.md",
        home / ".config" / "agents",
        home / ".codex",
        home / ".local" / "bin",
        home / ".config" / "fnox",
        home / ".config" / "git",
        home / ".config" / "herdr-app",
        home / ".config" / "jouet" / "rules",
        home / ".config" / "zsh",
        home / ".config" / "starship.toml",
        home / ".zshenv",
        home / ".claude" / "CLAUDE.md",
        home / ".gemini" / "GEMINI.md",
        home / ".gemini" / "config" / "AGENTS.md",
        home / ".gemini" / "config" / "hooks",
        home / ".gemini" / "config" / "rules",
        home / ".agents" / "skills",
        home / ".claude" / "skills",
        home / ".config" / "opencode",
        home / ".zcode",
    )
    orphan_managed_parents = {
        home / ".gemini" / "config" / "hooks",
        home / ".gemini" / "config" / "rules",
        home / ".agents" / "skills",
        home / ".claude" / "skills",
        home / ".local" / "bin",
        home / ".config" / "opencode",
        home / ".zcode",
        home / ".zcode" / "cli",
    }
    codex_dir = home / ".codex"
    for root_item in scan_roots:
        if not root_item.exists() and not root_item.is_symlink():
            continue
        depth_limit = 1 if root_item == codex_dir else 3
        for entry in _iter_managed_entries(root_item, max_depth=depth_limit):
            if entry.is_symlink():
                raw_target = Path(os.readlink(entry))
                resolved = entry.resolve(strict=False)
                if _is_legacy_dotfiles_target(raw_target) or _is_legacy_dotfiles_target(
                    resolved
                ):
                    errors.append(
                        f"no-legacy-symlinks: {entry} still links to legacy dotfiles ({resolved})"
                    )
                if not entry.exists() and entry.parent in orphan_managed_parents:
                    errors.append(
                        f"orphan-symlink: dangling symlink {entry} -> {raw_target}"
                    )

    # host-dotfiles-status (`mise dot status --json`)
    try:
        dot_raw = subprocess.check_output(
            ["mise", "-C", str(home), "dot", "status", "--json"],
            text=True,
            timeout=10,
        )
        dot_data = json.loads(dot_raw)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        errors.append(
            f"host-dotfiles-status: failed to run `mise -C ~ dot status --json`: {exc}"
        )
        dot_data = {}

    healthy_states = {
        "applied",
        "tracked",
        "absent",
        "not_on_this_machine",
        "ok",
        "synced",
        "match",
    }
    if isinstance(dot_data, dict):
        entries = (dot_data.get("files") or []) + (dot_data.get("edits") or [])
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            state = str(entry.get("state") or entry.get("status") or "")
            if state and state not in healthy_states:
                target_lbl = (
                    entry.get("target") or entry.get("path") or entry.get("edit")
                )
                errors.append(f"host-dotfiles-status: {target_lbl} state={state}")
        for orphan in dot_data.get("orphaned") or []:
            if isinstance(orphan, dict):
                errors.append(
                    f"host-dotfiles-status: orphaned {orphan.get('target')} state={orphan.get('state', 'orphaned')}"
                )
    elif isinstance(dot_data, list):
        for entry in dot_data:
            if not isinstance(entry, dict):
                continue
            state = str(entry.get("state") or entry.get("status") or "")
            if state and state not in healthy_states:
                errors.append(
                    f"host-dotfiles-status: {entry.get('target')} state={state}"
                )

    return (
        errors,
        "STRICT Option A host parity and dotfiles status verified",
    )


def _strip_git_core_from_path(path_value: str, git_exec_path: str = "") -> str:
    """Drop git hook-injected `*/git-core` / `GIT_EXEC_PATH` prefixes without masking real PATH order."""
    norm_exec = git_exec_path.rstrip(os.sep)
    suffix = f"{os.sep}git-core"
    kept = [
        entry
        for entry in path_value.split(os.pathsep)
        if not entry.rstrip(os.sep).endswith(suffix)
        and (not norm_exec or entry.rstrip(os.sep) != norm_exec)
    ]
    return os.pathsep.join(kept)


def _mise_env_path_entries(env: Mapping[str, str], home: Path) -> frozenset[str]:
    """PATH entries mise itself adds (`[env]._.path`, tool bins, wrappers), from `mise env --json` on a bare PATH."""
    mise_bin = shutil.which("mise", path=env.get("PATH"))
    if not mise_bin:
        return frozenset()
    base = ("/usr/bin", "/bin")
    probe_env = {k: v for k, v in env.items() if k not in ("MISE_SHELL", "__MISE_DIFF")}
    probe_env["PATH"] = os.pathsep.join(base)
    try:
        proc = subprocess.run(
            [mise_bin, "-C", str(home), "env", "--json"],
            capture_output=True,
            text=True,
            env=probe_env,
            stdin=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
        data = json.loads(proc.stdout) if proc.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):  # fmt: skip
        return frozenset()
    mise_path = data.get("PATH") if isinstance(data, dict) else None
    if not isinstance(mise_path, str):
        return frozenset()
    return frozenset(
        os.path.normpath(entry)
        for entry in mise_path.split(os.pathsep)
        if entry and os.path.normpath(entry) not in base
    )


def _normalize_path_for_mise_doctor(
    path_value: str,
    env: Mapping[str, str],
    repo_root: Path,
    home: Path,
    mise_env_entries: frozenset[str] = frozenset(),
) -> str:
    """Strip shim-mode `mise` task-injected tool/wrapper/repo-venv and mise `[env]._.path` prefixes when `shims` stays in PATH."""
    cleaned = _strip_git_core_from_path(path_value, env.get("GIT_EXEC_PATH", ""))
    if env.get("MISE_SHELL") or env.get("__MISE_DIFF"):
        return cleaned

    raw_data_dir = env.get("MISE_DATA_DIR")
    if raw_data_dir:
        data_dir = Path(raw_data_dir).expanduser()
    elif env.get("XDG_DATA_HOME"):
        data_dir = Path(env["XDG_DATA_HOME"]).expanduser() / "mise"
    else:
        data_dir = home / ".local" / "share" / "mise"

    bases = tuple(dict.fromkeys([data_dir, data_dir.resolve(strict=False)]))
    shims_dirs = {os.path.normpath(str(d / "shims")) for d in bases}
    entries = [entry for entry in cleaned.split(os.pathsep) if entry]
    if not any(
        os.path.normpath(entry) in shims_dirs or os.path.realpath(entry) in shims_dirs
        for entry in entries
    ):
        return cleaned

    installs_exact = {os.path.normpath(str(d / "installs")) for d in bases}
    installs_prefixes = tuple(f"{p}{os.sep}" for p in installs_exact)
    wrappers_dirs = {
        os.path.normpath(str(d / "command-wrappers" / "bin")) for d in bases
    }
    repo_roots = (repo_root, repo_root.resolve(strict=False))
    venv_dirs = {os.path.normpath(str(r / ".venv" / "bin")) for r in repo_roots}

    def _is_mise_injected(entry: str) -> bool:
        for candidate in (os.path.normpath(entry), os.path.realpath(entry)):
            if (
                candidate in installs_exact
                or candidate.startswith(installs_prefixes)
                or candidate in wrappers_dirs
                or candidate in venv_dirs
                or candidate in mise_env_entries
            ):
                return True
        return False

    return os.pathsep.join(entry for entry in entries if not _is_mise_injected(entry))


def check_mise_doctor_clean(repo_root: Path | None = None) -> tuple[list[str], str]:
    """Verify `mise -C ~ doctor --json` reports 0 errors and 0 warnings."""
    if _live_host_skipped():
        return [], _skip_reason("skipped live host mise-doctor-clean")
    home = Path.home()
    root = repo_root if repo_root is not None else Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    # Resolve mise before PATH normalization can drop the directory that holds it.
    mise_cmd = shutil.which("mise", path=env.get("PATH")) or "mise"
    if "PATH" in env:
        activated = bool(env.get("MISE_SHELL") or env.get("__MISE_DIFF"))
        mise_env_entries = (
            frozenset() if activated else _mise_env_path_entries(env, home)
        )
        env["PATH"] = _normalize_path_for_mise_doctor(
            env["PATH"], env, root, home, mise_env_entries
        )
    try:
        proc = subprocess.run(
            [mise_cmd, "-C", str(home), "doctor", "--json"],
            capture_output=True,
            text=True,
            env=env,
            stdin=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # fmt: skip
        return [
            f"mise-doctor-clean: failed to run `mise -C ~ doctor --json`: {exc}"
        ], ""
    errors: list[str] = []
    if not proc.stdout.strip():
        return [
            f"mise-doctor-clean: empty JSON output (rc={proc.returncode}): {proc.stderr.strip()}"
        ], ""
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return [f"mise-doctor-clean: invalid JSON: {exc}"], ""
    if not isinstance(data, dict):
        return [
            f"mise-doctor-clean: expected JSON object, got {type(data).__name__}"
        ], ""
    if proc.returncode != 0:
        errors.append(f"mise-doctor-clean: exited {proc.returncode}")
    for err in data.get("errors") or []:
        errors.append(f"mise-doctor-clean error: {err}")
    for warn in data.get("warnings") or []:
        errors.append(f"mise-doctor-clean warning: {warn}")
    return errors, "mise -C ~ doctor --json reported 0 errors and 0 warnings"


def _load_ignored_prefixes(mise_dir: Path) -> tuple[Path, ...]:
    miserc = mise_dir / "miserc.toml"
    if not miserc.is_file():
        return ()
    try:
        data = tomllib.loads(miserc.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):  # fmt: skip
        return ()
    raw = data.get("ignored_config_paths")
    if not isinstance(raw, list):
        return ()
    out: list[Path] = []
    for entry in raw:
        if isinstance(entry, str) and entry.strip():
            out.append(Path(entry).expanduser().resolve(strict=False))
    return tuple(out)


def _is_ignored_path(path: Path, ignored_prefixes: tuple[Path, ...]) -> bool:
    resolved = path.resolve(strict=False)
    return any(
        resolved == prefix or prefix in resolved.parents for prefix in ignored_prefixes
    )


def _collect_host_tools_and_wrappers(
    mise_dir: Path, state_dir: Path
) -> tuple[set[str], set[str]]:
    declared_wrappers: set[str] = set()
    used_tools: set[str] = set()

    def _collect(
        cfg_path: Path, *, collect_wrappers: bool = False, owned_only: bool = False
    ) -> None:
        if not cfg_path.is_file():
            return
        try:
            data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):  # fmt: skip
            return
        if (
            collect_wrappers
            and isinstance(data.get("wrappers"), dict)
            and (not owned_only or _project_wrappers().ownership(cfg_path) == "owned")
        ):
            declared_wrappers.update(str(k) for k in data["wrappers"])
        if isinstance(data.get("tools"), dict):
            used_tools.update(str(k) for k in data["tools"])

    # Pruning conservatively protects declarations even in inactive fragments.
    for cfg_path in sorted(mise_dir.glob("config*.toml")):
        _collect(cfg_path, collect_wrappers=True)
    conf_d = mise_dir / "conf.d"
    if conf_d.is_dir():
        for fragment in sorted(conf_d.rglob("*.toml")):
            _collect(fragment, collect_wrappers=True)

    ignored_prefixes = _load_ignored_prefixes(mise_dir)
    tracked_dir = state_dir / "tracked-configs"
    if tracked_dir.is_dir():
        for link in sorted(tracked_dir.iterdir()):
            try:
                target = link.resolve(strict=True)
            except OSError:
                continue
            if not target.is_file() or _is_ignored_path(target, ignored_prefixes):
                continue
            # A live tracked config of an owned project (a lead's project or worktree still in use) owns its
            # [wrappers]: declared state, not residue. Third-party, ignored and removed configs never count (#140).
            _collect(target, collect_wrappers=True, owned_only=True)
    return declared_wrappers, used_tools


def _project_wrappers() -> Any:
    """The shared stdlib `project_wrappers` module (also used by host:prune)."""
    lib_dir = str(Path(__file__).resolve().parents[2] / "unix/home/.config/mise/lib")
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    import project_wrappers

    return project_wrappers


def _orphan_wrapper_detail(wrapper: Path, mise_dir: Path, state_dir: Path) -> str:
    """Name what created an orphan wrapper (#140): the ignored tracked configs that declare it, or none found."""
    declarers: list[str] = []
    gone = 0
    ignored_prefixes = _load_ignored_prefixes(mise_dir)
    tracked_dir = state_dir / "tracked-configs"
    links = sorted(tracked_dir.iterdir()) if tracked_dir.is_dir() else []
    for link in links:
        try:
            target = link.resolve(strict=True)
        except OSError:
            gone += 1
            continue
        if not target.is_file():
            continue
        try:
            data = tomllib.loads(target.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):  # fmt: skip
            continue
        wrappers = data.get("wrappers")
        if isinstance(wrappers, dict) and wrapper.name in wrappers:
            pw = _project_wrappers()
            if _is_ignored_path(target, ignored_prefixes):
                why = "ignored by miserc ignored_config_paths"
            else:
                state, origin = pw.config_origin(target)
                why = (
                    "ownership-probe-failed: git could not read its origin"
                    if state == pw.UNKNOWN
                    else f"not an owned project: origin {pw.shown_origin(origin)}"
                )
            home = Path.home()
            shown = (
                f"~/{target.relative_to(home)}"
                if target.is_relative_to(home)
                else str(target)
            )
            declarers.append(f"{shown} ({why})")
    try:
        mtime = time.strftime(
            "%Y-%m-%dT%H:%M:%S%z", time.localtime(wrapper.lstat().st_mtime)
        )
    except OSError:
        mtime = "unknown"
    source = (
        f"declared by {', '.join(declarers)}"
        if declarers
        else "no tracked mise config declares it"
        + (f" ({gone} tracked config link(s) point at removed files)" if gone else "")
    )
    return (
        f"created {mtime}; {source}; fix: `mise run host:prune --apply` removes orphan wrappers. "
        "Read third-party repos instead of running mise in them"
    )


def find_orphaned_mise_staging_dirs(
    installs_dir: Path, home: Path
) -> tuple[list[Path], list[str]]:
    """Delegate to shared stdlib `mise_staging_prune.find_orphaned_mise_staging_dirs`."""
    lib_dir = str(
        Path(__file__).resolve().parents[2]
        / "unix"
        / "home"
        / ".config"
        / "mise"
        / "lib"
    )
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    from mise_staging_prune import (
        find_orphaned_mise_staging_dirs as _find_orphaned_mise_staging_dirs,
    )

    return _find_orphaned_mise_staging_dirs(installs_dir, home)


def find_dead_codex_otel(codex_cfg: Path) -> list[str]:
    """Return descriptions of dead `[otel]` stanzas (e.g. `symphony-cpp-local` or `127.0.0.1:4318`) in *codex_cfg*."""
    if not codex_cfg.is_file():
        return []
    try:
        data = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):  # fmt: skip
        return []
    otel_tbl = data.get("otel")
    if not isinstance(otel_tbl, dict):
        return []
    reasons: list[str] = []
    if otel_tbl.get("environment") == "symphony-cpp-local":
        reasons.append("environment=symphony-cpp-local")
    stack: list[dict[object, object]] = [otel_tbl]
    while stack:
        cur = stack.pop()
        ep = cur.get("endpoint")
        if isinstance(ep, str) and (
            ep == "http://127.0.0.1:4318/v1/logs"
            or ep.startswith(("http://127.0.0.1:4318", "http://localhost:4318"))
        ):
            reasons.append(f"endpoint={ep}")
        for val in cur.values():
            if isinstance(val, dict):
                stack.append(val)
    return reasons


def _collect_installed_bin_names(installs_dir: Path) -> set[str]:
    """Collect executable filenames under `installs/` cleanly without walking deep deps."""
    names: set[str] = set()
    if not installs_dir.is_dir():
        return names
    is_darwin = sys.platform == "darwin"

    def _norm(name: str) -> str:
        return name.lower() if is_darwin else name

    def _scan(cur: Path, depth: int) -> None:
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError:
            return
        for entry in entries:
            try:
                is_dir = entry.is_dir(follow_symlinks=True)
                is_file = entry.is_file(follow_symlinks=True)
            except OSError:
                continue
            if is_file:
                if os.access(entry.path, os.X_OK):
                    names.add(_norm(entry.name))
                continue
            if not is_dir or depth >= 4:
                continue
            if cur.name == "node_modules" and entry.name != ".bin":
                continue
            if entry.name in {".git", "__pycache__", ".venv"}:
                continue
            _scan(Path(entry.path), depth + 1)

    _scan(installs_dir, 0)
    return names


# Per-probe limit inside host-hygiene. Measured under the sync's staggered load (two guest doctors at once, pc
# load 19-46): `zsh -ic 'which vb && vb whoami'` took up to 8.9 s, every mise/pitchfork probe up to 1 s. A
# timeout is still a failure, and its message names the limit it hit.
HOST_HYGIENE_PROBE_TIMEOUT_S = 30


def _hygiene_timeout(argv: Sequence[str], exc: subprocess.TimeoutExpired) -> str:
    """A host-hygiene probe that hit its limit: a failure that says it timed out and after how long."""
    return (
        f"probe-timed-out: `{' '.join(argv)}` timed out after {exc.timeout:g}s "
        "(limit HOST_HYGIENE_PROBE_TIMEOUT_S; host load?); the check could not verify this item"
    )


def check_host_hygiene(repo_root: Path) -> tuple[list[str], str]:
    """Verify clean host shims, wrappers, plugins, pitchfork daemons, vb, local bins, opencode.jsonc, config.local.toml, and skills."""
    if _live_host_skipped():
        return [], _skip_reason("skipped live host-hygiene")

    home = Path.home()
    data_dir = Path(
        os.environ.get("MISE_DATA_DIR", str(home / ".local" / "share" / "mise"))
    )
    state_dir = Path(
        os.environ.get("MISE_STATE_DIR", str(home / ".local" / "state" / "mise"))
    )
    host_mise_dir = home / ".config" / "mise"
    errors: list[str] = []

    # 1. Dead/broken shims + active global bin-paths check
    installs_dir = data_dir / "installs"
    shims_dir = data_dir / "shims"
    if shims_dir.is_dir():
        is_darwin = sys.platform == "darwin"
        installed_bins = _collect_installed_bin_names(installs_dir)
        shim_names = [
            entry.name
            for entry in sorted(shims_dir.iterdir())
            if entry.name != ".DS_Store" and (entry.is_file() or entry.is_symlink())
        ]
        suspect_shims = [
            name
            for name in shim_names
            if (name.lower() if is_darwin else name) not in installed_bins
        ]

        def _probe_shim(name: str) -> str | None:
            try:
                proc = subprocess.run(
                    ["mise", "-C", str(home), "which", name],
                    capture_output=True,
                    text=True,
                    stdin=subprocess.DEVNULL,
                    timeout=HOST_HYGIENE_PROBE_TIMEOUT_S,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                return _hygiene_timeout(["mise", "which", name], exc)
            except (OSError, subprocess.SubprocessError) as exc:  # fmt: skip
                return f"broken-shim: {name} ({exc})"
            if proc.returncode != 0:
                detail = (
                    proc.stderr.strip()
                    or proc.stdout.strip()
                    or f"rc={proc.returncode}"
                )
                if "is a mise bin however it is not currently active" in detail:
                    return None
                return f"broken-shim: {name} ({detail})"
            return None

        if suspect_shims:
            with ThreadPoolExecutor(max_workers=8) as pool:
                for msg in pool.map(_probe_shim, suspect_shims):
                    if msg:
                        errors.append(msg)

    try:
        bin_paths_out = subprocess.check_output(
            ["mise", "-C", str(home), "bin-paths"],
            text=True,
            timeout=HOST_HYGIENE_PROBE_TIMEOUT_S,
        )
        for line in bin_paths_out.splitlines():
            p = line.strip()
            if p and "shims" not in Path(p).parts and not Path(p).is_dir():
                errors.append(f"broken-global-bin-path: {p}")
    except subprocess.TimeoutExpired as exc:
        errors.append(_hygiene_timeout(["mise", "bin-paths"], exc))
    except (OSError, subprocess.SubprocessError) as exc:  # fmt: skip
        errors.append(f"mise-bin-paths-failed: {exc}")

    # 1b. Inactive orphaned <tool>-<8-char> mise staging/install dirs
    orphaned_staging_dirs, staging_probe_errs = find_orphaned_mise_staging_dirs(
        installs_dir, home
    )
    errors.extend(staging_probe_errs)
    for staging_dir in orphaned_staging_dirs:
        errors.append(
            f"orphaned-mise-staging-dir: {staging_dir} (run `mise run host:prune --apply`)"
        )

    declared_wrappers, used_tools = _collect_host_tools_and_wrappers(
        host_mise_dir, state_dir
    )

    # 2. Orphaned command-wrappers
    wrappers_dir = data_dir / "command-wrappers" / "bin"
    if wrappers_dir.is_dir():
        for entry in sorted(wrappers_dir.iterdir()):
            if entry.name != ".DS_Store" and entry.name not in declared_wrappers:
                errors.append(
                    f"orphaned-command-wrapper: {entry} "
                    f"({_orphan_wrapper_detail(entry, host_mise_dir, state_dir)})"
                )

    # 3. Stale unconfigured plugins
    configured_plugin_tokens: set[str] = set()
    for tool in used_tools:
        configured_plugin_tokens.add(tool)
        if ":" in tool:
            backend, rest = tool.split(":", 1)
            configured_plugin_tokens.add(rest.replace("/", "-"))
            configured_plugin_tokens.add(f"{backend}-{rest}".replace("/", "-"))
            configured_plugin_tokens.add(rest.split("/")[-1])

    try:
        reg_plugins = [
            line.strip()
            for line in subprocess.check_output(
                ["mise", "-C", str(home), "plugins", "ls"],
                text=True,
                timeout=HOST_HYGIENE_PROBE_TIMEOUT_S,
            ).splitlines()
            if line.strip()
        ]
    except subprocess.TimeoutExpired as exc:
        errors.append(_hygiene_timeout(["mise", "plugins", "ls"], exc))
        reg_plugins = []
    except (OSError, subprocess.SubprocessError):  # fmt: skip
        reg_plugins = []

    def _held_by_versions(name: str) -> str:
        # Mirrors plugin_keeps_installs in host:prune (#1055): a plugin is kept while installs/<name> holds
        # versions, unless .mise.backend.toml names a backend-qualified non-plugin `full`; then --apply cannot clear it.
        tool_dir = data_dir / "installs" / name
        try:
            held = any(
                not e.name.startswith(".") and e.exists() for e in tool_dir.iterdir()
            )
        except FileNotFoundError:
            held = False
        except OSError:
            held = True
        if not held:
            return ""
        try:
            full = tomllib.loads(
                (tool_dir / ".mise.backend.toml").read_text(encoding="utf-8")
            ).get("full")
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            full = None
        if not isinstance(full, str) or ":" not in full:
            return (
                f" (versions remain in installs/{name} with no readable backend in .mise.backend.toml, so host:prune"
                " keeps it: identify the tool's backend with `mise ls` and check nothing uses it before uninstalling)"
            )
        if not full.startswith(("vfox:", "vfox-backend:", "asdf:")):
            return ""
        return (
            f" (versions remain in installs/{name}, so host:prune keeps it: check nothing uses them, then"
            f" `mise uninstall --all --yes {full}`)"
        )

    for plugin in reg_plugins:
        if plugin not in configured_plugin_tokens:
            errors.append(f"stale-mise-plugin: {plugin}{_held_by_versions(plugin)}")

    plugins_dir = data_dir / "plugins"
    if plugins_dir.is_dir():
        for pdir in sorted(plugins_dir.iterdir()):
            if pdir.name != ".DS_Store" and pdir.name not in configured_plugin_tokens:
                errors.append(
                    f"orphaned-plugin-dir: {pdir}{_held_by_versions(pdir.name)}"
                )

    # 4. Retired stopped pitchfork daemons
    if shutil.which("pitchfork"):
        try:
            pf_raw = subprocess.check_output(
                ["pitchfork", "list", "--json"],
                text=True,
                timeout=HOST_HYGIENE_PROBE_TIMEOUT_S,
            )
            pf_list = json.loads(pf_raw)
        except subprocess.TimeoutExpired as exc:
            errors.append(_hygiene_timeout(["pitchfork", "list", "--json"], exc))
            pf_list = []
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
            errors.append(
                f"pitchfork-list: failed to query `pitchfork list --json`: {exc}"
            )
            pf_list = []
        if isinstance(pf_list, list):
            for row in pf_list:
                if not isinstance(row, dict):
                    continue
                daemon_id = str(row.get("id") or "")
                ns = str(row.get("namespace") or "")
                status = str(row.get("status") or "")
                is_retired = daemon_id in {
                    "dotfiles-v2/vercel-board",
                    "global/vercel-board",
                    "legacy/pitchfork",
                } or ns.startswith("test.results.")
                if status == "stopped" and is_retired:
                    errors.append(f"retired-pitchfork-daemon: {daemon_id} (stopped)")

    # 5. Interactive zsh `which vb && vb whoami` (only where board env is configured)
    if shutil.which("zsh") and (home / ".config" / "board" / "env.sh").is_file():
        try:
            vb_proc = subprocess.run(
                ["zsh", "-ic", "which vb && vb whoami"],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=HOST_HYGIENE_PROBE_TIMEOUT_S,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            errors.append(
                _hygiene_timeout(["zsh", "-ic", "which vb && vb whoami"], exc)
            )
        except (OSError, subprocess.SubprocessError) as exc:  # fmt: skip
            errors.append(
                f"vb-zsh-check: `zsh -ic 'which vb && vb whoami'` failed: {exc}"
            )
        else:
            if vb_proc.returncode != 0:
                errors.append(
                    f"vb-zsh-check: `zsh -ic 'which vb && vb whoami'` failed (rc={vb_proc.returncode}): "
                    f"{vb_proc.stderr.strip() or vb_proc.stdout.strip()}"
                )

    # 6. Stale ~/.local/bin/{uv,uvx,hermes,hermes-acp,hermes-agent}
    local_bin = home / ".local" / "bin"
    for tool_bin in ("uv", "uvx"):
        cand = local_bin / tool_bin
        if cand.exists() or cand.is_symlink():
            try:
                managed_bin = subprocess.check_output(
                    ["mise", "-C", str(home), "which", tool_bin],
                    text=True,
                    timeout=HOST_HYGIENE_PROBE_TIMEOUT_S,
                ).strip()
            except subprocess.TimeoutExpired as exc:
                errors.append(_hygiene_timeout(["mise", "which", tool_bin], exc))
                continue
            except (OSError, subprocess.SubprocessError):  # fmt: skip
                managed_bin = ""
            if not managed_bin or Path(managed_bin).resolve(
                strict=False
            ) != cand.resolve(strict=False):
                errors.append(
                    f"stale-local-bin: {cand} conflicts with managed mise `{tool_bin}` ({managed_bin})"
                )

    for hbin in ("hermes", "hermes-acp", "hermes-agent"):
        hcand = local_bin / hbin
        if not (hcand.exists() or hcand.is_symlink()):
            continue
        is_legacy = False
        if hcand.is_symlink():
            raw_link = os.readlink(hcand)
            resolved_link = str(hcand.resolve(strict=False))
            is_legacy = (
                "/.hermes/hermes-agent/" in raw_link
                or "/.hermes/hermes-agent/" in resolved_link
            )
        elif hcand.is_file() and hcand.stat().st_size <= 4096:
            is_legacy = "/.hermes/hermes-agent/" in hcand.read_text(
                encoding="utf-8", errors="ignore"
            )
        if is_legacy or hbin == "hermes":
            managed_hermes = (
                home / ".local" / "share" / "hermes-cli.noindex" / "bin" / "hermes"
            )
            if is_legacy or (
                hbin == "hermes"
                and managed_hermes.is_file()
                and hcand.resolve(strict=False) != managed_hermes.resolve(strict=False)
            ):
                errors.append(f"stale-local-bin: {hcand} shadows managed hermes")

    # 6b. Dangling symlinks or zero-byte completion files in ~/.cache/zsh/completions
    zsh_completions = home / ".cache" / "zsh" / "completions"
    if zsh_completions.is_dir():
        for entry in sorted(zsh_completions.iterdir()):
            if entry.is_symlink() and not entry.exists():
                errors.append(
                    f"stale-zsh-completion: dead symlink {entry} (run `mise run host:prune --apply`)"
                )
            elif entry.is_file() and not entry.is_symlink():
                try:
                    if entry.stat().st_size == 0:
                        errors.append(
                            f"stale-zsh-completion: zero-byte file {entry} (run `mise run host:prune --apply`)"
                        )
                except OSError:
                    pass

    # 7. Unmanaged ~/.config/opencode/opencode.jsonc
    oc_jsonc = home / ".config" / "opencode" / "opencode.jsonc"
    if oc_jsonc.exists() or oc_jsonc.is_symlink():
        errors.append(f"unmanaged-opencode-jsonc: {oc_jsonc}")

    # 7b. Dead [otel] stanza in ~/.codex/config.toml (Tier 0 B1)
    codex_cfg = home / ".codex" / "config.toml"
    dead_otel_reasons = find_dead_codex_otel(codex_cfg)
    if dead_otel_reasons:
        errors.append(
            f"dead-codex-otel: {codex_cfg} has dead [otel] stanza ({', '.join(dead_otel_reasons)}; run `mise run host:prune-codex-otel --apply`)"
        )

    # 8. Untracked config.local.toml
    checked_local_paths: set[Path] = set()
    for base_mise in (
        _main_checkout_root(repo_root) / "unix" / "home" / ".config" / "mise",
        host_mise_dir.resolve(strict=False),
    ):
        cand_local = base_mise / "config.local.toml"
        if cand_local in checked_local_paths:
            continue
        checked_local_paths.add(cand_local)
        if cand_local.exists() or cand_local.is_symlink():
            errors.append(f"untracked-config-local: {cand_local}")

    # 9. ~/.agents/skills/.mise-skills.json + exact parity for `mise -C ~ skills ls`
    skills_dir = home / ".agents" / "skills"
    manifest_path = skills_dir / ".mise-skills.json"
    recorded_links: dict[str, Any] = {}
    if not manifest_path.is_file():
        errors.append(f"skills-manifest-missing: {manifest_path}")
    else:
        try:
            mdata = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(mdata, dict) and isinstance(mdata.get("links"), dict):
                recorded_links = mdata["links"]
            else:
                errors.append(f"skills-manifest-invalid: {manifest_path}")
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"skills-manifest-invalid: {manifest_path}: {exc}")

    try:
        skills_raw = subprocess.check_output(
            ["mise", "-C", str(home), "skills", "ls", "--json"],
            text=True,
            timeout=HOST_HYGIENE_PROBE_TIMEOUT_S,
        )
        skills_list = json.loads(skills_raw)
    except subprocess.TimeoutExpired as exc:
        errors.append(_hygiene_timeout(["mise", "skills", "ls", "--json"], exc))
        skills_list = []
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        errors.append(f"skills-ls-failed: {exc}")
        skills_list = []

    if isinstance(skills_list, list):
        for row in skills_list:
            if not isinstance(row, dict):
                continue
            sname = str(row.get("name") or "")
            spath = str(row.get("path") or "")
            if not sname or not spath:
                continue
            link = skills_dir / sname
            if not link.is_symlink() or not link.exists():
                errors.append(f"skills-parity: missing or broken link {link}")
                continue
            if link.resolve(strict=False) != Path(spath).resolve(strict=False):
                errors.append(
                    f"skills-parity: {link} -> {link.resolve(strict=False)} (expected {spath})"
                )
            if manifest_path.is_file() and sname not in recorded_links:
                errors.append(f"skills-parity: {sname} not tracked in {manifest_path}")

    # 10. Ignored tracked-configs symlinks still lingering under state/tracked-configs
    ignored_prefixes = _load_ignored_prefixes(host_mise_dir)
    tracked_dir = state_dir / "tracked-configs"
    if tracked_dir.is_dir() and ignored_prefixes:
        for link in sorted(tracked_dir.iterdir()):
            try:
                target = link.resolve(strict=True)
            except OSError:
                continue
            if _is_ignored_path(target, ignored_prefixes):
                errors.append(f"ignored-tracked-config: {link.name} -> {target}")

    return (
        errors,
        "host hygiene, shims, wrappers, plugins, daemons, vb, local bins, zsh completions, and skills parity verified",
    )


def check_jouet_rules(repo_root: Path) -> list[str]:
    """Run `jouet rule test` on committed repo rules and `--all`."""
    errors: list[str] = []
    rules_dir = repo_root / "unix" / "home" / ".config" / "jouet" / "rules"
    if rules_dir.is_dir():
        for rule_file in sorted(
            p
            for p in rules_dir.rglob("*")
            if p.suffix in {".toml", ".luau"} and p.is_file()
        ):
            try:
                proc = subprocess.run(
                    ["jouet", "rule", "test", str(rule_file)],
                    capture_output=True,
                    text=True,
                    stdin=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:  # fmt: skip
                errors.append(
                    f"jouet-rules: {rule_file.relative_to(repo_root)} failed: {exc}"
                )
                continue
            if proc.returncode != 0:
                errors.append(
                    f"jouet-rules: {rule_file.relative_to(repo_root)} failed: "
                    f"{proc.stderr.strip() or proc.stdout.strip()}"
                )
    try:
        all_proc = subprocess.run(
            ["jouet", "rule", "test", "--all"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # fmt: skip
        errors.append(f"jouet-rules: `jouet rule test --all` failed: {exc}")
    else:
        if all_proc.returncode != 0:
            errors.append(
                f"jouet-rules: `jouet rule test --all` failed: "
                f"{all_proc.stderr.strip() or all_proc.stdout.strip()}"
            )
    return errors


def check_mise_prune_health(repo_root: Path) -> tuple[list[str], list[str], str]:
    """Live-host only: stale uv receipts that block `mise prune`, and the prunable backlog."""
    canary, recorded = _canary_facts(repo_root, "mise-prune-health.json")
    if canary:
        # The canary tree carries recorded facts, so the verdict logic sees a known-bad input
        # without touching the live install tree (verification-altitude).
        if not isinstance(recorded, dict):
            return ["mise-prune-health: canary recording missing or malformed"], [], ""
        stale = [
            (Path(str(row.get("receipt", ""))), str(row.get("target", "")))
            for row in recorded.get("stale", [])
            if isinstance(row, dict)
        ]
        prunable = recorded.get("prunable") or [1, "", "mise ERROR canary"]
        if not (isinstance(prunable, list) and len(prunable) == 3):
            return ["mise-prune-health: canary prunable probe malformed"], [], ""
        return mise_prune_health(
            stale=stale, prunable=(int(prunable[0]), str(prunable[1]), str(prunable[2]))
        )
    if _live_host_skipped():
        return (
            [],
            [],
            f"mise-prune-health skipped ({_skip_reason('live mise install probe')})",
        )
    stale = stale_python_receipts(mise_installs_dir())
    mise_cmd = shutil.which("mise") or "mise"
    try:
        proc = subprocess.run(
            [mise_cmd, "-C", str(Path.home()), "ls", "--prunable", "--json"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=120,
            check=False,
        )
        prunable = (proc.returncode, proc.stdout, proc.stderr)
    except (OSError, subprocess.SubprocessError) as exc:  # fmt: skip
        prunable = (1, "", f"mise ERROR could not run: {exc}")
    return mise_prune_health(stale=stale, prunable=prunable)


MISE_PRUNE_WARN_COUNT = 20
MISE_PRUNE_WARN_BYTES = 5 * 1024**3


def mise_installs_dir() -> Path:
    """The live mise tool installs root, in mise's own precedence: $MISE_DATA_DIR,
    $XDG_DATA_HOME/mise, then ~/.local/share/mise."""
    data = os.environ.get("MISE_DATA_DIR", "").strip()
    if data:
        return Path(data).expanduser() / "installs"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "mise" / "installs"
    return Path.home() / ".local" / "share" / "mise" / "installs"


def stale_python_receipts(installs_dir: Path) -> list[tuple[Path, str]]:
    """uv receipts whose Python is missing or lives outside installs/python/<version>.

    mise calls such an installation unknown and refuses to prune at all
    ("cannot safely prune"), so one receipt blocks every prune. Alias dirs
    (symlinks such as `latest`) are skipped: their target is scanned.
    """
    valid_root = installs_dir / "python"
    stale: list[tuple[Path, str]] = []
    for receipt in sorted(installs_dir.glob("*/*/.mise-uv/python.json")):
        version_dir = receipt.parent.parent
        if version_dir.is_symlink() and "~uv~" not in version_dir.name:
            # A convenience alias (`latest`, `0`); its target is scanned on its own.
            continue
        try:
            data = json.loads(receipt.read_text(encoding="utf-8"))
            if not isinstance(data, list) or not data:
                raise ValueError("python.json is not a nonempty list")
            target = data[0]
            if not isinstance(target, str):
                raise TypeError("python.json[0] is not a path string")
        except (OSError, ValueError, IndexError, TypeError):
            stale.append((receipt, "<unreadable>"))
            continue
        path = Path(target)
        if not path.is_file() or valid_root not in path.parents:
            stale.append((receipt, target))
    return stale


def receipt_repair(receipt: Path) -> tuple[str, str] | None:
    """(tool, version) to reinstall for one stale receipt, or None for a receipt under mise's own Python.

    installs/python* is mise's own interpreter: reinstalling it is not the documented repair, so
    such a receipt is reported by path instead of being folded into a repair group.
    """
    tool = receipt.parents[2].name
    if tool == "python" or tool.startswith("python-"):
        return None
    return (tool.replace("-", ":", 1), receipt.parents[1].name.split("~uv~")[0])


def receipt_repairs(stale: Sequence[tuple[Path, str]]) -> list[tuple[str, str]]:
    """Unique (tool, version) pairs behind stale receipts, from installs/<tool>/<version>/.mise-uv/."""
    return sorted(
        {pair for receipt, _target in stale if (pair := receipt_repair(receipt))}
    )


def mise_prune_error(stderr: str) -> str | None:
    """The first real `mise ERROR` line, never the closing Version or --verbose hints."""
    for line in stderr.splitlines():
        text = line.strip()
        if not text.startswith("mise ERROR"):
            continue
        if "Version:" in text or "Run with --verbose" in text or "MISE_VERBOSE" in text:
            continue
        return text
    return None


def _dir_bytes(path: Path) -> int:
    """Cheap apparent size of one install dir (an upper bound: file sizes, no symlink targets)."""
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def summarize_prunable(
    rows: Sequence[object], size_of: Callable[[Path], int] = _dir_bytes
) -> tuple[int, int]:
    """(count, bytes) over `mise ls --prunable --json` rows, sized by install_path."""
    count = 0
    total = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        count += 1
        raw = row.get("install_path")
        if not isinstance(raw, str) or not raw:
            continue
        try:
            total += size_of(Path(raw))
        except OSError:
            continue
    return count, total


def mise_prune_health(
    *,
    stale: Sequence[tuple[Path, str]],
    prunable: tuple[int, str, str],
    size_of: Callable[[Path], int] = _dir_bytes,
) -> tuple[list[str], list[str], str]:
    """Errors (fail), warnings (advisory), and the OK message for the mise-prune-health check."""
    errors: list[str] = []
    warnings: list[str] = []
    repairs = receipt_repairs(stale)
    # A receipt the repair grouping cannot name (e.g. one under installs/python) still blocks
    # every prune, so it is reported by path even when other receipts have a repair.
    unrepairable = sorted(
        str(receipt) for receipt, _target in stale if receipt_repair(receipt) is None
    )
    if repairs:
        errors.append(
            f"mise-prune-health: {len(stale)} stale uv receipt(s) point at unknown Python installs and block `mise prune`:"
        )
        for tool, version in repairs:
            errors.append(
                f"mise-prune-health:   {tool}@{version}: mise uninstall --all --yes {tool}@{version} "
                f"&& mise install {tool}@{version}"
            )
    if unrepairable:
        named = ", ".join(unrepairable[:3])
        more = " ..." if len(unrepairable) > 3 else ""
        errors.append(
            f"mise-prune-health: {len(unrepairable)} stale uv receipt(s) point at unknown Python installs and block "
            f"`mise prune`: {named}{more}; repair the owning tool with `mise uninstall --all --yes <tool>@<version>` "
            "then `mise install <tool>@<version>`"
        )
    rc, out, err = prunable
    if rc != 0:
        detail = mise_prune_error(err) or f"`mise ls --prunable --json` exited {rc}"
        if not repairs:
            errors.append(f"mise-prune-health: {detail}")
        return errors, warnings, ""
    try:
        tools = json.loads(out)
    except ValueError as exc:
        errors.append(
            f"mise-prune-health: invalid `mise ls --prunable --json` output: {exc}"
        )
        return errors, warnings, ""
    if not isinstance(tools, dict) or not all(
        isinstance(rows, list) for rows in tools.values()
    ):
        errors.append(
            "mise-prune-health: invalid `mise ls --prunable --json` output: expected a mapping of tool to rows"
        )
        return errors, warnings, ""
    rows = [row for tool_rows in tools.values() for row in tool_rows]
    count, total = summarize_prunable(rows, size_of)
    if count >= MISE_PRUNE_WARN_COUNT or total >= MISE_PRUNE_WARN_BYTES:
        warnings.append(
            f"mise-prune-health: {count} prunable version(s), ~{total / 1024**3:.1f} GiB reclaimable "
            "(upper bound); run `mise run host:prune --apply`"
        )
    return (
        errors,
        warnings,
        f"{count} prunable version(s), ~{total / 1024**3:.1f} GiB reclaimable (upper bound)",
    )


def check_usage_lint(repo_root: Path) -> list[str]:
    """Run `usage lint -W -q` on every `#USAGE`-bearing task script."""
    errors: list[str] = []
    task_roots = (
        repo_root / "tasks",
        repo_root / "unix" / "home" / ".config" / "mise" / "tasks",
    )
    checked = 0
    for root in task_roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if not re.search(r"^#USAGE ", text, re.MULTILINE):
                continue
            checked += 1
            try:
                proc = subprocess.run(
                    ["usage", "lint", "-W", "-q", str(path)],
                    capture_output=True,
                    text=True,
                    stdin=subprocess.DEVNULL,
                    timeout=60,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:  # fmt: skip
                errors.append(f"usage-lint: {path.relative_to(repo_root)}: {exc}")
                continue
            if proc.returncode != 0 or proc.stderr.strip() or proc.stdout.strip():
                detail = (
                    proc.stderr.strip()
                    or proc.stdout.strip()
                    or f"rc={proc.returncode}"
                )
                errors.append(f"usage-lint: {path.relative_to(repo_root)}: {detail}")
    if checked == 0:
        errors.append("usage-lint: found zero #USAGE task files")
    return errors


def check_pitchfork_config(repo_root: Path) -> list[str]:
    """Validate committed pitchfork config cleanly via `pitchfork daemons --json`."""
    errors: list[str] = []
    configs: list[Path] = []
    for cand in (
        repo_root / "pitchfork.toml",
        repo_root / "unix" / "home" / ".config" / "pitchfork" / "config.toml",
    ):
        if cand.is_file():
            configs.append(cand)
    if not configs:
        return ["pitchfork-config: no pitchfork config file found"]

    for cfg in configs:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            (tmp_dir / "pitchfork.toml").write_text(
                cfg.read_text(encoding="utf-8"), encoding="utf-8"
            )
            env = dict(os.environ)
            env["HOME"] = str(tmp_dir)
            env["XDG_CONFIG_HOME"] = str(tmp_dir / ".config")
            try:
                proc = subprocess.run(
                    ["pitchfork", "daemons", "--json"],
                    cwd=tmp_dir,
                    env=env,
                    capture_output=True,
                    text=True,
                    stdin=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:  # fmt: skip
                errors.append(
                    f"pitchfork-config: {cfg.relative_to(repo_root)} failed: {exc}"
                )
                continue
            if proc.returncode != 0:
                errors.append(
                    f"pitchfork-config: {cfg.relative_to(repo_root)} failed: "
                    f"{proc.stderr.strip() or proc.stdout.strip()}"
                )
                continue
            try:
                parsed = json.loads(proc.stdout)
                if not isinstance(parsed, list) or not parsed:
                    errors.append(
                        f"pitchfork-config: {cfg.relative_to(repo_root)} parsed zero daemons"
                    )
            except json.JSONDecodeError as exc:
                errors.append(
                    f"pitchfork-config: {cfg.relative_to(repo_root)} invalid JSON: {exc}"
                )
    return errors


def check_dockerignore_secret_guard(repo_root: Path) -> list[str]:
    """Verify `.dockerignore` excludes local secrets and Python/macOS build artifacts after `!unix/home/.config/mise/**`."""
    errors: list[str] = []
    dockerignore = repo_root / ".dockerignore"
    if not dockerignore.is_file():
        return [".dockerignore is missing"]
    lines = [
        line.strip()
        for line in dockerignore.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    include_idx = -1
    for idx, line in enumerate(lines):
        if line == "!unix/home/.config/mise/**":
            include_idx = idx
    required_after = (
        "**/*.local.*",
        "**/__pycache__",
        "**/__pycache__/**",
        "**/*.pyc",
        "**/.DS_Store",
    )
    for pat in required_after:
        if pat not in lines:
            errors.append(
                f"dockerignore-secret-guard: missing `{pat}` in .dockerignore"
            )
        elif include_idx >= 0 and lines.index(pat) < include_idx:
            errors.append(
                f"dockerignore-secret-guard: `{pat}` must appear after `!unix/home/.config/mise/**` in .dockerignore"
            )
    dockerfile = repo_root / "docker" / "ubuntu" / "Dockerfile"
    if dockerfile.is_file():
        for lineno, line in enumerate(
            dockerfile.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if ".local." in line:
                errors.append(
                    f"dockerignore-secret-guard: {dockerfile.relative_to(repo_root)}:{lineno} references `.local.`"
                )
    return errors


def check_mac_build_disk_guard(repo_root: Path) -> list[str]:
    """Verify every Mac Docker Desktop image build runs under tasks/py/mac_build_guard.py."""
    errors: list[str] = []
    guard = repo_root / "tasks" / "py" / "mac_build_guard.py"
    if not guard.is_file():
        errors.append("mac-build-disk-guard: tasks/py/mac_build_guard.py is missing")

    up_path = repo_root / "tasks" / "container" / "up"
    if not up_path.is_file():
        errors.append("mac-build-disk-guard: tasks/container/up is missing")
    else:
        desktop_builds = [
            (lineno, line)
            for lineno, line in enumerate(
                up_path.read_text(encoding="utf-8").splitlines(), start=1
            )
            if "--builder desktop-linux" in line and not line.lstrip().startswith("#")
        ]
        if not desktop_builds:
            errors.append(
                "mac-build-disk-guard: no Mac desktop-linux buildx build found in tasks/container/up"
            )
        for lineno, line in desktop_builds:
            if "mac_build_guard.py" not in line:
                errors.append(
                    f"mac-build-disk-guard: unguarded Mac build in tasks/container/up:{lineno}"
                )

    cert_path = repo_root / "tasks" / "cpp" / "cert"
    if not cert_path.is_file():
        errors.append("mac-build-disk-guard: tasks/cpp/cert is missing")
    else:
        run_line = 'env -u BUILDX_BUILDER DOCKER_BUILDKIT=1 "${bcmd[@]}" "${root}"'
        cond_line = ""
        guard_cond = ""
        guard_lineno = -1
        run_lineno = -1
        for lineno, line in enumerate(
            cert_path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            stripped = line.lstrip()
            if stripped.startswith("#"):
                continue
            if stripped.startswith("if "):
                cond_line = stripped
            elif stripped == "fi" or stripped.startswith("fi "):
                cond_line = ""
            if (
                guard_lineno < 0
                and "bcmd=(" in stripped
                and "mac_build_guard.py" in stripped
            ):
                guard_lineno = lineno
                guard_cond = cond_line
            if run_lineno < 0 and run_line in stripped:
                run_lineno = lineno
        if guard_lineno < 0 or run_lineno < 0:
            errors.append(
                "mac-build-disk-guard: tasks/cpp/cert must wrap Mac bcmd with mac_build_guard.py"
            )
        elif guard_lineno > run_lineno:
            errors.append(
                "mac-build-disk-guard: tasks/cpp/cert wraps bcmd after executing buildx build"
            )
        elif not (
            "== mac" in guard_cond
            and "== local" in guard_cond
            and "Darwin" in guard_cond
            and "DOCKER_HOST" in guard_cond
        ):
            errors.append(
                "mac-build-disk-guard: tasks/cpp/cert guard condition must cover both label==mac and Darwin non-ssh label==local"
            )
    return errors


_HUB_WRITER_RE = re.compile(
    r"\b(?:ln|cp|install|mv|tee|rsync|dd|chmod|rm|truncate)\b"
    r"|\bsed\s+-\w*i|\b(?:curl|wget)\b.*\s(?:-[oO]|--output(?:-document)?)\b|\bof="
    r"|>>?\s*[\"']?(?:\S*\.local/bin/|\$)"
)


def check_hub_managed_paths(repo_root: Path) -> list[str]:
    """A hub installer under tasks/hub/ must not write a ~/.local/bin path that [dotfiles] manages."""
    managed: set[str] = set()
    errors: list[str] = []
    for cfg in sorted((repo_root / "unix/home/.config/mise").glob("config*.toml")):
        try:
            data = tomllib.loads(cfg.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
            errors.append(
                f"hub-managed-paths: cannot parse {cfg.relative_to(repo_root)}"
            )
            continue
        for target in data.get("dotfiles", {}):
            if isinstance(target, str) and target.startswith("~/.local/bin/"):
                managed.add(target.rsplit("/", 1)[1])
    if not managed:
        errors.append(
            "hub-managed-paths: no ~/.local/bin entries under [dotfiles] in unix/home/.config/mise/config*.toml"
        )
    hub_dir = repo_root / "tasks/hub"
    if not hub_dir.is_dir():
        errors.append("hub-managed-paths: tasks/hub is missing")
        return errors
    for script in sorted(p for p in hub_dir.rglob("*") if p.is_file()):
        try:
            lines = script.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            errors.append(
                f"hub-managed-paths: cannot read {script.relative_to(repo_root)}"
            )
            continue
        # Variables the script points at a managed path (av_bin="${HOME}/.local/bin/agentsview").
        aliases: dict[str, str] = {}
        for line in lines:
            m = re.match(
                r"\s*(?:(?:local|readonly|declare|export)\s+)?(\w+)=[\"']?[^\"'\s]*\.local/bin/([\w.-]+)[\"']?\s*$",
                line,
            )
            if m and m.group(2) in managed:
                aliases[m.group(1)] = m.group(2)
        for lineno, line in enumerate(lines, 1):
            if line.lstrip().startswith("#") or not _HUB_WRITER_RE.search(line):
                continue
            hits = {
                name
                for name in managed
                if re.search(rf"\.local/bin/{re.escape(name)}(?![\w.-])", line)
            }
            hits |= {
                name
                for var, name in aliases.items()
                if re.search(rf"\$\{{?{var}\b", line)
            }
            for name in sorted(hits):
                errors.append(
                    f"hub-managed-paths: {script.relative_to(repo_root)}:{lineno} writes ~/.local/bin/{name}, "
                    "a [dotfiles]-managed path (mise dot apply is its only writer)"
                )
    return errors


_IMAGE_BUILD_STEP = "- name: Build docker/ubuntu/Dockerfile"
_IMAGE_CACHE_REPO = "ghcr.io/ray-manaloto/dotfiles-v2-buildcache"
_IMAGE_EXPORT_IF = (
    "((github.event_name == 'push' && github.ref == 'refs/heads/main') || "
    "(github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main' "
    "&& inputs.cache_export))"
)
_IMAGE_SCAN_IF = (
    "github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main' "
    "&& inputs.cache_export && needs.image-build-export.result == 'success'"
)


def _workflow_job(text: str, job_id: str) -> str | None:
    """Text of one top-level job (two-space key) in a workflow, or None."""
    match = re.search(rf"^  {re.escape(job_id)}:\n", text, re.MULTILINE)
    if match is None:
        return None
    end = re.search(r"^  [A-Za-z0-9_-]+:\n", text[match.end() :], re.MULTILINE)
    return text[match.end() : match.end() + end.start() if end else len(text)]


APT_MIRROR_PACKAGE = "ghcr.io/ray-manaloto/dotfiles-v2-apt-mirror"
_APT_MIRROR_ARG_RE = re.compile(r"^ARG APT_MIRROR_IMAGE=(\S*)$", re.MULTILINE)
_APT_MIRROR_MOUNT = "--mount=type=bind,from=apt-mirror,target=/mirror"
# Any package-manager fetch or install, with any options in between (`-o Key=val` included), and the
# mise bootstrap phase that installs apt packages. Matched after --mount flags are removed, so cache
# ids and /etc/apt paths never count.
# Word separators include exec-form JSON (`["apt-get", "install", ...]`).
_APT_SEP = r"""[\s"',\[\]]+"""
_APT_WORK_RE = re.compile(
    rf"\b(?:apt-get|apt|aptitude){_APT_SEP}(?:[^\s;&|\"',\[\]]+{_APT_SEP})*?"
    r"(?:update|install|upgrade|dist-upgrade|full-upgrade|build-dep|download|source)\b"
    rf"|\bdpkg{_APT_SEP}(?:[^\s;&|\"',\[\]]+{_APT_SEP})*?(?:-i|--install|--unpack)\b"
    r"|\bbootstrap\s+--only\s+[\w,]*packages"
)
_RUN_RE = re.compile(r"^\s*(?:ONBUILD\s+)?RUN\b", re.IGNORECASE)
_MOUNT_FLAG_RE = re.compile(r"--mount=\S+")
_VISIBILITY_RUN = 'tasks/py/ghcr_visibility.py visibility --package "${MIRROR_PACKAGE}" --expect private'
# Reviewed copies (`_normalized_digest`, comments and blank lines ignored) of the whole apt-mirror
# workflow and of ci.yml's apt-mirror resolve and image build steps. Changing either needs a review
# of the privacy and fork-only-fallback guarantees, then a new digest here (the error prints it).
_APT_MIRROR_WORKFLOW_SHA256 = (
    "ef0ab8642e0d7da9aedd1ed6803e0270ff649f028230ccf60164d8c3f0f52dd7"
)
_CI_APT_MIRROR_STEPS_SHA256 = (
    "a4beef33201145d58f79795434f3d749cbb762d162003e27e1dc4ea9d98a2b83"
)


_HEREDOC_RE = re.compile(r"""(?<!<)<<(?!<)-?(['"]?)([A-Za-z_]\w*)\1""")


def _heredoc_end(lines: list[str], i: int, line: str) -> int:
    """Index just past the heredoc bodies that *line* opens, with lines[i] the first body line.

    `<<<word` (a here-string) is not a heredoc. When a terminator is missing (a `$((1<<n))` shift,
    say), *line* is treated as opening none, so the rest of the file is never swallowed.
    """
    j = i
    for m in _HEREDOC_RE.finditer(line):
        while j < len(lines) and lines[j].strip() != m.group(2):
            j += 1
        if j >= len(lines):
            return i
        j += 1  # the delimiter
    return j


def _dockerfile_stages(text: str) -> list[tuple[str, str]]:
    """`(stage name, body)` per FROM of a Dockerfile, with backslash continuations joined.

    Comment-only lines are dropped first, as Docker drops them even inside a continuation.
    """
    uncommented = "\n".join(
        ln for ln in text.splitlines() if not ln.lstrip().startswith("#")
    )
    joined = re.sub(r"\\\n\s*", " ", uncommented)
    # Split at FROM lines outside heredoc bodies: a `FROM ...` line inside `RUN <<EOF` is data.
    chunks: list[list[str]] = []
    lines = joined.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if re.match(r"FROM\s", line, re.IGNORECASE):
            chunks.append([line])
            continue
        if chunks:
            chunks[-1].append(line)
        end = _heredoc_end(lines, i, line)
        if chunks:
            chunks[-1].extend(lines[i:end])
        i = end
    stages: list[tuple[str, str]] = []
    for chunk in chunks:
        m = re.search(r"\sAS\s+(\S+)\s*$", chunk[0], re.IGNORECASE)
        stages.append((m.group(1) if m else "", "\n".join(chunk)))
    return stages


def _run_instructions(body: str) -> list[str]:
    """Each RUN instruction of a stage body, heredoc bodies (`RUN <<EOF ... EOF`) included."""
    runs: list[str] = []
    lines = body.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not _RUN_RE.match(line):
            continue
        end = _heredoc_end(lines, i, line)
        runs.append("\n".join([line, *lines[i:end]]))
        i = end
    return runs


# Renovate-managed values are masked before hashing, so a routine bump does not trip
# apt-mirror-pin's review gate: a mise CalVer (`version: YYYY.N.N` in a jdx/mise-action step)
# and an action's commit SHA with its version comment (D154). Every other byte stays pinned.
# Renovate cannot recompute this digest (it is no datasource value, and the Mend-hosted app
# runs no postUpgradeTasks).
# Match the reviewed step layout only. Nested run text and unrelated inputs stay pinned.
_ACTION_PIN = re.compile(
    r"^(        uses: [A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@)[0-9a-f]{40}(?: # v[0-9]+(?:\.[0-9]+)*)?$"
)


def _normalized_digest(text: str) -> str:
    """sha256 of *text* without comment/blank lines, trailing space and Renovate pins."""
    lines = []
    for ln in text.splitlines():
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        ln = ln.rstrip()
        # Literal mask tokens in the source must never impersonate a valid pin.
        if "<sha>" in ln or "<mise-calver>" in ln:
            ln = "\\" + ln
        if lines[-2:] == ["        uses: jdx/mise-action@<sha>", "        with:"]:
            ln = re.sub(
                r"^(          version: )[0-9]{4}\.[0-9]+\.[0-9]+$",
                r"\1<mise-calver>",
                ln,
            )
        ln = _ACTION_PIN.sub(r"\1<sha>", ln)
        lines.append(ln)
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def _workflow_job_steps(text: str, job: str) -> list[dict[str, str]]:
    """The steps of one job of a GitHub workflow, comment lines dropped (stdlib-only parse).

    Each step is `{"name", "if", "continue-on-error", "body"}`; `body` is the step's full text.
    """
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    start = next(
        (
            i
            for i, ln in enumerate(lines)
            if re.fullmatch(rf"  {re.escape(job)}:\s*", ln)
        ),
        None,
    )
    if start is None:
        return []
    end = next(
        (
            i
            for i in range(start + 1, len(lines))
            if re.match(r"  \S", lines[i]) or re.match(r"\S", lines[i])
        ),
        len(lines),
    )
    steps: list[dict[str, str]] = []
    current: list[str] | None = None
    for ln in lines[start + 1 : end]:
        if re.match(r"      - ", ln):
            if current is not None:
                steps.append(_step_fields(current))
            current = [ln]
        elif current is not None and (ln.startswith("        ") or not ln.strip()):
            current.append(ln)
        elif current is not None:
            steps.append(_step_fields(current))
            current = None
    if current is not None:
        steps.append(_step_fields(current))
    return steps


def _step_fields(step: list[str]) -> dict[str, str]:
    fields = {"body": "\n".join(step)}
    for ln in step:
        m = re.match(r"\s*-?\s*(name|if|continue-on-error):\s*(.*)$", ln)
        if m and m.group(1) not in fields:
            fields[m.group(1)] = m.group(2).strip()
    return fields


def _mise_sync_targets(config: dict[str, Any]) -> set[str]:
    """Target paths `mise dotfiles apply` syncs: `[dotfiles]` keys plus `[dotfile_groups.*.entries]` keys."""
    targets: set[str] = set()
    dotfiles = config.get("dotfiles")
    if isinstance(dotfiles, dict):
        targets.update(dotfiles)
    groups = config.get("dotfile_groups")
    if isinstance(groups, dict):
        for group in groups.values():
            if isinstance(group, dict):
                entries = group.get("entries")
                if isinstance(entries, dict):
                    targets.update(entries)
    return targets


class _StrictFrontmatterError(ValueError):
    """A frontmatter construct the strict fallback parser does not understand."""


def _savant_fence_body(text: str) -> tuple[str | None, str | None]:
    """Return the frontmatter body between the leading `---` fences.

    Exactly one of (body, error) is None. The closing fence is the first
    `---` line at the opening fence's base indentation; the body keeps the
    original indentation after the base indent is removed, so the YAML parser
    sees what the file declares.
    """
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip()), None)
    if start is None or lines[start].strip() != "---":
        return None, "frontmatter must start with a `---` fence"
    base = len(lines[start]) - len(lines[start].lstrip(" \t"))
    body: list[str] = []
    for line in lines[start + 1 :]:
        indent = len(line) - len(line.lstrip(" \t"))
        if line.strip() and indent <= base and line.strip() == "---":
            return "\n".join(body), None
        body.append(line[base:] if line.startswith(" " * base) else line)
    return None, "frontmatter is not closed by a `---` fence"


def _yaml_frontmatter_mapping(yaml: Any, body: str) -> Any:
    """Parse frontmatter YAML, rejecting duplicate mapping keys.

    PyYAML keeps the last duplicate key by default, which would let a
    discarded `permissions` list still count denies (PR #761 F3), so the
    loader raises on any repeated key.
    """

    class _UniqueKeyLoader(yaml.SafeLoader):
        pass

    def _construct_mapping(loader: Any, node: Any, deep: bool = False) -> Any:
        seen: list[Any] = []
        for key_node, _value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if any(key == prior for prior in seen):
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key {key!r}",
                    key_node.start_mark,
                )
            seen.append(key)
        return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)

    _UniqueKeyLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
    )
    loader = _UniqueKeyLoader(body)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _strict_scalar(value: str) -> str:
    """Return one plain or simply quoted scalar; reject anything ambiguous."""
    value = value.strip()
    if not value:
        raise _StrictFrontmatterError("empty value")
    if value[0] in "\"'":
        quote = value[0]
        if len(value) < 2 or value[-1] != quote:
            raise _StrictFrontmatterError(f"unterminated quoted value {value!r}")
        inner = value[1:-1]
        if quote in inner or "\\" in inner:
            raise _StrictFrontmatterError(
                f"escapes or embedded quotes are unsupported in {value!r}"
            )
        return inner
    if any(ch in value for ch in "\"'"):
        raise _StrictFrontmatterError(f"embedded quote in plain value {value!r}")
    if value[0] in "[{&*!|>%@`" or value[0] == "#":
        raise _StrictFrontmatterError(f"unsupported YAML indicator in {value!r}")
    if " #" in value or ": " in value:
        raise _StrictFrontmatterError(f"ambiguous plain value {value!r}")
    return value


def _strict_flow_mapping(entry: str) -> dict[str, str]:
    """Parse a flat `{ key: value, ... }` flow mapping, rejecting ambiguity."""
    body = entry.strip()
    if not (body.startswith("{") and body.endswith("}")):
        raise _StrictFrontmatterError(f"expected a flow mapping, got {entry!r}")
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    for ch in body[1:-1]:
        if quote is not None:
            if ch == quote:
                quote = None
            elif ch == ",":
                raise _StrictFrontmatterError(
                    "comma inside a quoted value is unsupported"
                )
            buf.append(ch)
        elif ch in "\"'":
            quote = ch
            buf.append(ch)
        elif ch == ",":
            parts.append("".join(buf))
            buf = []
        elif ch in "{}[]":
            raise _StrictFrontmatterError("nested flow collections are unsupported")
        else:
            buf.append(ch)
    if quote is not None:
        raise _StrictFrontmatterError("unterminated quote in a flow mapping")
    parts.append("".join(buf))
    fields: dict[str, str] = {}
    for part in parts:
        key, sep, value = part.partition(":")
        if not sep:
            raise _StrictFrontmatterError(f"expected key: value, got {part!r}")
        key = key.strip()
        if key in fields:
            raise _StrictFrontmatterError(f"duplicate field {key!r}")
        fields[key] = _strict_scalar(value)
    return fields


def _strict_frontmatter_mapping(body: str) -> dict[str, Any]:
    """Parse only the simple frontmatter subset; reject everything else.

    Fallback for interpreters without PyYAML: top-level plain or simply
    quoted scalars plus a `permissions:` list of flat flow mappings. Block
    scalars, nested collections, duplicate keys, tabs, anchors/tags and
    quoted commas raise _StrictFrontmatterError instead of being interpreted
    best-effort (PR #761 F2/F3).
    """
    mapping: dict[str, Any] = {}
    in_permissions = False
    sequence_indent: int | None = None
    for number, line in enumerate(body.splitlines(), start=1):
        content = line.strip()
        if not content or content.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" \t"))
        if "\t" in line[:indent]:
            raise _StrictFrontmatterError(f"line {number}: tab indentation")
        if content.startswith("- "):
            if not in_permissions:
                raise _StrictFrontmatterError(
                    f"line {number}: sequence outside permissions is unsupported"
                )
            if sequence_indent is None:
                sequence_indent = indent
            elif indent != sequence_indent:
                # 17d164e9 F2: sibling items share one indentation level.
                raise _StrictFrontmatterError(
                    f"line {number}: inconsistent permissions indentation "
                    f"({indent} != {sequence_indent})"
                )
            mapping["permissions"].append(_strict_flow_mapping(content[2:]))
            continue
        if indent:
            raise _StrictFrontmatterError(
                f"line {number}: nested structure is unsupported"
            )
        key, sep, value = content.partition(":")
        if not sep:
            raise _StrictFrontmatterError(f"line {number}: expected key: value")
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", key):
            raise _StrictFrontmatterError(f"line {number}: unsupported key {key!r}")
        if key in mapping:
            raise _StrictFrontmatterError(f"line {number}: duplicate key {key!r}")
        in_permissions = key == "permissions"
        sequence_indent = None
        if in_permissions:
            if value.strip():
                raise _StrictFrontmatterError(
                    f"line {number}: inline permissions value is unsupported"
                )
            mapping[key] = []
        else:
            mapping[key] = _strict_scalar(value)
    return mapping


def _savant_frontmatter(text: str) -> tuple[dict[str, Any], list[str]]:
    """Parse the fenced savant.md frontmatter into its top-level mapping.

    PyYAML (`yaml.safe_load` semantics, a declared dependency) parses the
    real YAML when importable, with duplicate keys rejected (PR #761 F3).
    Without PyYAML, `_strict_frontmatter_mapping` accepts only the simple
    subset it fully understands and rejects everything else with a named
    error, never a best-effort interpretation (PR #761 F2). Returns the
    mapping (empty on error) and error strings.
    """
    body, fence_error = _savant_fence_body(text)
    if fence_error is not None:
        return {}, [fence_error]
    assert body is not None
    try:
        import yaml
    except ImportError:
        try:
            return _strict_frontmatter_mapping(body), []
        except _StrictFrontmatterError as exc:
            return {}, [
                f"frontmatter construct needs PyYAML ({exc}); "
                "the strict fallback parsed nothing"
            ]
    try:
        data = _yaml_frontmatter_mapping(yaml, body)
    except yaml.YAMLError as exc:
        return {}, [f"frontmatter is not valid YAML ({exc})"]
    if data is None:
        return {}, []
    if not isinstance(data, dict):
        return {}, [f"frontmatter must be a mapping (got {type(data).__name__})"]
    return data, []


def _savant_permission_rules(
    mapping: Mapping[str, Any],
) -> tuple[list[tuple[str, str, str]], str | None]:
    """Validate the parsed permissions list into (action, resource, effect) rules."""
    raw = mapping.get("permissions")
    if raw is None:
        return [], None
    if not isinstance(raw, list):
        return [], f"permissions must be a list (got {type(raw).__name__})"
    rules: list[tuple[str, str, str]] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            return [], (
                f"permissions[{index}] must be a mapping (got {type(entry).__name__})"
            )
        action = entry.get("action")
        resource = entry.get("resource")
        effect = entry.get("effect")
        if not (
            isinstance(action, str)
            and action
            and isinstance(resource, str)
            and resource
            and isinstance(effect, str)
            and effect
        ):
            return [], (
                f"permissions[{index}] needs non-empty string action, "
                "resource and effect"
            )
        rules.append((action, resource, effect))
    return rules, None


_SAVANT_PROTECTED_ACTIONS = ("edit", "shell", "subagent")

# Exact permission contract for savant.md (D141 read-only advisory agent): the
# intentional, effective set in file order. Order is semantic because OpenCode
# applies the last matching rule, so the check compares this list exactly; any
# change to savant.md permissions must update this constant in the same PR
# (deliberate and reviewable, no silent reopen possible).
_SAVANT_EXPECTED_PERMISSIONS: tuple[tuple[str, str, str], ...] = (
    ("edit", "*", "deny"),
    ("subagent", "*", "deny"),
    ("question", "*", "deny"),
    ("shell", "*", "deny"),
    ("read", "*", "allow"),
    ("grep", "*", "allow"),
    ("glob", "*", "allow"),
    ("webfetch", "*", "allow"),
    ("websearch", "*", "allow"),
    ("skill", "*", "allow"),
    ("external_directory", "~/.agents/**", "allow"),
)


def _savant_contract_violations(
    expected: Sequence[tuple[str, str, str]] = _SAVANT_EXPECTED_PERMISSIONS,
) -> list[str]:
    """Self-check the expected contract: one catch-all deny last, no protected allow.

    A plain list scan, no glob math: the safety property of the contract stays
    verifiable even though the check no longer re-derives wildcard semantics
    (the overlapping-glob case cannot hide because the list is exact).
    """
    violations: list[str] = []
    for action in _SAVANT_PROTECTED_ACTIONS:
        rules = [
            (resource, effect)
            for rule_action, resource, effect in expected
            if rule_action == action
        ]
        if any(effect == "allow" for _, effect in rules):
            violations.append(
                f"{action}: the contract must not allow a protected action"
            )
        catch_all = [
            (index, effect)
            for index, (resource, effect) in enumerate(rules)
            if resource in ("*", "**")
        ]
        if len(catch_all) != 1:
            violations.append(
                f"{action}: expected exactly one catch-all rule, found {len(catch_all)}"
            )
            continue
        index, effect = catch_all[0]
        if effect != "deny":
            violations.append(f"{action}: the catch-all rule must deny, not {effect!r}")
        elif index != len(rules) - 1:
            violations.append(
                f"{action}: the catch-all deny must be the last rule for the action"
            )
    return violations


def _savant_permission_drift(
    rules: Sequence[tuple[str, str, str]],
    expected: Sequence[tuple[str, str, str]] = _SAVANT_EXPECTED_PERMISSIONS,
) -> list[str]:
    """Named diff lines between parsed permission rules and the exact contract."""
    lines: list[str] = []
    matcher = difflib.SequenceMatcher(a=list(expected), b=list(rules), autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "delete":
            lines.append(f"missing permission rule(s): {list(expected[i1:i2])}")
        elif tag == "insert":
            lines.append(f"unexpected permission rule(s): {list(rules[j1:j2])}")
        else:
            lines.append(
                f"changed permission rule(s): expected {list(expected[i1:i2])}, "
                f"got {list(rules[j1:j2])}"
            )
    return lines


def check_experiential_model_available(
    repo_root: Path,
) -> tuple[list[str], list[str], str]:
    """Verify the managed config declares the Experiential model; the live listing is advisory.

    Repo-file facts always run (CI and repo scope included): opencode.json declares
    ``providers.experiential.models["gpt-6.3-astra:free"]``, and shared.toml carries exactly
    one ``[proxy]`` rule for ``api.experientiallabs.ai`` (a duplicate was shipped once and
    removed). Outside CI/repo scope ``opencode models`` is probed; a missing listing warns
    (the free tier may be retired or offline), never errors, mirroring the savant-agent
    fail-open probe.
    """
    label = "experiential-model-available"
    errors: list[str] = []
    warnings: list[str] = []
    opencode_rel = "unix/home/.config/opencode/opencode.json"
    opencode_path = repo_root / opencode_rel
    if not opencode_path.is_file():
        errors.append(f"{label}: missing {opencode_rel}")
    else:
        try:
            cfg = json.loads(opencode_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append(f"{label}: {opencode_rel} unreadable or invalid JSON ({exc})")
        else:
            model = (
                cfg.get("providers", {})
                .get("experiential", {})
                .get("models", {})
                .get("gpt-6.3-astra:free")
            )
            if model is None:
                errors.append(
                    f"{label}: {opencode_rel} has no providers.experiential.models"
                    '["gpt-6.3-astra:free"] entry'
                )
    fnox_rel = "unix/home/.config/fnox/shared.toml"
    fnox_path = repo_root / fnox_rel
    if not fnox_path.is_file():
        errors.append(f"{label}: missing {fnox_rel}")
    else:
        domain = "api.experientiallabs.ai"
        try:
            fnox_text = fnox_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{label}: {fnox_rel} unreadable ({exc})")
        else:
            count = fnox_text.count(f'domain = "{domain}"')
            if count != 1:
                errors.append(
                    f"{label}: {fnox_rel} must carry exactly one proxy rule for {domain} "
                    f"(found {count})"
                )
    if errors:
        return errors, warnings, ""
    if _live_host_skipped():
        return (
            errors,
            warnings,
            _skip_reason("repo facts verified; live model probe skipped"),
        )
    binary = shutil.which("opencode")
    if binary is None:
        warnings.append(f"{label}: opencode binary not found; live model probe skipped")
        return (
            errors,
            warnings,
            "repo facts verified; live model probe skipped (no binary)",
        )
    try:
        proc = subprocess.run(
            [binary, "models"],
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
        warnings.append(f"{label}: live model probe failed ({exc})")
        return errors, warnings, "repo facts verified; live model probe inconclusive"
    if proc.returncode != 0:
        warnings.append(
            f"{label}: `opencode models` exited {proc.returncode}; "
            "live probe inconclusive"
        )
        return errors, warnings, "repo facts verified; live model probe inconclusive"
    listed = {line.strip() for line in proc.stdout.splitlines()}
    if "experiential/gpt-6.3-astra:free" not in listed:
        warnings.append(
            f"{label}: experiential/gpt-6.3-astra:free not listed "
            "(retired or unavailable? the check stays advisory)"
        )
        return errors, warnings, "repo facts verified; model not listed live (see WARN)"
    return errors, warnings, "model declared and listed live"


def check_savant_agent(repo_root: Path) -> tuple[list[str], list[str], str]:
    """Verify the ephemeral Savant agent repo facts (D141); live probes are advisory.

    Repo-file facts always run (CI and repo scope included): the `savant`
    agent file exists with its subagent mode, in-file `#max` model pin and
    its permission list exactly equal to `_SAVANT_EXPECTED_PERMISSIONS`
    (whose self-check requires a catch-all deny per protected action); the
    `opencode-savant-review` skill and wrapper exist; config.toml carries
    both sync entries and no retired herdr entry. The live `opencode models`
    listing is probed only outside CI/repo scope and reported as a warning,
    never an error: retirement must not block (D136/D141 fail-open) and skip
    classification is the wrapper probe's job. When the daemon resolves a
    synced `savant` agent, its resolved permission list is compared to the
    same contract and any drift is a warning, never an error (the committed
    file is the hard gate); absence from the daemon warns only.
    """
    label = "savant-agent"
    errors: list[str] = []
    warnings: list[str] = []
    agent_rel = "unix/home/.config/opencode/agents/savant.md"
    agent_path = repo_root / agent_rel
    if not agent_path.is_file():
        errors.append(f"{label}: missing {agent_rel}")
    else:
        text = agent_path.read_text(encoding="utf-8")
        # Frontmatter is parsed as YAML (PyYAML when importable, a strict
        # rejecting fallback otherwise), then the permission list is compared
        # to the exact contract: order included, because last-match-wins makes
        # it semantic, so an overlapping-glob reopen cannot hide (PR #761 F1).
        # The contract itself is scanned for a catch-all deny per protected
        # action. A pin or deny quoted in the body, a comment, a pin inside the
        # description or a longer model suffix still cannot satisfy a check.
        mapping, fm_errors = _savant_frontmatter(text)
        errors.extend(f"{label}: {agent_rel} {err}" for err in fm_errors)
        rules, rules_error = _savant_permission_rules(mapping)
        if rules_error is not None:
            errors.append(f"{label}: {agent_rel} {rules_error}")
        for violation in _savant_contract_violations():
            errors.append(
                f"{label}: internal permission contract is unsafe ({violation})"
            )
        if not fm_errors:
            if mapping.get("mode") != "subagent":
                errors.append(
                    f"{label}: {agent_rel} mode must be subagent "
                    f"(got {mapping.get('mode')!r})"
                )
            if mapping.get("model") != "opencode/subq-savant-1.4-free#max":
                errors.append(
                    f"{label}: {agent_rel} model must pin "
                    "opencode/subq-savant-1.4-free#max in-file "
                    f"(got {mapping.get('model')!r})"
                )
            if rules_error is None:
                for line in _savant_permission_drift(rules):
                    errors.append(f"{label}: {agent_rel} {line}")
    for rel in (
        "unix/home/.agents/skills/opencode-savant-review/SKILL.md",
        "unix/home/.agents/skills/opencode-savant-review/scripts/run_savant.py",
    ):
        if not (repo_root / rel).is_file():
            errors.append(f"{label}: missing {rel}")
    cfg_rel = "unix/home/.config/mise/config.toml"
    cfg_path = repo_root / cfg_rel
    # Parse the sync tables instead of substring-searching the file: a
    # commented-out entry or a path under an unrelated table ([tools],
    # [env]) must not satisfy the check (PR #761 bot F1). `mise dotfiles
    # apply` reads target paths as keys of [dotfiles] and of
    # [dotfile_groups.<group>.entries]; a malformed file fails closed.
    sync_targets: set[str] | None = None
    if not cfg_path.is_file():
        errors.append(f"{label}: missing {cfg_rel}")
    else:
        try:
            cfg_data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            errors.append(f"{label}: {cfg_rel} unreadable or invalid TOML ({exc})")
        else:
            sync_targets = _mise_sync_targets(cfg_data)
    if sync_targets is not None:
        for entry in (
            "~/.config/opencode/agents/savant.md",
            "~/.agents/skills/opencode-savant-review",
        ):
            if entry not in sync_targets:
                errors.append(
                    f"{label}: {cfg_rel} missing sync entry {entry!r} as a "
                    "[dotfiles] or [dotfile_groups.*.entries] key"
                )
        if "~/.agents/skills/herdr-opencode-savant" in sync_targets:
            errors.append(
                f"{label}: {cfg_rel} still carries the retired herdr-opencode-savant entry"
            )
    if errors:
        return errors, warnings, ""
    if _live_host_skipped():
        return (
            errors,
            warnings,
            _skip_reason("repo facts verified; live model probe skipped"),
        )
    binary = shutil.which("opencode")
    if binary is None:
        warnings.append(f"{label}: opencode binary not found; live model probe skipped")
        return (
            errors,
            warnings,
            "repo facts verified; live model probe skipped (no binary)",
        )
    # Shared 45s deadline for both live probes: the mise task timeout is
    # 60s, so two independent 30s timeouts could overrun it (PR #761 F2).
    live_deadline = time.monotonic() + 45
    msg = "agent file and sync entries verified"
    # A failed model listing is advisory only (retirement must not block and
    # the wrapper owns skip classification), so never return here: the
    # permission probe below is what catches an OpenCode schema change and
    # must still run when the listing fails or times out (PR #761 F3).
    try:
        proc = subprocess.run(
            [binary, "models"],
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=max(1.0, live_deadline - time.monotonic()),
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
        warnings.append(f"{label}: live model probe failed ({exc})")
        msg = "repo facts verified; live model probe inconclusive"
    else:
        if proc.returncode != 0:
            warnings.append(
                f"{label}: `opencode models` exited {proc.returncode}; "
                "live probe inconclusive"
            )
            msg = "repo facts verified; live model probe inconclusive"
        else:
            listed = [line.strip() for line in proc.stdout.splitlines()]
            if "opencode/subq-savant-1.4-free" not in listed:
                warnings.append(
                    f"{label}: opencode/subq-savant-1.4-free not listed "
                    "(retired? the wrapper skips fail-open)"
                )
                msg = "repo facts verified; model not listed live (see WARN)"
            else:
                msg = "agent file and sync entries verified; model listed live"
    # Permission-resolution probe (live only, advisory): when the daemon can
    # resolve the synced `savant` agent, its resolved permission list is
    # compared to the exact contract and any drift is warned, so an OpenCode
    # schema change that silently drops the block is visible without failing
    # the check. Absence from the daemon list (not yet synced, stale daemon)
    # warns only.
    try:
        dbg = subprocess.run(
            [binary, "debug", "agents"],
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=max(1.0, live_deadline - time.monotonic()),
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
        warnings.append(f"{label}: `opencode debug agents` failed ({exc})")
        return errors, warnings, msg
    if dbg.returncode != 0:
        warnings.append(
            f"{label}: `opencode debug agents` exited {dbg.returncode}; "
            "permission resolution unprobed"
        )
        return errors, warnings, msg
    try:
        agents = json.loads(dbg.stdout)
    except json.JSONDecodeError:
        warnings.append(f"{label}: `opencode debug agents` output unparsable")
        return errors, warnings, msg
    savant = None
    if isinstance(agents, list):
        for agent in agents:
            if isinstance(agent, dict) and (
                agent.get("name") == "savant" or agent.get("id") == "savant"
            ):
                savant = agent
                break
    if savant is None:
        warnings.append(
            f"{label}: savant not visible to `opencode debug agents` "
            "(not synced yet or daemon stale); permission resolution unprobed"
        )
        return errors, warnings, msg
    # Exact-contract probe (live only, advisory): compare the daemon-resolved
    # permission list to the same contract the repo check enforces. Drift is a
    # warning, never an error: the daemon may be stale or normalize shapes,
    # and the committed file check is the hard gate. No early return past it.
    resolved = savant.get("permissions")
    if isinstance(resolved, list) and all(isinstance(perm, dict) for perm in resolved):
        resolved_rules = [
            (
                str(perm.get("action")),
                str(perm.get("resource")),
                str(perm.get("effect")),
            )
            for perm in resolved
        ]
        for line in _savant_permission_drift(resolved_rules):
            warnings.append(f"{label}: daemon-resolved savant agent {line} (advisory)")
    else:
        warnings.append(
            f"{label}: daemon-resolved savant permissions not comparable "
            f"({type(resolved).__name__}); contract unprobed"
        )
    return errors, warnings, msg


def check_apt_mirror_pin(repo_root: Path) -> list[str]:
    """G26/D87: hermetic apt inputs pinned by digest, never an unpinned archive.

    * docker/ubuntu/Dockerfile pins ``ARG APT_MIRROR_IMAGE`` (before the first FROM) to
      ``dotfiles-v2-apt-mirror:<APT::Snapshot>@sha256:<digest>`` and declares the ``apt-mirror``
      stage from it;
    * every RUN that fetches apt packages (except the pc-cuda-only offload-runtimes stage, G26b)
      bind-mounts that stage at /mirror and selects its source with apt-sources.sh, then writes the
      runtime source with ``apt-sources.sh --final``;
    * apt-sources.sh keeps ``Snapshot: no``, the stray-source refusal and the --print-uris check;
    * docker/apt-mirror/Dockerfile captures from the same mise and ubuntu digests;
    * the apt-mirror workflow checks the package is private before and after the push, and the CI
      image build asks apt-mirror-image.sh (forks fall back to the snapshot, this repo requires
      the mirror).
    """
    label = "apt-mirror-pin"
    errors: list[str] = []
    df_path = repo_root / "docker" / "ubuntu" / "Dockerfile"
    conf_path = repo_root / "unix/home/.config/mise/assets/container/apt-snapshot.conf"
    if not df_path.is_file() or not conf_path.is_file():
        return [
            f"{label}: docker/ubuntu/Dockerfile or assets/container/apt-snapshot.conf is missing"
        ]
    df = df_path.read_text(encoding="utf-8")
    snap = re.search(
        r'^APT::Snapshot "([0-9]{8}T[0-9]{6}Z)";$',
        conf_path.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    refs = _APT_MIRROR_ARG_RE.findall(df)
    first_from = re.search(r"^FROM\s", df, re.MULTILINE)
    if len(refs) != 1:
        errors.append(
            f"{label}: expected one `ARG APT_MIRROR_IMAGE=` line in the Dockerfile, found {len(refs)}"
        )
    else:
        arg_at = df.index(f"ARG APT_MIRROR_IMAGE={refs[0]}")
        if first_from is None or arg_at > first_from.start():
            errors.append(
                f"{label}: `ARG APT_MIRROR_IMAGE` must come before the first FROM"
            )
        m = re.fullmatch(
            re.escape(APT_MIRROR_PACKAGE)
            + r":([0-9]{8}T[0-9]{6}Z)@sha256:([0-9a-f]{64})",
            refs[0],
        )
        if m is None:
            errors.append(
                f"{label}: APT_MIRROR_IMAGE must be {APT_MIRROR_PACKAGE}:<snapshot>@sha256:<64 hex>, not {refs[0]!r}"
            )
        else:
            if snap is None or m.group(1) != snap.group(1):
                errors.append(
                    f"{label}: APT_MIRROR_IMAGE tag {m.group(1)} != APT::Snapshot "
                    f"{snap.group(1) if snap else '<missing>'}; run the apt-mirror workflow, then "
                    "`mise run deps:apt-mirror pin --digest <sha256:...>`"
                )
            if set(m.group(2)) == {"0"}:
                errors.append(
                    f"{label}: APT_MIRROR_IMAGE still has the placeholder all-zero digest"
                )
    if not re.search(r"^FROM \$\{APT_MIRROR_IMAGE\} AS apt-mirror$", df, re.MULTILINE):
        errors.append(
            f"{label}: Dockerfile missing `FROM ${{APT_MIRROR_IMAGE}} AS apt-mirror`"
        )
    apt_runs = 0
    for stage, body in _dockerfile_stages(df):
        if stage == "offload-runtimes":
            continue  # pc-cuda only; inherits llvm-tarball's pinned source (G26b follow-up)
        for line in _run_instructions(body):
            if not _APT_WORK_RE.search(_MOUNT_FLAG_RE.sub(" ", line)):
                continue
            apt_runs += 1
            # The mount must be one of the RUN's own flags, not text later in the command.
            flags = re.match(
                r"\s*(?:ONBUILD\s+)?RUN((?:\s+--\S+)*)", line, re.IGNORECASE
            )
            if _APT_MIRROR_MOUNT not in (flags.group(1).split() if flags else []):
                errors.append(
                    f"{label}: stage {stage or '<unnamed>'} apt RUN must bind-mount the apt-mirror "
                    "stage at /mirror as a RUN flag"
                )
            for needle, why in (
                ("apt-sources.sh /", "select the source with apt-sources.sh"),
                (
                    "apt-sources.sh --final ",
                    "write the runtime source with apt-sources.sh --final",
                ),
            ):
                if needle not in line:
                    errors.append(
                        f"{label}: stage {stage or '<unnamed>'} apt RUN must {why}"
                    )
    if apt_runs < 3:
        errors.append(
            f"{label}: expected the llvm-tarball, 1a-cpp and 1a-base apt RUNs, found {apt_runs}"
        )
    sources = repo_root / "unix/home/.config/mise/assets/container/apt-sources.sh"
    src_txt = sources.read_text(encoding="utf-8") if sources.is_file() else ""
    for needle in (
        "Snapshot: no",
        "--print-uris update",
        "apt would fetch outside",
        "unexpected apt sources",
        ".dotfiles-apt-mirror",
    ):
        if needle not in src_txt:
            errors.append(
                f"{label}: assets/container/apt-sources.sh missing {needle!r}"
            )
    capture = repo_root / "docker" / "apt-mirror" / "Dockerfile"
    if not capture.is_file():
        errors.append(f"{label}: docker/apt-mirror/Dockerfile is missing")
    else:
        cap = capture.read_text(encoding="utf-8")
        for image in ("ghcr.io/jdx/mise", "ubuntu"):
            plat = r"^FROM(?:\s+--platform=\S+)?\s+"
            pat = re.compile(
                rf"{plat}({re.escape(image)}:\S+@sha256:[0-9a-f]{{64}})(?=\s|$)",
                re.MULTILINE | re.IGNORECASE,
            )
            # Every FROM of the image is digest-pinned in both files.
            every = re.compile(
                rf"{plat}((?:docker\.io/(?:library/)?)?{re.escape(image)}(?:[:@\s]\S*|$))",
                re.MULTILINE | re.IGNORECASE,
            )
            for name, txt in (
                ("docker/ubuntu/Dockerfile", df),
                ("docker/apt-mirror/Dockerfile", cap),
            ):
                loose = sorted(
                    r
                    for r in every.findall(txt)
                    if not re.fullmatch(r"\S+:\S+@sha256:[0-9a-f]{64}", r)
                )
                if loose:
                    errors.append(
                        f"{label}: {name} FROM {image} is not digest-pinned: {loose}"
                    )
            want, got = set(pat.findall(df)), set(pat.findall(cap))
            if not want or got != want:
                errors.append(
                    f"{label}: docker/apt-mirror/Dockerfile {image} FROM {sorted(got)} != docker/ubuntu/Dockerfile {sorted(want)}"
                )
    wf = repo_root / ".github" / "workflows" / "apt-mirror.yml"
    wf_txt = wf.read_text(encoding="utf-8") if wf.is_file() else ""
    steps = _workflow_job_steps(wf_txt, "publish")
    push = [i for i, s in enumerate(steps) if "push=true" in s["body"]]
    vis = [i for i, s in enumerate(steps) if _VISIBILITY_RUN in s["body"]]
    uncommented = "\n".join(
        ln for ln in wf_txt.splitlines() if not ln.lstrip().startswith("#")
    )
    if f"MIRROR_PACKAGE: {APT_MIRROR_PACKAGE}" not in uncommented or len(push) != 1:
        errors.append(
            f"{label}: apt-mirror.yml's publish job must push MIRROR_PACKAGE {APT_MIRROR_PACKAGE} in one step"
        )
    else:
        before = [i for i in vis if i < push[0]]
        after = [i for i in vis if i > push[0]]
        why = "(a package first pushed by GITHUB_TOKEN from this public repository is created PUBLIC)"
        if not before or not after:
            errors.append(
                f"{label}: apt-mirror.yml's publish job must check the package is private in a step "
                f"before and a step after the push {why}"
            )
        else:
            for i in (before[0], push[0], after[0]):
                if steps[i].get("continue-on-error", "false") != "false":
                    errors.append(
                        f"{label}: publish step {steps[i].get('name', i)!r} must not continue on error"
                    )
            if steps[before[0]].get("if"):
                errors.append(
                    f"{label}: the before-push visibility check must run unconditionally {why}"
                )
            if "always()" not in steps[after[0]].get("if", ""):
                errors.append(
                    f"{label}: the after-push visibility check must run with always() {why}"
                )
    ci = repo_root / ".github" / "workflows" / "ci.yml"
    ci_txt = ci.read_text(encoding="utf-8") if ci.is_file() else ""
    resolve = [
        s
        for job in re.findall(r"^  ([\w-]+):\s*$", ci_txt, re.MULTILINE)
        for s in _workflow_job_steps(ci_txt, job)
        if "docker/ubuntu/apt-mirror-image.sh" in s["body"]
    ]
    # Only a pull request from a fork may fall back; every other build requires the mirror.
    for needle in (
        "FORK: ${{ github.event_name == 'pull_request' && "
        "github.event.pull_request.head.repo.full_name != github.repository }}",
        "policy=require",
        'if [[ "${FORK}" == true ]]; then policy=fallback; fi',
        'apt-mirror-image.sh --policy "${policy}"',
    ):
        if len(resolve) != 1 or needle not in resolve[0]["body"]:
            errors.append(
                f"{label}: ci.yml needs one apt-mirror resolve step with {needle!r} "
                "(this repository's builds require the mirror; only forks fall back)"
            )
    build = [
        s
        for job in re.findall(r"^  ([\w-]+):\s*$", ci_txt, re.MULTILINE)
        for s in _workflow_job_steps(ci_txt, job)
        if s.get("name") == "Build docker/ubuntu/Dockerfile"
    ]
    if len(build) != 1 or (
        "build-args: APT_MIRROR_IMAGE=${{ steps.apt-mirror.outputs.image }}"
        not in build[0]["body"]
    ):
        errors.append(
            f"{label}: ci.yml's Build docker/ubuntu/Dockerfile step must pass APT_MIRROR_IMAGE from the resolve step"
        )
    # Allowlist backstop: the whole apt-mirror workflow (triggers, permissions, env, every job) and
    # ci.yml's resolve and build steps are pinned, so no edit (an `|| true`, a new trigger, a job
    # `if:`, a second push, another package, a forced policy or build-arg) slips past the checks above.
    for what, got, want in (
        (
            ".github/workflows/apt-mirror.yml",
            _normalized_digest(wf_txt) if wf_txt else "",
            _APT_MIRROR_WORKFLOW_SHA256,
        ),
        (
            "ci.yml's apt-mirror resolve and image build steps",
            _normalized_digest(resolve[0]["body"] + "\n" + build[0]["body"])
            if len(resolve) == 1 and len(build) == 1
            else "",
            _CI_APT_MIRROR_STEPS_SHA256,
        ),
    ):
        if got != want:
            errors.append(
                f"{label}: {what} changed (normalized sha256 {got or '<missing>'}); review that "
                "the package stays private before and after every push and that only forks fall "
                "back to the snapshot, then update the pinned digest in tasks/py/doctor_checks.py"
            )
    return errors


_DOCKER_GLOBAL_FLAGS_WITH_VALUE = frozenset(
    {"-H", "--host", "-c", "--context", "-l", "--log-level", "--config", "--tlscacert"}
)
_BUILDX_FLAGS_WITH_VALUE = frozenset({"--builder", "--config"})
_BUILD_OUTPUT_FLAG = re.compile(
    r"^(?:--output=\S+|-o\S*|--load(?:=true)?|--push(?:=true)?)$|^--output$"
)
_SHELL_SEPARATORS = re.compile(r"&&|\|\||;|\||\$\(|`|\(|\)")
_SHELL_PREFIXES = frozenset(
    {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "sudo", "time"}
    | {"command", "exec", "nohup", "env", "builtin"}
)
_QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'")
_YAML_RUN_PREFIX = re.compile(r"^\s*(?:-\s+)?(?:run:\s*)?(?:[|>][+-]?\s*)?")
_MISE_INSTALL = re.compile(r"\bmise\s(?![^&;|]*\brun\b)[^&;|]*\binstall\b")


def _docker_builds(command: str) -> list[list[str]]:
    """Argument lists of each `docker [flags] [buildx] build|bake` invocation inside *command*.

    A logical line is split on shell separators so one build never vouches for another; a
    segment counts only when `docker` is its first word (after env assignments), so an
    `echo "docker build"` string is not a build. Global docker flags before the subcommand
    (`docker --debug buildx build`, `docker -H host build`) are skipped.
    """
    builds: list[list[str]] = []
    masked = _QUOTED.sub(
        lambda m: re.sub(r"[&;|()`$]", "_", m.group(0)),
        _YAML_RUN_PREFIX.sub("", command, count=1),
    )
    for segment in _SHELL_SEPARATORS.split(masked):
        try:
            words = shlex.split(segment)
        except ValueError:
            words = segment.split()
        while words and (
            re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0])
            or words[0] in _SHELL_PREFIXES
        ):
            words = words[1:]
        if not words or words[0] != "docker":
            continue
        rest = words[1:]
        while rest and rest[0].startswith("-"):
            rest = rest[2:] if rest[0] in _DOCKER_GLOBAL_FLAGS_WITH_VALUE else rest[1:]
        if rest and rest[0] in {"buildx", "image", "builder"}:
            rest = rest[1:]
            while rest and rest[0].startswith("-"):
                rest = rest[2:] if rest[0] in _BUILDX_FLAGS_WITH_VALUE else rest[1:]
        if rest and rest[0] in {"build", "bake"}:
            builds.append(rest[1:])
    return builds


def _workflow_steps(lines: list[str]) -> list[str]:
    """Each `- ` list item of the workflow as one text block, found by indentation."""
    steps: list[str] = []
    current: list[str] = []
    indent = -1
    for line in lines:
        stripped = line.lstrip()
        width = len(line) - len(stripped)
        if stripped.startswith("- ") and (indent < 0 or width <= indent):
            if current:
                steps.append("\n".join(current))
            current, indent = [line], width
        elif current and (not stripped or width > indent):
            current.append(line)
        elif current:
            steps.append("\n".join(current))
            current, indent = [], -1
    if current:
        steps.append("\n".join(current))
    return steps


_PHASE1B_DELEGATION = re.compile(r"\bmise\s[^&;|]*\brun\b[^&;|]*\bcontainer:phase1b\b")
_ABSENT = object()


def _task_uv_link_mode(task_text: str, inherited: str | None = None):
    """Exported UV_LINK_MODE state in the container:phase1b task before its locked install.

    Only exported assignments reach the retry wrapper and mise. `inherited` is the value the
    Dockerfile RUN already exported into the task process (ENV, RUN `export`, or RUN env prefix):
    a bare task assignment then overrides it (Bash keeps the export attribute), while without an
    inherited export a bare assignment counts only once a later `export` appears. Command prefixes
    (`UV_LINK_MODE=v some-command`) are scoped to their command and never enter persistent state;
    the install line's own prefix overrides. Returns the exported value at the install, None after
    an `unset`, or _ABSENT when nothing was ever exported (the inherited value then applies).
    """
    lines = [
        line for line in task_text.splitlines() if not line.lstrip().startswith("#")
    ]
    install_at = next(
        (i for i, line in enumerate(lines) if _LOCKED_INSTALL_RE.search(line)),
        len(lines),
    )
    exported: str | None = inherited
    is_exported = inherited is not None
    unset_seen = False
    pending: str | None = None
    for line in lines[:install_at]:
        stripped = line.strip()
        if re.match(r"unset\s+UV_LINK_MODE\b", stripped):
            exported = None
            is_exported = False
            unset_seen = True
            pending = None
        elif assign := re.match(r"export\s+UV_LINK_MODE=([^\s;]+)", stripped):
            exported = assign.group(1).strip("\"'")
            is_exported = True
            pending = exported
        elif re.match(r"export\s+UV_LINK_MODE\s*$", stripped):
            if pending is not None:
                exported = pending
                is_exported = True
        elif assign := re.match(r"UV_LINK_MODE=([^\s;]+)\s*;?\s*$", stripped):
            # Standalone assignment only: a prefix (`UV_LINK_MODE=v cmd`) is
            # scoped to its command and must not become persistent state.
            pending = assign.group(1).strip("\"'")
            if is_exported:
                exported = pending
    if install_at < len(lines):
        prefix = re.match(
            r"UV_LINK_MODE=([^\s;]+)\s+(?:bash|mise)\b", lines[install_at].strip()
        )
        if prefix:
            return prefix.group(1).strip("\"'")
    if is_exported:
        return exported
    return None if unset_seen else _ABSENT


def _run_exported_uv_link_mode(
    head: str, anchor_start: int, env: str | None, env_exported: bool
) -> str | None:
    """UV_LINK_MODE value the RUN exports into the delegated mise process, or None.

    Segment-aware (one Bash `-c` shell): assignments persist across `&&`/`;` segments only when
    exported (ENV/ARG seed, `export`, or a bare assignment overriding an exported variable);
    a prefix (`UV_LINK_MODE=v some-command`) is scoped to that segment's command. The trailing
    VAR=value chain of the final segment is the env prefix of the delegating mise command itself.
    """
    value = env
    exported = env_exported
    # Drop the instruction keyword and --mount flags so the first segment
    # starts at the first shell command.
    pre_anchor = re.sub(
        r"^\s*RUN(?:\s+--mount(?:=\S+|\s+\S+))*\s+", "", head[:anchor_start]
    )
    segments = re.split(r"&&|;", pre_anchor)
    for segment in segments[:-1]:
        stripped = segment.strip()
        if re.match(r"unset\s+UV_LINK_MODE\b", stripped):
            value, exported = None, False
        elif assign := re.match(r"export\s+UV_LINK_MODE=([^\s;&|]+)", stripped):
            value, exported = assign.group(1).strip("\"'"), True
        elif exported and (
            assign := re.match(r"UV_LINK_MODE=([^\s;&|]+)\s*$", stripped)
        ):
            value = assign.group(1).strip("\"'")
    if segments:
        chain = re.search(
            r"(?:^|\s)((?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*[A-Za-z_][A-Za-z0-9_]*=\S+)\s*$",
            segments[-1],
        )
        if chain:
            for token in chain.group(1).split():
                if token.startswith("UV_LINK_MODE="):
                    value = token.split("=", 1)[1].strip("\"'")
                    exported = True
    return value if exported else None


_LOCKED_INSTALL_RE = re.compile(r"\bmise\b[^|\n]*\binstall\b[^|\n]*--locked\b")


def _task_has_locked_install(task_text: str) -> bool:
    """True when the delegated task runs a recognizable locked mise install.

    Uses the same recognizer as `_task_uv_link_mode` so the guard and the
    environment scan can never disagree about where the install is.
    """
    for line in task_text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        if _LOCKED_INSTALL_RE.search(line):
            return True
    return False


def _uv_link_mode_errors(
    dockerfile_text: str, phase1b_task_text: str | None = None
) -> list[str]:
    """Problems with the effective UV_LINK_MODE at each mise install RUN that mounts the uv cache.

    Tracks the value through `ENV`/`ARG` (both `K=V` and `K V`), inherits it across `FROM <stage>`,
    then applies the RUN's own assignments before the install; the last assignment wins, so a later
    override (or `unset`) invalidates `copy`. A RUN that delegates to the container:phase1b task
    (#719) is judged on the exported value at its locked install, falling back to the value the
    RUN exports into the delegating mise process when the task never assigns it.
    """
    lines = [
        line
        for line in dockerfile_text.splitlines()
        if not line.lstrip().startswith("#")
    ]
    stage_env: dict[str, tuple[str | None, bool]] = {}
    env: str | None = None
    env_exported = False
    stage: str | None = None
    found = False
    errors: list[str] = []
    for instruction in _joined_commands(lines):
        head = instruction.strip()
        keyword = head.split(None, 1)[0].upper() if head else ""
        if keyword == "FROM":
            if stage is not None:
                stage_env[stage] = (env, env_exported)
            words = head.split()
            env, env_exported = stage_env.get(
                words[1] if len(words) > 1 else "", (None, False)
            )
            stage = words[3] if len(words) > 3 and words[2].upper() == "AS" else None
        elif keyword in {"ENV", "ARG"}:
            for value in re.findall(r"\bUV_LINK_MODE(?:=|\s+)([^\s=]*)", head):
                env = value.strip("\"'") or None
                env_exported = env is not None
        elif keyword == "RUN" and "uv-cache" in head:
            match = _MISE_INSTALL.search(head)
            delegated = _PHASE1B_DELEGATION.search(head)
            if not match and not delegated:
                continue
            found = True
            effective = env
            anchor = match or delegated
            if anchor is None:  # pragma: no cover - guarded above
                continue
            for verb, value in re.findall(
                r"\b(unset\s+)?UV_LINK_MODE(?:=(\S+))?",
                head[: anchor.start()],
            ):
                if verb:
                    effective = None
                elif value:
                    effective = value.strip("\"';")
            suffix = ""
            if delegated and not match:
                suffix = " (via container:phase1b)"
                if phase1b_task_text is None:
                    errors.append(
                        "the mise install RUN mounting the uv cache delegates to container:phase1b "
                        "but unix/home/.config/mise/tasks/container/phase1b is missing"
                    )
                    continue
                if not _task_has_locked_install(phase1b_task_text):
                    errors.append(
                        "the mise install RUN mounting the uv cache delegates to container:phase1b "
                        "but the task has no locked mise install (`install --locked`)"
                    )
                    continue
                # The exported value at the delegating invocation seeds the task
                # scan; a bare task assignment overrides it (Bash semantics). When
                # the task exports nothing itself, only that exported value counts
                # -- never a loose RUN assignment scoped to an earlier command.
                inherited = _run_exported_uv_link_mode(
                    head, anchor.start(), env, env_exported
                )
                task_effective = _task_uv_link_mode(phase1b_task_text, inherited)
                effective = (
                    task_effective if task_effective is not _ABSENT else inherited
                )
            if effective != "copy":
                errors.append(
                    f"the mise install RUN mounting the uv cache runs with UV_LINK_MODE={effective!r}{suffix}"
                )
    if not found:
        errors.append("no mise install RUN mounting the uv cache was found")
    return errors


def check_ci_health_contract(repo_root: Path) -> list[str]:
    """Pin the per-run Image Build health check (D89) to its baseline and workflow job.

    The baseline must parse with sane thresholds, every step it names must exist in
    ci.yml, and the `image-build-health` job must call the script with read-only
    `actions: read` so a slow build can only warn.
    """
    label = "ci-health-contract"
    baseline_path = repo_root / "unix/home/.config/mise/assets/ci-health/baseline.json"
    workflow = repo_root / ".github" / "workflows" / "ci.yml"
    if not baseline_path.is_file() or not workflow.is_file():
        return [f"{label}: baseline.json or ci.yml is missing"]
    try:
        data = json.loads(baseline_path.read_text(encoding="utf-8"))
        job_warn = data["image_build"]["job_warn_s"]
        steps = data["image_build"]["step_warn_s"]
        warn, fail = data["apt"]["warn_bytes_per_s"], data["apt"]["fail_bytes_per_s"]
    except (ValueError, KeyError, TypeError) as exc:
        return [f"{label}: baseline.json is malformed ({exc!r})"]
    errors: list[str] = []
    if data.get("schema_version") != 1:
        errors.append(f"{label}: baseline schema_version must be 1")
    if not isinstance(job_warn, int) or job_warn < 1:
        errors.append(f"{label}: image_build.job_warn_s must be a positive integer")
    if not isinstance(steps, dict) or not steps:
        errors.append(f"{label}: image_build.step_warn_s must name at least one step")
        steps = {}
    if not (isinstance(warn, int) and isinstance(fail, int) and 0 <= fail <= warn):
        errors.append(f"{label}: apt rates must be integers with 0 <= fail <= warn")
    text = workflow.read_text(encoding="utf-8")
    build_job = re.search(r"^  image-build:\n(.*?)(?=^  \S)", text, re.M | re.S)
    build_body = build_job.group(1) if build_job else ""
    for name in steps:
        if not re.search(rf"(?m)^\s+- name: {re.escape(name)}\s*$", build_body):
            errors.append(
                f"{label}: baseline step `{name}` is not an exact step name in the image-build job of ci.yml"
            )
    block = re.search(r"^  image-build-health:\n(.*?)(?=^  \S|\Z)", text, re.M | re.S)
    if block is None:
        return [*errors, f"{label}: ci.yml has no image-build-health job"]
    body = block.group(1)
    perms = re.search(
        r"(?m)^    permissions:[ \t]*(\S.*)?\n((?:      .*\n|[ \t]*\n)*)", body
    )
    granted: dict[str, str] = {}
    if perms is not None and not (perms.group(1) or "").strip():
        for raw in perms.group(2).splitlines():
            key, sep, value = raw.split("#", 1)[0].partition(":")
            if sep and key.strip():
                granted[key.strip()] = value.strip()
    if granted != {"contents": "read", "actions": "read"}:
        errors.append(
            f"{label}: image-build-health permissions must be exactly contents: read and "
            f"actions: read, got {granted or 'none'}"
        )
    if "tasks/py/ci_image_build_check.py" not in body:
        errors.append(
            f"{label}: image-build-health must run tasks/py/ci_image_build_check.py"
        )
    return errors


def check_ci_image_warnings(repo_root: Path) -> list[str]:
    """Image Build stays warning-clean by construction (the live run is `mise run ci:warnings`).

    Each rule removed one recurring CI warning: a buildx build with no exporter ("No output
    specified with docker-container driver"), actions/cache or buildkit-cache-dance saving
    BuildKit mount stores that are empty on this image path ("Path Validation Error"), and uv
    hardlinking across the cache mount's filesystem ("Failed to hardlink files"). Every
    build-push-action step and every docker build command is judged on its own.
    """
    label = "ci-image-warnings"
    ci = repo_root / ".github" / "workflows" / "ci.yml"
    dockerfile = repo_root / "docker" / "ubuntu" / "Dockerfile"
    if not ci.is_file() or not dockerfile.is_file():
        return [
            f"{label}: .github/workflows/ci.yml or docker/ubuntu/Dockerfile is missing"
        ]
    errors: list[str] = []
    code_lines = [
        line.split("#", 1)[0] for line in ci.read_text(encoding="utf-8").splitlines()
    ]
    code = "\n".join(code_lines)
    action_steps = [
        step
        for step in _workflow_steps(code_lines)
        if "uses: docker/build-push-action" in step
    ]
    if not action_steps:
        errors.append(f"{label}: ci.yml has no docker/build-push-action step")
    for step in action_steps:
        if "outputs: type=image,push=false" not in step:
            first = step.strip().splitlines()[0].strip()
            errors.append(
                f"{label}: the build-push-action step `{first}` needs `outputs: type=image,push=false` "
                "(buildx warns `No output specified with docker-container driver` otherwise)"
            )
    for needle in ("actions/cache", "buildkit-cache-dance"):
        if needle in code:
            errors.append(
                f"{label}: ci.yml uses {needle}; the mirror-fed image build leaves its BuildKit mount "
                "stores empty, so every save step warns `Path Validation Error` (the GHCR layer cache is the cache)"
            )
    for command in _joined_commands(code_lines):
        for args in _docker_builds(command):
            if not any(_BUILD_OUTPUT_FLAG.match(arg) for arg in args):
                errors.append(
                    f"{label}: ci.yml runs `{command.strip()}`; every build needs its own explicit "
                    "`--output`/`--load`/`--push` (e.g. `--output type=cacheonly`)"
                )
    phase1b_task = repo_root / "unix/home/.config/mise/tasks/container/phase1b"
    task_text = (
        phase1b_task.read_text(encoding="utf-8") if phase1b_task.is_file() else None
    )
    errors.extend(
        f"{label}: docker/ubuntu/Dockerfile: {problem} (the uv cache mount and the install target "
        "are different filesystems: `Failed to hardlink files`; it must be `copy`)"
        for problem in _uv_link_mode_errors(
            dockerfile.read_text(encoding="utf-8"), task_text
        )
    )
    return errors


def _joined_commands(lines: list[str]) -> list[str]:
    """Logical commands: backslash-continued lines joined into one."""
    commands: list[str] = []
    current = ""
    for line in lines:
        stripped = line.rstrip()
        if stripped.endswith("\\"):
            current += stripped[:-1] + " "
            continue
        commands.append(current + stripped)
        current = ""
    if current:
        commands.append(current)
    return commands


def check_image_build_cache(repo_root: Path) -> list[str]:
    """Pin the CI Image Build BuildKit layer cache against the eviction race.

    The gha backend's 10 GB LRU quota evicted blobs main's index still named, so
    the cache lives in GHCR. Readers get ``packages: read`` and never export; the
    one export job holds ``packages: write`` and runs only on a main push or a
    ``cache_export`` dispatch, with ``mode=max`` and ``ignore-error=true``
    (BuildKit honours ignore-error on cache-to only).
    """
    label = "image-build-cache"
    workflow = repo_root / ".github" / "workflows" / "ci.yml"
    if not workflow.is_file():
        return [f"{label}: .github/workflows/ci.yml is missing"]
    text = workflow.read_text(encoding="utf-8")
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip() == _IMAGE_BUILD_STEP]
    if len(starts) != 1:
        return [
            f"{label}: expected exactly one `{_IMAGE_BUILD_STEP}` step in ci.yml, found {len(starts)}"
        ]
    start = starts[0]
    indent = len(lines[start]) - len(lines[start].lstrip())
    step: dict[str, str] = {}
    for line in lines[start + 1 :]:
        stripped = line.strip()
        if stripped and len(line) - len(line.lstrip()) <= indent:
            break
        for key in ("cache-from", "cache-to"):
            if stripped.startswith(f"{key}:"):
                if key in step:
                    return [f"{label}: duplicate `{key}` in the image build step"]
                step[key] = stripped.split(":", 1)[1].strip()
    errors: list[str] = []
    want_from = f"type=registry,ref={_IMAGE_CACHE_REPO}:${{{{ matrix.scope }}}}"
    if step.get("cache-from") != want_from:
        errors.append(
            f"{label}: cache-from must read main's per-arch GHCR cache (`{want_from}`), "
            f"got `{step.get('cache-from')}`"
        )
    cache_to = step.get("cache-to", "")
    if not cache_to.startswith("${{ env.IMAGE_CACHE_EXPORT == 'true' && format(") or (
        not cache_to.endswith("|| '' }}")
    ):
        errors.append(
            f"{label}: cache-to must export only when IMAGE_CACHE_EXPORT is 'true', got `{cache_to}`"
        )
    match = re.search(r"format\('([^']*)'\s*,\s*matrix\.scope\s*\)", cache_to)
    opts = (
        dict(part.split("=", 1) for part in match.group(1).split(",") if "=" in part)
        if match
        else {}
    )
    for key, want in (
        ("type", "registry"),
        ("ref", f"{_IMAGE_CACHE_REPO}:{{0}}"),
        ("mode", "max"),
        ("image-manifest", "true"),
        ("oci-mediatypes", "true"),
        ("ignore-error", "true"),
    ):
        if opts.get(key) != want:
            errors.append(
                f"{label}: cache-to needs `{key}={want}`, got `{opts.get(key)}`"
            )
    code = [line.split("#", 1)[0].strip() for line in lines]
    if any("type=gha" in line for line in code):
        errors.append(
            f"{label}: ci.yml uses a type=gha cache; its 10 GB LRU quota evicts referenced blobs"
        )
    if code.count("packages: write") != 1:
        errors.append(
            f"{label}: `packages: write` must appear exactly once in ci.yml (the export job)"
        )
    reader = _workflow_job(text, "image-build") or ""
    exporter = _workflow_job(text, "image-build-export") or ""
    for job_id, body, perm, export, steps in (
        (
            "image-build",
            reader,
            "packages: read",
            "'false'",
            "steps: &image-build-steps",
        ),
        (
            "image-build-export",
            exporter,
            "packages: write",
            "'true'",
            "steps: *image-build-steps",
        ),
    ):
        if not body:
            errors.append(f"{label}: ci.yml has no `{job_id}` job")
            continue
        for needle in (perm, f"IMAGE_CACHE_EXPORT: {export}", steps):
            if needle not in body:
                errors.append(f"{label}: job `{job_id}` must carry `{needle}`")
    if reader and (
        "!(github.event_name == 'push' && github.ref == 'refs/heads/main')"
        not in reader
        or "!(github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main' && inputs.cache_export)"
        not in reader
    ):
        errors.append(
            f"{label}: job `image-build` must skip main pushes and cache_export dispatches"
        )
    if exporter and _IMAGE_EXPORT_IF not in exporter:
        errors.append(
            f"{label}: job `image-build-export` must run only on `{_IMAGE_EXPORT_IF}`"
        )
    if exporter and "name: Image Build (${{ matrix.platform }})" not in exporter:
        errors.append(
            f"{label}: job `image-build-export` must keep the `Image Build (<platform>)` name ci_metrics reads"
        )
    # The lock-step sync treats exactly the export legs' job names as advisory on main's push run (D155).
    sync_py = repo_root / "tasks" / "py" / "lockstep_sync.py"
    sync_text = sync_py.read_text(encoding="utf-8") if sync_py.is_file() else ""
    pinned = re.search(r"^CI_EXPORT_JOB_NAMES = \((.*)\)$", sync_text, re.M)
    want_names = sorted(
        f"Image Build ({p})" for p in re.findall(r"(?m)^ +- platform: (\S+)$", text)
    )
    if not pinned or sorted(re.findall(r'"([^"]+)"', pinned.group(1))) != want_names:
        errors.append(
            f"{label}: CI_EXPORT_JOB_NAMES in tasks/py/lockstep_sync.py must be exactly {want_names} "
            "(the image-build-export legs of ci.yml)"
        )
    scanner = _workflow_job(text, "image-cache-leak-scan") or ""
    for needle in (
        _IMAGE_SCAN_IF,
        "environment: image-cache-leak-scan",
        "packages: read",
        "tasks/py/ci_cache_leak_scan.py",
    ):
        if needle not in scanner:
            errors.append(f"{label}: job `image-cache-leak-scan` must carry `{needle}`")
    _, _, anchored_steps = reader.partition("steps: &image-build-steps")
    if "docker/login-action@" not in anchored_steps:
        errors.append(f"{label}: the anchored image build steps must log in to GHCR")
    return errors


_OPTIONAL_LOCKS_ENV = re.compile(
    r'^env\s*\{[^}]*\["GIT_OPTIONAL_LOCKS"\]\s*=\s*"0"', re.MULTILINE
)


def _strip_pkl_line_comments(text: str) -> str:
    return "\n".join(line.split("//", 1)[0] for line in text.splitlines())


def check_git_index_locks(
    repo_root: Path, *, now: float | None = None, max_age_s: int = 600
) -> list[str]:
    """Keep hk read-only git calls lock-free and name stale `index.lock` files in any worktree.

    hk's fail_fast kills in-flight steps; a killed `git status` used to leave a 0-byte
    index.lock that blocked every later commit (fixed by `GIT_OPTIONAL_LOCKS=0`, jdx/hk#1911).
    A lock older than ``max_age_s`` that no process has open is reported with its path.
    """
    errors: list[str] = []
    hk_pkl = repo_root / "hk.pkl"
    if hk_pkl.is_file() and not _OPTIONAL_LOCKS_ENV.search(
        _strip_pkl_line_comments(hk_pkl.read_text(encoding="utf-8"))
    ):
        errors.append(
            'git-index-locks: hk.pkl must keep top-level `env { ["GIT_OPTIONAL_LOCKS"] = "0" }` '
            "(fail_fast kills a step's `git status` mid-refresh and strands index.lock)"
        )
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    lsof = shutil.which("lsof")
    if lsof is None:
        # Without lsof a long-running git command is indistinguishable from a crashed one;
        # never block a push on a guess. The hk.pkl invariant above still applies.
        return errors
    try:
        out = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
    except OSError:
        return errors
    if out.returncode != 0:
        return errors
    common = Path(out.stdout.strip())
    if (
        not common.is_absolute()
    ):  # git < 2.31 has no --path-format; resolve it ourselves
        common = (repo_root / common).resolve()
    locks = [
        common / "index.lock",
        *sorted((common / "worktrees").glob("*/index.lock")),
    ]
    now = time.time() if now is None else now
    for lock in locks:
        try:
            age = now - lock.stat().st_mtime
        except OSError:
            continue
        if age < max_age_s:
            continue
        if subprocess.run(
            [lsof, "-t", str(lock)], capture_output=True, text=True, check=False
        ).stdout.strip():
            continue
        errors.append(
            f"git-index-locks: stale {lock} ({int(age)}s old, no process has it open); "
            f"check `lsof {lock}` and that no git command runs in that worktree, "
            f"then remove it: rm {lock}"
        )
    return errors


def check_main_checkout_on_main(repo_root: Path) -> tuple[list[str], str]:
    """The main checkout (the worktree whose git dir is the common dir) must sit on branch `main`.

    A branch-target review once left it on a detached HEAD at a `wt/*` branch and nobody noticed
    until `pr:land`. Works from any linked worktree: the main checkout is found through
    `git rev-parse --git-common-dir`. A host-state check, so CI and repo scope skip it.
    """
    if _live_host_skipped():
        return [], _skip_reason("skipped main-checkout-on-main (live host check)")
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)

    def git(*args: str, cwd: Path) -> str | None:
        try:
            p = subprocess.run(
                ["git", "-C", str(cwd), *args],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
                env=env,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return p.stdout.strip() if p.returncode == 0 else None

    common = git("rev-parse", "--git-common-dir", cwd=repo_root)
    if not common:
        return [], "skipped (not in a git repo)"
    common_dir = Path(common)
    if not common_dir.is_absolute():
        common_dir = repo_root / common_dir
    common_dir = common_dir.resolve()
    if git("rev-parse", "--is-bare-repository", cwd=common_dir) == "true":
        return [], "skipped (bare repository has no main checkout)"
    if common_dir.name != ".git":
        return [], f"skipped (unrecognised git common dir {common_dir.name!r})"
    main_root = common_dir.parent
    head = git("symbolic-ref", "-q", "HEAD", cwd=main_root)
    if head == "refs/heads/main":
        return [], "main checkout is on main"
    if head:
        actual = f"branch {head.removeprefix('refs/heads/')}"
    else:
        sha = git("rev-parse", "--short", "HEAD", cwd=main_root)
        if sha is None:
            return [], "skipped (cannot read the main checkout HEAD)"
        actual = f"detached HEAD at {sha}"
    return (
        [
            f"main-checkout-on-main: the main checkout ({main_root.name}) is on {actual}, not main; "
            "no agent may run git checkout/switch/reset there. Restore it from the main checkout "
            "once no agent uses it: git switch main"
        ],
        "",
    )


_ROADMAP_REMAINING = re.compile(r"remaining:", re.IGNORECASE)
_ROADMAP_SHIPPED = re.compile(r"\*\*Shipped|Shipped:", re.IGNORECASE)
_ROADMAP_EXTEND = re.compile(
    r"\b(?:extend|update|edit|fix|harden)\w*(?:\s+[^\s`]+){0,3}\s*$", re.IGNORECASE
)
_ROADMAP_ITEM = re.compile(r"^\s*(?:[-*+]|\d+\.)\s")
_ROADMAP_CODE = re.compile(r"`([^`\n]+)`")
_ROADMAP_BRACES = re.compile(r"\{([^{}]*)\}")
_ROADMAP_TASK = re.compile(r"^[a-z0-9][a-z0-9-]*(?::[a-z0-9][a-z0-9-]*)+$")
ROADMAP_TASK_DIRS = ("tasks", "unix/home/.config/mise/tasks")


def _expand_braces(token: str) -> list[str]:
    m = _ROADMAP_BRACES.search(token)
    if m is None:
        return [token]
    out: list[str] = []
    for alt in m.group(1).split(","):
        out.extend(_expand_braces(token[: m.start()] + alt + token[m.end() :]))
    return out


def _roadmap_path_candidates(token: str) -> list[tuple[str, list[str]]]:
    """Map one backticked token to (label, candidate repo paths); [] when it is not a path."""
    token = token.strip()
    if (
        not token
        or any(c.isspace() for c in token)
        or any(c in token for c in "*?$<>@")
    ):
        return []
    if _ROADMAP_TASK.match(token):  # mise task name, e.g. bootstrap:agy
        rel = token.replace(":", "/")
        return [(token, [f"{d}/{rel}" for d in ROADMAP_TASK_DIRS])]
    out: list[tuple[str, list[str]]] = []
    for path in _expand_braces(token):
        if "/" in path or re.search(r"\.[A-Za-z][A-Za-z0-9]*$", path):
            path = path.removeprefix("./").strip("/")
            if path:
                out.append((path, [path]))
    return out


def _roadmap_main_files(repo_root: Path) -> tuple[set[str], str] | None:
    """Tracked files on `main` (or origin/main, else HEAD) as repo-relative paths."""
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    for ref in ("main", "origin/main", "HEAD"):
        try:
            out = subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo_root),
                    "ls-tree",
                    "-r",
                    "--name-only",
                    "-z",
                    ref,
                ],
                capture_output=True,
                text=True,
                check=False,
                env=env,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):  # fmt: skip
            return None
        if out.returncode == 0:
            return {p for p in out.stdout.split("\0") if p}, ref
    return None


def find_roadmap_drift(text: str, files: set[str]) -> list[str]:
    """Return `ROADMAP.md:<line>` warnings for "Remaining:" text naming a path in ``files``.

    A list item is the bullet line plus its continuation lines; only text after the
    item's "Remaining:" marker is scanned, and scanning stops at the next
    "Shipped:" / "**Shipped" marker, so "Shipped:" paths never warn. A hit needs a
    backticked candidate containing "/" that is an exact tracked file path (bare
    basenames and directories never warn). A candidate preceded within ~3 words by
    extend/update/edit/fix/harden (case-insensitive) is an "extend an existing file"
    item and is not a hit.
    """
    lines = text.splitlines()
    items: list[list[int]] = []
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if (
            not items
            or not stripped
            or stripped.startswith("#")
            or _ROADMAP_ITEM.match(line)
        ):
            items.append([idx])
        else:
            items[-1].append(idx)
    warnings: list[str] = []
    for item in items:
        offset = 0
        starts: list[int] = []
        for idx in item:
            starts.append(offset)
            offset += len(lines[idx]) + 1
        joined = "\n".join(lines[i] for i in item)
        m = _ROADMAP_REMAINING.search(joined)
        if m is None:
            continue
        lineno = item[max(i for i, s in enumerate(starts) if s <= m.start())] + 1
        found: list[str] = []
        tail = joined[m.end() :]
        stop = _ROADMAP_SHIPPED.search(tail)
        if stop is not None:
            tail = tail[: stop.start()]
        for cm in _ROADMAP_CODE.finditer(tail):
            if _ROADMAP_EXTEND.search(tail[: cm.start()]):
                continue
            code = cm.group(1)
            for label, candidates in _roadmap_path_candidates(code):
                hit = next(
                    (c for c in candidates if "/" in c and c in files),
                    None,
                )
                if hit is not None and label not in found:
                    found.append(label if hit == label else f"{label} ({hit})")
        if found:
            warnings.append(
                f"roadmap-drift: ROADMAP.md:{lineno} lists as Remaining work that exists on main: "
                + ", ".join(f"`{f}`" for f in found)
                + "; move it to Shipped with the commit that landed it"
            )
    return warnings


def check_roadmap_drift(repo_root: Path) -> tuple[list[str], str]:
    """Warn-only: ROADMAP.md "Remaining:" lines must not name paths already on main."""
    roadmap = repo_root / "ROADMAP.md"
    if not roadmap.is_file():
        return [], "no ROADMAP.md"
    listed = _roadmap_main_files(repo_root)
    if listed is None:
        return [], "skipped: git ls-tree unavailable"
    files, ref = listed
    try:
        text = roadmap.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:  # fmt: skip
        return [], f"skipped: cannot read ROADMAP.md ({exc})"
    warnings = find_roadmap_drift(text, files)
    return warnings, f"no ROADMAP.md Remaining: entry names a path on {ref}"


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _mise_action_with_version(
    lines: list[str], uses_idx: int, key: str = "version"
) -> str | None:
    """Return `with.<key>` (default `version`) of the workflow step whose `uses:` is on `uses_idx`.

    Keys of a step mapping may come in any order, so this reads the whole step
    block and only accepts `<key>:` directly under that step's `with:`.
    """
    start = uses_idx
    while start >= 0 and not re.match(r"^\s*-\s", lines[start]):
        start -= 1
    if start < 0:
        return None
    item = re.match(r"^(\s*)-\s+", lines[start])
    assert item is not None
    item_indent, key_indent = len(item.group(1)), item.end()
    end = start + 1
    while end < len(lines) and (
        not lines[end].strip() or _indent(lines[end]) > item_indent
    ):
        end += 1
    block = lines[start:end]
    for i, row in enumerate(block):
        row_key = row[key_indent:] if i else row[item.end() :]
        if (i and _indent(row) != key_indent) or not re.match(
            r"with:\s*(?:#.*)?$", row_key
        ):
            continue
        child_indent = None
        for child in block[i + 1 :]:
            if not child.strip():
                continue
            if _indent(child) <= key_indent:
                break
            child_indent = child_indent or _indent(child)
            if _indent(child) != child_indent:
                continue
            m = re.match(
                rf"^\s*{re.escape(key)}:\s*['\"]?([0-9]{{4}}\.[0-9]+\.[0-9]+)", child
            )
            if m:
                return m.group(1)
    return None


PACKSLIP_NET_TIMEOUT = 20
PACKSLIP_DOWNLOAD_BUDGET = (
    30  # seconds per download; two downloads plus verify stay under 120s
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _packslip_fetch(url: str, dest: Path) -> None:
    """Download ``url`` to ``dest`` (HTTPS only); urllib/OS errors go to the caller."""
    if not url.startswith("https://"):
        raise ValueError(f"refusing non-HTTPS URL {url}")
    deadline = time.monotonic() + PACKSLIP_DOWNLOAD_BUDGET
    with urllib.request.urlopen(url, timeout=PACKSLIP_NET_TIMEOUT) as resp:
        chunks: list[bytes] = []
        while chunk := resp.read(1 << 16):
            chunks.append(chunk)
            if time.monotonic() > deadline:
                raise TimeoutError(f"download of {url} exceeded its time budget")
    dest.write_bytes(b"".join(chunks))


def check_packslip_mise_pin(
    repo_root: Path,
    *,
    fetch: Any = None,
    run: Any = None,
    cache_dir: Path | None = None,
) -> tuple[list[str], list[str]]:
    """Check that PACKSLIP_MISE_PIN signs the pinned mise release; return (errors, warnings).

    Offline part: both provisioning tasks carry a well-formed pin that agrees. Online part:
    fetch the pinned mise release's packslip bundle and the pinned packslip binary (sha256
    checked), then run `packslip verify --pin`. A missing network downgrades to a warning;
    a 404 bundle, a digest mismatch or a failed verify is an error.
    """
    fetch = fetch or _packslip_fetch
    run = run or subprocess.run
    errors: list[str] = []
    warnings: list[str] = []
    vm_text = (repo_root / "tasks" / "vm" / "up").read_text(encoding="utf-8")
    pc_text = (repo_root / "tasks" / "pc" / "up").read_text(encoding="utf-8")

    def var(text: str, name: str, pattern: str) -> str | None:
        m = re.search(rf'^{name}="({pattern})"', text, re.MULTILINE)
        return m.group(1) if m else None

    mise_ver = var(pc_text, "MISE_VER", r"[0-9]{4}\.[0-9]+\.[0-9]+")
    pins = {
        "tasks/vm/up": var(vm_text, "PACKSLIP_MISE_PIN", r"ps1_[a-z0-9]{26}"),
        "tasks/pc/up": var(pc_text, "PACKSLIP_MISE_PIN", r"ps1_[a-z0-9]{26}"),
    }
    for rel, found in pins.items():
        if found is None:
            errors.append(
                f"packslip-mise-pin: {rel} lacks a well-formed PACKSLIP_MISE_PIN (ps1_ + 26 chars)"
            )
    if mise_ver is None:
        errors.append("packslip-mise-pin: tasks/pc/up lacks MISE_VER")
    if len({p for p in pins.values() if p}) > 1:
        errors.append(
            f"packslip-mise-pin: PACKSLIP_MISE_PIN differs between tasks: {pins}"
        )
    if errors or mise_ver is None:
        return errors, warnings
    pin = pins["tasks/pc/up"] or ""

    machine = platform.machine().lower()
    if sys.platform == "linux" and machine in {"x86_64", "amd64"}:
        os_arch, src, sha_var = "linux-x64", pc_text, "PACKSLIP_SHA256_LINUX_X64"
    elif sys.platform == "darwin" and machine in {"arm64", "aarch64"}:
        os_arch, src, sha_var = "darwin-arm64", vm_text, "PACKSLIP_SHA256_MACOS_ARM64"
    else:
        warnings.append(
            f"WARNING packslip-mise-pin: skipped signer verification on {sys.platform}/{machine} "
            "(no pinned packslip binary for this platform)"
        )
        return errors, warnings
    packslip_ver = var(src, "PACKSLIP_VER", r"v[0-9]+\.[0-9]+\.[0-9]+")
    packslip_sha = var(src, sha_var, r"[a-f0-9]{64}")
    if not packslip_ver or not packslip_sha:
        errors.append(
            f"packslip-mise-pin: missing PACKSLIP_VER or {sha_var} in provisioning task"
        )
        return errors, warnings

    root = cache_dir or (
        Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        / "dotfiles-v2-doctor"
    )
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        binary = root / f"packslip-{packslip_ver}-{os_arch}-{packslip_sha[:12]}"
        if binary.is_file() and _sha256_file(binary) == packslip_sha:
            binary.chmod(0o755)
        else:
            tmp = binary.with_suffix(f".{os.getpid()}.part")
            try:
                fetch(
                    "https://github.com/jdx/packslip/releases/download/"
                    f"{packslip_ver}/packslip-{packslip_ver}-{os_arch}",
                    tmp,
                )
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    errors.append(
                        f"packslip-mise-pin: packslip {packslip_ver} has no {os_arch} release asset "
                        "(PACKSLIP_VER is wrong)"
                    )
                    return errors, warnings
                raise
            if _sha256_file(tmp) != packslip_sha:
                tmp.unlink(missing_ok=True)
                errors.append(
                    f"packslip-mise-pin: downloaded packslip {packslip_ver} does not match {sha_var}"
                )
                return errors, warnings
            tmp.chmod(0o755)
            tmp.replace(binary)
        bundle = root / f"mise-{mise_ver}.{os.getpid()}.sigstore.json"
        try:
            fetch(
                f"https://github.com/jdx/mise/releases/download/v{mise_ver}/packslip.sigstore.json",
                bundle,
            )
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                errors.append(
                    f"packslip-mise-pin: mise v{mise_ver} publishes no packslip.sigstore.json, "
                    "so `packslip install github.com/jdx/mise` cannot succeed"
                )
                return errors, warnings
            raise
    except (
        urllib.error.URLError,
        TimeoutError,
        OSError,
        http.client.HTTPException,
    ) as exc:
        warnings.append(
            "WARNING packslip-mise-pin: skipped signer verification "
            f"(network or cache unavailable: {type(exc).__name__})"
        )
        return errors, warnings

    try:
        try:
            proc = run(
                [str(binary), "verify", str(bundle), "--pin", pin],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        finally:
            bundle.unlink(missing_ok=True)
    except subprocess.TimeoutExpired:
        warnings.append(
            "WARNING packslip-mise-pin: skipped signer verification (packslip verify timed out)"
        )
        return errors, warnings
    except OSError as exc:
        errors.append(f"packslip-mise-pin: cannot execute pinned packslip: {exc}")
        return errors, warnings
    head = (proc.stdout or "").splitlines()[:1]
    want = f"ok: github.com/jdx/mise {mise_ver} "
    if proc.returncode != 0:
        detail = (
            (proc.stderr or proc.stdout or "").strip().splitlines() or ["no output"]
        )[0]
        errors.append(
            f"packslip-mise-pin: PACKSLIP_MISE_PIN {pin} does not verify mise v{mise_ver}: {detail}"
        )
    elif not head or not head[0].startswith(want):
        errors.append(
            f"packslip-mise-pin: bundle does not describe github.com/jdx/mise {mise_ver}: {head}"
        )
    return errors, warnings


def _json5_without_comments(text: str) -> str:
    """Drop // and /* */ comments while keeping string literals (renovate.json5 is JSON5)."""
    out: list[str] = []
    i, n = 0, len(text)
    quote: str | None = None
    while i < n:
        ch = text[i]
        if quote is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            out.append(ch)
            i += 1
            continue
        if text.startswith("//", i):
            end = text.find("\n", i)
            i = n if end < 0 else end
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _renovate_ignore_paths(text: str) -> list[str] | None:
    """The strings of renovate.json5's top-level ignorePaths array, or None when absent.

    Renovate honours only the repo-scoped key, and JSON5 keeps the last duplicate, so the last
    depth-1 occurrence wins; a packageRule-scoped or commented key must not be read. Both the
    bare and the quoted key spelling are valid JSON5.
    """
    code = _json5_without_comments(text)
    bare_key = re.compile(r"ignorePaths\s*:\s*\[")
    after_key = re.compile(r"\s*:\s*\[")
    depth = 0
    starts: list[int] = []
    i = 0
    while i < len(code):
        ch = code[i]
        if ch in "\"'":
            end = i + 1
            while end < len(code):
                if code[end] == "\\":
                    end += 2
                    continue
                if code[end] == ch:
                    break
                end += 1
            token = code[i + 1 : end]
            match = after_key.match(code, end + 1) if token == "ignorePaths" else None
            if depth == 1 and match is not None:
                starts.append(match.end())
                depth += 1
                i = match.end()
                continue
            i = end + 1
            continue
        if ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
        elif (
            depth == 1
            and code.startswith("ignorePaths", i)
            and (i == 0 or not (code[i - 1].isalnum() or code[i - 1] in "_-"))
        ):
            match = bare_key.match(code, i)
            if match is not None:
                starts.append(match.end())
                depth += 1
                i = match.end()
                continue
        i += 1
    if not starts:
        return None
    start = starts[-1]
    depth = 1
    in_str = False
    esc = False
    end = start
    while end < len(code):
        ch = code[end]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                break
        end += 1
    return re.findall(r"""["']([^"']+)["']""", code[start:end])


def _renovate_glob_match(path: str, pattern: str) -> bool:
    """Match a repo-relative path against a Renovate (minimatch) glob.

    `*` matches within one path segment only; `**` matches zero or more whole segments.
    """
    segments = path.split("/")
    parts = pattern.split("/")

    def match(pi: int, si: int) -> bool:
        while pi < len(parts):
            if parts[pi] == "**":
                return any(match(pi + 1, k) for k in range(si, len(segments) + 1))
            if si >= len(segments) or not fnmatch.fnmatchcase(segments[si], parts[pi]):
                return False
            pi += 1
            si += 1
        return si == len(segments)

    return match(0, 0)


def _renovate_ignores(path: str, patterns: list[str]) -> bool:
    """Mirror Renovate's ignore: a pattern ignores by plain substring or by minimatch glob."""
    return any(
        path.find(pattern) >= 0 or _renovate_glob_match(path, pattern)
        for pattern in patterns
    )


def check_renovate_canary_ignores(repo_root: Path) -> list[str]:
    """Renovate never manages a doctor canary.

    Each tree under tests/fixtures/doctor-canaries/ is a known-bad repo that the canary runner
    (hk step check-canaries) feeds to a check, so a dependency bot rewriting one would rewrite the
    very fact the canary asserts. The shared Renovate preset deliberately disables
    :ignoreModulesAndTests, and ignorePaths does not merge upstream, so .github/renovate.json5's
    own ignorePaths list is the repo's whole policy and must cover every canary.
    """
    label = "renovate-canary-ignores"
    renovate = repo_root / ".github" / "renovate.json5"
    canaries = repo_root / "tests" / "fixtures" / "doctor-canaries"
    if not renovate.is_file():
        return [f"{label}: .github/renovate.json5 is missing"]
    if not canaries.is_dir():
        return [f"{label}: tests/fixtures/doctor-canaries is missing"]
    patterns = _renovate_ignore_paths(renovate.read_text(encoding="utf-8"))
    if patterns is None:
        return [f"{label}: .github/renovate.json5 has no ignorePaths"]
    errors: list[str] = []
    for tree in sorted(p for p in canaries.iterdir() if p.is_dir()):
        if not any(p.is_file() for p in (tree / "tree").rglob("*")):
            # A missing or misnamed tree/ would otherwise pass silently.
            errors.append(
                f"{label}: tests/fixtures/doctor-canaries/{tree.name}/tree has no files"
            )
            continue
        # Every committed file must be ignored, not one representative sample: a pattern like
        # .../canary/**/*.yml would otherwise leave the tree's non-YAML files managed.
        for path in sorted(p for p in (tree / "tree").rglob("*") if p.is_file()):
            rel = path.relative_to(repo_root).as_posix()
            if not _renovate_ignores(rel, patterns):
                errors.append(
                    f"{label}: {rel} is not covered by ignorePaths"
                    f" ({', '.join(patterns) or 'empty'})"
                )
    return errors


def check_mise_version_parity(repo_root: Path) -> list[str]:
    """Verify pinned mise versions match across Dockerfile, vm:up, pc:up, env:doctor, CI workflows, AGENTS.md, and configs."""
    errors: list[str] = []
    observed: dict[str, str] = {}
    floors: dict[str, str] = {}

    dockerfile = repo_root / "docker" / "ubuntu" / "Dockerfile"
    if dockerfile.is_file():
        m = re.search(
            r"FROM\s+(?:ghcr\.io/jdx|jdxcode)/mise:([0-9]+\.[0-9]+\.[0-9]+)@",
            dockerfile.read_text(encoding="utf-8"),
        )
        if m:
            observed["docker/ubuntu/Dockerfile"] = m.group(1)
        else:
            errors.append(
                "mise-version-parity: missing pinned mise image in docker/ubuntu/Dockerfile"
            )

    vm_up = repo_root / "tasks" / "vm" / "up"
    if vm_up.is_file():
        m = re.search(
            r'^MISE_VER="([0-9]+\.[0-9]+\.[0-9]+)"',
            vm_up.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        if m:
            observed["tasks/vm/up"] = m.group(1)
        else:
            errors.append("mise-version-parity: missing MISE_VER in tasks/vm/up")

    pc_up = repo_root / "tasks" / "pc" / "up"
    if pc_up.is_file():
        pc_text = pc_up.read_text(encoding="utf-8")
        m = re.search(r'^MISE_VER="([0-9]+\.[0-9]+\.[0-9]+)"', pc_text, re.MULTILINE)
        if m:
            observed["tasks/pc/up"] = m.group(1)
        else:
            errors.append("mise-version-parity: missing MISE_VER in tasks/pc/up")
        if vm_up.is_file():
            pin_re = re.compile(r'^PACKSLIP_MISE_PIN="(ps1_[a-z0-9]+)"', re.MULTILINE)
            vm_pin = pin_re.search(vm_up.read_text(encoding="utf-8"))
            pc_pin = pin_re.search(pc_text)
            if not vm_pin or not pc_pin:
                errors.append(
                    "mise-version-parity: missing PACKSLIP_MISE_PIN in tasks/vm/up or tasks/pc/up"
                )
            elif vm_pin.group(1) != pc_pin.group(1):
                errors.append(
                    "mise-version-parity: PACKSLIP_MISE_PIN skew between tasks/vm/up "
                    f"({vm_pin.group(1)}) and tasks/pc/up ({pc_pin.group(1)})"
                )

    workflows_dir = repo_root / ".github" / "workflows"
    if workflows_dir.is_dir():
        for wf in sorted(workflows_dir.glob("*.y*ml")):
            lines = wf.read_text(encoding="utf-8").splitlines()
            for idx, line in enumerate(lines):
                if "jdx/mise-action@" not in line:
                    continue
                found = _mise_action_with_version(lines, idx)
                rel = f"{wf.relative_to(repo_root)}:{idx + 1}"
                if found:
                    observed[rel] = found
                else:
                    errors.append(
                        f"mise-version-parity: {rel} uses jdx/mise-action without a pinned `version:`"
                    )
                # mise-action's own floor (jdx/mise#17206): it must equal the config floors below.
                floor = _mise_action_with_version(lines, idx, "min_version")
                if floor:
                    floors[f"{rel} min_version"] = floor
                else:
                    errors.append(
                        f"mise-version-parity: {rel} uses jdx/mise-action without `min_version:`"
                    )

    agents_md = repo_root / "AGENTS.md"
    if agents_md.is_file():
        for ver in sorted(
            set(
                re.findall(
                    r"mise[ :]([0-9]{4}\.[0-9]+\.[0-9]+)",
                    agents_md.read_text(encoding="utf-8"),
                )
            )
        ):
            observed[f"AGENTS.md ({ver})"] = ver

    skill_md = (
        repo_root
        / "unix"
        / "home"
        / ".agents"
        / "skills"
        / "mise-bootstrap-ops"
        / "SKILL.md"
    )
    if skill_md.is_file():
        for ver in sorted(
            set(
                re.findall(
                    r"mise[ :]([0-9]{4}\.[0-9]+\.[0-9]+)",
                    skill_md.read_text(encoding="utf-8"),
                )
            )
        ):
            observed[f"mise-bootstrap-ops/SKILL.md ({ver})"] = ver

    pc_doctor = repo_root / "tasks" / "pc" / "doctor"
    if pc_doctor.is_file():
        pc_doctor_text = re.sub(
            r"(?m)^\s*#.*$", "", pc_doctor.read_text(encoding="utf-8")
        )
        if re.search(r"[0-9]{4}\.[0-9]+\.[0-9]+", pc_doctor_text):
            errors.append(
                "mise-version-parity: tasks/pc/doctor hardcodes a mise version; derive it from MISE_VER in tasks/pc/up"
            )
        elif not (
            re.search(
                r"\$\(mise --version\)\s*==[^\n]*EXPECTED_MISE_VER", pc_doctor_text
            )
            and re.search(r"EXPECTED_MISE_VER=%q", pc_doctor_text)
            and re.search(r"(?<![A-Z_])MISE_VER=", pc_doctor_text)
        ):
            errors.append(
                "mise-version-parity: tasks/pc/doctor must compare `mise --version` to EXPECTED_MISE_VER, exported from MISE_VER in tasks/pc/up"
            )

    env_doctor = repo_root / "tasks" / "env" / "doctor"
    if env_doctor.is_file():
        ed_text = env_doctor.read_text(encoding="utf-8")
        ed_vers = re.findall(r'"([0-9]{4}\.[0-9]+\.[0-9]+)"', ed_text)
        if not ed_vers:
            errors.append(
                "mise-version-parity: missing mise version check in tasks/env/doctor"
            )
        elif len(set(ed_vers)) != 1:
            errors.append(
                f"mise-version-parity: inconsistent versions in tasks/env/doctor: {sorted(set(ed_vers))}"
            )
        else:
            floors["tasks/env/doctor"] = ed_vers[0]

    for rel_toml in ("mise.toml", "unix/home/.config/mise/config.toml"):
        p = repo_root / rel_toml
        if p.is_file():
            data = tomllib.loads(p.read_text(encoding="utf-8"))
            mv = data.get("min_version")
            if isinstance(mv, str) and mv:
                floors[rel_toml] = mv
            else:
                errors.append(f"mise-version-parity: missing min_version in {rel_toml}")

    # Installed pins must all agree; the floors must agree with each other and
    # never exceed the installed pin (a floor can only rise after every
    # environment runs the binary, so the pin may lead the floor).
    if len(set(observed.values())) > 1:
        summary = ", ".join(f"{k}={v}" for k, v in sorted(observed.items()))
        errors.append(f"mise-version-parity: version skew detected: {summary}")
    if len(set(floors.values())) > 1:
        summary = ", ".join(f"{k}={v}" for k, v in sorted(floors.items()))
        errors.append(f"mise-version-parity: floor skew detected: {summary}")
    if observed and floors:

        def _key(v: str) -> tuple[int, ...]:
            return tuple(int(x) for x in v.split("."))

        installed = min(observed.values(), key=_key)
        for where, floor in sorted(floors.items()):
            if _key(floor) > _key(installed):
                errors.append(
                    f"mise-version-parity: floor above the installed pin: {where}={floor} > {installed}"
                )
    return errors


def _load_mise_registry_map() -> dict[str, list[tuple[str, list[str]]]]:
    out = subprocess.check_output(["mise", "registry"], text=True, timeout=15)
    by_backend: dict[str, list[tuple[str, list[str]]]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        short = parts[0]
        backends = parts[1:]
        for backend in backends:
            backend_norm = backend.split("[", 1)[0].lower()
            if backend_norm:
                by_backend.setdefault(backend_norm, []).append((short, backends))
    return by_backend


# Env vars that make Claude Code skip feature-flag fetching (code.claude.com/docs/en/env-vars#features-that-need-feature-flag-fetching),
# plus CLAUDE_CODE_DISABLE_SHIP. Set globally they silently remove /ship and /steward, so they may only be scoped to a single command.
_FLAG_FETCH_KILLERS = frozenset(
    {
        "CLAUDE_CODE_DISABLE_FEATURE_FLAGS",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
        "CLAUDE_CODE_DISABLE_SHIP",
        "DISABLE_GROWTHBOOK",
        "DISABLE_TELEMETRY",
        "DO_NOT_TRACK",
    }
)


# Keep shell words intact so quoted and escaped separators stay inside their command.
_SHELL_STARTUP_TOKENS = re.compile(
    r"""(?:\\.|'[^']*'|"(?:\\.|[^"\\])*"|[^\s;&|'"\\])+|[;&|]+|\S"""
)
_SHELL_STARTUP_FLAG_FALLBACK = re.compile(
    r"(?:^|\s)(" + "|".join(sorted(_FLAG_FETCH_KILLERS)) + r")="
)


def _shell_startup_flag_names(line: str) -> set[str]:
    segments: list[str] = []
    start = 0
    end = len(line)
    for match in _SHELL_STARTUP_TOKENS.finditer(line):
        token = match[0]
        if token.startswith("#"):
            end = match.start()
            break
        if token[0] in ";&|":
            segments.append(line[start : match.start()])
            start = match.end()
    segments.append(line[start:end])

    names: set[str] = set()
    for segment in segments:
        try:
            words = shlex.split(segment)
        except ValueError:
            # A physical line may end inside a multiline value. Check the raw text.
            names.update(_SHELL_STARTUP_FLAG_FALLBACK.findall(line))
            names.update(_SHELL_STARTUP_FLAG_FALLBACK.findall(segment))
            continue
        if words[:1] == ["export"]:
            assignments = words[1:]
        elif words[:2] in (["declare", "-x"], ["typeset", "-x"]):
            assignments = words[2:]
        elif all(re.match(r"[a-zA-Z_][a-zA-Z0-9_]*=", word) for word in words):
            # Bare assignments may be exported by allexport or an attribute set
            # in an earlier sourced file. Command-prefix assignments stay scoped.
            assignments = words
        else:
            continue
        names.update(
            _FLAG_FETCH_KILLERS
            & {word.partition("=")[0] for word in assignments if "=" in word}
        )
    return names


def _check_flag_fetch_env(
    repo_root: Path,
    mise_dir: Path,
    malformed_configs: set[Path] | None = None,
) -> list[str]:
    """Reject global [env] / Dockerfile ENV entries that turn off Claude Code feature-flag fetching."""
    errors: list[str] = []
    msg = (
        "it disables Claude Code feature-flag fetching and removes /ship and /steward from every new session "
        "(scope it per command)"
    )
    # Global env files: user config*.toml, conf.d/<topic>/mise.toml fragments, and repo-root/doctor mise configs.
    try:
        global_paths = _mise_config_files().global_config_paths(
            mise_dir, environments=True
        )
    except (OSError, ValueError) as exc:
        errors.append(f"config-hygiene: {mise_dir}: cannot list mise configs: {exc}")
        global_paths = []
    try:
        project_paths = _mise_config_files().project_config_paths(repo_root)
    except (OSError, ValueError) as exc:
        errors.append(
            f"config-hygiene: {repo_root / 'mise'}: cannot list project mise configs: {exc}"
        )
        project_paths = []
    env_files = {
        *global_paths,
        *mise_dir.glob("conf.d/**/mise.toml"),
        *mise_dir.glob("conf.d/*.toml"),
        *repo_root.glob("mise.toml"),
        *repo_root.glob("mise.*.toml"),
        *repo_root.glob(".mise.toml"),
        *repo_root.glob(".mise.*.toml"),
        *project_paths,
        *repo_root.glob("mise/doctor/mise.toml"),
    }
    for env_file in sorted(f for f in env_files if f.is_file()):
        rel = env_file.relative_to(repo_root).as_posix()
        try:
            cfg = tomllib.loads(env_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            errors.append(
                f"config-hygiene: {rel}: cannot parse for [env] flag-fetch check: {exc}"
            )
            if malformed_configs is not None:
                malformed_configs.add(env_file)
            continue
        env_tbl = cfg.get("env")
        settings = cfg.get("settings")
        py_settings = settings.get("python") if isinstance(settings, dict) else None
        uv_auto = (
            py_settings.get("uv_venv_auto", False)
            if isinstance(py_settings, dict)
            else False
        )
        if (
            isinstance(env_tbl, dict)
            and str(env_tbl.get("MISE_PYTHON_UV_VENV_AUTO", "false")).lower() != "false"
        ):
            uv_auto = env_tbl["MISE_PYTHON_UV_VENV_AUTO"]
        if uv_auto not in (False, "false"):
            errors.append(
                f"config-hygiene: {rel} sets python.uv_venv_auto = {uv_auto!r}; it puts the checkout's .venv/bin on "
                "PATH, so /ship and /steward refuse to watch PRs (use `uv run` or .venv/bin/python in tasks)"
            )
        if (
            isinstance(env_tbl, dict)
            and isinstance(env_tbl.get("_"), dict)
            and "python" in env_tbl["_"]
        ):
            errors.append(
                f"config-hygiene: {rel} [env] _.python.venv activates a venv on PATH; /ship and /steward refuse to "
                "watch PRs with a checkout dir on PATH (scope it to a task env instead)"
            )
        if isinstance(env_tbl, dict):
            for name in sorted(_FLAG_FETCH_KILLERS & set(env_tbl)):
                # mise `[env] NAME = false` unsets an inherited value, which is the safe direction.
                if env_tbl[name] is False:
                    continue
                errors.append(f"config-hygiene: {rel} [env] sets {name}; {msg}")
    # Only ENV instructions persist into containers (RUN-scoped `NAME=1 cmd` is fine); both `ENV K=V` and `ENV K V`.
    for dockerfile in sorted(repo_root.glob("docker/**/Dockerfile*")):
        try:
            text = dockerfile.read_text(encoding="utf-8")
        except OSError:
            continue
        logical = re.sub(
            r"\\\n",
            " ",
            "\n".join(
                ln for ln in text.splitlines() if not ln.lstrip().startswith("#")
            ),
        )
        env_lines = [
            ln.strip()[4:]
            for ln in logical.splitlines()
            if re.match(r"ENV\s", ln.strip(), re.IGNORECASE)
        ]
        keys: set[str] = set()
        for ln in env_lines:
            try:
                args = shlex.split(ln)
            except ValueError:
                args = ln.split()
            if not args:
                continue
            # `ENV K=V K2="a b"` sets only the keys; legacy `ENV K V` sets the first word.
            keys |= (
                {a.split("=", 1)[0] for a in args if "=" in a}
                if "=" in args[0]
                else {args[0]}
            )
        for name in sorted(keys & _FLAG_FETCH_KILLERS):
            errors.append(
                f"config-hygiene: {dockerfile.relative_to(repo_root).as_posix()} sets {name}; {msg}"
            )
    home = repo_root / "unix" / "home"
    shell_files = {
        *home.glob(".zshenv"),
        *home.glob(".config/zsh/**/*"),
        *mise_dir.glob("assets/**/*.sh"),
    }
    for sh_file in sorted(f for f in shell_files if f.is_file()):
        try:
            lines = sh_file.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        names = {name for line in lines for name in _shell_startup_flag_names(line)}
        for name in sorted(names):
            errors.append(
                f"config-hygiene: {sh_file.relative_to(repo_root).as_posix()} exports {name}; {msg}"
            )
    return errors


# Directories every target already has (or an installed package owns), so a [bootstrap.files] entry
# inside one needs no declaration.
_BOOTSTRAP_STANDARD_PARENTS = frozenset(
    {
        "/etc",
        "/etc/apt/apt.conf.d",
        "/etc/modules-load.d",
        "/etc/profile.d",
        "/etc/sysctl.d",
        "/etc/systemd/system",
        "/usr/local/bin",
        "/usr/local/sbin",
        "~",
        "~/.config",
        "~/.local/bin",
        # Created by the sudo, zsh and ufw packages, which apply before files.
        "/etc/sudoers.d",
        "/etc/zsh",
        "/etc/ufw",
    }
)


def _bootstrap_scope(entry: object) -> tuple[frozenset[str] | None, str]:
    """`(os selector or None for every OS, phase)` of a [bootstrap.files|directories] entry."""
    if not isinstance(entry, dict):
        return None, ""
    raw_os = entry.get("os")
    selector = (
        frozenset([raw_os])
        if isinstance(raw_os, str)
        else frozenset(str(o) for o in raw_os)
        if isinstance(raw_os, list)
        else None
    )
    return selector, str(entry.get("phase", ""))


_LEASE_WRAPPER_EXEMPT = frozenset({"claude"})


def _check_guest_lease_wrappers(repo_root: Path, mise_dir: Path) -> list[str]:
    """Every guest tool that reads the GitHub lease is a wrapper in each guest layer.

    The lease is never exported, so a tool that needs it (gh, pinact) runs through a script in
    `unix/home/.config/agent-secrets/bin`. That script only wins when `[dotfiles]` links it and both guest
    layers (container and VM) declare `[wrappers.<name>]` and keep mise from shimming the name; a missing piece
    leaves the guest tool unauthenticated, which is how pinact hit the 60-call GitHub limit. `claude` is a
    launcher for another login and is exempt.
    """
    bin_dir = repo_root / "unix" / "home" / ".config" / "agent-secrets" / "bin"
    if not bin_dir.is_dir():
        return []
    names = sorted(
        p.name
        for p in bin_dir.iterdir()
        if p.is_file() and p.name not in _LEASE_WRAPPER_EXEMPT
    )
    layers: dict[str, dict[str, Any]] = {}
    for layer in ("config.toml", "config.container.toml", "config.vm.toml"):
        try:
            layers[layer] = tomllib.loads(
                (mise_dir / layer).read_text(encoding="utf-8")
            )
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            # A missing layer is not listed by global config discovery, so nothing else would report it.
            return [
                f"config-hygiene: {layer} cannot be read ({type(exc).__name__}); the guest lease wrapper "
                "checks did not run"
            ]
    errors: list[str] = []
    dotfiles = layers["config.toml"].get("dotfiles")
    for name in names:
        target = f"~/.config/agent-secrets/bin/{name}"
        if not isinstance(dotfiles, dict) or target not in dotfiles:
            errors.append(
                f"config-hygiene: config.toml [dotfiles] does not link {target}; the guest never gets the wrapper"
            )
        for layer in ("config.container.toml", "config.vm.toml"):
            cfg = layers[layer]
            wrappers = cfg.get("wrappers")
            entry = wrappers.get(name) if isinstance(wrappers, dict) else None
            command = entry.get("command") if isinstance(entry, dict) else None
            if not isinstance(command, str) or not command.endswith(
                f"/.config/agent-secrets/bin/{name}"
            ):
                errors.append(
                    f"config-hygiene: {layer} has no [wrappers.{name}] running {target}; mise exec "
                    f"would reach the unauthenticated {name}"
                )
            settings = cfg.get("settings")
            excluded = settings.get("shims") if isinstance(settings, dict) else None
            excluded = excluded.get("exclude") if isinstance(excluded, dict) else None
            if not isinstance(excluded, list) or name not in excluded:
                errors.append(
                    f"config-hygiene: {layer} [settings] shims.exclude omits {name!r}; a mise shim "
                    f"would shadow the lease wrapper (arrays replace across layers, so repeat every name)"
                )
    return errors


def _leased_github_app_repos(agents: dict[str, Any]) -> tuple[list[str], list[str]]:
    leases = agents.get("leases")
    if not isinstance(leases, dict):
        return (
            [],
            [
                "config-hygiene: unix/home/.config/fnox/agents.toml missing [leases] table"
            ],
        )
    repos: list[str] = []
    errors: list[str] = []
    for lease_name, lease in leases.items():
        if not isinstance(lease, dict) or lease.get("type") != "github-app":
            continue
        raw_repos = lease.get("repositories")
        if not isinstance(raw_repos, list) or not all(
            isinstance(repo, str) and repo for repo in raw_repos
        ):
            errors.append(
                f"config-hygiene: unix/home/.config/fnox/agents.toml "
                f"[leases.{lease_name}].repositories must be a list of non-empty strings"
            )
            continue
        repos.extend(raw_repos)
    return repos, errors


def _allowed_github_api_paths(
    cfg: dict[str, Any], name: str
) -> tuple[set[str], list[str]]:
    proxy = cfg.get("proxy")
    rules = proxy.get("rules") if isinstance(proxy, dict) else None
    if not isinstance(rules, list):
        return (
            set(),
            [
                f"config-hygiene: unix/home/.config/fnox/land/{name} missing [[proxy.rules]] list"
            ],
        )
    allowed: set[str] = set()
    errors: list[str] = []
    for idx, rule in enumerate(rules):
        if not isinstance(rule, dict) or rule.get("domain") != "api.github.com":
            continue
        raw_paths = rule.get("paths")
        if not isinstance(raw_paths, list) or not all(
            isinstance(path, str) and path for path in raw_paths
        ):
            errors.append(
                f"config-hygiene: unix/home/.config/fnox/land/{name} "
                f"proxy.rules[{idx}].paths must be a list of non-empty strings"
            )
            continue
        allowed.update(raw_paths)
    return allowed, errors


def _check_guest_land_paths(repo_root: Path) -> list[str]:
    """Every leased repository in agents.toml must be allowed in guest landing proxy rules."""
    fnox_dir = repo_root / "unix" / "home" / ".config" / "fnox"
    agents_path = fnox_dir / "agents.toml"
    if not agents_path.is_file():
        return []
    try:
        agents = tomllib.loads(agents_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return [
            f"config-hygiene: unix/home/.config/fnox/agents.toml cannot be read ({type(exc).__name__}); "
            "guest land path checks did not run"
        ]
    repos, errors = _leased_github_app_repos(agents)
    expected = {"/graphql", *(f"/repos/ray-manaloto/{repo}" for repo in repos)}
    for name in ("guest-linux.toml", "guest-vm.toml"):
        land_path = fnox_dir / "land" / name
        try:
            cfg = tomllib.loads(land_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            errors.append(
                f"config-hygiene: unix/home/.config/fnox/land/{name} cannot be read ({type(exc).__name__}); "
                "guest land path checks did not run"
            )
            continue
        daemon_cfg = cfg.get("daemon")
        if not isinstance(daemon_cfg, dict) or daemon_cfg.get("enabled") is not False:
            errors.append(
                f"config-hygiene: unix/home/.config/fnox/land/{name} must set [daemon] enabled = false "
                "(rotating mounted lease must bypass fnox daemon cache)"
            )
        allowed, path_errors = _allowed_github_api_paths(cfg, name)
        errors.extend(path_errors)
        missing = sorted(expected - allowed)
        if missing:
            errors.append(
                f"config-hygiene: unix/home/.config/fnox/land/{name} api.github.com proxy rule "
                f"is missing paths {', '.join(missing)}"
            )
    return errors


def _check_bootstrap_file_parents(
    repo_root: Path, config_paths: list[Path]
) -> list[str]:
    """mise creates no missing parent for a [bootstrap.files] target (apply fails with ENOENT).

    Every file's parent must be a standard directory or be declared in [bootstrap.directories] (or be an
    ancestor of a declared directory, which mise creates like `mkdir -p`). A declaration only counts for a
    file on the same OS and in the same phase. Declarations are pooled across configs because the container
    phases and the pc config layer on one another.
    """
    files: list[tuple[str, str, frozenset[str] | None, str]] = []
    declared: list[tuple[str, frozenset[str] | None, str]] = []
    for cfg_file in config_paths:
        try:
            data = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            continue  # reported by the caller
        boot = data.get("bootstrap")
        if not isinstance(boot, dict):
            continue
        rel = cfg_file.relative_to(repo_root).as_posix()
        dirs = boot.get("directories")
        if isinstance(dirs, dict):
            for path, entry in dirs.items():
                scope_os, phase = _bootstrap_scope(entry)
                declared.append((str(path).rstrip("/") or "/", scope_os, phase))
        entries = boot.get("files")
        if isinstance(entries, dict):
            for target, entry in entries.items():
                scope_os, phase = _bootstrap_scope(entry)
                files.append((rel, str(target), scope_os, phase))
    errors: list[str] = []
    for rel, target, file_os, file_phase in sorted(files):
        parent = str(PurePosixPath(target).parent)
        if parent in _BOOTSTRAP_STANDARD_PARENTS:
            continue
        covered = any(
            (parent == path or parent in {str(p) for p in PurePosixPath(path).parents})
            and phase == file_phase
            and (dir_os is None or (file_os is not None and file_os <= dir_os))
            for path, dir_os, phase in declared
        )
        if not covered:
            errors.append(
                f"config-hygiene: {rel}: [bootstrap.files.{target!r}] parent {parent} is neither a "
                "standard directory nor declared in [bootstrap.directories] for the same os and phase; "
                "mise does not create it"
            )
    return errors


_PC_HOST_LAYERS = ("config.toml", "config.linux.toml", "config.pc.toml")
_TOOLCHAIN_PIN = re.compile(r"clang|gcc|llvm|p2996|/toolchains/", re.IGNORECASE)


def _pc_host_toolchain_pins(rel: str, name: str, cfg_data: dict[str, Any]) -> list[str]:
    """Flag a compiler pin in a layer the minimal pc host reads (D120).

    The pc host carries no compilers, so a toolchain in `config.toml`, `config.linux.toml`
    or `config.pc.toml` must be scoped to macOS only; Linux toolchains live in container layers.
    A host-layer pin needs a host-requirements probe (shared libraries) first.
    """
    if name not in _PC_HOST_LAYERS or not isinstance(cfg_data.get("tools"), dict):
        return []
    errors: list[str] = []
    for key, spec in cfg_data["tools"].items():
        if not _TOOLCHAIN_PIN.search(str(key)):
            continue
        os_val = spec.get("os") if isinstance(spec, dict) else None
        scoped = [os_val] if isinstance(os_val, str) else os_val
        if (
            isinstance(scoped, list)
            and scoped
            and all(isinstance(o, str) and o.split("/")[0] == "macos" for o in scoped)
        ):
            continue
        errors.append(
            f"config-hygiene: {rel}: toolchain pin `{key}` is read by the minimal pc host (D120); "
            "scope it to macOS or move it to a container layer (config.container.toml)"
        )
    return errors


def check_config_hygiene(repo_root: Path) -> list[str]:
    """Validate registry short names, hyphenated npm prerelease, wrapper flags, programs.json, and [dotfiles] paths."""
    errors: list[str] = []
    mise_dir = repo_root / "unix" / "home" / ".config" / "mise"
    main_cfg_path = mise_dir / "config.toml"
    if not main_cfg_path.is_file():
        return ["config-hygiene: missing unix/home/.config/mise/config.toml"]

    malformed_configs: set[Path] = set()
    errors.extend(_check_flag_fetch_env(repo_root, mise_dir, malformed_configs))

    try:
        raw_reg_map = _load_mise_registry_map()
    except (OSError, subprocess.SubprocessError) as exc:
        return [*errors, f"config-hygiene: failed to load `mise registry`: {exc}"]

    reg_map, short_to_backends = _normalize_registry_entries(raw_reg_map)
    # 1, 2, 3, 4 & 6. Registry canonical short names, hyphenated npm prerelease, wrapper checks, and dotfiles paths across config*.toml.
    # Short-name rule: a backend-qualified key is an error only when `mise registry` already maps it to a
    # short name (so upstream can switch backends). Tools absent from the registry keep an explicit backend.
    try:
        config_paths = _mise_config_files().global_config_paths(
            mise_dir, environments=True
        )
    except (OSError, ValueError) as exc:
        return [
            *errors,
            f"config-hygiene: {mise_dir}: cannot list mise configs: {exc}",
        ]
    for cfg_file in config_paths:
        if cfg_file in malformed_configs:
            continue
        rel = cfg_file.relative_to(repo_root).as_posix()
        try:
            cfg_data = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            errors.append(f"config-hygiene: {rel}: cannot parse mise config: {exc}")
            malformed_configs.add(cfg_file)
            continue
        # Trust is set once per root and inherited by every worktree (docs/harness-trust.md).
        # Paranoid mode approves files one by one, and since mise 2026.11.15 it refuses any
        # config reached through the ~/.config/mise link, so it must stay off.
        settings_tbl = cfg_data.get("settings")
        if isinstance(settings_tbl, dict) and settings_tbl.get("paranoid") not in (
            None,
            False,
            [],
        ):
            errors.append(
                f"config-hygiene: {rel}: remove [settings] paranoid; it breaks trust-once for "
                "linked ~/.config/mise and worktrees (docs/harness-trust.md)"
            )
        errors.extend(_pc_host_toolchain_pins(rel, cfg_file.name, cfg_data))
        tools_tbl = cfg_data.get("tools")
        if isinstance(tools_tbl, dict):
            for tool_key, spec in tools_tbl.items():
                key_str = str(tool_key)
                base_key = key_str.split("[", 1)[0]
                if ":" in base_key:
                    lookup_key = base_key.lower()
                    reg_entry = reg_map.get(lookup_key)
                    if reg_entry is not None:
                        short, _backends = reg_entry
                        errors.append(
                            f"config-hygiene: {rel}: use canonical mise registry short name `{short}` instead of `{key_str}`"
                        )
                    is_npm_tool = lookup_key.startswith("npm:")
                else:
                    backends = short_to_backends.get(base_key.lower(), [])
                    is_npm_tool = bool(
                        backends and backends[0].lower().startswith("npm:")
                    )

                if is_npm_tool:
                    ver = _tool_version(spec) or ""
                    if "-" in ver and not (
                        isinstance(spec, dict) and spec.get("prerelease") is True
                    ):
                        errors.append(
                            f"config-hygiene: {rel}: hyphenated npm tool `{key_str}` ({ver}) must set `prerelease = true`"
                        )

        # 4 & 6. No raw ../ or ../../ [dotfiles] traversals + bidirectional source parity
        dotfiles = cfg_data.get("dotfiles")
        if isinstance(dotfiles, dict):
            for target_key, dspec in dotfiles.items():
                if not isinstance(dspec, dict):
                    continue
                src = dspec.get("source")
                if not isinstance(src, str) or not src:
                    continue
                parts = Path(src).parts
                if ".." in parts:
                    if (
                        dspec.get("merge") is True
                        and src in ALLOWED_DOTFILES_MERGE_RELATIVE
                    ):
                        continue
                    errors.append(
                        f"config-hygiene: {rel} [dotfiles].{target_key!r} has raw parent traversal `..` in source={src!r}"
                    )

    errors.extend(_check_dotfiles_parity(repo_root, mise_dir, malformed_configs))
    errors.extend(_check_bootstrap_file_parents(repo_root, config_paths))
    errors.extend(_check_guest_lease_wrappers(repo_root, mise_dir))
    errors.extend(_check_guest_land_paths(repo_root))

    # 5. programs.json uses declarative binary flags
    programs_path = (
        repo_root / "unix" / "home" / ".config" / "herdr-app" / "programs.json"
    )
    if not programs_path.is_file():
        errors.append(
            "config-hygiene: missing unix/home/.config/herdr-app/programs.json"
        )
    else:
        pdata = json.loads(programs_path.read_text(encoding="utf-8"))
        programs = pdata.get("programs") if isinstance(pdata, dict) else None
        if not isinstance(programs, dict):
            errors.append("config-hygiene: programs.json missing `programs` object")
        else:
            for pname, expected_argv in EXPECTED_PROGRAMS.items():
                entry = programs.get(pname)
                run_argv = entry.get("run") if isinstance(entry, dict) else None
                if not isinstance(run_argv, list) or not run_argv:
                    errors.append(
                        f"config-hygiene: programs.json `{pname}` missing `run` argv"
                    )
                elif [str(x) for x in run_argv] != expected_argv:
                    errors.append(
                        f"config-hygiene: programs.json `{pname}` must invoke {expected_argv!r} (got {run_argv!r})"
                    )
    return errors


_APT_PIN_KEY_RE = re.compile(r"^apt:([a-z0-9][a-z0-9+.-]+)(?::(amd64|arm64))?$")
_APT_UPSTREAM_VER_RE = re.compile(r"^[0-9][A-Za-z0-9.+~:-]*$")
_APT_REVISION_VER_RE = re.compile(r"^[A-Za-z0-9.+~]+$")
_APT_ARCH_OS = {"amd64": "linux/x64", "arm64": "linux/arm64"}
# Build deps of the clang-p2996 recipe (cpp-standard pc-compiler-bootstrap.sh `deps=`);
# `config.container-cpp.toml` must pin each so the image builds it with no extra packages.
_P2996_BUILD_DEPS = (
    "zstd",
    "python3-dev",
    "swig",
    "libedit-dev",
    "libxml2-dev",
    "zlib1g-dev",
    "libzstd-dev",
    "libncurses-dev",
    "libffi-dev",
)


_APT_MAX_EPOCH = 2147483647


def _is_exact_apt_version(ver: str) -> bool:
    if not isinstance(ver, str) or not ver or ver.lower() == "latest":
        return False
    if any(ch.isspace() for ch in ver):
        return False
    epoch, sep, rest = ver.partition(":")
    if sep:
        if not epoch or not (epoch.isascii() and epoch.isdigit()):
            return False
        norm_epoch = epoch.lstrip("0") or "0"
        if len(norm_epoch) > 10 or int(norm_epoch) > _APT_MAX_EPOCH:
            return False
    else:
        rest = ver
    if not rest:
        return False
    upstream, rev_sep, revision = rest.rpartition("-")
    if rev_sep:
        if not revision or _APT_REVISION_VER_RE.fullmatch(revision) is None:
            return False
    else:
        upstream = rest
    if _APT_UPSTREAM_VER_RE.fullmatch(upstream) is None:
        return False
    return not (not sep and ":" in upstream)


# LLDBConfig.cmake requires SWIG 4 or later for Python bindings. PyPI also
# publishes post releases of the three-component SWIG release versions.
_P2996_SWIG_MAJOR = r"(?:[4-9]|[1-9][0-9]+)"
_P2996_SWIG_RELEASE = re.compile(
    rf"{_P2996_SWIG_MAJOR}\.[0-9]+\.[0-9]+(?:\.post[0-9]+)?"
)


def check_p2996_host_tools(repo_root: Path) -> list[str]:
    """Require a macOS-scoped SWIG release compatible with the p2996 LLDB build."""
    rel = "unix/home/.config/mise/config.toml"
    mise_dir = repo_root / "unix/home/.config/mise"
    try:
        if not (mise_dir / "config.toml").is_file():
            return [
                f"p2996-host-tools: {rel}: unreadable (missing required config.toml)"
            ]
        data = _mise_config_files().global_config(mise_dir)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError) as exc:
        return [f"p2996-host-tools: {rel}: unreadable ({exc})"]
    tools = data.get("tools")
    spec = tools.get("pypi:swig") if isinstance(tools, dict) else None
    prefix = f"p2996-host-tools: {rel}: 'pypi:swig'"
    if spec is None:
        return [f"{prefix} is not declared in [tools]; `mise prune` would remove it"]
    if (
        not isinstance(spec, dict)
        or not isinstance(version := spec.get("version"), str)
        or not _P2996_SWIG_RELEASE.fullmatch(version)
    ):
        return [f"{prefix} must pin an exact SWIG 4 or later release for LLDB"]
    if spec.get("os") not in ("macos", ["macos"]):
        return [f"{prefix} must be scoped to macOS only (Linux gets it from apt)"]
    return []


def _check_p2996_build_deps(packages: dict[str, Any], rel: str) -> list[str]:
    errors: list[str] = []
    for arch in _APT_ARCH_OS:
        versions = {}
        for dep in ("python3", *_P2996_BUILD_DEPS):
            key = f"apt:{dep}"
            spec = packages.get(key, packages.get(f"{key}:{arch}"))
            if spec is None:
                errors.append(
                    f"container-apt-pins: {rel}: missing clang-p2996 build dep {key!r} for {arch}; "
                    "declare it in [bootstrap.packages] before running `mise run deps:apt-pin`"
                )
            else:
                versions[dep] = _tool_version(spec)
        swig = versions.get("swig")
        # The optional Debian epoch does not identify the upstream SWIG major.
        if swig and not re.match(
            rf"0*{_P2996_SWIG_MAJOR}(?![0-9])", swig.split(":", 1)[-1]
        ):
            errors.append(
                f"container-apt-pins: {rel}: 'apt:swig' ({swig}) on {arch} must provide SWIG 4 or later for LLDB"
            )
        runtime, dev = versions.get("python3"), versions.get("python3-dev")
        if runtime and dev and runtime != dev:
            errors.append(
                f"container-apt-pins: {rel}: 'apt:python3-dev' ({dev}) must match 'apt:python3' ({runtime}) on {arch}"
            )
    return errors


def check_container_apt_pins(repo_root: Path) -> list[str]:
    """Fail if any `apt:*` entry in `config.container*.toml` uses `latest` or non-exact values."""
    mise_dir = repo_root / "unix" / "home" / ".config" / "mise"
    cfg_files = sorted(mise_dir.glob("config.container*.toml"))
    cpp_cfg = mise_dir / "config.container-cpp.toml"
    errors: list[str] = []
    if cpp_cfg not in cfg_files:
        errors.append(f"container-apt-pins: missing {cpp_cfg.relative_to(repo_root)}")
    for cfg_file in cfg_files:
        rel = cfg_file.relative_to(repo_root).as_posix()
        try:
            cfg_data = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            errors.append(f"container-apt-pins: {rel}: invalid TOML ({exc})")
            continue

        bootstrap = cfg_data.get("bootstrap", {})
        if not isinstance(bootstrap, dict):
            errors.append(f"container-apt-pins: {rel}: [bootstrap] must be a table")
            continue
        packages = bootstrap.get("packages")
        if packages is None and cfg_file != cpp_cfg:
            continue
        if not isinstance(packages, dict):
            errors.append(
                f"container-apt-pins: {rel}: [bootstrap.packages] must be a table"
            )
            continue

        seen_pkg_arches: dict[str, set[str | None]] = {}
        for raw_key, spec in packages.items():
            key = str(raw_key)
            if not key.startswith("apt:"):
                continue
            key_m = _APT_PIN_KEY_RE.fullmatch(key)
            if key_m is None:
                errors.append(
                    f"container-apt-pins: {rel}: invalid apt key {key!r}; expected 'apt:<pkg>' or 'apt:<pkg>:(amd64|arm64)'"
                )
                continue
            pkg, arch = key_m.group(1), key_m.group(2)
            seen_pkg_arches.setdefault(pkg, set()).add(arch)

            if isinstance(spec, str):
                if arch is not None:
                    errors.append(
                        f"container-apt-pins: {rel}: arch-qualified {key!r} must use an inline table with os = {_APT_ARCH_OS[arch]!r}"
                    )
                elif not _is_exact_apt_version(spec):
                    errors.append(
                        f"container-apt-pins: {rel}: {key!r} uses non-exact version {spec!r}; run `mise run deps:apt-pin`"
                    )
            elif isinstance(spec, dict):
                extra_keys = set(spec) - {"version", "os"}
                if extra_keys:
                    errors.append(
                        f"container-apt-pins: {rel}: {key!r} has unsupported inline-table keys {sorted(extra_keys)}"
                    )
                raw_ver = spec.get("version")
                if not isinstance(raw_ver, str) or not _is_exact_apt_version(raw_ver):
                    errors.append(
                        f"container-apt-pins: {rel}: {key!r} uses missing or non-exact version {raw_ver!r}; run `mise run deps:apt-pin`"
                    )
                if arch is not None:
                    expected_os = _APT_ARCH_OS[arch]
                    os_val = spec.get("os")
                    valid_os = os_val == expected_os or os_val == [expected_os]
                    if not valid_os:
                        errors.append(
                            f"container-apt-pins: {rel}: arch-qualified {key!r} must set os = {expected_os!r} (got {os_val!r})"
                        )
                elif "os" in spec:
                    errors.append(
                        f"container-apt-pins: {rel}: unqualified {key!r} cannot carry an `os` filter; use arch-qualified `{key}:amd64` / `{key}:arm64`"
                    )
            else:
                errors.append(
                    f"container-apt-pins: {rel}: unsupported declaration type for {key!r}"
                )

        if cfg_file == cpp_cfg:
            errors.extend(_check_p2996_build_deps(packages, rel))

        for pkg, arches in sorted(seen_pkg_arches.items()):
            if None in arches and len(arches) > 1:
                errors.append(
                    f"container-apt-pins: {rel}: package {pkg!r} mixes plain `apt:{pkg}` and arch-qualified entries"
                )

    return errors


def _strip_merge_target(target_key: str) -> str:
    """Resolve `~/.path/to/file.json/subkey` -> `.path/to/file.json`."""
    rel = target_key[2:] if target_key.startswith("~/") else target_key
    parts = Path(rel).parts
    for idx, part in enumerate(parts):
        if "." in part and idx < len(parts) - 1 and idx > 0:
            return Path(*parts[: idx + 1]).as_posix()
    return rel


def _is_group_excluded(rel_in_group: str, excludes: list[str]) -> bool:
    name = Path(rel_in_group).name
    for pat in excludes:
        if fnmatch.fnmatch(rel_in_group, pat) or fnmatch.fnmatch(name, pat):
            return True
    return False


def _check_dotfiles_parity(
    repo_root: Path, mise_dir: Path, malformed_configs: set[Path]
) -> list[str]:
    """Verify [dotfiles] and [dotfile_groups] stay bidirectionally aligned with unix/home/."""
    home_root = repo_root / "unix" / "home"
    if not home_root.is_dir():
        return []
    errors: list[str] = []
    declared_targets: set[str] = set()
    referenced_tilde_sources: list[tuple[str, str]] = []
    groups: list[tuple[str, str, list[str], dict[str, Any]]] = []
    shared_group_defs: dict[str, tuple[dict[str, Any], str]] = {}
    role_group_defs: list[tuple[str, tuple[dict[str, Any], str]]] = []
    has_real_dotfiles_tree = (home_root / ".zshenv").is_file()

    try:
        config_paths = _mise_config_files().global_config_paths(
            mise_dir, environments=True
        )
    except (OSError, ValueError) as exc:
        return [f"config-hygiene: {mise_dir}: cannot list mise configs: {exc}"]
    for cfg_file in config_paths:
        if cfg_file in malformed_configs:
            continue
        try:
            cfg_data = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            rel_cfg = cfg_file.relative_to(repo_root).as_posix()
            errors.append(f"config-hygiene: {rel_cfg}: cannot parse mise config: {exc}")
            continue
        rel_cfg = cfg_file.relative_to(repo_root).as_posix()
        dotfiles = cfg_data.get("dotfiles")
        if isinstance(dotfiles, dict):
            for target_key, dspec in dotfiles.items():
                if not isinstance(target_key, str):
                    continue
                if not isinstance(dspec, dict) or "block" in dspec or "line" in dspec:
                    declared_targets.add(target_key)
                    continue
                if dspec.get("mode") == "absent":
                    # `mode = "absent"` removes a target and cannot satisfy a source dependency.
                    continue
                if set(dspec) == {"permissions"}:
                    # A permissions-only entry sets the mode of an existing live path (mise
                    # `[dotfiles]`); like a block/line edit it has no source to check.
                    declared_targets.add(target_key)
                    continue
                declared_targets.add(target_key)
                src = dspec.get("source")
                if isinstance(src, str) and src:
                    if src.startswith("~/"):
                        referenced_tilde_sources.append((rel_cfg, src))
                    elif (
                        has_real_dotfiles_tree
                        and ".." not in Path(src).parts
                        and not (cfg_file.parent / src).exists()
                    ):
                        errors.append(
                            f"config-hygiene: {rel_cfg} [dotfiles].{target_key!r} missing source {src!r}"
                        )
                elif dspec.get("merge") is True:
                    if has_real_dotfiles_tree:
                        base_rel = _strip_merge_target(target_key)
                        if not (home_root / base_rel).exists():
                            errors.append(
                                f"config-hygiene: {rel_cfg} [dotfiles].{target_key!r} missing base file unix/home/{base_rel}"
                            )
                elif (
                    has_real_dotfiles_tree
                    and target_key.startswith("~/")
                    and not (home_root / target_key[2:]).exists()
                ):
                    errors.append(
                        f"config-hygiene: {rel_cfg} [dotfiles].{target_key!r} missing unix/home/{target_key[2:]}"
                    )

        dot_groups = cfg_data.get("dotfile_groups")
        if isinstance(dot_groups, dict):
            valid_groups = {
                gname: (gdata, rel_cfg)
                for gname, gdata in dot_groups.items()
                if isinstance(gdata, dict)
            }
            if (
                cfg_file.parent == mise_dir
                and cfg_file.name.startswith("config.")
                and cfg_file.name != "config.toml"
            ):
                role_group_defs.extend(valid_groups.items())
            else:
                # Each later shared file replaces same-name custom groups as mise does.
                shared_group_defs.update(valid_groups)

    for gname, (gdata, rel_cfg) in [
        *shared_group_defs.items(),
        *role_group_defs,
    ]:
        g_root_value = gdata.get("root")
        if not isinstance(g_root_value, str) or not g_root_value:
            errors.append(
                f"config-hygiene: {rel_cfg} [dotfile_groups.{gname}] missing required root"
            )
            continue
        g_root = g_root_value
        g_target = str(gdata.get("target") or "~")
        g_excl = [str(x) for x in gdata.get("exclude") or []]
        g_entries = gdata.get("entries")
        entries_dict = g_entries if isinstance(g_entries, dict) else {}
        base_dir = home_root if g_root == "." else home_root / g_root
        if has_real_dotfiles_tree and not base_dir.exists():
            errors.append(
                f"config-hygiene: {rel_cfg} [dotfile_groups.{gname}] missing root {g_root!r}"
            )
        for e_key, e_spec in entries_dict.items():
            declared_targets.add(str(e_key))
            if isinstance(e_spec, dict) and isinstance(
                e_src := e_spec.get("source"), str
            ):
                if e_src.startswith("~/"):
                    referenced_tilde_sources.append((rel_cfg, e_src))
                elif has_real_dotfiles_tree and not (base_dir / e_src).exists():
                    errors.append(
                        f"config-hygiene: {rel_cfg} [dotfile_groups.{gname}.entries].{e_key!r} missing source {e_src!r}"
                    )
        groups.append((g_root, g_target, g_excl, entries_dict))

    if not has_real_dotfiles_tree:
        return errors

    for rel_cfg, tsrc in referenced_tilde_sources:
        if tsrc not in declared_targets and not _is_covered_by_groups(tsrc, groups):
            errors.append(
                f"config-hygiene: {rel_cfg} references undeclared tilde source {tsrc!r}"
            )

    skip_prefixes = (".config/mise/",)
    skip_names = {".DS_Store", "ruff.toml"}
    for path in sorted(home_root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(home_root).as_posix()
        if any(rel.startswith(p) for p in skip_prefixes):
            continue
        if (
            path.name in skip_names
            or "__pycache__" in path.parts
            or path.suffix == ".pyc"
        ):
            continue
        if rel.startswith(".agents/skills/"):
            skill_parts = Path(rel).parts
            if len(skill_parts) >= 3:
                target_skill = f"~/.agents/skills/{skill_parts[2]}"
                if target_skill not in declared_targets and not _is_covered_by_groups(
                    target_skill, groups
                ):
                    errors.append(
                        f"config-hygiene: unregistered skill directory unix/home/.agents/skills/{skill_parts[2]}"
                    )
            continue
        target_tilde = f"~/{rel}"
        if target_tilde in declared_targets or _is_covered_by_groups(
            target_tilde, groups
        ):
            continue
        # Merge-only targets like hooks.json are declared as `~/...json/<key>`
        if any(dt.startswith(f"{target_tilde}/") for dt in declared_targets):
            continue
        errors.append(
            f"config-hygiene: unregistered dotfile unix/home/{rel} (missing in config*.toml [dotfiles]/[dotfile_groups])"
        )
    return errors


def _is_covered_by_groups(
    target_tilde: str,
    groups: list[tuple[str, str, list[str], dict[str, Any]]],
) -> bool:
    for g_root, g_target, g_excl, entries_dict in groups:
        if target_tilde == g_target or target_tilde in entries_dict:
            return True
        prefix = f"{g_target.rstrip('/')}/"
        if target_tilde.startswith(prefix):
            rel_in_group = target_tilde[len(prefix) :]
            if "*" not in g_excl and not _is_group_excluded(rel_in_group, g_excl):
                return True
        elif g_root == "." and g_target == "~":
            rel_in_group = (
                target_tilde[2:] if target_tilde.startswith("~/") else target_tilde
            )
            if "*" not in g_excl and not _is_group_excluded(rel_in_group, g_excl):
                return True
    return False


def evaluate_mise_audit_payload(data: Any) -> tuple[list[str], list[str]]:
    """Return `(fixable_errors, unpatched_advisories)` from `mise audit --json` payload."""
    if not isinstance(data, dict):
        return [f"expected JSON object, got {type(data).__name__}"], []
    fixable: list[str] = []
    advisories: list[str] = []
    for vuln in data.get("vulnerabilities") or []:
        if not isinstance(vuln, dict):
            continue
        tool = vuln.get("tool") or "unknown"
        ver = vuln.get("version") or ""
        vid = vuln.get("id") or "unknown"
        summary = vuln.get("summary") or ""
        fixed = vuln.get("fixed") or []
        if fixed:
            fixed_str = ", ".join(str(x) for x in fixed)
            fixable.append(f"{tool}@{ver} {vid} fixed in [{fixed_str}]: {summary}")
        else:
            advisories.append(f"{tool}@{ver} {vid} (unpatched): {summary}")
    return fixable, advisories


def post_commit_advisory(repo_root: Path) -> int:
    """Fast non-blocking post-commit notice when `unix/home/**` changed."""
    try:
        changed = subprocess.check_output(
            [
                "git",
                "-C",
                str(repo_root),
                "diff-tree",
                "--no-commit-id",
                "--name-only",
                "-r",
                "HEAD",
            ],
            text=True,
            timeout=5,
        ).splitlines()
    except (OSError, subprocess.SubprocessError):  # fmt: skip
        return 0
    home_changes = [line for line in changed if line.startswith("unix/home/")]
    if home_changes:
        sys.stdout.write(
            f"post-commit advisory: {len(home_changes)} unix/home/ file(s) changed; "
            "run `mise run host:sync-gemini` or `mise dot apply` if syncing live host.\n"
        )
    # `mise doctor project` hides a passing check's output, so surface roadmap drift here,
    # but only on `main`: ROADMAP.md is sole-writer there, so wt/* commits stay quiet.
    try:
        branch = subprocess.check_output(
            ["git", "-C", str(repo_root), "rev-parse", "--abbrev-ref", "HEAD"],
            text=True,
            timeout=5,
            env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"),
        ).strip()
    except (OSError, subprocess.SubprocessError):  # fmt: skip
        return 0
    if branch == "main":
        for warning in check_roadmap_drift(repo_root)[0]:
            sys.stdout.write(
                f"post-commit advisory: {warning} (update ROADMAP.md on main)\n"
            )
    return 0


def check_herdr_app_bundle() -> tuple[list[str], str]:
    """Verify macOS Herdr.app is in /Applications/Herdr.app with no duplicate ~/Applications/Herdr.app."""
    home = Path.home()
    if (
        _live_host_skipped()
        or sys.platform != "darwin"
        or (home / ".config" / "dotfiles-v2" / "vm-env.sh").is_file()
    ):
        return [], "Non-macOS/CI/VM: skipped herdr-app-bundle"
    errors: list[str] = []
    app_sys = Path("/Applications/Herdr.app")
    app_usr = home / "Applications" / "Herdr.app"
    if not app_sys.is_dir():
        errors.append("herdr-app-bundle: missing /Applications/Herdr.app")
    if app_usr.exists() or app_usr.is_symlink():
        errors.append(
            f"herdr-app-bundle: duplicate {app_usr} shadows /Applications/Herdr.app"
        )
    return errors, "Herdr.app bundle verified exclusively at /Applications/Herdr.app"


def check_codex_managed_config(repo_root: Path) -> tuple[list[str], str]:
    """Validate the managed config and rule files using the installed CLI."""
    assets = repo_root / "unix/home/.config/mise/assets/codex"
    try:
        mise_dir = assets.parents[1]
        if not (mise_dir / "config.toml").is_file():
            return ["egm-deep: missing required unix/home/.config/mise/config.toml"], ""
        cfg = _mise_config_files().global_config(mise_dir)
        dotfiles = cfg.get("dotfiles")
        if not isinstance(dotfiles, dict):
            return ["egm-deep: invalid mise [dotfiles] table"], ""
        for target, source in (
            ("egm-deep.config.toml", "profiles/egm-deep.config.toml.tera"),
            ("egm-deep", "egm-deep"),
        ):
            entry = dotfiles[f"~/.codex/{target}"]
            mode = "template" if source.endswith(".tera") else "copy"
            expected_entry = {"source": f"assets/codex/{source}", "mode": mode}
            if target.endswith(".toml"):
                expected_entry["permissions"] = "0600"
            if entry != expected_entry:
                return [f"egm-deep: restore the managed copy of {target}"], ""
        astra = json.loads((mise_dir / "data/models.json").read_text())["codex"]["astra"]  # fmt: skip
        render = lambda t: t.replace("{{ vars.codex_astra_model }}", astra["model"]).replace("{{ vars.codex_astra_effort }}", astra["effort"])  # fmt: skip  # noqa: E731
        profiles = assets / "profiles"
        review = tomllib.loads((profiles / "review.config.toml").read_text())
        if (
            review.get("sandbox_mode") != "read-only"
            or review.get("approval_policy") != "never"
        ):
            return ["review requires read-only sandbox and never approval"], ""
        for path in profiles.rglob("*"):
            if path.is_dir() or path.relative_to(profiles).as_posix() in {
                "review.config.toml",
                "egm-deep.config.toml.tera",
            }:
                continue
            overrides = {"approval_policy", "sandbox_mode"} & tomllib.loads(
                render(path.read_text())
            ).keys()
            if overrides:
                return [f"{path.name} must inherit {', '.join(sorted(overrides))}"], ""
        profile = tomllib.loads(render((assets / "profiles/egm-deep.config.toml.tera").read_text()))  # fmt: skip
        agents = profile["agents"]
        if not isinstance(agents, dict):
            return ["egm-deep requires an agents table"], ""
        expected_v2 = {"enabled": True, "max_concurrent_threads_per_session": 9, "disable_native_tools": False, "wait_agent_enabled": True}  # fmt: skip
        if (
            profile.get("sandbox_mode") != "read-only"
            or profile.get("approval_policy") != "never"
            or profile.get("model") != "gpt-6.2-sol"
            or profile.get("model_reasoning_effort") != "medium"
            or agents.get("default_subagent_model") != astra["model"]
            or agents.get("default_subagent_reasoning_effort") != "xhigh"
            or json.dumps(profile["features"]["multi_agent_v2"], sort_keys=True)
            != json.dumps(expected_v2, sort_keys=True)
        ):
            return [
                "egm-deep requires a read-only Sol/medium lead, Astra/xhigh reviewers and nine slots"
            ], ""
        defaults = sorted((assets / "agents").glob("egm-*.toml*"))
        if len(defaults) != 8:
            return ["expected eight default EGM roles"], ""
        for path in defaults:
            role = tomllib.loads(path.read_text())
            name = Path(path.name.removesuffix(".tera")).stem.replace(
                "egm-", "egm-deep-", 1
            )
            role["name"] = name
            del role["model"], role["model_reasoning_effort"]
            relative = f"egm-deep/{path.name.removesuffix('.tera')}"
            if agents[name]["config_file"] != relative:
                return [f"{name}: expected config_file {relative}"], ""
            deep = assets / relative
            if json.dumps(
                tomllib.loads(deep.read_text()), sort_keys=True
            ) != json.dumps(role, sort_keys=True):
                return [f"{name}: keep the default rubric and inherit deep routing"], ""
    except (KeyError, OSError, TypeError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError) as exc:  # fmt: skip
        return [f"invalid EGM deep profile or role: {exc}"], ""

    codex = shutil.which("codex")
    if not codex:
        return [], "not verified: Codex not installed"
    if _live_host_skipped():
        return [], _skip_reason("native Codex configuration not verified in repo scope")

    minimum = (0, 172, 0)
    try:
        version = subprocess.run(
            [codex, "--version"], capture_output=True, text=True, timeout=5, check=True
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"could not determine installed Codex version: {exc}"], ""
    match = re.fullmatch(
        r"codex(?:-cli)? (\d+)\.(\d+)\.(\d+)(?:[-+][\w.+-]+)?", version
    )
    if match is None:
        return [], f"not verified: unrecognized Codex version output {version!r}"
    if tuple(map(int, match.groups())) < minimum:
        return [], f"not verified: {version} is below the supported minimum 0.172.0"

    rules = repo_root / "unix/home/.codex/rules"
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="codex-managed-config-") as directory:
        isolated_home = Path(directory)
        env = {**os.environ, "CODEX_HOME": directory}
        config = isolated_home / "config.toml"

        def run_check(label: str, args: list[str]) -> None:
            try:
                result = subprocess.run(
                    [codex, *args],
                    cwd=isolated_home,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
            except subprocess.TimeoutExpired:
                errors.append(f"{label}: native Codex probe timed out after 8 seconds")
                return
            if result.returncode:
                failure = result.stdout.strip() or result.stderr.strip()
                errors.append(f"{label}: {failure or f'exit {result.returncode}'}")

        try:
            base = (assets / "config-common.toml").read_text(encoding="utf-8")
            startup = ["app-server", "--strict-config", "--print-startup-config"]
            config.write_text(base, encoding="utf-8")
            run_check("merged config", startup)
            shutil.copytree(assets / "egm-deep", isolated_home / "egm-deep")
            for name in ("astra", "egm-deep", "luna", "review", "sol"):
                profile = next((assets / "profiles").glob(f"{name}.config.toml*"), assets / "profiles" / name)  # fmt: skip
                config.write_text(render(profile.read_text()), encoding="utf-8")
                run_check(profile.name, startup)
            run_check(
                "execpolicy",
                [
                    "execpolicy",
                    "check",
                    "--rules",
                    str(rules / "guards.rules"),
                    "--rules",
                    str(rules / "workflow.rules"),
                    "--",
                    "git",
                    "status",
                ],
            )
        except OSError as exc:
            errors.append(str(exc))
    return (
        errors,
        "native CLI accepted the merged config, five profiles and execpolicy rules",
    )


CODEX_DECLARED_HOOK_FILES = ("dcg-hooks.json", "learn-hooks.json")


def _deployed_codex_declaration_dir() -> Path:
    """The deployed Codex hook declaration: `assets/codex` in the account's ~/.config/mise.

    That is the global config dir `[dotfiles]` merges into ~/.codex/hooks.json from. It is taken from the passwd
    home, never from MISE_CONFIG_DIR, XDG_CONFIG_HOME or HOME: a branch `[env]` or an untracked mise.local.toml can
    set those without a reviewable diff, and a smaller declaration would weaken the check.
    """
    return (
        Path(pwd.getpwuid(os.getuid()).pw_dir) / ".config" / "mise" / "assets" / "codex"
    )


_GIT_LOCATION_ENV = ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")


def _is_linked_worktree(repo_root: Path) -> bool:
    """True only when git names a different main checkout; any git error answers False (the strict mode).

    Git location variables are dropped so an inherited GIT_DIR cannot make a main checkout look like a worktree.
    """
    env = {k: v for k, v in os.environ.items() if k not in _GIT_LOCATION_ENV}
    try:
        common_raw = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            env=env,
            timeout=5,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):  # fmt: skip
        return False
    if not common_raw:
        return False
    common = Path(common_raw)
    if not common.is_absolute():
        common = repo_root / common
    common = common.resolve(strict=False)
    return common.name == ".git" and common.parent != repo_root.resolve(strict=False)


def codex_declared_hook_set(
    assets: Path,
) -> set[tuple[str, str | None, str, object, bool]] | None:
    """The (eventName, matcher, command, timeout, async) hooks a Codex declaration dir names, or None if unreadable.

    Mirrors `codex_trust.trust._declared_user_hooks` with the stdlib (the doctor runs on system Python).
    """
    out: set[tuple[str, str | None, str, object, bool]] = set()
    for name in CODEX_DECLARED_HOOK_FILES:
        try:
            data = json.loads((assets / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        groups = data.get("hooks") if isinstance(data, dict) else None
        for event, entries in (groups if isinstance(groups, dict) else {}).items():
            event_name = event[:1].lower() + event[1:]
            for entry in entries if isinstance(entries, list) else []:
                if not isinstance(entry, dict):
                    continue
                matcher = entry.get("matcher")
                handlers = entry.get("hooks")
                if matcher is not None and not isinstance(matcher, str):
                    continue
                for hook in handlers if isinstance(handlers, list) else []:
                    # Same shape rules as the library; malformed hooks are skipped (the trust check reports them).
                    if (
                        not isinstance(hook, dict)
                        or hook.get("type", "command") != "command"
                    ):
                        continue
                    command = hook.get("command")
                    timeout = hook.get("timeout", 600)
                    is_async = hook.get("async", False)
                    if (
                        not isinstance(command, str)
                        or isinstance(timeout, bool)
                        or not isinstance(timeout, (int, float))
                        or not isinstance(is_async, bool)
                    ):
                        continue
                    out.add((event_name, matcher, command, timeout, is_async))
    return out


def codex_branch_hook_notes(branch_assets: Path, deployed_assets: Path) -> list[str]:
    """Info lines for hooks this branch declares differently from the deployed declaration (none if identical)."""
    branch = codex_declared_hook_set(branch_assets)
    deployed = codex_declared_hook_set(deployed_assets)
    if branch is None or deployed is None:
        return []

    def label(hook: tuple[str, str | None, str, object, bool]) -> str:
        event, matcher, command, _timeout, _async = hook
        return f"{event} {matcher or '-'} {command[:60]}"

    notes = [
        f"declared, deploys after merge: {label(h)}"
        for h in sorted(branch - deployed, key=repr)
    ]
    notes += [
        f"removed on this branch, stays live until merge: {label(h)}"
        for h in sorted(deployed - branch, key=repr)
    ]
    return notes


def _codex_trust_python(repo_root: Path) -> Path | None:
    """Return the locked venv python used to run the codex_trust CLI, or None."""
    venv_py = repo_root / ".venv" / "bin" / "python"
    if not venv_py.is_file():
        venv_py = _main_checkout_root(repo_root) / ".venv" / "bin" / "python"
    return venv_py if venv_py.is_file() else None


def _run_codex_trust_cli(
    repo_root: Path, venv_py: Path, cli_args: list[str], timeout: int
) -> subprocess.CompletedProcess[str]:
    lib_dir = repo_root / "unix" / "home" / ".config" / "mise" / "lib"
    return subprocess.run(
        [
            str(venv_py),
            "-I",
            "-B",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); from codex_trust.cli import main; raise SystemExit(main(sys.argv[2:]))",
            str(lib_dir),
            *cli_args,
        ],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=timeout,
        check=False,
    )


def codex_hook_trust_verdict(
    rc: int, data: dict[str, Any]
) -> tuple[list[str], list[str]]:
    """Derive the doctor verdict from `codex:hook-trust --check --json`.

    The CLI exit code is authoritative: a non-zero rc is always a failure, so the
    doctor can never report "passed" while `mise run codex:hook-trust --check` fails.
    Returns `(errors, warnings)`.
    """
    findings = [f for f in data.get("findings") or [] if isinstance(f, dict)]
    warnings = [
        f"WARNING codex-hook-trust {f.get('status')}: {f.get('key')} ({f.get('issue')})"
        for f in findings
        if f.get("advisory")
    ]
    stale = [x for x in data.get("stale_sessions") or [] if isinstance(x, dict)]
    if stale:
        pids = " ".join(str(x.get("pid")) for x in stale)
        warnings.append(
            f"WARNING codex-hook-trust stale-sessions: restart these Codex sessions: {pids} "
            "(started before the last trust change; they still hold the old trust)"
        )
    errors: list[str] = []
    for err in data.get("errors") or []:
        if isinstance(err, dict):
            errors.append(
                f"codex-hook-trust error: {err.get('code')}: {err.get('message')}"
            )
    for f in findings:
        if not f.get("advisory"):
            errors.append(
                f"codex-hook-trust {f.get('status')}: {f.get('key')} ({f.get('issue')})"
            )
    if rc != 0 and not errors:
        errors.append(
            f"codex-hook-trust: `codex:hook-trust --check` exited {rc} without a listed error "
            "(run `mise run codex:hook-trust --check --json`)"
        )
    return errors, warnings


def check_codex_hook_trust(repo_root: Path) -> tuple[list[str], str]:
    """Verify Codex hook-trust task availability and live trust state."""
    base = repo_root / "unix" / "home" / ".config" / "mise" / "tasks" / "codex"
    for p in (base / "hook-trust", base / "plugin-update", base / "hook-probe"):
        if not p.is_file() or not os.access(p, os.X_OK):
            return [
                f"codex-hook-trust: missing executable task {p.relative_to(repo_root)}"
            ], ""
    home = Path.home()
    if _live_host_skipped():
        return [], _skip_reason("live Codex hook trust not verified")
    explicit_home = (os.environ.get("CODEX_HOME") or "").strip()
    codex_home = Path(explicit_home or home / ".codex").expanduser()
    if explicit_home and not (codex_home / "config.toml").is_file():
        return [
            "codex-hook-trust: CODEX_HOME is set but is not a Codex home (no config.toml). "
            "Fix: unset CODEX_HOME or point it at the Codex home directory"
        ], ""
    if not (codex_home / "config.toml").is_file():
        return [], "live Codex hook trust not verified: no config.toml"
    if not shutil.which("codex"):
        return [], "live Codex hook trust not verified: Codex not installed"
    if not (codex_home / "hooks.json").is_file():
        return [
            "codex-hook-trust: the declared user hooks are not rendered (no hooks.json in the Codex home). "
            "Fix: run `mise dot apply`, then `mise run codex:hook-trust --repair`"
        ], ""
    venv_py = _codex_trust_python(repo_root)
    if venv_py is None:
        return [
            "codex-hook-trust: cannot verify hook trust, missing .venv/bin/python. Fix: run `uv sync` (or `mise run py-deps-fresh`) in the main checkout"
        ], ""
    # A linked worktree judges live hooks against the deployed declaration (the files `[dotfiles]` merges into
    # hooks.json), so a branch that adds or changes a hook can commit; its delta is reported as info. The main
    # checkout (doctor, post-merge, post-land sync) stays strict: live must equal its own declaration.
    check_args = ["hook-trust", "--check", "--json"]
    branch_notes: list[str] = []
    if _is_linked_worktree(repo_root):
        deployed = _deployed_codex_declaration_dir()
        check_args += ["--declared-dir", str(deployed)]
        branch_notes = codex_branch_hook_notes(
            repo_root / "unix/home/.config/mise/assets/codex", deployed
        )
    try:
        proc = _run_codex_trust_cli(repo_root, venv_py, check_args, 25)
    except (OSError, subprocess.SubprocessError) as exc:  # fmt: skip
        return [f"codex-hook-trust: failed executing hook-trust --check: {exc}"], ""
    if not proc.stdout.strip():
        return [
            f"codex-hook-trust: empty output (rc={proc.returncode}): {proc.stderr.strip()}"
        ], ""
    try:
        data = json.loads(proc.stdout.strip().splitlines()[-1])
    except json.JSONDecodeError as exc:
        return [f"codex-hook-trust: invalid JSON ({exc})"], ""
    if not isinstance(data, dict):
        return ["codex-hook-trust: expected a JSON object from hook-trust --check"], ""
    # The doctor uses system Python. Validate the wire response with the same
    # generated model and project interpreter as the CLI, without importing its deps here.
    lib = repo_root / "unix/home/.config/mise/lib"
    try:
        validation = subprocess.run(
            [
                str(venv_py),
                "-I",
                "-B",
                "-c",
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "from dotfiles_py.generated.codex_trust_schema import CodexTrustResponse; "
                "CodexTrustResponse.model_validate_json(sys.stdin.buffer.read())",
                str(lib),
            ],
            input=proc.stdout.strip().splitlines()[-1],
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # fmt: skip
        return [f"codex-hook-trust: could not validate response: {exc}"], ""
    if validation.returncode:
        return [
            "codex-hook-trust: response does not match the CodexTrustResponse schema"
        ], ""
    errors, warnings = codex_hook_trust_verdict(proc.returncode, data)
    warnings = [*branch_notes, *warnings]
    rpc_failed = any(
        isinstance(e, dict) and e.get("code") == "ERR_RPC_FAILED"
        for e in data.get("errors") or []
    )
    if errors and rpc_failed:
        # Incomplete hooks/list discovery: --repair refuses the same way, so never suggest it.
        errors.append(
            "fix: Codex hooks/list discovery failed or was incomplete; run `codex --version` and "
            "`mise run codex:hook-trust --check --json` to see the failing scope, fix it, then re-run "
            "(docs/codex-hook-trust.md)"
        )
        return errors, "\n".join(warnings)
    if errors:
        repairable = (
            "PLUGIN",
            "UNMIGRATED",
            "ORPHAN",
            "LEGACY",
            "MODIFIED",
            "UNTRUSTED",
        )
        if any(k in e.upper() for e in errors for k in repairable):
            errors.append(
                "fix: first confirm the changed plugin bundle matches the pinned, reviewed version "
                "(`mise run codex:plugin-update <plugin>` shows the hook-surface diff; --repair accepts the installed hash as-is), "
                "then run `mise run codex:hook-trust --repair` (plugin hooks and the repo-declared user hooks; review any other user hook in Codex /hooks) "
                "and restart the Codex sessions it lists (docs/codex-hook-trust.md)"
            )
        else:
            errors.append(
                "fix: inspect `mise run codex:hook-trust --check --json` (docs/codex-hook-trust.md)"
            )
        return errors, "\n".join(warnings)
    basis = (
        " (worktree: live hooks match the deployed declaration)"
        if "--declared-dir" in check_args
        else ""
    )
    return [], "\n".join(
        [f"enabled repo-managed and plugin hook trust passed{basis}", *warnings]
    )


def _codex_marketplace_policy_errors(
    policy: Mapping[str, Any], defaults: Mapping[str, Any], reviewer: Mapping[str, Any]
) -> list[str]:
    """Repo-scope invariants: the allowlist, team defaults and reviewer manifest agree."""
    errors: list[str] = []
    allowed = policy.get("allowed")
    builtin = policy.get("builtin")
    types = policy.get("import_item_types")
    if not isinstance(allowed, dict) or not isinstance(builtin, list) or not types:
        return [
            "codex-marketplaces: marketplaces.json needs builtin, allowed and import_item_types"
        ]
    names = set(allowed) | set(builtin)
    for name, src in allowed.items():
        if "claude" in name.lower() or "claude" in str(src).lower():
            errors.append(
                f"codex-marketplaces: allowlist names a Claude marketplace: {name} ({src})"
            )
    desktop = defaults.get("desktop") or {}
    if desktop.get("external-agent-import-sync-enabled") is not False:
        errors.append(
            "codex-marketplaces: config-common.toml must pin [desktop] external-agent-import-sync-enabled = false"
        )
    pinned = desktop.get("external-agent-import-sync-item-types") or {}
    for item in types:
        if pinned.get(item) is not False:
            errors.append(
                f"codex-marketplaces: config-common.toml must pin import item type {item} = false"
            )
    codex = reviewer.get("codex") or {}
    sources = codex.get("marketplaces") or {}
    for name in sources:
        if name not in names:
            errors.append(
                f"codex-marketplaces: reviewer-plugins codex marketplace {name} is not allowlisted"
            )
    # Codex hook approvals hash the whole plugin: a hook-bearing marketplace must be commit-pinned,
    # or every upstream commit (even README-only) re-prompts "plugin contents changed".
    for name in (policy.get("pinned") or {}).get("names") or []:
        src = str(sources.get(name, ""))
        pin = re.fullmatch(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)@[0-9a-f]{40}", src)
        if not pin:
            errors.append(
                f"codex-marketplaces: hook-bearing marketplace {name} must be pinned as "
                f"owner/repo@<40-hex commit> in reviewer-plugins.json (got {src or 'nothing'})"
            )
        elif f"https://github.com/{pin[1]}".lower() != (
            str(allowed.get(name, "")).lower().removesuffix(".git").rstrip("/")
        ):
            errors.append(
                f"codex-marketplaces: pinned marketplace {name} repo {pin[1]} != allowlisted "
                f"{allowed.get(name) or 'nothing'}"
            )
    for pid in codex.get("plugins") or []:
        if str(pid).split("@", 1)[-1] not in names:
            errors.append(
                f"codex-marketplaces: reviewer-plugins codex plugin {pid} is from a non-allowlisted marketplace"
            )
    return errors


def _codex_live_marketplace_errors(
    policy: Mapping[str, Any],
    live: Mapping[str, Any],
    reviewer: Mapping[str, Any] | None = None,
) -> list[str]:
    """Live ~/.codex/config.toml matches the allowlist and keeps the desktop importer off."""
    errors: list[str] = []
    allowed: Mapping[str, str] = policy["allowed"]
    names = set(allowed) | set(policy["builtin"])

    def table(value: Any) -> Mapping[str, Any]:
        return value if isinstance(value, Mapping) else {}

    def norm(src: str) -> str:
        s = src.strip().rstrip("/").lower()
        s = re.sub(r"^git@github\.com:", "https://github.com/", s)
        return s.removesuffix(".git")

    desktop = table(live.get("desktop"))
    sync = desktop.get("external-agent-import-sync-enabled")
    if sync is True:
        errors.append(
            "codex-marketplaces: ChatGPT desktop 'Keep imports in sync' is on; "
            "turn it off in the app settings, then run `mise dot apply`"
        )
    elif sync is not False:
        errors.append(
            "codex-marketplaces: [desktop] external-agent-import-sync-enabled is not pinned false "
            "(run `mise dot apply`)"
        )
    types = table(desktop.get("external-agent-import-sync-item-types"))
    on = sorted(k for k, v in types.items() if v is not False)
    if on:
        errors.append(
            f"codex-marketplaces: desktop import item types not off: {', '.join(on)} (run `mise dot apply`)"
        )
    for name, spec in sorted(table(live.get("marketplaces")).items()):
        src = str(table(spec).get("source", ""))
        if name not in names:
            errors.append(
                f"codex-marketplaces: marketplace {name} ({src}) is not allowlisted; "
                f"remove it with `codex plugin marketplace remove {name}`"
            )
        elif name in allowed and norm(src) != norm(allowed[name]):
            errors.append(
                f"codex-marketplaces: marketplace {name} source {src} != allowlisted {allowed[name]}"
            )
    sources = table(table(reviewer).get("codex")).get("marketplaces") or {}
    live_mps = table(live.get("marketplaces"))
    for name in (policy.get("pinned") or {}).get("names") or []:
        want = str(sources.get(name, "")).rpartition("@")[2]
        if not re.fullmatch(r"[0-9a-f]{40}", want):
            continue  # the repo-scope check already reports an unpinned source
        have = str(table(live_mps.get(name)).get("ref") or "")
        uses = any(
            pid.rpartition("@")[2] == name and table(spec).get("enabled") is not False
            for pid, spec in table(live.get("plugins")).items()
        )
        if name not in live_mps and uses:
            errors.append(
                f"codex-marketplaces: enabled plugin from pinned marketplace {name} but the "
                "marketplace is missing; run `mise run bootstrap:reviewer-plugins`"
            )
        elif name in live_mps and have != want:
            errors.append(
                f"codex-marketplaces: marketplace {name} at ref {have or 'unpinned'}, pinned {want}; "
                "run `mise run bootstrap:reviewer-plugins`"
            )
    plugins = table(live.get("plugins"))
    for pid in sorted(plugins):
        # A disabled stub (e.g. mcp-policy's `[plugins."apify@apify"] enabled = false`) loads nothing.
        if table(plugins[pid]).get("enabled") is False:
            continue
        if "@" not in pid:
            errors.append(f"codex-marketplaces: plugin id {pid!r} names no marketplace")
            continue
        mkt = pid.split("@", 1)[1]
        if mkt not in names:
            errors.append(
                f"codex-marketplaces: plugin {pid} comes from non-allowlisted marketplace {mkt}; "
                f"remove it with `codex plugin remove {pid}`"
            )
    return errors


def check_codex_marketplaces(repo_root: Path) -> tuple[list[str], str]:
    """Codex uses only allowlisted (Codex-native) marketplaces and never imports Claude config."""
    mise_dir = repo_root / "unix/home/.config/mise"
    try:
        policy = json.loads(
            (mise_dir / "assets/codex/marketplaces.json").read_text(encoding="utf-8")
        )
        defaults = tomllib.loads(
            (mise_dir / "assets/codex/config-common.toml").read_text(encoding="utf-8")
        )
        reviewer = json.loads(
            (mise_dir / "assets/reviewer-plugins.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError) as exc:
        return [f"codex-marketplaces: cannot read policy files: {exc}"], ""
    errors = _codex_marketplace_policy_errors(policy, defaults, reviewer)
    if errors:
        return errors, ""
    if _live_host_skipped():
        return [], _skip_reason("allowlist consistent; live ~/.codex not verified")
    codex_home = Path(
        os.environ.get("CODEX_HOME") or Path.home() / ".codex"
    ).expanduser()
    config = codex_home / "config.toml"
    if not config.is_file():
        return [], "live Codex marketplaces not verified: no config.toml"
    try:
        live = tomllib.loads(config.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"codex-marketplaces: cannot parse {config}: {exc}"], ""
    errors = _codex_live_marketplace_errors(policy, live, reviewer)
    if errors:
        return errors, ""
    names = set(policy["allowed"]) | set(policy["builtin"])
    cache = codex_home / "plugins" / "cache"
    stale = (
        sorted(p.name for p in cache.iterdir() if p.is_dir() and p.name not in names)
        if cache.is_dir()
        else []
    )
    note = (
        f"; stale plugin caches (safe to delete): {', '.join(stale)}" if stale else ""
    )
    return (
        [],
        f"only allowlisted Codex marketplaces and plugins, desktop import off{note}",
    )


def check_mise_binary_integrity(repo_root: Path) -> tuple[list[str], str]:
    """Verify host:harden-bins, dcg guardrails/hooks, and 0555 binary immutability inside mise installs/."""
    errors: list[str] = []
    harden_task = (
        repo_root
        / "unix"
        / "home"
        / ".config"
        / "mise"
        / "tasks"
        / "host"
        / "harden-bins"
    )
    if not harden_task.is_file() or not os.access(harden_task, os.X_OK):
        errors.append(
            f"mise-binary-integrity: missing executable {harden_task.relative_to(repo_root)}"
        )

    dcg_cfg = repo_root / "unix" / "home" / ".config" / "dcg" / "config.toml"
    if not dcg_cfg.is_file():
        errors.append(
            "mise-binary-integrity: missing unix/home/.config/dcg/config.toml"
        )
    else:
        try:
            dcg_data = tomllib.loads(dcg_cfg.read_text(encoding="utf-8"))
            custom_paths = (
                (dcg_data.get("packs") or {}).get("custom_paths")
                if isinstance(dcg_data.get("packs"), dict)
                else None
            )
            if not isinstance(custom_paths, list) or not any(
                "packs/*.yaml" in str(p) for p in custom_paths
            ):
                errors.append(
                    "mise-binary-integrity: dcg config.toml missing packs.custom_paths for ~/.config/dcg/packs/*.yaml"
                )
        except tomllib.TOMLDecodeError as exc:
            errors.append(f"mise-binary-integrity: invalid dcg config.toml: {exc}")

    dcg_pack = (
        repo_root / "unix" / "home" / ".config" / "dcg" / "packs" / "mise-protect.yaml"
    )
    if not dcg_pack.is_file():
        errors.append(
            "mise-binary-integrity: missing unix/home/.config/dcg/packs/mise-protect.yaml"
        )
    else:
        pack_txt = dcg_pack.read_text(encoding="utf-8")
        if "custom.mise_protect" not in pack_txt:
            errors.append(
                "mise-binary-integrity: mise-protect.yaml missing id custom.mise_protect"
            )
        if shutil.which("dcg"):
            try:
                vp = subprocess.run(
                    ["dcg", "pack", "validate", str(dcg_pack)],
                    capture_output=True,
                    text=True,
                    stdin=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                )
                if vp.returncode != 0:
                    errors.append(
                        f"mise-binary-integrity: dcg pack validate failed: {vp.stderr.strip() or vp.stdout.strip()}"
                    )
            except (OSError, subprocess.SubprocessError) as exc:  # fmt: skip
                errors.append(f"mise-binary-integrity: dcg pack validate error: {exc}")

    agy_hook = (
        repo_root
        / "unix"
        / "home"
        / ".gemini"
        / "config"
        / "hooks"
        / "agy-dcg-guard.py"
    )
    if not agy_hook.is_file() or not os.access(agy_hook, os.X_OK):
        errors.append(
            f"mise-binary-integrity: missing executable {agy_hook.relative_to(repo_root)}"
        )

    hooks_json = repo_root / "unix" / "home" / ".gemini" / "config" / "hooks.json"
    if not hooks_json.is_file() or "agy-dcg-guard.py" not in hooks_json.read_text(
        encoding="utf-8"
    ):
        errors.append(
            "mise-binary-integrity: hooks.json missing dcg-guard entry referencing agy-dcg-guard.py"
        )

    for rel_asset in (
        "unix/home/.config/mise/assets/claude/dcg-hooks.json",
        "unix/home/.config/mise/assets/codex/dcg-hooks.json",
    ):
        ap = repo_root / rel_asset
        if not ap.is_file():
            errors.append(f"mise-binary-integrity: missing {rel_asset}")
        else:
            try:
                adata = json.loads(ap.read_text(encoding="utf-8"))
                if not isinstance((adata.get("hooks") or {}).get("PreToolUse"), list):
                    errors.append(
                        f"mise-binary-integrity: {rel_asset} missing PreToolUse hook list"
                    )
            except (OSError, json.JSONDecodeError) as exc:
                errors.append(
                    f"mise-binary-integrity: invalid JSON in {rel_asset}: {exc}"
                )

    if not _live_host_skipped():
        home = Path.home()
        data_dir = Path(
            os.environ.get("MISE_DATA_DIR", str(home / ".local" / "share" / "mise"))
        )
        installs_dir = data_dir / "installs"
        if installs_dir.is_dir():
            writable_bins: list[str] = []
            for cur_dir, dirnames, filenames in os.walk(
                installs_dir, followlinks=False
            ):
                vcpkg_root = ".vcpkg-root" in filenames
                dirnames[:] = [
                    d
                    for d in dirnames
                    if d not in BINARY_HARDEN_SKIP_DIRS
                    and not (vcpkg_root and d in VCPKG_SCRATCH_DIRS)
                    and not (sys.platform == "darwin" and d.endswith(".app"))
                    and not os.path.islink(os.path.join(cur_dir, d))
                ]
                for fname in filenames:
                    fpath = os.path.join(cur_dir, fname)
                    try:
                        st = os.lstat(fpath)
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode) or (st.st_mode & 0o111) == 0:
                        continue
                    if (st.st_mode & 0o222) == 0:
                        continue
                    try:
                        with open(fpath, "rb") as fh:
                            hdr = fh.read(4)
                    except OSError:
                        continue
                    if hdr in COMPILED_BINARY_MAGICS:
                        writable_bins.append(fpath)
            if writable_bins:
                preview = ", ".join(writable_bins[:5])
                extra = (
                    f" (+{len(writable_bins) - 5} more)"
                    if len(writable_bins) > 5
                    else ""
                )
                errors.append(
                    f"mise-binary-integrity: {len(writable_bins)} compiled binary(ies) writable in {installs_dir}: {preview}{extra} (run `mise run host:harden-bins`)"
                )

    return (
        errors,
        "mise-binary-integrity: harden-bins, dcg guardrails/hooks, and 0555 binary immutability verified",
    )


def check_agy_rc_health(
    repo_root: Path, *, strict_host: bool = False
) -> tuple[list[str], str]:
    """Verify Antigravity CLI Remote Control guard task and LaunchAgent health when configured."""
    guard = (
        repo_root
        / "unix"
        / "home"
        / ".config"
        / "mise"
        / "tasks"
        / "host"
        / "agy-rc-guard"
    )
    if not guard.is_file() or not os.access(guard, os.X_OK):
        return [f"agy-rc-health: missing executable {guard.relative_to(repo_root)}"], ""
    home = Path.home()
    if (
        _live_host_skipped()
        or sys.platform != "darwin"
        or (home / ".config" / "dotfiles-v2" / "vm-env.sh").is_file()
    ):
        return [], "Non-macOS/CI/VM: skipped live agy-rc-health"
    plist = (
        home / "Library" / "LaunchAgents" / "com.google.antigravity-cli-daemon.plist"
    )
    try:
        proc = subprocess.run(
            [
                "mise",
                "-C",
                str(repo_root),
                "run",
                "-q",
                "host:agy-rc-guard",
                "--check",
                "--json",
            ],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # fmt: skip
        return [f"agy-rc-health: failed executing agy-rc-guard: {exc}"], ""
    if not proc.stdout.strip():
        return [
            f"agy-rc-health: empty output (rc={proc.returncode}): {proc.stderr.strip()}"
        ], ""
    try:
        data = json.loads(proc.stdout.strip().splitlines()[-1])
    except json.JSONDecodeError as exc:
        return [f"agy-rc-health: invalid JSON ({exc})"], ""
    if not plist.is_file() and not strict_host and data.get("rc_running") is not True:
        return (
            [],
            "pre-activation: com.google.antigravity-cli-daemon LaunchAgent not yet installed (tasks/host/agy-rc-guard ready)",
        )
    if proc.returncode != 0:
        issues = data.get("issues") or []
        return [f"agy-rc-health: {item}" for item in issues] or [
            f"agy-rc-health: exited {proc.returncode}"
        ], ""
    return [], "agy-rc-health: Antigravity Remote Control daemon and token healthy"


def _gemini_legacy_skills() -> ModuleType:
    """Load the legacy-mirror predicate shared with `host:sync-gemini`."""
    lib_dir = Path(__file__).resolve().parents[2] / "unix/home/.config/mise/lib"
    sys.path.insert(0, str(lib_dir))
    try:
        return importlib.import_module("gemini_legacy_skills")
    finally:
        sys.path.remove(str(lib_dir))


def check_skills_6harness_parity(repo_root: Path) -> tuple[list[str], str]:
    """Verify canonical ~/.agents/skills coverage across Codex, OpenCode, AGY, Claude, ZCode, and Hermes."""
    errors: list[str] = []
    repo_skills_dir = repo_root / "unix" / "home" / ".agents" / "skills"
    required_skills = (
        "agy-session-ops",
        "mise-bootstrap-ops",
        "post-task-learn",
        "pwf-status",
        "vercel-board",
    )
    for skill in required_skills:
        if not (repo_skills_dir / skill / "SKILL.md").is_file():
            errors.append(
                f"skills-6harness-parity: missing canonical unix/home/.agents/skills/{skill}/SKILL.md"
            )
    bootstrap_skills = (
        repo_root
        / "unix"
        / "home"
        / ".config"
        / "mise"
        / "tasks"
        / "bootstrap"
        / "skills"
    )
    hermes_sync = (
        repo_root
        / "unix"
        / "home"
        / ".config"
        / "mise"
        / "tasks"
        / "hermes"
        / "skills-sync"
    )
    for p in (bootstrap_skills, hermes_sync):
        if not p.is_file() or not os.access(p, os.X_OK):
            errors.append(
                f"skills-6harness-parity: missing executable {p.relative_to(repo_root)}"
            )
    if _live_host_skipped():
        return errors, _skip_reason("repo-level 6-harness skill structure verified")

    home = Path.home()
    is_cutover, _ = _is_dotfiles_v2_mise_cutover(home, repo_root=repo_root)
    if not is_cutover:
        return errors, "PRE-CUTOVER: repo-level 6-harness skill structure verified"

    agents_skills = home / ".agents" / "skills"
    gemini_skills = home / ".gemini" / "config" / "skills"
    claude_skills = home / ".claude" / "skills"
    for legacy in _gemini_legacy_skills().legacy_entries(gemini_skills, agents_skills):
        errors.append(
            f"skills-6harness-parity: legacy {legacy} still present; agy reads {agents_skills} natively (run `mise run host:sync-gemini`)"
        )
    if shutil.which("agentsview"):
        av_skill = agents_skills / "agentsview-finding-history"
        if not (av_skill / "SKILL.md").is_file() or av_skill.is_symlink():
            errors.append(
                "skills-6harness-parity: ~/.agents/skills/agentsview-finding-history must be a real agentsview-managed dir (run `mise run bootstrap:skills`)"
            )
        if not (claude_skills / "agentsview-finding-history").is_symlink():
            errors.append(
                "skills-6harness-parity: ~/.claude/skills/agentsview-finding-history must symlink to ../../.agents/skills/agentsview-finding-history"
            )
    for skill in required_skills:
        host_req = agents_skills / skill
        if not (host_req / "SKILL.md").is_file():
            errors.append(
                f"skills-6harness-parity: missing canonical host skill ~/.agents/skills/{skill}/SKILL.md (run `mise run bootstrap:skills`)"
            )
    if agents_skills.is_dir():
        for skill_entry in sorted(agents_skills.iterdir()):
            if not (skill_entry / "SKILL.md").is_file():
                continue
            claude_target = claude_skills / skill_entry.name
            if claude_target.is_symlink():
                if claude_target.resolve(strict=False) != skill_entry.resolve(
                    strict=False
                ):
                    errors.append(
                        f"skills-6harness-parity: ~/.claude/skills/{skill_entry.name} symlink mismatch against {skill_entry}"
                    )
            elif not (
                claude_target.is_dir() and (claude_target / "SKILL.md").is_file()
            ):
                errors.append(
                    f"skills-6harness-parity: ~/.claude/skills/{skill_entry.name} missing/invalid against {skill_entry}"
                )
    zcode_skills = home / ".zcode" / "skills"
    if zcode_skills.is_symlink():
        if zcode_skills.resolve(strict=False) == agents_skills.resolve(strict=False):
            errors.append(
                f"skills-6harness-parity: stale ~/.zcode/skills root symlink -> {agents_skills}; zcode reads ~/.agents/skills natively"
            )
    elif zcode_skills.is_dir():
        for stale in sorted(zcode_skills.iterdir()):
            if (
                stale.is_symlink()
                and os.readlink(stale) == f"../../.agents/skills/{stale.name}"
            ):
                errors.append(
                    f"skills-6harness-parity: stale ~/.zcode/skills/{stale.name} mirror; zcode reads ~/.agents/skills natively"
                )
    hermes_cfg = home / ".hermes" / "config.yaml"
    if hermes_cfg.is_file():
        htext = hermes_cfg.read_text(encoding="utf-8", errors="replace")
        if "~/.agents/skills" not in htext and str(agents_skills) not in htext:
            errors.append(
                "skills-6harness-parity: ~/.hermes/config.yaml missing ~/.agents/skills under external_dirs"
            )
    return (
        errors,
        "6-harness skills parity verified across Codex, OpenCode, AGY, Claude, ZCode, and Hermes",
    )


def check_agents_skills_upstream(
    repo_root: Path,
) -> tuple[list[str], list[str], str]:
    """Canonical skills' upstream metadata matches the allowlist asset.

    Mixed severity: missing/invalid metadata, unlisted non-original skills,
    allowlist drift and marketplace copies are errors; a skill name that
    collides with a known unrelated third-party skill is INFO only. The
    audit module loads from this script's own directory, not the (possibly
    canary-fixture) repo root, so the check runs identically either way.
    """
    path = Path(__file__).resolve().parent / "skills_audit.py"
    spec = importlib.util.spec_from_file_location("skills_audit", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.audit_repo(repo_root)


def _load_reviewer_plugins_lib(repo_root: Path):
    import importlib.util

    path = repo_root / "unix/home/.config/mise/lib/reviewer_plugins.py"
    spec = importlib.util.spec_from_file_location("reviewer_plugins", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_SHIP_SKILLS = ("ship-local", "steward")


def _claude_settings_ship_errors(label: str, data: object) -> list[str]:
    """Claude settings that remove /ship or /steward: flag-fetch killers in `env`, skill overrides, bundled skills off."""
    if not isinstance(data, dict):
        return []
    errors: list[str] = []
    env = data.get("env")
    if isinstance(env, dict):
        for name in sorted(_FLAG_FETCH_KILLERS & set(env)):
            errors.append(
                f"claude-ship-env: {label} env sets {name}; it turns off feature-flag fetching and removes /ship and /steward"
            )
    overrides = data.get("skillOverrides")
    if isinstance(overrides, dict):
        for skill in _SHIP_SKILLS:
            if str(overrides.get(skill, "")).lower() == "off":
                errors.append(
                    f"claude-ship-env: {label} skillOverrides turns off {skill}"
                )
    if data.get("disableBundledSkills") is True:
        errors.append(
            f"claude-ship-env: {label} disableBundledSkills removes /ship and /steward"
        )
    return errors


# Synced plugins whose bundled connector MCP servers (slack, notion, gmail, ...) the owner keeps off
# in every Claude Code session; they are for Claude Desktop work. `disableClaudeAiConnectors` does
# not cover plugin-bundled servers, so `enabledPlugins` must turn them off (owner, 2026-12-01).
_CONNECTOR_PLUGINS = ("finance@synced", "productivity@synced")


def _connector_plugins_off(data: object) -> bool:
    plugins = data.get("enabledPlugins") if isinstance(data, dict) else None
    return isinstance(plugins, dict) and all(
        plugins.get(name) is False for name in _CONNECTOR_PLUGINS
    )


def _claude_settings_mcp_errors(label: str, data: object) -> list[str]:
    """Owner rule: claude.ai connectors stay off unless a concrete need is shown."""
    if not isinstance(data, dict):
        return []
    errors: list[str] = []
    plugins = data.get("enabledPlugins")
    if isinstance(plugins, dict):
        for name in _CONNECTOR_PLUGINS:
            if plugins.get(name) is True:
                errors.append(
                    f"claude-ship-env: {label} enabledPlugins turns {name} on; its connector MCP servers stay off in Claude Code"
                )
    if data.get("disableClaudeAiConnectors") is False:
        errors.append(
            f"claude-ship-env: {label} disableClaudeAiConnectors=false turns claude.ai connectors on"
        )
    env = data.get("env")
    if isinstance(env, dict) and str(
        env.get("ENABLE_CLAUDEAI_MCP_SERVERS", "")
    ).lower() in {"1", "true", "yes", "on"}:
        errors.append(
            f"claude-ship-env: {label} env ENABLE_CLAUDEAI_MCP_SERVERS turns claude.ai connectors on"
        )
    return errors


def _env_url_host(text: str, var: str) -> str:
    """Return the lowercased host of ``export VAR="https://host/..."`` in a shell env file."""
    m = re.search(
        rf'^\s*(?:export\s+)?{var}="?https?://([^/:"\s]+)', text, re.MULTILINE
    )
    return m.group(1).rstrip(".").lower() if m else ""


def _board_env_errors(home: Path) -> list[str]:
    """BOARD_URL must name the pc Hub: not a local board, and the same host as agentsview."""
    errors: list[str] = []
    env_sh = home / ".config" / "board" / "env.sh"
    if env_sh.is_file():
        text = env_sh.read_text(encoding="utf-8", errors="replace")
        if re.search(r"BOARD_URL=\"?https?://(127\.0\.0\.1|localhost)", text):
            errors.append(
                "board-pc-only: ~/.config/board/env.sh points at a local board; "
                "run `mise -C ~ run hub:sync-clients`"
            )
        # hub:sync-clients writes both client envs from the same pc Hub name, so a board host
        # that differs from the agentsview host is a stale or hand-written board env.
        av_sh = home / ".config" / "agentsview" / "env.sh"
        board_host = _env_url_host(text, "BOARD_URL")
        av_host = (
            _env_url_host(
                av_sh.read_text(encoding="utf-8", errors="replace"), "AGENTSVIEW_SERVER"
            )
            if av_sh.is_file()
            else ""
        )
        if board_host and av_host and board_host != av_host:
            errors.append(
                "board-pc-only: ~/.config/board/env.sh names a different host than the pc Hub "
                "in ~/.config/agentsview/env.sh; run `mise -C ~ run hub:sync-clients`"
            )
    return errors


def check_board_pc_only() -> tuple[list[str], str]:
    """Boards are hosted only on pc: no board daemon, listener, serve route or local BOARD_URL on a Mac."""
    if platform.system() != "Darwin":
        env_errors = _board_env_errors(Path.home())
        return env_errors, "not a Mac; pc hosts the board and BOARD_URL points at it"
    errors: list[str] = []
    home = Path.home()

    def run(cmd: list[str]) -> str:
        try:
            return subprocess.run(
                cmd, capture_output=True, text=True, timeout=20, check=False
            ).stdout
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"board-pc-only: `{' '.join(cmd)}` failed: {exc}")
            return ""

    if shutil.which("pitchfork"):
        try:
            rows = json.loads(run(["pitchfork", "list", "--json"]) or "[]")
        except json.JSONDecodeError:
            rows = []
        for row in rows if isinstance(rows, list) else []:
            daemon_id = str(row.get("id") or "") if isinstance(row, dict) else ""
            if daemon_id.endswith("/vercel-board") and row.get("status") == "running":
                errors.append(
                    f"board-pc-only: pitchfork daemon {daemon_id} is running on this Mac; "
                    "run `pitchfork stop vercel-board`"
                )
    if shutil.which("lsof"):
        pids = [
            pid
            for pid in run(["lsof", "-nP", "-iTCP:4100", "-sTCP:LISTEN", "-t"]).split()
            if "board" in run(["ps", "-o", "command=", "-p", pid])
        ]
        if pids:
            errors.append(
                f"board-pc-only: a board process listens on TCP 4100 on this Mac (pids {' '.join(pids)}); "
                "boards run only on pc"
            )
    if shutil.which("tailscale") and "127.0.0.1:4100" in run(
        ["tailscale", "serve", "status", "--json"]
    ):
        errors.append(
            "board-pc-only: tailscale serve still proxies to the Mac board (127.0.0.1:4100); "
            "run `tailscale serve --https=443 off`"
        )
    errors.extend(_board_env_errors(home))
    return errors, "no board runs on this Mac and BOARD_URL points at pc"


SHIP_PACK_RULES = (
    "push-no-verify",
    "push-hooks-path-override",
    "push-hook-config-override",
    "push-hk-skip-env",
    "git-config-env-injection",
    "persistent-hooks-path",
    "push-config-redirect",
    "push-alias-skip-hooks",
    "ship-marker-forgery",
)


HK_SHADOW_CONFIGS = (
    "hk.local.pkl",
    ".hkrc.pkl",
    ".config/hk.local.pkl",
    ".config/hk.pkl",
    "hk.toml",
    "hk.yaml",
    "hk.yml",
    "hk.json",
)
HK_TOP_LEVEL_ENV = {"GIT_OPTIONAL_LOCKS": "0"}
# The pre-push hook's env must be exactly this: dotfiles-sanctioned hides the caller worktree's mise config
# (MISE_IGNORED_CONFIG_PATHS) from the task it runs, and the push hooks judge that worktree, so they read its config as
# a direct push does (docs/shipping/pr-finish.md). Any other hook-level value could carry an owner-push marker past
# review-receipts.
PRE_PUSH_HOOK_ENV = {"MISE_IGNORED_CONFIG_PATHS": ""}
HK_TOP_LEVEL_KEYS = frozenset(
    {"min_hk_version", "env", "recheck_after_fix", "hooks", "steps"}
)


HK_SKIP_HOOK = "pre-push"
HK_FALSY = frozenset({"0", "false", "no", "off", ""})


def _git_hk_skip_error(repo_root: Path) -> str:
    """Non-empty reason when git config (local, global or system) skips hk, or git cannot answer (fail closed)."""
    try:
        out = subprocess.run(
            ["git", "-C", str(repo_root), "config", "--get-regexp", r"^hk\.skip"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return "git config --get-regexp hk.skip timed out (fail closed)"
    except OSError as exc:
        return f"cannot run git to read hk.skip git config ({type(exc).__name__}: {exc}); fail closed"
    if out.returncode == 0:
        key = (out.stdout.split() or ["hk.skip*"])[0]
        return f"git config {key} skips hk steps or hooks"
    if out.returncode != 1:  # exit 1 is git's "no matching key"
        detail = (out.stderr.strip().splitlines() or ["no output"])[-1]
        return f"git config --get-regexp hk.skip exited {out.returncode} ({detail}); fail closed"
    return ""


def _skip_names(value: str) -> set[str]:
    return {n for n in re.split(r"[,\s]+", value) if n}


def _hk_env_skip_error(env: Mapping[str, str]) -> str:
    """Non-empty reason when an hk env variable in `env` skips a gated step, the pre-push hook or hk itself.

    Sees only this process's environment; agent shells are covered by dcg `custom.ship_protocol`.
    """
    for var in ("HK_SKIP_STEPS", "HK_SKIP_STEP"):
        hit = sorted(_skip_names(env.get(var, "")) & set(GATE_STEPS))
        if hit:
            return (
                f"{var} skips gated step {', '.join(hit)} in the doctor's environment"
            )
    for var in ("HK_SKIP_HOOK", "HK_SKIP_HOOKS"):
        if HK_SKIP_HOOK in _skip_names(env.get(var, "")):
            return f"{var} skips the {HK_SKIP_HOOK} hook in the doctor's environment"
    if "HK" in env and env["HK"].strip().lower() in HK_FALSY:
        return "HK is set to a false value (HK=0 bypasses hk's hook launcher) in the doctor's environment"
    if env.get("HK_FILE"):
        return "HK_FILE replaces the project hk.pkl the doctor evaluates"
    if _skip_names(env.get("HK_EXCLUDE", "")):
        return (
            "HK_EXCLUDE excludes files from every hk step in the doctor's environment"
        )
    return ""


def _hk_user_config_path(env: Mapping[str, str]) -> Path:
    """User config hk 2.14 reads: $HK_CONFIG_DIR, else $XDG_CONFIG_HOME/hk, else ~/.config/hk, plus config.pkl."""
    if env.get("HK_CONFIG_DIR"):
        base = Path(env["HK_CONFIG_DIR"])
    elif env.get("XDG_CONFIG_HOME"):
        base = Path(env["XDG_CONFIG_HOME"]) / "hk"
    else:
        base = Path(env.get("HOME") or Path.home()) / ".config" / "hk"
    return base / "config.pkl"


def _hk_user_config_error(pkl: str, env: Mapping[str, str]) -> str:
    """Non-empty reason when the user-level hk config skips a gated step or the pre-push hook, or cannot be read."""
    path = _hk_user_config_path(env)
    if not os.path.lexists(path):
        return ""
    try:
        out = subprocess.run(
            [pkl, "eval", "-f", "json", str(path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=25,
            env=dict(env),
            stdin=subprocess.DEVNULL,
        )
        if out.returncode != 0:
            tail = (out.stderr.strip().splitlines() or ["pkl eval failed"])[-1]
            return f"cannot evaluate user hk config {path}: {tail} (fail closed)"
        cfg = json.loads(out.stdout)
        if not isinstance(cfg, dict):
            return f"user hk config {path} did not evaluate to a mapping (fail closed)"
        steps = cfg.get("skip_steps") or []
        hooks = cfg.get("skip_hooks") or []
        hit = sorted(set(steps) & set(GATE_STEPS))
        if hit:
            return f"user hk config {path} sets skip_steps covering gated step {', '.join(hit)}"
        if HK_SKIP_HOOK in hooks:
            return f"user hk config {path} sets skip_hooks covering {HK_SKIP_HOOK}"
        if cfg.get("exclude"):
            return f"user hk config {path} sets exclude (it can hide files from a gated step)"
        # Top-level env reaches every gated step (an owner-push marker would pass review-receipts).
        if cfg.get("env"):
            return (
                f"user hk config {path} sets env (it is merged into every gated step)"
            )
        if cfg.get("defaults"):
            return f"user hk config {path} sets defaults (a skip_steps/skip_hooks/exclude source)"
        pre_push = (cfg.get("hooks") or {}).get(HK_SKIP_HOOK)
        if isinstance(pre_push, dict) and (
            pre_push.get("enabled", True) is not True or pre_push.get("env")
        ):
            return (
                f"user hk config {path} disables or sets env on the {HK_SKIP_HOOK} hook"
            )
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        return f"cannot read user hk config {path}: {type(exc).__name__}: {exc} (fail closed)"
    return ""


def mutable_hk_override_error(repo_root: Path, env: Mapping[str, str]) -> str:
    """Explain any mutable config that invalidates checks against the committed hk.pkl."""
    pkl = shutil.which("pkl", path=env.get("PATH"))
    if pkl is None:
        return "pkl is not on PATH (fail closed)"
    shadows = [name for name in HK_SHADOW_CONFIGS if (repo_root / name).exists()]
    if shadows:
        return f"{', '.join(shadows)} overrides hk.pkl (it can skip a gated step)"
    return (
        _git_hk_skip_error(repo_root)
        or _hk_env_skip_error(env)
        or _hk_user_config_error(pkl, env)
    )


def _evaluated_pre_push_steps(repo_root: Path) -> tuple[dict[str, Any] | None, str]:
    """Return hooks["pre-push"].steps as evaluated by pkl, or (None, reason) when it cannot be read."""
    override = mutable_hk_override_error(repo_root, os.environ)
    if override:
        return None, override
    try:
        out = subprocess.run(
            [
                "pkl",
                "eval",
                "-f",
                "json",
                # hk:/ module URIs are served by the running hk (hk 2.16+).
                "--external-module-reader",
                "hk=hk read",
                str(repo_root / "hk.pkl"),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=25,
        )
        if out.returncode != 0:
            return None, (out.stderr.strip().splitlines() or ["pkl eval failed"])[-1]
        config = json.loads(out.stdout)
        # Top-level skip_steps / skip_hooks / exclude / profiles ... make hk skip a gate without touching the
        # step, so the config may carry only these keys (and no HK_* env).
        extra = sorted(set(config) - HK_TOP_LEVEL_KEYS)
        # Top-level env is merged into every step's environment (an owner-push marker would pass
        # review-receipts), so it must be exactly the one benign variable hk.pkl sets.
        if config.get("env") != HK_TOP_LEVEL_ENV:
            extra.append("env")
        if extra:
            return (
                None,
                f"hk.pkl sets top-level {', '.join(extra)} (it can skip a gated step or hook)",
            )
        hook = config["hooks"]["pre-push"]
        if hook.get("enabled", True) is not True:
            return None, 'hooks["pre-push"] is disabled (enabled = false)'
        odd = sorted(
            k
            for k, v in hook.items()
            if (
                k not in ("steps", "enabled", "fail_on_fix")
                and not (k == "env" and v == PRE_PUSH_HOOK_ENV)
            )
            or (k == "fail_on_fix" and v is not False)
        )
        if odd:
            return (
                None,
                f'hooks["pre-push"] sets {", ".join(odd)} (it must run the plain check path)',
            )
        if hook.get("env") != PRE_PUSH_HOOK_ENV:
            return (
                None,
                f'hooks["pre-push"] env must be exactly {PRE_PUSH_HOOK_ENV} (the hooks read the pushed worktree\'s '
                "mise config even inside dotfiles-sanctioned pr:ship)",
            )
        steps = hook["steps"]
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return (
        (steps, "")
        if isinstance(steps, dict)
        else (None, "pre-push steps not a mapping")
    )


# Pre-push steps the ship-protocol doctor holds to an allowlist: every evaluated field must equal the
# step's GATE_INERT_BASELINE entry (its required values plus the hk defaults), so any other field that can
# skip, rewire or soften the gate (condition, glob, check_diff, prefix, shell, env, depends, fix ...) is
# refused by name. `tests` only runs under `hk test`, never on a push, so it is not compared.
GATE_STEPS = ("review-receipts", "betterleaks-commits", "private-paths-outgoing")
GATE_IGNORED_FIELDS = ("tests",)
# Fields hk always emits as an empty default. Any other field absent from the baseline is refused when
# present at all: an empty value can still skip a step (`glob = ""`, `types = List()`, `exclude = ""`).
GATE_EMPTY_DEFAULTS: dict[str, Any] = {
    "required": [],
    "depends": [],
    "exclude": [],
    "env": {},
    "sandbox_writable": [],
}


SHIP_GATE_ARGV = [
    "python3",
    "-I",
    "-B",
    "unix/home/.gemini/config/hooks/agy-code-review-guard.py",
    "--check-push",
]

LEAK_GATE_ARGV = [
    "python3",
    "-I",
    "-B",
    "tasks/py/push_leak_scan.py",
    "{{hook_args}}",
]


# hk version whose evaluated Step defaults GATE_INERT_BASELINE was captured from. A bump of the pinned
# `[tools].hk` must regenerate the dict (`doctor_checks.py gate-baseline`) and update this in the same PR.
GATE_INERT_BASELINE_HK = "2.18.0"

# Pkl of each gated step's required (non-default) fields, per step name, and the Pkl expression it extends
# (a Builtins entry carries its own non-default fields). `gate-baseline` evaluates both against the pinned hk
# Config.pkl/Builtins.pkl and keeps every non-empty field, which is exactly what GATE_INERT_BASELINE holds.
# These bodies mirror the steps in hk.pkl `prePushSteps`; the doctor compares the evaluated hk.pkl to the result.
GATE_BASELINE_STEP_BASE: dict[str, str] = {
    "review-receipts": "new Step",
    "betterleaks-commits": "(Builtins.betterleaks)",
    "private-paths-outgoing": "new Step",
}
GATE_BASELINE_STEP_PKL: dict[str, str] = {
    "review-receipts": f"""
        exclusive = true
        stdin = "{{{{hook_stdin}}}}"
        check = new CommandSpec {{
          command = new Command {{ argv = List({", ".join(json.dumps(a) for a in SHIP_GATE_ARGV)}) }}
          effect = "read"
        }}
""",
    "betterleaks-commits": f"""
        scan = "commits"
        stdin = "{{{{hook_stdin}}}}"
        check = new CommandSpec {{
          command = new Command {{ argv = List({", ".join(json.dumps(a) for a in LEAK_GATE_ARGV)}) }}
          effect = "read"
        }}
        env {{ ["BETTERLEAKS_CONFIG"] = ".betterleaks.toml" }}
""",
    "private-paths-outgoing": """
        exclusive = true
        stdin = "{{hook_stdin}}"
        check = new CommandSpec {
          command = new Command {
            argv = List(
              "mise",
              "run",
              "privacy:scan",
              "--outgoing",
              "--hook-args",
              "{{hook_args}}",
            )
          }
          effect = "read"
        }
""",
}

_GATE_COMMON: dict[str, Any] = {
    "_type": "step",
    "allow_binary": False,
    "allow_symlinks": False,
    "cache": False,
    "allow_failure": False,
    "apply_check_diff": True,
    "check_after_diff": False,
    "check_failed_files": False,
    "check_first": False,
    "batch": False,
    "clean_git_env": False,
    "stomp": False,
    "interactive": False,
    "sandbox_network": False,
    "hide": False,
    "output_summary": "stderr",
}
GATE_INERT_BASELINE: dict[str, dict[str, Any]] = {
    "review-receipts": {
        **_GATE_COMMON,
        "exclusive": True,
        "stdin": "{{hook_stdin}}",
        "requires_ref_range": False,
        "check": {"command": {"argv": SHIP_GATE_ARGV}, "effect": "read"},
    },
    "betterleaks-commits": {
        **_GATE_COMMON,
        "exclusive": False,
        "stdin": "{{hook_stdin}}",
        "requires_ref_range": True,
        "check": {"command": {"argv": LEAK_GATE_ARGV}, "effect": "read"},
        "env": {"BETTERLEAKS_CONFIG": ".betterleaks.toml"},
    },
    "private-paths-outgoing": {
        **_GATE_COMMON,
        "exclusive": True,
        "stdin": "{{hook_stdin}}",
        "requires_ref_range": False,
        "check": {
            "command": {
                "argv": [
                    "mise",
                    "run",
                    "privacy:scan",
                    "--outgoing",
                    "--hook-args",
                    "{{hook_args}}",
                ]
            },
            "effect": "read",
        },
    },
}


def _gate_disablers(name: str, step: dict[str, Any]) -> list[str]:
    """Fields of the evaluated pre-push step `name` that differ from its GATE_INERT_BASELINE entry."""
    baseline = GATE_INERT_BASELINE[name]
    found = [
        key
        for key, want in baseline.items()
        if key not in GATE_IGNORED_FIELDS and step.get(key) != want
    ]
    # Allowlist: any other evaluated field, even with an empty value (for example condition, glob,
    # check_diff, check_list_files, fix, stage, prefix, shell, depends, batch_min_files) can rewire,
    # skip or soften the check, so refuse it.
    found += [
        key
        for key, value in step.items()
        if key not in baseline
        and key not in GATE_IGNORED_FIELDS
        and not (
            key in GATE_EMPTY_DEFAULTS
            and type(value) is type(GATE_EMPTY_DEFAULTS[key])
            and value == GATE_EMPTY_DEFAULTS[key]
        )
    ]
    return found


GATE_BASELINE_REGEN_CMD = "python3 -I -B tasks/py/doctor_checks.py gate-baseline"


def _pinned_hk_version(repo_root: Path) -> str | None:
    """`[tools].hk` version pinned in the managed global mise config, or None when unreadable."""
    try:
        mise_dir = repo_root / "unix/home/.config/mise"
        if not (mise_dir / "config.toml").is_file():
            return None
        cfg = _mise_config_files().global_config(mise_dir)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):  # fmt: skip
        return None
    tools = cfg.get("tools")
    tool = tools.get("hk") if isinstance(tools, dict) else None
    version = tool.get("version") if isinstance(tool, dict) else tool
    return version if isinstance(version, str) else None


def _installed_hk_version() -> str | None:
    """Version printed by `hk --version`, or None when hk is absent or unparsable."""
    hk = shutil.which("hk")
    if hk is None:
        return None
    try:
        out = subprocess.run(
            [hk, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):  # fmt: skip
        return None
    match = re.search(r"\d+\.\d+\.\d+\S*", out.stdout)
    return match.group(0) if match else None


def _baseline_drift(repo_root: Path) -> tuple[str, str]:
    """(pin_error, drift_hint): pin_error is non-empty when the pinned hk differs from the baseline."""
    pinned = _pinned_hk_version(repo_root)
    installed = _installed_hk_version()
    # hk.pkl's Builtins.pkl import picks the Config.pkl whose defaults get evaluated, so it must agree too.
    try:
        pkl_text = (repo_root / "hk.pkl").read_text(encoding="utf-8")
    except OSError:  # fmt: skip
        pkl_text = ""
    live_lines = [
        ln for ln in pkl_text.splitlines() if not ln.lstrip().startswith("//")
    ]
    imported = sorted(
        {
            m
            for ln in live_lines
            for m in re.findall(r"hk/releases/download/v([^/\s\"]+)/hk@", ln)
        }
    )
    # `hk:/Builtins.pkl` is served by the running hk (`hk read`), so it tracks [tools].hk
    # instead of pinning a package version in hk.pkl.
    hk_scheme = any(re.search(r'import\s+"hk:/Builtins\.pkl"', ln) for ln in live_lines)
    if hk_scheme and imported:
        imported_version = f"{', '.join(imported)} and hk:/Builtins.pkl"
    elif hk_scheme:
        # hk:/ carries no version of its own; [tools].hk is checked below.
        imported_version = GATE_INERT_BASELINE_HK
    else:
        imported_version = (
            imported[0] if len(imported) == 1 else (", ".join(imported) or None)
        )
    pin_error = ""
    if imported_version != GATE_INERT_BASELINE_HK:
        pin_error = (
            f"ship-protocol: hk.pkl hk import is {imported_version or 'missing'} but GATE_INERT_BASELINE was captured "
            f"from hk {GATE_INERT_BASELINE_HK}; regenerate it with `{GATE_BASELINE_REGEN_CMD}` and keep the "
            "hk.pkl hk import, [tools].hk and GATE_INERT_BASELINE_HK on one version"
        )
    elif pinned != GATE_INERT_BASELINE_HK:
        pin_error = (
            f"ship-protocol: hk is pinned to {pinned} but GATE_INERT_BASELINE was captured from "
            f"hk {GATE_INERT_BASELINE_HK}; regenerate it with `{GATE_BASELINE_REGEN_CMD}`, paste the output "
            "over GATE_INERT_BASELINE and set GATE_INERT_BASELINE_HK to the pinned version"
        )
    differing = next(
        (v for v in (pinned, installed) if v and v != GATE_INERT_BASELINE_HK), None
    )
    hint = (
        f" (hk is {differing} but GATE_INERT_BASELINE was captured from {GATE_INERT_BASELINE_HK};"
        f" a changed hk default is the likely cause, regenerate it with `{GATE_BASELINE_REGEN_CMD}`)"
        if differing
        else ""
    )
    return pin_error, hint


def regenerate_inert_baseline(
    hk_version: str, step: str = "review-receipts"
) -> dict[str, Any]:
    """Evaluate the step against hk `hk_version`'s Config.pkl/Builtins.pkl and return its baseline dict.

    Keeps every non-empty evaluated field (including False defaults) except GATE_IGNORED_FIELDS,
    which is exactly what GATE_INERT_BASELINE[step] holds.
    """
    pkl = shutil.which("pkl")
    if pkl is None:
        raise RuntimeError("pkl is not on PATH")
    if step not in GATE_BASELINE_STEP_PKL:
        raise RuntimeError(
            f"unknown gated step {step!r}; known: {sorted(GATE_BASELINE_STEP_PKL)}"
        )
    if not re.fullmatch(r"\d+\.\d+\.\d+", hk_version):
        raise RuntimeError(f"not a plain hk version: {hk_version!r}")
    pkg = f"package://github.com/jdx/hk/releases/download/v{hk_version}/hk@{hk_version}"
    src = (
        f'amends "{pkg}#/Config.pkl"\n'
        f'import "{pkg}#/Builtins.pkl"\n'
        f'hooks {{ ["pre-push"] {{ steps {{ ["probe"] = {GATE_BASELINE_STEP_BASE[step]} {{{GATE_BASELINE_STEP_PKL[step]}}} }} }} }}\n'
    )
    with tempfile.TemporaryDirectory() as tmp:
        probe = Path(tmp) / "probe.pkl"
        probe.write_text(src, encoding="utf-8")
        try:
            out = subprocess.run(
                [pkl, "eval", "-f", "json", str(probe)],
                capture_output=True,
                text=True,
                check=False,
                timeout=120,
            )
        except (OSError, subprocess.SubprocessError) as exc:  # fmt: skip
            raise RuntimeError(f"{type(exc).__name__}: {exc}") from exc
    if out.returncode != 0:
        raise RuntimeError((out.stderr.strip().splitlines() or ["pkl eval failed"])[-1])
    try:
        evaluated = json.loads(out.stdout)["hooks"]["pre-push"]["steps"]["probe"]
    except (ValueError, KeyError) as exc:  # fmt: skip
        raise RuntimeError(f"unexpected pkl output: {exc}") from exc
    return {
        k: v
        for k, v in evaluated.items()
        if k not in GATE_IGNORED_FIELDS and v not in (None, [], {}, "")
    }


SHIPKIT_TASKS = (
    "pr/ship",
    "pr/land",
    "worktree/new",
    "worktree/rm",
    "herdr/tidy",
    "doctor/matrix",
)


def check_ship_protocol(repo_root: Path) -> tuple[list[str], str]:
    """The shipping protocol is enforced, not just documented (docs/pr-shipping-protocol.md)."""
    errors: list[str] = []
    # Ask pkl for the evaluated pre-push hook so comments or dead text cannot satisfy the check.
    pre_push, pkl_err = _evaluated_pre_push_steps(repo_root)
    pin_error, drift_hint = _baseline_drift(repo_root)
    if pin_error:
        errors.append(pin_error)
    receipts = (pre_push or {}).get("review-receipts")
    argv = (
        receipts.get("check", {}).get("command", {}).get("argv", [])
        if isinstance(receipts, dict)
        and isinstance(receipts.get("check"), dict)
        and isinstance(receipts["check"].get("command"), dict)
        else []
    )
    if pkl_err:
        errors.append(
            f"ship-protocol: cannot evaluate hk.pkl pre-push steps: {pkl_err}"
        )
    elif "--check-push" not in argv:
        errors.append(
            "ship-protocol: evaluated hk.pkl pre-push hook lacks the review-receipts step (agy-code-review-guard.py --check-push)"
        )
    elif isinstance(receipts, dict) and receipts.get("stdin") != "{{hook_stdin}}":
        errors.append(
            'ship-protocol: pre-push review-receipts must read the pushed refs (stdin = "{{hook_stdin}}")'
        )
    elif argv != SHIP_GATE_ARGV:
        errors.append(
            f"ship-protocol: pre-push review-receipts argv must be exactly {SHIP_GATE_ARGV}"
        )
    # The three specific review-receipts messages above name argv/stdin; the allowlist covers the rest.
    receipts_reported = len(errors) > (1 if pin_error else 0)
    if not pkl_err:
        for name in GATE_STEPS:
            step = (pre_push or {}).get(name)
            if name == "review-receipts" and receipts_reported:
                continue
            if not isinstance(step, dict):
                if (
                    name != "review-receipts"
                ):  # a missing review-receipts is reported above
                    errors.append(
                        f"ship-protocol: evaluated hk.pkl pre-push hook lacks the {name} step"
                    )
            elif disablers := _gate_disablers(name, step):
                errors.append(
                    f"ship-protocol: pre-push {name} step is disabled or neutralised by hk fields "
                    f"({', '.join(disablers)}); it must run unconditionally on every push{drift_hint}"
                )
    ship = (repo_root / "tasks" / "pr" / "ship").read_text(encoding="utf-8")
    if not re.search(
        r'^DOTFILES_PR_SHIP=1 sh -c .*DOTFILES_DRAFT_PARENT=\$\$.*exec "\$@".* sh "\$\{adapter_pinned:-0\}" "\$\{shipkit_bin\}" pr ship\b',
        ship,
        re.MULTILINE,
    ):
        errors.append(
            "ship-protocol: tasks/pr/ship does not mark its own shipkit pr ship push"
        )
    # shipkit must resolve through mise (`mise which shipkit`), never the bare PATH: long-lived agent sessions
    # inherit a stale PATH that can put an older shipkit first.
    for rel in SHIPKIT_TASKS:
        text = "\n".join(
            line
            for line in (repo_root / "tasks" / rel)
            .read_text(encoding="utf-8")
            .splitlines()
            if not line.lstrip().startswith("#")
        )
        if not re.search(r"shipkit_bin=.*mise which shipkit", text):
            errors.append(
                f"ship-protocol: tasks/{rel} must set shipkit_bin from `mise which shipkit`"
            )
        if re.search(
            r"(?:^|[;&|(`{!]|\b(?:exec|then|else|do|if|elif|while|until|env|command|xargs|time)\s)\s*(?:[A-Z_]+=\S+\s+)*shipkit\b|\$\(shipkit\b|command -v shipkit",
            text,
            re.MULTILINE,
        ):
            errors.append(
                f"ship-protocol: tasks/{rel} runs shipkit from the bare PATH; use the mise-resolved $shipkit_bin"
            )
    shipkit_cfg_path = repo_root / ".shipkit.toml"
    shipkit_cfg = (
        tomllib.load(shipkit_cfg_path.open("rb")) if shipkit_cfg_path.is_file() else {}
    )
    if shipkit_cfg.get("hooks", {}).get("ship_gates") != "tasks/pr/ship-gates":
        errors.append(
            'ship-protocol: .shipkit.toml [hooks].ship_gates must be "tasks/pr/ship-gates"'
        )
    ship_gates_path = repo_root / "tasks" / "pr" / "ship-gates"
    ship_gates = (
        ship_gates_path.read_text(encoding="utf-8") if ship_gates_path.is_file() else ""
    )
    if "unset DOTFILES_PR_SHIP" not in ship_gates:
        errors.append(
            "ship-protocol: tasks/pr/ship-gates does not scrub DOTFILES_PR_SHIP"
        )
    guard = (
        repo_root
        / "unix"
        / "home"
        / ".gemini"
        / "config"
        / "hooks"
        / "agy-code-review-guard.py"
    ).read_text(encoding="utf-8")
    for flag in ('"--check-push"', '"--review-report"'):
        if flag not in guard:
            errors.append(f"ship-protocol: agy-code-review-guard.py lacks {flag}")
    pack = (
        repo_root / "unix" / "home" / ".config" / "dcg" / "packs" / "ship-protocol.yaml"
    )
    pack_text = pack.read_text(encoding="utf-8") if pack.is_file() else ""
    if "id: custom.ship_protocol" not in pack_text:
        errors.append(
            "ship-protocol: missing dcg pack unix/home/.config/dcg/packs/ship-protocol.yaml"
        )
    errors.extend(
        f"ship-protocol: dcg pack lacks rule {rule}"
        for rule in SHIP_PACK_RULES
        if pack_text and f"name: {rule}" not in pack_text
    )
    mise_dir = repo_root / "unix/home/.config/mise"
    base_config = mise_dir / "config.toml"
    if not base_config.is_file():
        errors.append(
            "ship-protocol: missing required unix/home/.config/mise/config.toml"
        )
    try:
        cfg = _mise_config_files().global_config(mise_dir)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError) as exc:  # fmt: skip
        errors.append(f"ship-protocol: cannot read global mise config: {exc}")
        cfg = {}
    dotfiles = cfg.get("dotfiles")
    pack_spec = (
        dotfiles.get("~/.config/dcg/packs/ship-protocol.yaml")
        if isinstance(dotfiles, dict)
        else None
    )
    pack_is_linked = isinstance(pack_spec, str) and bool(pack_spec)
    pack_is_linked |= isinstance(pack_spec, dict) and pack_spec.get("mode") != "absent"
    if not pack_is_linked:
        errors.append(
            "ship-protocol: [dotfiles] does not link ~/.config/dcg/packs/ship-protocol.yaml"
        )
    live = "repo checks only (CI or DOTFILES_DOCTOR_SCOPE=repo)"
    if (
        not os.environ.get("CI")
        and os.environ.get("DOTFILES_DOCTOR_SCOPE", "full") != "repo"
    ):
        live_pack = Path.home() / ".config" / "dcg" / "packs" / "ship-protocol.yaml"
        if not live_pack.is_file():
            errors.append(
                "ship-protocol: ~/.config/dcg/packs/ship-protocol.yaml is not linked; run `mise dot apply`"
            )
        live = "dcg pack linked on this host"
    warn = f"; WARN: {drift_hint.strip(' ()')}" if drift_hint and not errors else ""
    return (
        errors,
        f"pre-push review-receipts gate, pr:ship marker and dcg ship_protocol pack present; {live}{warn}",
    )


def _agentsview_server_pids(ps_rows: str, records: list[Path]) -> dict[int, str]:
    """Live local AgentsView servers: `agentsview serve` / `daemon start` processes, plus any
    `daemon.<pid>.json` record whose PID is the very process that wrote it. MCP clients and
    one-shot CLI reads are not servers.

    `ps_rows` is `LC_ALL=C ps -axo pid=,lstart=,command=` output: pid, a 5-field start time
    (`Tue Nov 24 17:37:53 2026`), then the command line."""
    procs: dict[int, tuple[float | None, list[str]]] = {}
    for line in ps_rows.splitlines():
        fields = line.split()
        if len(fields) < 7 or not fields[0].isdigit():
            continue
        try:
            started: float | None = time.mktime(
                time.strptime(" ".join(fields[1:6]), "%a %b %d %H:%M:%S %Y")
            )
        except ValueError:
            started = None
        procs[int(fields[0])] = (started, fields[6:])
    servers: dict[int, str] = {}
    for pid, (_, argv) in procs.items():
        if Path(argv[0]).name == "agentsview" and (
            argv[1:2] == ["serve"] or argv[1:3] == ["daemon", "start"]
        ):
            servers[pid] = "process"
    for record in records:
        pid_text = record.name.removeprefix("daemon.").removesuffix(".json")
        if not pid_text.isdigit() or int(pid_text) not in procs:
            continue
        started, argv = procs[int(pid_text)]
        if Path(argv[0]).name != "agentsview":
            continue
        # macOS reuses PIDs, so a stale record can name a later agentsview client. The record's
        # create_time (epoch ms) must match the live process's start time to count.
        try:
            meta = json.loads(record.read_text(encoding="utf-8")).get("metadata") or {}
            created = int(meta["create_time"]) / 1000
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
        if started is not None and abs(started - created) <= 2:
            servers.setdefault(int(pid_text), f"record {record.name}")
    return servers


def _is_guest(home: Path) -> bool:
    """A dotfiles-v2 guest: a Linux container (container=docker or /.dockerenv) or the Tart VM."""
    return (
        os.environ.get("container") == "docker"  # noqa: SIM112 - the OCI convention is lowercase
        or Path("/.dockerenv").exists()
        or (home / ".config" / "dotfiles-v2" / "vm-env.sh").is_file()
    )


def _codex_daemon_pids(ps_rows: str) -> dict[int, str]:
    """`codex app-server ...` processes from `ps -A -o pid=,lstart=,args=` rows: pid -> start time.

    Matched on argv[0] basename `codex` and argv[1] `app-server` (not a substring), so a shell
    whose command line merely mentions the daemon is not counted. Transient stdio app-servers
    (`--stdio` / `--listen stdio://`, e.g. the codex-hook-trust client) are not daemons. A
    `node .../codex app-server` npm-shim launch is not matched; guests use the native binary."""
    found: dict[int, str] = {}
    for line in ps_rows.splitlines():
        fields = line.split()
        if len(fields) < 8 or not fields[0].isdigit():
            continue
        argv = fields[6:]
        if Path(argv[0]).name != "codex" or argv[1] != "app-server":
            continue
        if "--stdio" in argv or any("stdio://" in a for a in argv):
            continue
        found[int(fields[0])] = " ".join(fields[1:6])
    return found


_PROC = Path("/proc")


def _in_own_mount_ns(pid: int) -> bool | None:
    """Whether `pid` shares this process's mount namespace. Development guests run with
    --pid host (D46), so `ps -A` also lists the host's and sibling guests' processes.

    True when the system has no /proc at all (the macOS Tart VM, where every listed
    process is local). None whenever a link is unreadable, ours included (another user's
    process, one that exited, or a restricted procfs): ownership is unverifiable, so it must
    never get kill advice."""
    if not (_PROC / "self").exists():
        return True
    try:
        mine = os.readlink(_PROC / "self" / "ns" / "mnt")
    except OSError:
        return None
    try:
        theirs = os.readlink(_PROC / str(pid) / "ns" / "mnt")
    except OSError:
        return None
    return mine == theirs


def check_codex_daemon_guest(home: Path | None = None) -> tuple[list[str], str]:
    """Warn-only: a `codex app-server` daemon in a guest re-syncs plugins and can silently
    invalidate the owner's Codex /hooks trust (seen 2026-11-28: plain `codex` started one in the
    pc and mac containers and planning-with-files was re-extracted ~2 min later)."""
    home = home or Path.home()
    if not _is_guest(home):
        return [], "not a guest (a daemon on the Mac host is fine)"
    if _live_host_skipped():
        return [], _skip_reason("live process probe skipped")
    try:
        ps = subprocess.run(
            ["ps", "-ww", "-A", "-o", "pid=,lstart=,args="],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"codex-daemon-guest: `ps` failed: {exc}"], ""
    if ps.returncode != 0:
        # An unusable probe must not read as "no daemon".
        return [
            f"codex-daemon-guest: `ps` exited {ps.returncode}: {ps.stderr.strip()[:200]}"
        ], ""
    found = _codex_daemon_pids(ps.stdout)
    ownership = {pid: _in_own_mount_ns(pid) for pid in found}
    owned = {pid: found[pid] for pid, mine in ownership.items() if mine is True}
    unverifiable = sorted(pid for pid, mine in ownership.items() if mine is None)
    warnings: list[str] = []
    if owned:
        listed = ", ".join(f"pid {p} since {t}" for p, t in sorted(owned.items()))
        kill = " ".join(str(p) for p in sorted(owned))
        warnings.append(
            f"codex-daemon-guest: codex app-server daemon running ({listed}); it re-syncs plugins and "
            "can invalidate Codex /hooks trust. Stop it with `codex app-server daemon stop` and "
            f"`kill {kill}` (this guest's processes only; guests share the host PID namespace), "
            "then start Codex with `codex --no-daemon`."
        )
    if unverifiable:
        # Never advise killing a process that may belong to the host or a sibling guest.
        warnings.append(
            "codex-daemon-guest: could not verify which guest owns codex app-server pid(s) "
            f"{', '.join(map(str, unverifiable))} (mount namespace unreadable); not listed for "
            "`kill`. Check them with `codex app-server daemon stop` inside the guest that started them."
        )
    if not warnings:
        return [], "no codex app-server daemon in this guest"
    return warnings, ""


CODEX_CATALOG_TTL_HOURS = 3.0
# TTL plus two warmer cycles: Codex only refetches once the cache is older than its TTL, so a healthy warmer
# leaves it up to ~3.1 h old; older than this means the warmer is not running or its fetch keeps failing.
CODEX_CATALOG_WARN_HOURS = 3.5


def _load_codex_catalog_warm_lib(repo_root: Path | None):
    """The warmer's own stdlib lib, so the doctor reads `fetched_at` and the backoff state the same way."""
    import importlib.util

    root = repo_root or Path(__file__).resolve().parents[2]
    path = root / "unix/home/.config/mise/lib/codex_catalog_warm.py"
    spec = importlib.util.spec_from_file_location("codex_catalog_warm", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _codex_catalog_newest_fetch(
    warm: ModuleType, cache_dir: Path
) -> tuple[datetime | None, list[str]]:
    """Newest top-level `fetched_at` in the catalog cache files (streamed, never loaded) and any unreadable ones."""
    newest: datetime | None = None
    bad: list[str] = []
    for path in sorted(cache_dir.glob("*.json")):
        raw = warm.read_fetched_at(path)
        if raw is None:
            bad.append(f"{path.name}: no readable top-level fetched_at")
            continue
        try:
            stamp = warm.parse_stamp(raw)
        except ValueError:
            bad.append(f"{path.name}: unparsable fetched_at")
            continue
        if newest is None or stamp > newest:
            newest = stamp
    return newest, bad


def _codex_catalog_backoff_note(warm: ModuleType, home: Path, now: datetime) -> str:
    """Empty, or a clause naming the warmer's failure backoff (count and next attempt)."""
    failures, next_attempt = warm.read_backoff(warm.state_dir(home), now)
    if failures <= 0 or next_attempt is None:
        return ""
    if now < next_attempt:
        return (
            f"codex-catalog-warmer is in backoff after {failures} consecutive fetch failures "
            f"(next attempt {next_attempt:%Y-%m-%d %H:%M}Z)"
        )
    return f"codex-catalog-warmer has {failures} consecutive fetch failures (retry due)"


def check_agent_tabs_launched_right(
    repo_root: Path,
) -> tuple[list[str], list[str], str]:
    """Mixed severity. Fails when the committed agent-streams roster has a broken entry, or when the managed Claude
    defaultMode (the mode agents:launch launches with) is not an
    allowed launch mode. Warns for live local tabs: agents outside a wt/ worktree by foreground.cwd, Claude tabs
    without --name or in a refused mode, non-agent panes inside a wt/ worktree. Logic: lib/agents_launch.py."""
    lib = Path(__file__).resolve().parents[2] / "unix/home/.config/mise/lib"
    sys.path.insert(0, str(lib))
    try:
        launch = importlib.import_module("agents_launch")
    finally:
        sys.path.pop(0)
    settings = repo_root / "unix/home/.config/mise/assets/claude/settings-common.json"
    mode = launch.managed_mode(settings)
    errors = [
        f"agent-tabs-launched-right: unix/home/.config/mise/assets/claude/settings-common.json: {reason}"
        for reason in launch.mode_refusals(mode, mode)
    ]
    # The committed roster: every queued stream has its prompt and committed handoff (agents:launch reads them
    # from the pinned export, so a broken entry would only surface at launch time).
    errors.extend(
        f"agent-tabs-launched-right: {reason}"
        for reason in launch.roster_errors(repo_root)
    )
    if _live_host_skipped():
        return errors, [], f"managed mode {mode}; {_skip_reason('live herdr tabs')}"
    if shutil.which("hc") is None:
        return errors, [], f"managed mode {mode}; live tabs skipped (hc not installed)"
    warnings, msg = launch.audit_live()
    return errors, warnings, f"managed mode {mode}; {msg}"


def check_roster_state_drift(
    repo_root: Path,
    roster: Path | None = None,
    runner: Any = None,
    tabs: list[tuple[str, str]] | None = None,
) -> tuple[list[str], list[str], str]:
    """Mixed severity. Fails when a typed state in the published roster contradicts the state derived from worktree
    facts (lib/stream_state.py; e.g. "HOLD; needs gates" against a finished head or a gate receipt at HEAD). Warns
    when no roster is published or a live fact cannot be read."""
    lib = Path(__file__).resolve().parents[2] / "unix/home/.config/mise/lib"
    sys.path.insert(0, str(lib))
    try:
        state = importlib.import_module("stream_state")
        launch = importlib.import_module("agents_launch")
    finally:
        sys.path.pop(0)
    # Canary seam (tests/fixtures/doctor-canaries/roster-state-drift): recorded facts replace the live reads, the way
    # ready-table-policy.json's "snapshot" replaces the live ready:table snapshot. The repository never commits it.
    recorded = repo_root / ".roster-state-drift" / "facts.json"
    canary = os.environ.get(
        "DOTFILES_DOCTOR_CANARY"
    ) == "1" and "/tests/fixtures/doctor-canaries/" in str(repo_root.resolve())
    if roster is None and canary and recorded.is_file():
        data = json.loads(recorded.read_text(encoding="utf-8"))
        text = (recorded.parent / "roster.md").read_text(encoding="utf-8")
        tabs = [(str(n), str(c)) for n, c in data.get("tabs", [])]
        drift, rows = state.roster_drift(
            text, "roster.md", data.get("facts", []), data.get("queued", []), tabs
        )
        return (
            [f"roster-state-drift: {line}" for line in drift],
            [],
            f"{rows} recorded rows",
        )
    if roster is None and _live_host_skipped():
        return [], [], _skip_reason("the live roster and worktrees")
    path = roster or state.roster_path()
    if not path.is_file():
        return (
            [],
            [
                f"roster-state-drift: no typed roster at {path}; the shepherd publishes its order there (docs/agent-streams.md)"
            ],
            "no roster",
        )
    runner = runner or state.run
    if tabs is None:
        tabs = launch.live_tabs()
        if tabs is None:
            return (
                [],
                ["roster-state-drift: skipped (hc unavailable; live sessions unknown)"],
                "skipped",
            )
    facts, error = state.collect(runner, repo_root)
    if error:
        return [], [f"roster-state-drift: skipped ({error})"], "skipped"
    # The committed queue (HEAD), never an uncommitted edit: only a merged PR queues a stream (D129).
    code, out = runner(
        ["git", "-C", str(repo_root), "show", f"HEAD:{launch.ROSTER_REL}/queue.json"]
    )
    try:
        queue = json.loads(out) if code == 0 else None
    except ValueError:
        queue = None
    entries = queue.get("queued") if isinstance(queue, dict) else None
    if not isinstance(entries, list):
        return (
            [],
            ["roster-state-drift: skipped (the committed queue.json cannot be read)"],
            "skipped",
        )
    queued = [str(e.get("slug")) for e in entries if isinstance(e, dict)]
    try:
        roster_text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return (
            [],
            [f"roster-state-drift: skipped ({path} unreadable: {exc})"],
            "skipped",
        )
    drift, rows = state.roster_drift(
        roster_text,
        path.name,
        facts,
        queued,
        tabs,
    )
    errors = [f"roster-state-drift: {line}" for line in drift]
    warns = (
        []
        if rows
        else [f"roster-state-drift: {path} has no table with stream and state columns"]
    )
    return errors, warns, f"{rows} typed roster rows match their derived state"


def check_codex_catalog_cache(
    repo_root: Path | None = None,
    home: Path | None = None,
    now: datetime | None = None,
) -> tuple[list[str], str]:
    """Warn-only: the Codex remote plugin catalog cache is missing or older than its TTL plus slack.

    A stale cache makes `codex plugin list -m openai-curated-remote` refetch ~120 MB synchronously (~140 s on the
    Mac and VM), longer than the lock-step `bootstrap:reviewer-plugins` bound. The `codex-catalog-warmer` LaunchAgent
    keeps it fresh in the background (docs/mise-services.md)."""
    if platform.system() != "Darwin":
        return [], "not applicable (the warmer runs on the Mac host and the Tart VM)"
    if _live_host_skipped():
        return [], _skip_reason("live Codex cache not read")
    home = home or Path.home()
    codex_home = Path(os.environ.get("CODEX_HOME") or home / ".codex").expanduser()
    cache_dir = codex_home / "cache" / "remote_plugin_catalog"
    fix = "check `~/.local/state/dotfiles-v2/codex-catalog-warm/warm.log` and `mise run host:services`"
    try:
        warm = _load_codex_catalog_warm_lib(repo_root)
    except (ImportError, OSError, SyntaxError) as exc:
        return [f"codex-catalog-cache: cannot load the warmer lib ({exc})"], ""
    clock = now or datetime.now(UTC)
    backoff = _codex_catalog_backoff_note(warm, home, clock)
    tail = f"; {backoff}" if backoff else ""
    if not cache_dir.is_dir():
        return [
            f"codex-catalog-cache: no catalog cache under {cache_dir.name}; codex-catalog-warmer has not fetched it{tail} ({fix})"
        ], ""
    newest, bad = _codex_catalog_newest_fetch(warm, cache_dir)
    if newest is None:
        detail = "; ".join(bad) or "no cache files"
        return [
            f"codex-catalog-cache: no catalog cache with a readable fetched_at ({detail}){tail}; {fix}"
        ], ""
    age_h = (clock - newest).total_seconds() / 3600
    if age_h < -0.1:
        return [
            f"codex-catalog-cache: catalog cache fetched_at is {-age_h:.1f}h in the future (clock skew?); "
            f"the warmer treats it as expired{tail} ({fix})"
        ], ""
    if age_h > CODEX_CATALOG_WARN_HOURS:
        return [
            f"codex-catalog-cache: catalog cache is {age_h:.1f}h old (TTL {CODEX_CATALOG_TTL_HOURS:.0f}h, warn after "
            f"{CODEX_CATALOG_WARN_HOURS}h); the next `codex plugin list -m openai-curated-remote` refetches it for ~140 s. "
            f"codex-catalog-warmer is not keeping it fresh{tail} ({fix})"
        ], ""
    return (
        [],
        f"catalog cache is {age_h:.1f}h old (warn after {CODEX_CATALOG_WARN_HOURS}h){tail}",
    )


CODEX_CATALOG_WARMER_AGENT = "codex-catalog-warmer"
CODEX_CATALOG_WARMER_TASK = "codex:catalog-warm"
CODEX_CATALOG_WARMER_INTERVAL_S = (300, 1200)  # inclusive; Codex's TTL is 3 h


def check_codex_catalog_warmer(repo_root: Path) -> list[str]:
    """The catalog warmer LaunchAgent is declared in config.macos.toml (applied on the Mac host and the Tart VM)."""
    label = "codex-catalog-warmer"
    path = repo_root / "unix/home/.config/mise/config.macos.toml"
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"{label}: cannot read {path.name}: {exc}"]
    agents = (
        data.get("bootstrap", {}).get("macos", {}).get("launchd", {}).get("agents", {})
    )
    agent = agents.get(CODEX_CATALOG_WARMER_AGENT) if isinstance(agents, dict) else None
    if not isinstance(agent, dict):
        return [
            f"{label}: [bootstrap.macos.launchd.agents.{CODEX_CATALOG_WARMER_AGENT}] not declared in "
            f"{path.name}; the Codex catalog cache goes stale and lock-step sync pays a ~140 s refetch"
        ]
    errors: list[str] = []
    args = agent.get("args")
    argv = [str(a) for a in args] if isinstance(args, list) else []
    program = str(agent.get("program", ""))
    if CODEX_CATALOG_WARMER_TASK not in argv or "run" not in argv:
        errors.append(
            f"{label}: args must run `mise run ... {CODEX_CATALOG_WARMER_TASK}`, got {argv}"
        )
    if any(a in ("-l", "-lc", "-il", "--login") for a in argv) or program.endswith(
        ("bash", "zsh")
    ):
        errors.append(
            f"{label}: must not start a login shell (program {program!r}, args {argv})"
        )
    interval = agent.get("start_interval")
    low, high = CODEX_CATALOG_WARMER_INTERVAL_S
    if (
        not isinstance(interval, int)
        or isinstance(interval, bool)
        or not low <= interval <= high
    ):
        errors.append(
            f"{label}: start_interval must be an integer in {low}..{high} seconds, got {interval!r}"
        )
    if agent.get("keep_alive") or agent.get("keep_alive_on_failure"):
        errors.append(
            f"{label}: keep_alive* would respawn a long fetch; use start_interval only"
        )
    env = agent.get("environment")
    env = env if isinstance(env, dict) else {}
    secretish = [
        k
        for k in env
        if re.search(r"KEY|TOKEN|SECRET|PASSWORD|AUTH|CREDENTIAL", str(k), re.I)
    ]
    if secretish:
        errors.append(
            f"{label}: environment must carry no credentials (found credential-like keys {sorted(secretish)})"
        )
    for stream in ("stdout_path", "stderr_path"):
        if "dotfiles-v2/codex-catalog-warm" not in str(agent.get(stream, "")):
            errors.append(
                f"{label}: {stream} must log under ~/.local/state/dotfiles-v2/codex-catalog-warm/"
            )
    return errors


def check_agentsview_pc_only() -> tuple[list[str], str]:
    """AgentsView is served only by the pc hub: no local server on a Mac, and clients never auto-start one."""
    if platform.system() != "Darwin":
        return (
            [],
            "not a Mac; pc hosts AgentsView (hub unit and embed-build scratch daemon)",
        )
    if (
        os.environ.get("CI")
        or os.environ.get("DOTFILES_DOCTOR_SCOPE", "full") == "repo"
    ):
        return [], "skipped (live host check; CI or DOTFILES_DOCTOR_SCOPE=repo)"
    errors: list[str] = []
    home = Path.home()
    try:
        ps = subprocess.run(
            ["ps", "-axo", "pid=,lstart=,command="],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"agentsview-pc-only: `ps` failed: {exc}"], ""
    if ps.returncode != 0:
        return [
            f"agentsview-pc-only: `ps` exited {ps.returncode}: {ps.stderr.strip()[:200]}"
        ], ""
    ps_rows = ps.stdout
    records = sorted((home / ".agentsview").glob("daemon.*.json"))
    for pid, source in sorted(_agentsview_server_pids(ps_rows, records).items()):
        errors.append(
            f"agentsview-pc-only: a local AgentsView server runs on this Mac (pid {pid}, {source}); "
            "stop it with `agentsview daemon stop` (the pc hub serves AgentsView)"
        )
    env_sh = home / ".config" / "agentsview" / "env.sh"
    if not env_sh.is_file():
        errors.append(
            "agentsview-pc-only: ~/.config/agentsview/env.sh is missing, so reads can auto-start "
            "a local daemon; run `mise -C ~ run hub:sync-clients`"
        )
    # The wrapper sources env.sh, so the last assignment is the effective one, and it must be
    # exported to reach the agentsview binary the wrapper execs.
    elif [
        (m.group(1) or "") + m.group(2).strip("\"'")
        for m in re.finditer(
            r"^\s*(export\s+)?AGENTSVIEW_NO_DAEMON=(\S*)\s*$",
            env_sh.read_text(encoding="utf-8", errors="replace"),
            re.MULTILINE,
        )
    ][-1:] != ["export 1"]:
        errors.append(
            "agentsview-pc-only: ~/.config/agentsview/env.sh does not export AGENTSVIEW_NO_DAEMON=1, "
            "so reads can auto-start a local daemon; run `mise -C ~ run hub:sync-clients`"
        )
    # The wrapper restores an inherited AGENTSVIEW_NO_DAEMON over env.sh, so an exported 0 wins.
    inherited = os.environ.get("AGENTSVIEW_NO_DAEMON")
    if inherited is not None and inherited != "1":
        errors.append(
            f"agentsview-pc-only: the environment sets AGENTSVIEW_NO_DAEMON={inherited!r}, which "
            "overrides env.sh and lets reads auto-start a local daemon; unset it"
        )
    return (
        errors,
        "no AgentsView server runs on this Mac and clients cannot auto-start one",
    )


def check_agents_config_links(home: Path | None = None) -> tuple[list[str], str]:
    """No dangling symlink under ~/.config/agents (an orphan from a retired managed dotfile entry)."""
    if home is None:
        if (
            os.environ.get("CI")
            or os.environ.get("DOTFILES_DOCTOR_SCOPE", "full") == "repo"
        ):
            return [], "skipped (live host check; CI or DOTFILES_DOCTOR_SCOPE=repo)"
        home = Path.home()
    root = home / ".config" / "agents"
    errors: list[str] = []

    def classify(p: Path) -> None:
        """Append an error when `p` is a symlink whose target is missing (or cannot be inspected)."""
        try:
            p.stat()
        except (FileNotFoundError, NotADirectoryError):
            errors.append(
                f"agents-config-links: {p} is a dangling symlink "
                f"(target {os.readlink(p)}); the canonical file is ~/.agents/AGENTS.md. "
                f"Remove it with `rm -- {shlex.quote(str(p))}` (owner approval)"
            )
        except OSError as exc:
            errors.append(
                f"agents-config-links: cannot inspect symlink target of {p}: {exc}"
            )

    if root.is_symlink():
        classify(root)
        if errors:
            return errors, "~/.config/agents link checked"
    if not root.is_dir():
        return [], "~/.config/agents is absent"
    for p in sorted(root.rglob("*")):
        if p.is_symlink():
            classify(p)
    return errors, "no dangling symlinks under ~/.config/agents"


def check_claude_ship_env(repo_root: Path) -> tuple[list[str], str]:
    """Managed Claude settings (repo) and the live host keep /ship, /steward and feature-flag fetching, and keep claude.ai connectors off."""
    errors: list[str] = []
    killer_key = re.compile(r'"(' + "|".join(sorted(_FLAG_FETCH_KILLERS)) + r')"\s*:')
    managed = sorted(
        {
            *(repo_root / "unix/home/.config/mise/assets/claude").glob("**/*.json*"),
            *(repo_root / "unix/home/.claude").glob("**/*.json"),
        }
    )
    connectors_off = False
    plugins_off = False
    for path in managed:
        rel = path.relative_to(repo_root).as_posix()
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".json":
            try:
                data = json.loads(text)
                errors += _claude_settings_ship_errors(rel, data)
                errors += _claude_settings_mcp_errors(rel, data)
                connectors_off |= (
                    isinstance(data, dict)
                    and data.get("disableClaudeAiConnectors") is True
                )
                plugins_off |= _connector_plugins_off(data)
            except ValueError as exc:
                errors.append(f"claude-ship-env: {rel}: invalid JSON: {exc}")
        else:  # templates (.json.tera) are not JSON until rendered: match the same three settings textually
            if m := killer_key.search(text):
                errors.append(
                    f"claude-ship-env: {rel} sets {m.group(1)}; it removes /ship and /steward"
                )
            for skill in _SHIP_SKILLS:
                if re.search(rf'"{skill}"\s*:\s*"off"', text, re.I):
                    errors.append(
                        f"claude-ship-env: {rel} skillOverrides turns off {skill}"
                    )
            if re.search(r'"disableBundledSkills"\s*:\s*true', text):
                errors.append(
                    f"claude-ship-env: {rel} disableBundledSkills removes /ship and /steward"
                )
            for name in _CONNECTOR_PLUGINS:
                if re.search(rf'"{re.escape(name)}"\s*:\s*true', text):
                    errors.append(
                        f"claude-ship-env: {rel} enabledPlugins turns {name} on; its connector MCP servers stay off in Claude Code"
                    )
            plugins_off |= all(
                re.search(rf'"{re.escape(name)}"\s*:\s*false', text)
                for name in _CONNECTOR_PLUGINS
            )
            if re.search(r'"disableClaudeAiConnectors"\s*:\s*false', text):
                errors.append(f"claude-ship-env: {rel} turns claude.ai connectors on")
    if managed and not connectors_off:
        errors.append(
            "claude-ship-env: no managed Claude settings file sets disableClaudeAiConnectors=true; claude.ai connectors stay off unless needed"
        )
    if managed and not plugins_off:
        errors.append(
            "claude-ship-env: no managed Claude settings file sets enabledPlugins false for "
            + " and ".join(_CONNECTOR_PLUGINS)
            + "; their connector MCP servers stay off in Claude Code"
        )
    if errors or _live_host_skipped():
        return errors, (
            _skip_reason(
                f"{len(managed)} managed Claude settings files clean; live settings not probed"
            )
            if not errors
            else ""
        )
    settings = Path.home() / ".claude/settings.json"
    if settings.is_file():  # no settings file means nothing disables the ship skills
        try:
            live = json.loads(settings.read_text(encoding="utf-8"))
            errors += _claude_settings_ship_errors("~/.claude/settings.json", live)
            errors += _claude_settings_mcp_errors("~/.claude/settings.json", live)
            if (
                isinstance(live, dict)
                and live.get("disableClaudeAiConnectors") is not True
            ):
                errors.append(
                    "claude-ship-env: ~/.claude/settings.json does not set disableClaudeAiConnectors=true; run `mise dot apply`"
                )
            if not _connector_plugins_off(live):
                errors.append(
                    "claude-ship-env: ~/.claude/settings.json does not set enabledPlugins false for "
                    + " and ".join(_CONNECTOR_PLUGINS)
                    + "; run `mise dot apply`"
                )
        except (OSError, ValueError) as exc:
            errors.append(
                f"claude-ship-env: cannot read ~/.claude/settings.json: {exc}"
            )
    for name in sorted(_FLAG_FETCH_KILLERS & set(os.environ)):
        errors.append(
            f"claude-ship-env: this shell exports {name}; new Claude sessions started from it lose /ship and /steward"
        )
    venv = os.environ.get("VIRTUAL_ENV", "")
    if venv and Path(venv).resolve().is_relative_to(repo_root.resolve()):
        errors.append(
            f"claude-ship-env: a checkout venv is active (VIRTUAL_ENV={venv}); /ship and /steward refuse to watch."
            " Nothing in mise sets it (python.uv_venv_auto=false), so this shell inherited it: start a new shell"
        )
    return (
        errors,
        "managed and live Claude settings keep /ship and /steward available and claude.ai connectors off",
    )


_CLAUDE_MODEL_ROUTING = (
    ("advisorModel", "fable"),
    ("env.CLAUDE_CODE_SUBAGENT_MODEL", "sonnet"),
)


def _claude_model_routing_errors(label: str, data: object) -> list[str]:
    """Owner rule: `/advisor` is Fable and every subagent defaults to Sonnet (native `advisorModel`; no settings key exists for the subagent default, so its env var)."""
    if not isinstance(data, dict):
        return [f"claude-model-routing: {label} is not a JSON object"]
    env = data.get("env")
    got = {
        "advisorModel": data.get("advisorModel"),
        "env.CLAUDE_CODE_SUBAGENT_MODEL": env.get("CLAUDE_CODE_SUBAGENT_MODEL")
        if isinstance(env, dict)
        else None,
    }
    return [
        f"claude-model-routing: {label} {key}={got[key]!r}, expected {want!r}"
        for key, want in _CLAUDE_MODEL_ROUTING
        if got[key] != want
    ]


def check_claude_model_routing(repo_root: Path) -> tuple[list[str], str]:
    """The managed settings-common.json fragment and the live host set advisor=fable and subagent model=sonnet."""
    errors: list[str] = []
    fragment = repo_root / "unix/home/.config/mise/assets/claude/settings-common.json"
    merged: dict = {}
    try:
        data = json.loads(fragment.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        errors.append(f"claude-model-routing: {fragment.name}: cannot read: {exc}")
    else:
        merged = data if isinstance(data, dict) else {}
    errors += _claude_model_routing_errors("settings-common.json", merged)
    if errors or _live_host_skipped():
        return errors, (
            _skip_reason(
                "managed fragments set advisor=fable, subagent=sonnet; live not probed"
            )
            if not errors
            else ""
        )
    settings = Path.home() / ".claude/settings.json"
    try:
        errors += _claude_model_routing_errors(
            "~/.claude/settings.json",
            json.loads(settings.read_text(encoding="utf-8")),
        )
    except (OSError, ValueError) as exc:
        errors.append(
            f"claude-model-routing: cannot read ~/.claude/settings.json: {exc}; run `mise dot apply`"
        )
    return (
        errors,
        "managed and live Claude settings set advisorModel=fable and CLAUDE_CODE_SUBAGENT_MODEL=sonnet",
    )


# Keys that exactly one managed Claude settings fragment may set: two merge fragments that
# set one key leave one of them drifted for good (mise `merge` entries).
_CLAUDE_SINGLE_OWNER_KEYS = (
    "CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS",
    "CLAUDE_CODE_PLUGIN_DIRS",
    "statusLine",
)
_WHERE_LINE_MOD = "unix/home/.local/share/claude-mods/where-line"


def _expected_subagent_cap(home: Path) -> str:
    """16 on the Mac host, 20 on every guest and on pc (owner ruling 2026-12-04)."""
    is_vm = (
        home / ".config/dotfiles-v2/vm-env.sh"
    ).is_file() or "vm" in os.environ.get("MISE_ENV", "").split(",")
    return "16" if sys.platform == "darwin" and not is_vm else "20"


def check_claude_where_line(repo_root: Path) -> tuple[list[str], str]:
    """One fragment owns the cap, PLUGIN_DIRS and statusLine; the where-line mod is
    complete; live, every CLAUDE_CODE_PLUGIN_DIRS entry is a mod, statusLine is set and
    the cap matches the host."""
    errors: list[str] = []
    assets = repo_root / "unix/home/.config/mise/assets/claude"
    owners: dict[str, list[str]] = {k: [] for k in _CLAUDE_SINGLE_OWNER_KEYS}
    for frag in sorted([*assets.glob("*.json"), *assets.glob("*.json.tera")]):
        text = frag.read_text(encoding="utf-8")
        for key in _CLAUDE_SINGLE_OWNER_KEYS:
            if f'"{key}"' in text:
                owners[key].append(frag.name)
    for key, names in owners.items():
        if len(names) != 1:
            errors.append(
                f"claude-where-line: {key} must be set by exactly one fragment under "
                f"assets/claude, found {names or 'none'}"
            )
    for name in owners["CLAUDE_CODE_PLUGIN_DIRS"]:
        if "/claude-mods/where-line" not in (assets / name).read_text(encoding="utf-8"):
            errors.append(
                f"claude-where-line: {name} sets CLAUDE_CODE_PLUGIN_DIRS without the where-line mod"
            )
    mod = repo_root / _WHERE_LINE_MOD
    for rel in (".claude-plugin/plugin.json", "hooks/hooks.json", "hooks/register.tsx"):
        if not (mod / rel).is_file():
            errors.append(f"claude-where-line: {_WHERE_LINE_MOD}/{rel} is missing")
    helper = repo_root / "unix/home/.local/bin/claude-where"
    if not os.access(helper, os.X_OK):
        errors.append(
            "claude-where-line: unix/home/.local/bin/claude-where is missing or not executable"
        )
    if errors or _live_host_skipped():
        return errors, (
            _skip_reason(
                "managed fragments and the where-line mod verified; live not probed"
            )
            if not errors
            else ""
        )

    home = Path.home()
    try:
        live = json.loads((home / ".claude/settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [
            f"claude-where-line: cannot read ~/.claude/settings.json: {exc}; run `mise dot apply`"
        ], ""
    env = live.get("env") if isinstance(live, dict) else None
    env = env if isinstance(env, dict) else {}
    entries = [e for e in str(env.get("CLAUDE_CODE_PLUGIN_DIRS", "")).split(":") if e]
    for entry in entries:
        if not (Path(entry) / ".claude-plugin/plugin.json").is_file():
            errors.append(
                f"claude-where-line: CLAUDE_CODE_PLUGIN_DIRS entry {entry} has no .claude-plugin/plugin.json"
            )
    if not any(e.rstrip("/").endswith("/claude-mods/where-line") for e in entries):
        errors.append(
            "claude-where-line: CLAUDE_CODE_PLUGIN_DIRS does not load the where-line mod; run `mise dot apply`"
        )
    status_line = live.get("statusLine") if isinstance(live, dict) else None
    if not (isinstance(status_line, dict) and status_line.get("command")):
        errors.append(
            "claude-where-line: ~/.claude/settings.json has no statusLine command; run `mise dot apply`"
        )
    want = _expected_subagent_cap(home)
    got = env.get("CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS")
    if got != want:
        errors.append(
            f"claude-where-line: CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS={got!r}, expected {want!r} on this host; run `mise dot apply`"
        )
    return (
        errors,
        f"one owner per key, where-line mod present, live PLUGIN_DIRS resolve, cap {want}",
    )


_MCP_POLICY_PATH = "unix/home/.config/mise/assets/mcp-policy.json"
_MCP_POLICY_HARNESSES = {"agy", "claude", "codex", "hermes", "opencode", "zcode"}


def _mcp_plugin_declares_server(root: Path, harness: str) -> bool:
    def server_table(path: Path) -> bool:
        if not path.is_file():
            return False
        data = json.loads(path.read_text(encoding="utf-8"))
        servers = data.get("mcpServers", data)
        return isinstance(servers, dict) and bool(servers)

    manifest = root / f".{harness}-plugin/plugin.json"
    if not manifest.is_file():
        manifest = root / "plugin.json"
    if manifest.is_file():
        declaration = json.loads(manifest.read_text(encoding="utf-8")).get("mcpServers")
        for entry in declaration if isinstance(declaration, list) else [declaration]:
            if isinstance(entry, dict) and entry:
                return True
            if isinstance(entry, str):
                path = (root / entry).resolve()
                if path.is_relative_to(root.resolve()) and server_table(path):
                    return True
    return server_table(root / ".mcp.json")


def _mcp_live_plugins(home: Path, harness: str, names: set[str]) -> set[str]:
    if not names:
        return set()
    if harness == "claude":
        registry = home / ".claude/plugins/installed_plugins.json"
        if not registry.is_file():
            return set()
        installed = json.loads(registry.read_text(encoding="utf-8"))["plugins"]
        return {
            name
            for name in names
            if any(
                _mcp_plugin_declares_server(Path(record["installPath"]), harness)
                for record in installed.get(name, [])
            )
        }
    cache = home / ".codex/plugins/cache"
    plugins: set[str] = set()
    for name in names:
        plugin, _, marketplace = name.partition("@")
        if not all(
            re.fullmatch(r"[\w-][\w.-]*", part) for part in (plugin, marketplace)
        ):
            continue
        versions = cache / marketplace / plugin
        local = versions / "local"
        root = (
            local
            if local.is_dir()
            else max(
                (
                    path
                    for path in versions.glob("*/")
                    if re.fullmatch(r"[\w.+-]+", path.name)
                ),
                key=cmp_to_key(_compare_codex_cache_versions),
                default=None,
            )
        )
        if root is not None and _mcp_plugin_declares_server(root, harness):
            plugins.add(name)
    return plugins


def _compare_codex_cache_versions(left: Path, right: Path) -> int:
    def semver(name: str):
        match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-([\w.-]+))?(?:\+[\w.-]+)?", name)
        if match is None:
            return None
        major, minor, patch, pre = match.groups()
        prerelease = (
            tuple(
                (0, int(item)) if item.isdigit() else (1, item)
                for item in pre.split(".")
            )
            if pre
            else ()
        )
        return int(major), int(minor), int(patch), not pre, prerelease

    # Codex prefers local and otherwise compares SemVer pairs or sorts lexically.
    left_version, right_version = semver(left.name), semver(right.name)
    if left_version is not None and right_version is not None:
        return (left_version > right_version) - (left_version < right_version)
    return (left.name > right.name) - (left.name < right.name)


def _mcp_config_names(
    harness: str, data: dict[str, Any], *, manifest: bool = False
) -> list[tuple[str, str]]:
    def mapping(value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise ValueError
        return value

    def active(table: Any, flag: str, disabled: bool) -> list[str]:
        return [
            name
            for name, settings in mapping(table).items()
            if mapping(settings).get(flag) is not disabled
        ]

    def listed(value: Any) -> list[str]:
        if not isinstance(value, list) or not all(
            isinstance(name, str) for name in value
        ):
            raise ValueError
        return value

    if manifest:
        plugins = data.get("plugins", {} if harness == "agy" else [])
        plugins = list(mapping(plugins)) if harness == "agy" else listed(plugins)
        servers = listed(data.get("connected_mcps", [])) + listed(
            data.get("mcp_servers", [])
        )
    elif harness == "opencode":
        plugins = []
        plugin_settings = data.get("plugins", [])
        if not isinstance(plugin_settings, list):
            raise ValueError
        for plugin in plugin_settings:
            if isinstance(plugin, str):
                plugins.append(plugin)
            elif "package" in mapping(plugin):
                plugins.extend(listed([plugin["package"]]))
            # Built-in enablement directives do not declare a package.
        mcp = mapping(data.get("mcp", {}))
        servers = active(mcp.get("servers", {}), "disabled", True)
    elif harness == "codex":
        servers = active(data.get("mcp_servers", {}), "enabled", False)
        plugins = active(data.get("plugins", {}), "enabled", False)
    elif harness == "agy":
        servers = active(data.get("mcpServers", {}), "disabled", True)
        plugins = []
    elif harness == "zcode":
        servers = active(
            mapping(data.get("mcp", {})).get("servers", {}), "enabled", False
        )
        plugins = []
    else:
        servers = active(data.get("mcpServers", {}), "disabled", True)
        for project in mapping(data.get("projects", {})).values():
            servers.extend(
                active(mapping(project).get("mcpServers", {}), "disabled", True)
            )
        plugins = [
            name
            for name, enabled in mapping(data.get("enabledPlugins", {})).items()
            if enabled is not False
        ]
    return [("server", name) for name in servers] + [
        ("plugin", name) for name in plugins
    ]


def _mcp_policy_rules(path: Path) -> dict[tuple[str, str, str], str]:
    rules: dict[tuple[str, str, str], str] = {}
    entries = json.loads(path.read_text(encoding="utf-8"))["entries"]
    if not isinstance(entries, list) or not entries:
        raise ValueError
    for entry in entries:
        name, kind, harnesses, decision = (
            entry["name"],
            entry["kind"],
            entry["harnesses"],
            entry["decision"],
        )
        if (
            not isinstance(name, str)
            or not name
            or kind not in {"server", "plugin"}
            or not isinstance(harnesses, list)
            or not harnesses
            or decision not in {"keep", "cli", "skill", "deny"}
        ):
            raise ValueError
        for harness in harnesses:
            key = (harness, kind, name)
            if harness not in _MCP_POLICY_HARNESSES or key in rules:
                raise ValueError
            rules[key] = decision
    return rules


def _mcp_live_fix(harness: str, kind: str, name: str, label: str) -> str:
    commands = {
        ("claude", "server"): "claude mcp remove --scope user",
        ("claude", "plugin"): "claude plugin disable",
        ("codex", "server"): "codex mcp remove",
        ("codex", "plugin"): "codex plugin remove",
        ("agy", "server"): "agy mcp remove",
    }
    command = commands.get((harness, kind))
    if command and re.fullmatch(r"[\w:@./-]+", name) and not name.startswith("-"):
        return f"{command} {shlex.quote(name)}"
    return f"${{EDITOR:-vi}} {label}"


# Command lines a direct push can take; an allow rule matching any of them re-opens pushing.
_CLAUDE_PUSH_SAMPLES = (
    "git push",
    "git push origin main",
    "git push -u origin main",
    "git push --dry-run",
    "git -C x push origin y",
    "command git push",
)


def _bash_rule_matches(rule: str, command: str) -> bool:
    """True when a Claude `Bash` permission rule (bare, `*` or `:*` form) matches a command line."""
    if rule == "Bash":
        return True
    if not (rule.startswith("Bash(") and rule.endswith(")")):
        return False
    body = rule[5:-1]
    tail = ""
    if body.endswith(":*") or (body.endswith(" *") and "*" not in body[:-2]):
        body, tail = body[:-2], "( .*)?"
    pattern = re.escape(body).replace(r"\*", ".*") + tail
    return re.fullmatch(pattern, command) is not None


def _bash_rule_names_git_push(rule: str) -> bool:
    """True when a Bash rule's literal text names a `git ... push` call (any flags, remote or branch)."""
    if not (rule.startswith("Bash(") and rule.endswith(")")):
        return False
    try:
        arguments = iter(shlex.split(rule[5:-1].removesuffix(":*")))
    except ValueError:
        return False
    command = next(arguments, "")
    while command in {"command", "env", "exec", "nice"}:
        wrapper = command
        command = next(arguments, "")
        if wrapper == "nice" and command == "-n":
            next(arguments, None)
            command = next(arguments, "")
        if wrapper == "env":
            while command in {"-u", "--unset", "-i", "--ignore-environment"} or (
                command.startswith("-u") or command.startswith("--unset=")
            ):
                if command in {"-u", "--unset"}:
                    next(arguments, None)
                command = next(arguments, "")
        if command == "--":
            command = next(arguments, "")
        if wrapper == "env":
            while re.match(r"^[A-Za-z_]\w*=", command):
                command = next(arguments, "")
    if not _bash_rule_matches(f"Bash({command})", "git"):
        return False
    for token in arguments:
        if command == "*" and token == "git":
            # The leading wildcard can supply a command wrapper.
            command = token
            continue
        if token in {
            "-C",
            "-c",
            "--git-dir",
            "--work-tree",
            "--namespace",
            "--config-env",
            "--super-prefix",
            "--attr-source",
            "--shallow-file",
        }:
            next(arguments, None)
        elif token == "--exec-path":
            # Without an attached value Git prints the executable path and exits.
            return False
        elif not token.startswith("-"):
            return _bash_rule_matches(f"Bash({token})", "push")
    return False


def _claude_permission_rule_errors(label: str, data: dict) -> list[str]:
    """Validate Claude permission rules in one managed fragment without echoing rule text.

    Flags a malformed declaration, a Bash rule that mixes a mid-pattern `*` with the trailing `:*`
    prefix form (matched literally, so a deny like `Bash(* push * :*)` blocked nothing, #442), and a
    Bash allow rule that matches a direct `git push` (pushes go only through pr:ship).
    """
    permissions = data.get("permissions")
    if permissions is None:
        return []
    fix = f"fix with `${{EDITOR:-vi}} {label}`"
    if not isinstance(permissions, dict):
        return [f"mcp-policy: {label}: permissions is not an object; {fix}"]
    errors: list[str] = []
    for kind in ("allow", "deny", "ask"):
        rules = permissions.get(kind)
        if rules is None:
            continue
        if not isinstance(rules, list):
            errors.append(
                f"mcp-policy: {label}: permissions.{kind} is not a list; {fix}"
            )
            continue
        for index, rule in enumerate(rules):
            where = f"permissions.{kind}[{index}]"
            if not isinstance(rule, str):
                errors.append(f"mcp-policy: {label}: {where} is not a string; {fix}")
                continue
            if rule.startswith("Bash(") and rule.endswith(":*)") and "*" in rule[:-3]:
                errors.append(
                    f"mcp-policy: {label}: {where} mixes `*` with the trailing `:*` prefix "
                    "syntax and is matched literally; use `*` alone (e.g. `Bash(git push *)`); "
                    f"{fix}"
                )
            if kind == "allow" and (
                _bash_rule_names_git_push(rule)
                or any(_bash_rule_matches(rule, c) for c in _CLAUDE_PUSH_SAMPLES)
            ):
                errors.append(
                    f"mcp-policy: {label}: {where} allows a direct git push; pushes go only "
                    f"through pr:ship; {fix}"
                )
    return errors


def _load_permission_corpus():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "claude_permission_corpus",
        Path(__file__).resolve().with_name("claude_permission_corpus.py"),
    )
    if spec is None or spec.loader is None:
        raise ImportError("tasks/py/claude_permission_corpus.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _claude_push_policy_errors(repo_root: Path, label: str, data: dict) -> list[str]:
    """Every direct-push form is denied and no read-only corpus command is blocked (D93)."""
    permissions = data.get("permissions")
    permissions = permissions if isinstance(permissions, dict) else {}
    try:
        lib = _load_permission_corpus()
        corpus = lib.load_corpus(repo_root)
    except (OSError, ImportError, ValueError) as exc:
        return [f"mcp-policy: cannot load the permission corpus: {exc}"]
    return [
        *lib.corpus_errors(label, permissions, corpus),
        *lib.known_gap_errors(label, permissions, corpus),
    ]


def _guest_mcp_expected_errors(
    script: Path, rules: Mapping[tuple[str, str, str], str], repo_fix: str
) -> list[str]:
    """Verify tasks/doctor/guest-mcp-auth EXPECTED servers stay allowed in mcp-policy.json."""
    try:
        tree = ast.parse(script.read_text(encoding="utf-8"), filename=str(script))
        expected = next(
            (
                ast.literal_eval(node.value)
                for node in tree.body
                if isinstance(node, ast.Assign)
                and any(
                    isinstance(tgt, ast.Name) and tgt.id == "EXPECTED"
                    for tgt in node.targets
                )
            ),
            None,
        )
    except (OSError, SyntaxError, ValueError):
        return [
            f"mcp-policy: cannot read EXPECTED from tasks/doctor/guest-mcp-auth; fix with `{repo_fix}`"
        ]
    if (
        not isinstance(expected, (tuple, list))
        or not expected
        or not all(isinstance(s, str) and s for s in expected)
    ):
        return [
            f"mcp-policy: tasks/doctor/guest-mcp-auth EXPECTED must list server names; fix with `{repo_fix}`"
        ]
    out: list[str] = []
    for server in expected:
        decision = rules.get(("claude", "server", server))
        if decision != "keep":
            out.append(
                f"mcp-policy: tasks/doctor/guest-mcp-auth EXPECTED server {server!r} "
                f"has decision {decision or 'unlisted'} for claude; fix with `{repo_fix}`"
            )
    return out


def check_mcp_policy(repo_root: Path) -> tuple[list[str], str]:
    """Compare enabled MCP and plugin names against the repository policy."""
    try:
        rules = _mcp_policy_rules(repo_root / _MCP_POLICY_PATH)
    except (OSError, ValueError, KeyError, TypeError):
        return [
            f"mcp-policy: invalid policy; fix with `${{EDITOR:-vi}} {_MCP_POLICY_PATH}`"
        ], ""

    errors: list[str] = []
    managed_home = repo_root / "unix/home"
    assets = managed_home / ".config/mise/assets"
    repo_fix = f"${{EDITOR:-vi}} {_MCP_POLICY_PATH}"
    permissions = assets / "claude/settings-common.json"

    def scan(
        path: Path,
        label: str,
        harness: str,
        *,
        live: bool = False,
        manifest: bool = False,
    ) -> None:
        try:
            raw = path.read_text(encoding="utf-8")
            # An empty file declares nothing only where its harness agrees: agy's live
            # mcp_config.json (agy writes it 0-byte on first sign-in and reports "No MCP servers
            # configured") and a live TOML config (valid empty TOML; Codex accepts it, and it
            # passed before). Every repo-managed file, and an empty live JSON elsewhere, is an
            # error so a truncated config never passes silently.
            if not raw.strip():
                if not (live and (harness == "agy" or path.suffix == ".toml")):
                    raise ValueError
                data = {}
            else:
                data = tomllib.loads(raw) if path.suffix == ".toml" else json.loads(raw)
            if manifest:
                data = data.get(harness, {})
            if not isinstance(data, dict):
                raise ValueError
            names = _mcp_config_names(harness, data, manifest=manifest)
            if live:
                active_plugins = _mcp_live_plugins(
                    Path.home(),
                    harness,
                    {name for kind, name in names if kind == "plugin"},
                )
                names = [
                    (kind, name)
                    for kind, name in names
                    if kind != "plugin" or name in active_plugins
                ]
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            errors.append(
                f"mcp-policy: cannot read declarations in {label}; fix with `${{EDITOR:-vi}} {label}`"
            )
            return
        if harness == "claude" and not live and not manifest:
            errors.extend(_claude_permission_rule_errors(label, data))
        if (
            harness == "opencode"
            and not manifest
            and data.get("mcp", {}).keys()
            - {
                "servers",
                "timeout",
            }
        ):
            errors.append(
                f"mcp-policy: {label}: use OpenCode v2 mcp.servers for MCP declarations; "
                f"fix with `${{EDITOR:-vi}} {label}`"
            )
        if path == permissions:
            errors.extend(_claude_push_policy_errors(repo_root, label, data))
            deny_entries = data.get("deniedMcpServers", [])
            denied = (
                {
                    entry["serverName"]
                    for entry in deny_entries
                    if isinstance(entry, dict)
                    and isinstance(entry.get("serverName"), str)
                }
                if isinstance(deny_entries, list)
                else set()
            )
            for (client, kind, name), decision in sorted(rules.items()):
                if client != "claude" or decision == "keep":
                    continue
                if name == "claude.ai":
                    configured = data.get("disableClaudeAiConnectors") is True
                elif kind == "plugin":
                    prefix = f"plugin:{name.partition('@')[0]}:"
                    servers = {
                        server
                        for (client, kind, server), rule in rules.items()
                        if client == "claude"
                        and kind == "server"
                        and server.startswith(prefix)
                        and rule != "keep"
                    }
                    configured = bool(servers) and servers <= denied
                else:
                    configured = name in denied
                if not configured:
                    errors.append(
                        f"mcp-policy: {label}: missing Claude deny for {name!r}; "
                        f"fix with `${{EDITOR:-vi}} {label}`"
                    )
        for kind, name in sorted(set(names)):
            policy_name = name
            if harness == "opencode" and kind == "plugin":
                package, separator, _version = name.rpartition("@")
                if separator and package:
                    policy_name = package
            decision = rules.get((harness, kind, policy_name))
            if decision == "keep":
                continue
            fix = (
                _mcp_live_fix(harness, kind, name, label)
                if live
                and not (
                    harness == "claude"
                    and kind == "server"
                    and data.get("projects")
                    and name not in data.get("mcpServers", {})
                )
                else f"${{EDITOR:-vi}} {label}"
            )
            if decision is None:
                fix += f"` or record an approved decision with `{repo_fix}"
            errors.append(
                f"mcp-policy: {label}: {harness} {kind} {name!r} "
                f"has decision {decision or 'unlisted'}; fix with `{fix}`"
            )

    for path in sorted(
        {
            permissions,
            *(assets / "claude").rglob("*.json*"),
            *(managed_home / ".claude").rglob("*.json"),
        }
    ):
        if path.name.endswith((".json", ".json.tera")):
            scan(path, path.relative_to(repo_root).as_posix(), "claude")
    for rel, harness in (
        (".config/mise/assets/codex/config-common.toml", "codex"),
        (".config/opencode/opencode.json", "opencode"),
        (".gemini/config/mcp_config.json", "agy"),
        (".claude.json", "claude"),
        (".zcode/cli/setting.json", "zcode"),
    ):
        path = managed_home / rel
        if harness not in {"agy", "claude", "zcode"} or path.exists():
            scan(path, path.relative_to(repo_root).as_posix(), harness)
    manifest = assets / "reviewer-plugins.json"
    for harness in sorted(_MCP_POLICY_HARNESSES):
        scan(
            manifest, manifest.relative_to(repo_root).as_posix(), harness, manifest=True
        )
    guest_mcp_auth = repo_root / "tasks/doctor/guest-mcp-auth"
    if guest_mcp_auth.is_file():
        errors.extend(_guest_mcp_expected_errors(guest_mcp_auth, rules, repo_fix))

    if _live_host_skipped():
        return errors, _skip_reason("MCP policy checked against managed configurations")
    for rel, harness in (
        (".claude.json", "claude"),
        (".claude/settings.json", "claude"),
        (".codex/config.toml", "codex"),
        (".gemini/config/mcp_config.json", "agy"),
        (".zcode/cli/setting.json", "zcode"),
    ):
        path = Path.home() / rel
        if path.exists():
            scan(path, f"~/{rel}", harness, live=True)
    return errors, "MCP policy checked against managed and live configurations"


def check_claude_permission_drift(repo_root: Path) -> tuple[list[str], str]:
    """The live ~/.claude/settings.json carries every managed permission rule (D93)."""
    managed_path = (
        repo_root / "unix/home/.config/mise/assets/claude/settings-common.json"
    )
    if managed_path.is_file():
        try:
            managed_perm = json.loads(managed_path.read_text(encoding="utf-8")).get(
                "permissions", {}
            )
            if not isinstance(managed_perm, dict):
                raise ValueError("permissions is not an object")
            shape = _load_permission_corpus().permission_list_errors(
                "managed settings-common.json", managed_perm, "claude-permission-drift"
            )
            if shape or not isinstance(managed_perm.get("allow"), list):
                return shape or [
                    "claude-permission-drift: managed permissions.allow must be a list of strings"
                ], ""
            managed_allow = managed_perm["allow"]
            sanctioned = _load_permission_corpus().SANCTIONED_ALLOWS
        except (OSError, ImportError, ValueError, AttributeError) as exc:
            return [
                f"claude-permission-drift: cannot read the managed settings: {exc}"
            ], ""
        missing = [rule for rule in sanctioned if rule not in managed_allow]
        if missing:
            return [
                f"claude-permission-drift: managed settings lack sanctioned allow {rule!r}; "
                "add it to settings-common.json so agents can publish without owner approval"
                for rule in missing
            ], ""
    if _live_host_skipped():
        return [], _skip_reason("Claude permission drift is a live-host check")
    live_settings = Path.home() / ".claude/settings.json"
    if not live_settings.exists():
        if shutil.which("claude") or (Path.home() / ".local/bin/claude").exists():
            return [
                "claude-permission-drift: ~/.claude/settings.json is missing while `claude` is installed; "
                "apply the managed settings (`mise dotfiles apply`) so the sanctioned publish allows exist"
            ], ""
        return [], "no live ~/.claude/settings.json on this host"
    try:
        lib = _load_permission_corpus()
        managed_path = (
            repo_root / "unix/home/.config/mise/assets/claude/settings-common.json"
        )
        managed = json.loads(managed_path.read_text(encoding="utf-8")).get(
            "permissions", {}
        )
        live = json.loads(live_settings.read_text(encoding="utf-8"))
        if not isinstance(live, dict):
            raise ValueError("live settings are not a JSON object")
        corpus = lib.load_corpus(repo_root)
    except (OSError, ImportError, ValueError, AttributeError) as exc:
        return [
            f"claude-permission-drift: cannot compare live Claude permissions: {exc}"
        ], ""
    label = "~/.claude/settings.json"
    # Presence is not enough: a stray live ask or deny beats an allow, so the whole corpus is evaluated on the live rules.
    errors = lib.live_drift_errors(label, live, managed, corpus)
    return list(dict.fromkeys(errors)), (
        "live Claude permissions carry every managed rule and the sanctioned publish allows"
    )


def check_reviewer_plugins(repo_root: Path) -> tuple[list[str], str]:
    """Declared harness plugins are well-formed and checked wherever the CLI is installed."""
    errors: list[str] = []
    mise_dir = repo_root / "unix/home/.config/mise"
    for rel in (
        "tasks/bootstrap/reviewer-plugins",
        "tasks/repowise/guard",
        "tasks/repowise/init",
    ):
        task = mise_dir / rel
        if not task.is_file() or not os.access(task, os.X_OK):
            errors.append(f"reviewer-plugins: missing executable {rel}")
    try:
        lib = _load_reviewer_plugins_lib(repo_root)
        manifest = lib.load_manifest(mise_dir / "assets/reviewer-plugins.json")
    except (OSError, ImportError, ValueError) as exc:
        return [*errors, f"reviewer-plugins: cannot load manifest/lib: {exc}"], ""

    for harness, spec in manifest.items():
        errors.extend(
            f"reviewer-plugins: {harness}: {e}" for e in lib.gate_errors(spec)
        )

    pid_re = re.compile(r"[a-z0-9-]+@[a-z0-9-]+")
    # Marketplaces each harness ships built in; a Claude marketplace is never built in for Codex.
    builtin = {
        "claude": {"claude-plugins-official"},
        "codex": {"openai-bundled", "openai-curated", "openai-curated-remote"},
    }
    for harness in ("claude", "codex"):
        spec = manifest.get(harness, {})
        mps = {*spec.get("marketplaces", {}), *builtin[harness]}
        for pid in spec.get("plugins", []):
            if not pid_re.fullmatch(str(pid)):
                errors.append(
                    f"reviewer-plugins: {harness} plugin id {pid!r} is not name@marketplace"
                )
                continue
            mkt = str(pid).split("@", 1)[1]
            if mkt not in mps:
                errors.append(
                    f"reviewer-plugins: {harness} plugin {pid} has no declared marketplace {mkt}"
                )
    errors.extend(
        f"reviewer-plugins: {e}"
        for name, target in manifest.get("agy", {}).get("plugins", {}).items()
        for e in lib.agy_target_errors(name, target)
    )
    claude = manifest.get("claude", {})
    for mcp in claude.get("connected_mcps", []):
        plugin = str(mcp).split(":")[1] if str(mcp).startswith("plugin:") else ""
        if not any(str(p).split("@")[0] == plugin for p in claude.get("plugins", [])):
            errors.append(
                f"reviewer-plugins: connected MCP {mcp} has no matching Claude plugin"
            )
    oc_path = repo_root / "unix/home/.config/opencode/opencode.json"
    try:
        oc = json.loads(oc_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        oc = {}
        errors.append(f"reviewer-plugins: cannot read opencode.json: {exc}")
    oc_spec = manifest.get("opencode", {})
    for plug in oc_spec.get("plugins", []):
        if plug not in (oc.get("plugins") or []):
            errors.append(f"reviewer-plugins: opencode.json plugins missing {plug}")
    servers = (
        ((oc.get("mcp") or {}).get("servers") or {})
        if isinstance(oc.get("mcp"), dict)
        else {}
    )
    for name in oc_spec.get("mcp_servers", []):
        if name not in servers:
            errors.append(f"reviewer-plugins: opencode.json mcp.servers missing {name}")

    if errors or _live_host_skipped():
        return errors, (
            _skip_reason(
                "reviewer-plugins manifest well-formed; live install/status not probed"
            )
            if not errors
            else ""
        )
    home = Path.home()
    plugins_only = (
        sys.platform != "darwin"
        or (home / ".config" / "dotfiles-v2" / "vm-env.sh").is_file()
    )
    found = lib.check(
        manifest, home, require_connected=False, plugins_only=plugins_only
    )
    # A degraded remote catalog read (G13) is reported with the pass, never as drift.
    degraded = "".join(f"; {e}" for e in found if lib.is_advisory(e))
    live = [f"reviewer-plugins: {e}" for e in found if not lib.is_advisory(e)]
    if live:
        # Drift fails the check; keep the advisory beside it so the unverified remote plugins show.
        live += [f"reviewer-plugins: {e}" for e in found if lib.is_advisory(e)]
        live.append(
            "reviewer-plugins: run `mise run bootstrap:reviewer-plugins` to sync plugins"
        )
        return live, ""
    if plugins_only:
        return [], f"applicable harness plugin checks passed{degraded}"
    return (
        [],
        "applicable harness plugin and Repowise checks passed (Claude MCP sign-in: see reviewer-plugins-auth)"
        + degraded,
    )


def check_reviewer_plugins_auth(repo_root: Path) -> tuple[list[str], str]:
    """Advisory: declared Claude plugin MCPs that need interactive `/mcp` sign-in on this host.

    Sign-in is a per-host owner action no agent can perform, so a permanent "Needs authentication"
    is a warning (shown by doctor:matrix and `doctor:explain`), never a doctor failure. Manifest
    drift, missing plugins and an unguarded Repowise stay failures in `reviewer-plugins`.
    """
    if _live_host_skipped():
        return [], _skip_reason("Claude MCP sign-in not probed")
    home = Path.home()
    if (
        sys.platform != "darwin"
        or (home / ".config" / "dotfiles-v2" / "vm-env.sh").is_file()
    ):
        return [], "Claude MCP sign-in is only probed on the Mac host"
    try:
        lib = _load_reviewer_plugins_lib(repo_root)
        manifest = lib.load_manifest(
            repo_root / "unix/home/.config/mise/assets/reviewer-plugins.json"
        )
    except (OSError, ImportError, ValueError) as exc:  # fmt: skip
        return [f"reviewer-plugins-auth: cannot load manifest/lib: {exc}"], ""
    warnings = [
        f"reviewer-plugins-auth: {e}" for e in lib.mcp_connection_errors(manifest, home)
    ]
    if warnings:
        warnings.append(
            "reviewer-plugins-auth: owner action: in Claude Code run /mcp -> <server> -> Authenticate"
        )
    return warnings, "every declared Claude plugin MCP is Connected"


_PLUGIN_ALLOWLIST_PATH = "unix/home/.config/mise/assets/plugin-load-allowlist.json"
_PLUGIN_ALLOWLIST_SCHEMA = "schemas/plugin-load-allowlist.schema.json"
_PLUGIN_HARNESSES = frozenset({"claude", "codex", "agy"})
# Keys a harness plugin listing may use to report a load problem. Claude reports `notes` and
# `noteDetails`; codex and agy listings expose none today, so the scan is a forward guard.
_PLUGIN_PROBLEM_KEYS = ("errors", "error", "warnings", "warning", "loadErrors", "notes")
# Typed diagnostics (type, component) that mirror the text keys above.
_PLUGIN_TYPED_KEYS = ("errorDetails",)


def check_plugin_load_allowlist(
    repo_root: Path,
) -> tuple[list[str], list[dict[str, str]]]:
    """Static guard: the allowlist matches its schema and names only declared Claude plugins."""
    path = repo_root / _PLUGIN_ALLOWLIST_PATH
    label = "plugin-load-health"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"{label}: cannot read {_PLUGIN_ALLOWLIST_PATH}: {exc}"], []
    errors: list[str] = []
    if not isinstance(data, dict) or set(data) != {"$schema", "entries"}:
        return [f"{label}: allowlist needs exactly $schema and entries"], []
    if not isinstance(data["$schema"], str) or not data["$schema"]:
        errors.append(f"{label}: allowlist $schema must be a non-empty string")
    raw = data["entries"]
    if not isinstance(raw, list):
        return [*errors, f"{label}: allowlist entries must be a list"], []
    declared: dict[str, set[str]] = {}
    try:
        manifest = json.loads(
            (
                repo_root / "unix/home/.config/mise/assets/reviewer-plugins.json"
            ).read_text(encoding="utf-8")
        )
        for harness in _PLUGIN_HARNESSES:
            plugins = manifest.get(harness, {}).get("plugins", [])
            declared[harness] = set(plugins)
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        errors.append(f"{label}: cannot read reviewer-plugins.json: {exc}")
    entries: list[dict[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()
    try:
        schema = json.loads(
            (repo_root / _PLUGIN_ALLOWLIST_SCHEMA).read_text(encoding="utf-8")
        )
        entry_schema = schema["$defs"]["PluginLoadAllowlistEntry"]
        props: dict[str, dict[str, Any]] = entry_schema["properties"]
        harness_enum = schema["$defs"]["PluginLoadHarness"]["enum"]
        fields = set(entry_schema["required"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [*errors, f"{label}: cannot read {_PLUGIN_ALLOWLIST_SCHEMA}: {exc}"], []
    for index, entry in enumerate(raw):
        where = f"{label}: allowlist entry {index}"
        if not isinstance(entry, dict) or set(entry) != fields:
            errors.append(f"{where} needs exactly {', '.join(sorted(fields))}")
            continue
        if not all(isinstance(entry[k], str) for k in fields):
            errors.append(f"{where} fields must all be strings")
            continue
        if entry["harness"] not in harness_enum:
            errors.append(f"{where} harness must be one of {', '.join(harness_enum)}")
        for name, rule in props.items():
            if name == "harness":
                continue
            value = entry[name]
            if len(value.strip()) < rule.get("minLength", 0):
                errors.append(
                    f"{where} {name} needs at least {rule['minLength']} characters"
                )
            pattern = rule.get("pattern")
            if pattern and not re.search(pattern, value):
                errors.append(f"{where} {name} must match {pattern} (value not echoed)")
        if entry["type"] == "unknown" or entry["component"] in {"-", "?"}:
            errors.append(
                f"{where} must name a typed note; untyped diagnostics cannot be excused"
            )
        # Claude and Codex ids are name@marketplace; agy lists a bare plugin name.
        if entry["harness"] in {"claude", "codex"} and "@" not in entry["plugin"]:
            errors.append(
                f"{where} plugin must be name@marketplace for {entry['harness']}"
            )
        key = (entry["harness"], entry["plugin"], entry["type"], entry["component"])
        if key in seen:
            errors.append(f"{where} duplicates an earlier entry")
        seen.add(key)
        if declared and entry["plugin"] not in declared.get(entry["harness"], set()):
            errors.append(
                f"{where}: plugin (value not echoed) is not declared for {entry['harness']} in "
                "reviewer-plugins.json; remove the stale allowlist entry"
            )
        entries.append(entry)
    return errors, entries


def _redact_url_credentials(text: str) -> str:
    """Mask URL userinfo and query strings (both can carry credentials)."""
    text = re.sub(r"(://)[^/\s@]+@", r"\1***@", text)
    return re.sub(r"\?[^\s\"'\]]*", "?***", text)


def _plugin_json(
    argv: list[str], runner: Callable[..., Any]
) -> tuple[Any, str | None, str | None]:
    """Run one harness listing; returns (parsed JSON, None) or (None, failure text)."""
    try:
        proc = runner(argv, capture_output=True, text=True, timeout=30, check=False)
    except subprocess.TimeoutExpired:
        return None, f"`{' '.join(argv)}` timed out (unverified)", None
    except (OSError, subprocess.SubprocessError) as exc:  # fmt: skip
        return None, f"`{' '.join(argv)}` could not run: {exc}", None
    if proc.returncode != 0:
        tail = _redact_url_credentials((proc.stderr or proc.stdout or "").strip())[
            -200:
        ]
        return None, f"`{' '.join(argv)}` exited {proc.returncode}: {tail}", None
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        return None, f"`{' '.join(argv)}` printed invalid JSON: {exc}", None
    caveat = None
    if "failed to list" in (proc.stderr or "").lower():
        # The local inventory parsed fine; only the remote catalog is unverified.
        tail = _redact_url_credentials(proc.stderr.strip())[-200:]
        caveat = f"`{' '.join(argv)}` remote catalog unverified: {tail}"
    return data, None, caveat


# Known Claude `/plugins` wordings per note type. A text note is a verified rendering of a typed
# detail only when it equals one of these (whitespace and case normalized); any other text stays
# its own, non-allowlistable finding.
_PLUGIN_NOTE_RENDERINGS = {
    "folder-shadowed-by-manifest": (
        'Default {component}/ folder is ignored because the manifest sets "{component}"'
    ),
}


def _compile_note_renderings() -> dict[str, re.Pattern[str]]:
    out: dict[str, re.Pattern[str]] = {}
    for kind, template in _PLUGIN_NOTE_RENDERINGS.items():
        pattern = re.escape(" ".join(template.split()).casefold())
        placeholder = re.escape("{component}")
        pattern = pattern.replace(placeholder, r"(?P<c>[a-z0-9_.-]+)", 1)
        pattern = pattern.replace(placeholder, r"(?P=c)")
        out[kind] = re.compile(pattern)
    return out


_PLUGIN_NOTE_PATTERNS = _compile_note_renderings()


def _parse_known_note(text: Any) -> tuple[str, str] | None:
    """(type, component) when `text` is exactly a known Claude rendering, else None."""
    if not isinstance(text, str):
        return None
    normalized = " ".join(text.split()).casefold()
    for kind, pattern in _PLUGIN_NOTE_PATTERNS.items():
        match = pattern.fullmatch(normalized)
        if match:
            return kind, match.group("c")
    return None


def _plugin_show(value: Any, limit: int = 120) -> str:
    """Harness-supplied text, made safe to print: credentials redacted, then truncated."""
    return _redact_url_credentials(str(value))[:limit]


def _plugin_findings(
    harness: str, data: Any
) -> tuple[set[str], list[dict[str, str]], str | None]:
    """Installed plugin ids, one finding per load note or error, and a shape failure if any.

    A zero-exit listing that is not a list (or an object with an `installed` list), or a row
    without a usable id, is a shape failure, never an empty inventory: a clean verdict must
    come from a recognised payload.
    """
    findings: list[dict[str, str]] = []
    if isinstance(data, dict):
        # Listing-level diagnostics have no plugin row to attribute to; never drop them.
        for key in _PLUGIN_PROBLEM_KEYS:
            if data.get(key):
                findings.append(
                    {
                        "harness": harness,
                        "plugin": "(listing)",
                        "type": "unknown",
                        "component": "-",
                        "text": _plugin_show(f"{key}: {json.dumps(data[key])}", 200),
                    }
                )
        for key in ("noteDetails", *_PLUGIN_TYPED_KEYS):
            if data.get(key):
                findings.append(
                    {
                        "harness": harness,
                        "plugin": "(listing)",
                        "type": "unknown",
                        "component": "-",
                        "text": f"{key}: listing-level diagnostics present",
                    }
                )
        data = data.get("installed")
    if not isinstance(data, list):
        return set(), [], f"unrecognised {harness} plugin listing shape"
    installed: set[str] = set()
    for item in data:
        raw_id = (
            item.get("id") or item.get("pluginId") or item.get("name")
            if isinstance(item, dict)
            else None
        )
        if not isinstance(raw_id, str) or not raw_id.strip():
            return (
                set(),
                [],
                f"unrecognised {harness} plugin listing entry: ({type(item).__name__}, payload not echoed)",
            )
        name = raw_id
        installed.add(name)
        typed_count = {"noteDetails": 0, "errorDetails": 0}
        typed_by_key: dict[str, list[dict[str, Any]]] = {}
        for key in ("noteDetails", *_PLUGIN_TYPED_KEYS):
            details = item.get(key)
            typed = (
                [d for d in details if isinstance(d, dict)]
                if isinstance(details, list)
                else []
            )
            typed_count[key] = len(typed)
            typed_by_key[key] = typed
            malformed = details not in (None, []) and (
                not isinstance(details, list) or len(typed) != len(details)
            )
            if malformed:
                findings.append(
                    {
                        "harness": harness,
                        "plugin": name,
                        "type": "unknown",
                        "component": "-",
                        "text": f"{key}: unrecognised shape ({type(details).__name__}, payload not echoed)",
                    }
                )
            for detail in typed:
                kind = str(detail.get("type") or "unknown")
                component = str(detail.get("component") or "(none)")
                findings.append(
                    {
                        "harness": harness,
                        "plugin": name,
                        "type": kind,
                        "component": component,
                        "text": _plugin_show(f"{component}: {kind}"),
                    }
                )
        # A text note is deduped against a typed detail only when it is a verified rendering of
        # it; a verified rendering with no typed twin becomes the same typed finding, so one
        # allowlist entry covers both forms. Every other text stays an untyped finding.
        for key in _PLUGIN_PROBLEM_KEYS:
            value = item.get(key)
            if key == "notes" and isinstance(value, list):
                pending = [
                    (
                        str(d.get("type") or "unknown"),
                        str(d.get("component") or "(none)").casefold(),
                    )
                    for d in typed_by_key.get("noteDetails", [])
                ]
                leftover = []
                for text in value:
                    parsed = _parse_known_note(text)
                    if parsed and parsed in pending:
                        pending.remove(parsed)
                    elif parsed:
                        findings.append(
                            {
                                "harness": harness,
                                "plugin": name,
                                "type": parsed[0],
                                "component": parsed[1],
                                "text": _plugin_show(f"{parsed[1]}: {parsed[0]}"),
                            }
                        )
                    else:
                        leftover.append(text)
                value = leftover
            if value:
                findings.append(
                    {
                        "harness": harness,
                        "plugin": name,
                        "type": "unknown",
                        "component": "-",
                        "text": _plugin_show(f"{key}: {json.dumps(value)}", 200),
                    }
                )
    return installed, findings, None


def _plugin_harness_bin(repo_root: Path) -> Callable[[str], str | None]:
    """Resolve a harness CLI the way reviewer-plugins does: native Claude first, dead shims out."""
    try:
        lib = _load_reviewer_plugins_lib(repo_root)
        resolver = lib._bin
        home = Path.home()
        return lambda name: resolver(name, home)
    except (ImportError, AttributeError, OSError, SyntaxError):
        return shutil.which


def check_plugin_load_health(
    repo_root: Path,
    *,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> tuple[list[str], list[str], str]:
    """Live: fail on any harness plugin load note or error not covered by the allowlist.

    Returns (errors, warnings, ok message). Allowlisted notes are warnings; allowlist entries
    whose note vanished are reported stale (an error when the plugin is still installed, since
    the exception no longer applies; a warning when the plugin is not installed on this host).
    """
    errors, allowed = check_plugin_load_allowlist(repo_root)
    if errors:
        # An invalid allowlist never excuses anything and its values are never printed.
        allowed = []
    if _live_host_skipped():
        return errors, [], _skip_reason("live plugin load state not probed")
    probes = {
        "claude": ["claude", "plugin", "list", "--json"],
        "codex": ["codex", "plugin", "list", "--json"],
        "agy": ["agy", "plugin", "list", "--json"],
    }
    resolve = which or _plugin_harness_bin(repo_root)
    warnings: list[str] = []
    seen_keys: set[tuple[str, str, str, str]] = set()
    installed_by: dict[str, set[str]] = {}
    probed: list[str] = []
    skipped: list[str] = []
    for harness, argv in probes.items():
        binary = resolve(argv[0])
        if not binary:
            skipped.append(harness)
            continue
        data, failure, caveat = _plugin_json([binary, *argv[1:]], runner)
        if caveat:
            warnings.append(f"plugin-load-health: WARN {harness}: {caveat}")
        if failure:
            # Only Claude exposes load notes; a slow codex/agy catalog refresh must not
            # block commits, so its timeout is a visible WARN rather than a failure.
            if harness != "claude" and failure.endswith("timed out (unverified)"):
                warnings.append(f"plugin-load-health: WARN {harness}: {failure}")
            else:
                errors.append(f"plugin-load-health: {harness}: {failure}")
            continue
        installed, findings, shape = _plugin_findings(harness, data)
        if shape:
            errors.append(f"plugin-load-health: {harness}: {shape}")
            continue
        probed.append(harness)
        installed_by[harness] = installed
        for finding in findings:
            key = (harness, finding["plugin"], finding["type"], finding["component"])
            entry = next(
                (
                    e
                    for e in allowed
                    if (e["harness"], e["plugin"], e["type"], e["component"]) == key
                ),
                None,
            )
            if entry:
                seen_keys.add(key)
                warnings.append(
                    f"plugin-load-health: WARN {harness} {_plugin_show(finding['plugin'])} "
                    f"{_plugin_show(finding['text'], 200)} (allowlisted: {entry['upstream']})"
                )
            else:
                errors.append(
                    f"plugin-load-health: {harness} plugin {_plugin_show(finding['plugin'])} "
                    f"reports {_plugin_show(finding['text'], 200)}. Fix the plugin, or record "
                    f"an upstream-backed entry "
                    f"in {_PLUGIN_ALLOWLIST_PATH}"
                )
    for entry in allowed:
        key = (entry["harness"], entry["plugin"], entry["type"], entry["component"])
        if key in seen_keys or entry["harness"] not in probed:
            continue
        # A shared allowlist outlives staggered upgrades, so staleness warns and never blocks.
        reason = (
            "the note no longer appears; remove the entry once every host has upgraded"
            if entry["plugin"] in installed_by.get(entry["harness"], set())
            else "plugin is not installed on this host"
        )
        warnings.append(
            f"plugin-load-health: WARN stale allowlist entry {key}: {reason}"
        )
    if not probed:
        return (
            errors,
            warnings,
            "SKIP: no plugin harness CLI (claude, codex, agy) on PATH",
        )
    if "claude" in skipped:
        warnings.append(
            "plugin-load-health: WARN claude not on PATH; the harness with load-note data was not probed"
        )
    note = f"; skipped (not on PATH): {', '.join(skipped)}" if skipped else ""
    if "claude" in probed:
        # `claude plugin list --json` omits orphaned-marketplace diagnostics; say so explicitly.
        note += "; claude diagnostics without a listing row (orphaned marketplaces) are not covered"
    return (
        errors,
        warnings,
        f"no unallowlisted plugin load notes in {', '.join(probed)}{note}",
    )


# --- harness validation: version-dependent loader validators against this host's state ---
CODEX_DOCTOR_TIMEOUT_S = 100
AGY_PLUGIN_LIST_TIMEOUT_S = 60
# Per `claude plugin validate`. Measured under the sync's staggered load (two guest doctors at once, pc load
# 19-46): claude-plugins-official took up to 29.7 s, every other marketplace under 3 s. A timeout still fails.
HARNESS_VALIDATE_TIMEOUT_S = 90
# Per `agy plugin validate`: under 1 s each in the same measurement (13 declared plugins).
AGY_PLUGIN_VALIDATE_TIMEOUT_S = 30
# The repo-scope skill validator runs in hk pre-push, where a timeout is a SKIP: keep it short.
SKILL_VALIDATE_TIMEOUT_S = 20
# Codex doctor categories that are advisory by policy: network/desktop/title/updates/system/git
# warnings cover offline guests, terminal cosmetics and update nags. Everything else blocks.
CODEX_DOCTOR_ADVISORY_CATEGORIES = frozenset(
    {"network", "desktop", "title", "updates", "system", "git"}
)
# Non-ok Codex checks that are WARN, not failures, with the reason they cannot block.
# mcp.config reports optional env vars of the policy-approved node_repl server, which exist only
# inside a running Codex session, so a plain-shell `codex doctor` always sees them unset.
CODEX_DOCTOR_ADVISORY_CHECKS = {
    "mcp.config": "optional node_repl env vars are set only inside a Codex session",
}
# Third-party marketplace catalogs whose validator errors are upstream debt this repo cannot
# fix: (reason, pattern every demoted error message must match). Only matching errors are
# demoted, so a new manifest error from the same catalog still fails. An entry that demotes
# nothing is reported stale once the validator comes back clean.
MARKETPLACE_VALIDATION_UPSTREAM_DEBT: Mapping[str, tuple[str, str]] = {
    "claude-community": (
        "anthropics/claude-plugins-community lists plugins named claude-*, "
        "which the validator reserves",
        r"^plugins\[\d+\]\.name: Plugin name .*"
        r"(?:is reserved|reads as one of Anthropic's own)",
    ),
}
_CODEX_ROLLOUT_MISMATCH = re.compile("mismatch|missing|duplicate|malformed")
_CODEX_ROLLOUT_CLEAN_VALUES = frozenset({"0", "skipped (scan cap reached)"})
_CANARY_MARKER = "/tests/fixtures/doctor-canaries/"


def _canary_facts(repo_root: Path, name: str) -> tuple[bool, Any]:
    """(is_canary, recorded JSON) for a doctor-canary run.

    The canary runner executes the registered check with a fixture tree as cwd and
    DOTFILES_DOCTOR_CANARY=1. Live harness state is replaced by recorded JSON there so the
    verdict logic still receives a known-bad input; the marker keeps a real host run from
    ever reading it. A missing or malformed recording returns (True, None).
    """
    if os.environ.get("DOTFILES_DOCTOR_CANARY") != "1":
        return False, None
    if _CANARY_MARKER not in str(repo_root.resolve()) + "/":
        return False, None
    try:
        return True, json.loads((repo_root / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):  # fmt: skip
        return True, None


def _harness_show(value: Any, limit: int = 200) -> str:
    """Harness-supplied text made safe to print: credentials redacted, then truncated."""
    return _redact_url_credentials(" ".join(str(value).split()))[:limit]


def _harness_json(
    argv: Sequence[str], runner: Callable[..., Any], timeout: float
) -> tuple[Any, str, str]:
    """Run one read-only harness command and parse its JSON.

    Returns (payload, failure, kind) with kind "timeout" or "error" when payload is None.
    Raw output is never returned: it can carry credentials or private paths.
    """
    started = time.monotonic()
    try:
        proc = runner(
            list(argv),
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        elapsed = time.monotonic() - started
        return (
            None,
            f"timed out after {elapsed:.1f}s (limit {timeout:g}s; host load?) (unverified)",
            "timeout",
        )
    except (OSError, subprocess.SubprocessError) as exc:  # fmt: skip
        return None, f"could not run ({type(exc).__name__})", "error"
    if not (proc.stdout or "").strip():
        return None, f"printed no JSON (rc={proc.returncode})", "error"
    try:
        return json.loads(proc.stdout), "", ""
    except ValueError:
        return None, f"printed invalid JSON (rc={proc.returncode})", "error"


def _codex_doctor_tolerated(check: Mapping[str, Any]) -> str:
    """Reason a non-ok Codex check is advisory, or "" when it blocks."""
    name = str(check.get("id") or "")
    category = str(check.get("category") or "")
    if name in CODEX_DOCTOR_ADVISORY_CHECKS:
        return CODEX_DOCTOR_ADVISORY_CHECKS[name]
    if category in CODEX_DOCTOR_ADVISORY_CATEGORIES:
        return f"advisory category {category}"
    details = check.get("details")
    if (
        name == "state.rollout_db_parity"
        and isinstance(details, dict)
        and details.get("rollout DB scan cap reached") == "true"
    ):
        dirty = [
            str(key)
            for key, value in details.items()
            if _CODEX_ROLLOUT_MISMATCH.search(str(key))
            and str(value) not in _CODEX_ROLLOUT_CLEAN_VALUES
        ]
        if not dirty:
            return "scan capped with no mismatch counters"
    return ""


def codex_doctor_verdict(payload: Any) -> tuple[list[str], list[str], str]:
    """(errors, warnings, ok message) for `codex doctor --json` under the category policy."""
    if not isinstance(payload, dict):
        return ["codex-doctor: expected a JSON object"], [], ""
    if payload.get("schemaVersion") != 1:
        return (
            [
                "codex-doctor: unsupported schemaVersion "
                f"{_harness_show(payload.get('schemaVersion'), 40)!r} (expected 1)"
            ],
            [],
            "",
        )
    overall = payload.get("overallStatus")
    if overall not in {"ok", "warning", "error"}:
        return (
            [
                f"codex-doctor: unrecognised overallStatus {_harness_show(overall, 40)!r}"
            ],
            [],
            "",
        )
    checks = payload.get("checks")
    if not isinstance(checks, dict) or not checks:
        return ["codex-doctor: checks is not a non-empty object"], [], ""
    errors: list[str] = []
    warnings: list[str] = []
    saw_error = False
    for key, check in checks.items():
        if not isinstance(check, dict):
            errors.append(f"codex-doctor: {key}: check is not an object")
            continue
        missing = [
            field
            for field in ("id", "category", "status", "summary")
            if not isinstance(check.get(field), str) or not check.get(field)
        ]
        if missing:
            errors.append(f"codex-doctor: {key}: check missing {', '.join(missing)}")
            continue
        if check["id"] != key:
            errors.append(
                f"codex-doctor: {key}: check id "
                f"{_harness_show(check['id'], 80)!r} does not match its key"
            )
        status = check["status"]
        if status == "ok":
            continue
        if status not in {"warning", "error"}:
            errors.append(
                f"codex-doctor: {key}: unrecognised status "
                f"{_harness_show(status, 40)!r}"
            )
            continue
        line = f"codex-doctor: {key}: {status} - {_harness_show(check['summary'])}"
        if status == "error":
            saw_error = True
        reason = _codex_doctor_tolerated(check)
        if reason:
            warnings.append(f"WARN  {line} ({reason})")
        else:
            errors.append(line)
    if overall == "error" and not saw_error:
        # A recognized overall error that no check explains is still a failure:
        # never report a self-contradicting doctor payload as clean. A tolerated
        # error check explains it (WARN), so it is not re-failed here.
        errors.append("codex-doctor: overallStatus is error but no check reports one")
    # Resolve from the checker even when the canary runs in a fixture-only tree.
    common = (
        Path(__file__).resolve().parents[2]
        / "unix/home/.config/mise/assets/codex/config-common.toml"
    )
    try:
        managed = tomllib.loads(common.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [*errors, "codex-doctor: cannot load config-common.toml"], warnings, ""
    helper = checks.get("sandbox.helpers")
    details = helper.get("details") if isinstance(helper, dict) else None
    for key, field, labels in (
        ("approval_policy", "approval policy", {"never": "Never"}),
        ("sandbox_mode", "filesystem sandbox", {"danger-full-access": "unrestricted"}),
    ):
        declared = managed.get(key)
        expected = labels.get(declared) if isinstance(declared, str) else None
        if expected is None:
            errors.append(
                f"codex-doctor: missing or unsupported {key} in config-common.toml"
            )
        elif not isinstance(details, dict) or details.get(field) != expected:
            errors.append(
                f"codex-doctor: sandbox.helpers {field} missing or differs from managed {key}"
            )
    if errors:
        return errors, warnings, ""
    tolerated = f"; {len(warnings)} tolerated" if warnings else ""
    return [], warnings, f"{len(checks)} checks, no blocking findings{tolerated}"


def check_codex_doctor(
    repo_root: Path,
    *,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> tuple[list[str], list[str], str]:
    """Live: `codex doctor --json` has no blocking non-ok check under the category policy."""
    canary, facts = _canary_facts(repo_root, "codex-doctor.json")
    if canary:
        if facts is None:
            return (
                ["codex-doctor: canary codex-doctor.json is missing or invalid"],
                [],
                "",
            )
        return codex_doctor_verdict(facts)
    if _live_host_skipped():
        return [], [], _skip_reason("live codex doctor not probed")
    binary = (which or shutil.which)("codex")
    if not binary:
        return [], [], "SKIP: codex not on PATH"
    payload, failure, kind = _harness_json(
        [binary, "doctor", "--json"], runner, CODEX_DOCTOR_TIMEOUT_S
    )
    if kind == "timeout":
        # A stalled network probe is unverified, never a blocking finding (G13-style WARN).
        return [], [], f"SKIP: codex doctor {failure}"
    if kind:
        return [f"codex-doctor: codex doctor {failure}"], [], ""
    return codex_doctor_verdict(payload)


def agy_plugin_findings(plugin: str, payload: Any) -> tuple[list[str], list[str], str]:
    """(errors, warnings, ok message) from `agy plugin validate --json`.

    Errors fail (the loader skips those files); warnings are one WARN line per plugin.
    """
    label = f"agy-plugin-validate: {plugin}"
    if not isinstance(payload, dict):
        return [f"{label}: expected a JSON object"], [], ""
    name = payload.get("name")
    if not isinstance(name, str) or not name:
        return [f"{label}: validation output has no plugin name"], [], ""
    findings = payload.get("findings")
    if not isinstance(findings, list):
        return [f"{label}: findings is not a list"], [], ""
    errors: list[str] = []
    warnings: list[str] = []
    for finding in findings:
        if not isinstance(finding, dict) or not finding.get("message"):
            return [f"{label}: finding has no message"], [], ""
        severity = finding.get("severity")
        file = _harness_show(finding.get("file") or "-", 80)
        text = f"{file}: {_harness_show(finding['message'])}"
        if severity == "error":
            errors.append(f"{label}: {text}")
        elif severity == "warning":
            warnings.append(text)
        elif severity != "note":
            errors.append(
                f"{label}: unrecognised severity "
                f"{_harness_show(severity, 40)!r}: {text}"
            )
    lines = (
        [f"WARN  {label}: {len(warnings)} warnings, first: {warnings[0]}"]
        if warnings
        else []
    )
    ok = f"{name}: clean" if not findings else f"{name}: {len(findings)} findings"
    return errors, lines, ok


def _harness_rows(rows: Any, key: str, base: Path) -> tuple[dict[str, Path], str]:
    """(name -> path, shape failure) from a harness listing; a relative path joins base."""
    if not isinstance(rows, list):
        return {}, "unrecognised listing shape"
    paths: dict[str, Path] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            return {}, "unrecognised listing entry"
        raw = row.get(key)
        if isinstance(raw, str) and raw:
            path = Path(raw)
            paths[row["name"]] = path if path.is_absolute() else base / path
    return paths, ""


def _disabled_names(rows: Any) -> set[str]:
    """Names a harness listing reports as explicitly disabled."""
    if not isinstance(rows, list):
        return set()
    return {
        row["name"]
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("name"), str)
        and row.get("enabled") is False
    }


def check_agy_plugin_validate(
    repo_root: Path,
    *,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> tuple[list[str], list[str], str]:
    """Live: every declared agy plugin validates with no error finding.

    Warnings are WARN lines (upstream plugin content), errors fail (a loader will skip files).
    """
    try:
        manifest = json.loads(
            (
                repo_root / "unix/home/.config/mise/assets/reviewer-plugins.json"
            ).read_text(encoding="utf-8")
        )
    except (OSError, ValueError) as exc:  # fmt: skip
        return (
            [
                "agy-plugin-validate: cannot read reviewer-plugins.json "
                f"({type(exc).__name__})"
            ],
            [],
            "",
        )
    if not isinstance(manifest, dict):
        return ["agy-plugin-validate: reviewer-plugins.json is not an object"], [], ""
    agy = manifest.get("agy")
    if agy is not None and not isinstance(agy, dict):
        return (
            ["agy-plugin-validate: reviewer-plugins.json agy is not an object"],
            [],
            "",
        )
    plugins = agy.get("plugins") if isinstance(agy, dict) else None
    if plugins is not None and not isinstance(plugins, dict):
        return (
            ["agy-plugin-validate: reviewer-plugins.json agy.plugins is not an object"],
            [],
            "",
        )
    declared = sorted(plugins or {})
    if not declared:
        return ["agy-plugin-validate: no agy plugins declared"], [], ""
    canary, facts = _canary_facts(repo_root, "agy.json")
    recorded: dict[str, Any] | None = None
    if canary:
        if not isinstance(facts, dict):
            return (
                ["agy-plugin-validate: canary agy.json is missing or invalid"],
                [],
                "",
            )
        rows = facts.get("list")
        recorded = facts.get("validate")
        if not isinstance(recorded, dict) or rows is None:
            return (
                ["agy-plugin-validate: canary agy.json needs list and validate"],
                [],
                "",
            )
        paths, shape = _harness_rows(rows, "path", repo_root)
        if shape:
            return [f"agy-plugin-validate: canary {shape}"], [], ""
        disabled = _disabled_names(rows)
        binary = ""
    else:
        if _live_host_skipped():
            return [], [], _skip_reason("live agy plugins not validated")
        binary = (which or shutil.which)("agy")
        if not binary:
            return [], [], "SKIP: agy not on PATH"
        payload, failure, kind = _harness_json(
            [binary, "plugin", "list", "--json"], runner, AGY_PLUGIN_LIST_TIMEOUT_S
        )
        if kind == "timeout":
            return [], [], f"SKIP: agy plugin list {failure}"
        if kind:
            return [f"agy-plugin-validate: agy plugin list {failure}"], [], ""
        paths, shape = _harness_rows(payload, "path", repo_root)
        if shape:
            return [f"agy-plugin-validate: {shape}"], [], ""
        disabled = _disabled_names(payload)
    errors: list[str] = []
    warnings: list[str] = []
    validated = 0
    for name in declared:
        path = paths.get(name)
        if path is None:
            errors.append(
                f"agy-plugin-validate: declared plugin {name} is not installed"
            )
            continue
        if name in disabled:
            errors.append(f"agy-plugin-validate: declared plugin {name} is disabled")
            continue
        if not path.is_dir():
            errors.append(
                f"agy-plugin-validate: declared plugin {name} has no directory at its listed path"
            )
            continue
        if recorded is not None:
            if name not in recorded:
                errors.append(
                    f"agy-plugin-validate: canary has no recorded validation for {name}"
                )
                continue
            out, failure, kind = recorded[name], "", ""
        else:
            out, failure, kind = _harness_json(
                [binary, "plugin", "validate", str(path), "--strict", "--json"],
                runner,
                AGY_PLUGIN_VALIDATE_TIMEOUT_S,
            )
        if kind:
            errors.append(f"agy-plugin-validate: {name}: validate {failure}")
            continue
        errs, warns, _ = agy_plugin_findings(name, out)
        errors.extend(errs)
        warnings.extend(warns)
        validated += 1
    if errors:
        return errors, warnings, ""
    return (
        [],
        warnings,
        f"{validated} declared agy plugins validated ({len(warnings)} warnings)",
    )


def claude_validate_sections(
    payload: Any,
) -> tuple[list[str], list[str], list[str], str]:
    """(errors, warnings, advice, shape failure) from `claude plugin validate --json`."""
    if not isinstance(payload, dict) or not isinstance(payload.get("success"), bool):
        return [], [], [], "unrecognised claude plugin validate payload"
    errors: list[str] = []
    warnings: list[str] = []
    advice: list[str] = []
    manifest = payload.get("manifest")
    if manifest is not None:
        if not isinstance(manifest, dict):
            return [], [], [], "manifest is not an object"
        for kind, sink in (("errors", errors), ("warnings", warnings)):
            entries = manifest.get(kind)
            if entries is None:
                continue
            if not isinstance(entries, list):
                return [], [], [], f"manifest.{kind} is not a list"
            for entry in entries:
                if not isinstance(entry, dict) or not entry.get("message"):
                    return [], [], [], f"manifest.{kind} entry has no message"
                path = _harness_show(entry.get("path") or "-", 80)
                sink.append(f"{path}: {_harness_show(entry['message'])}")
    for entry in payload.get("advice") or []:
        if isinstance(entry, dict) and entry.get("message"):
            advice.append(_harness_show(entry["message"]))
        else:
            return [], [], [], "advice entry has no message"
    directory = payload.get("directory")
    findings = directory.get("findings") if isinstance(directory, dict) else None
    if findings is not None:
        if not isinstance(findings, list):
            return [], [], [], "directory.findings is not a list"
        for finding in findings:
            if not isinstance(finding, dict) or not finding.get("message"):
                return [], [], [], "directory finding has no message"
            title = _harness_show(
                finding.get("title") or finding.get("code") or "finding", 60
            )
            text = f"{title}: {_harness_show(finding['message'])}"
            blocking = (
                finding.get("blocking") is True or finding.get("severity") == "error"
            )
            (errors if blocking else warnings).append(text)
    if payload["success"] is False and not (errors or warnings or advice):
        # A failed validator that named nothing must never read as clean; when it did
        # name warnings/advice, those stay advisory rather than becoming hard errors.
        errors.append("validator reported failure with no parsed finding")
    return errors, warnings, advice, ""


def _marketplace_verdict(
    name: str,
    payload: Any,
    *,
    upstream_debt: Mapping[str, tuple[str, str]] = MARKETPLACE_VALIDATION_UPSTREAM_DEBT,
) -> tuple[list[str], list[str], str]:
    """(errors, warnings, ok message) for one marketplace, with recorded upstream debt.

    Errors fail unless they match the recorded upstream-debt pattern; warnings and advice are
    summarized into one WARN line so a chatty third-party catalog cannot flood doctor output.
    """
    label = f"claude-marketplace-validate: {name}"
    errors, warnings, advice, shape = claude_validate_sections(payload)
    if shape:
        return [f"{label}: {shape}"], [], ""
    notes: list[str] = []
    debt = upstream_debt.get(name)
    if debt:
        reason, pattern = debt
        matcher = re.compile(pattern)
        demoted = [error for error in errors if matcher.search(error)]
        errors = [error for error in errors if not matcher.search(error)]
        if demoted:
            notes.append(f"upstream debt ({reason}): {len(demoted)} errors")
        elif not errors:
            notes.append(
                f"stale upstream-debt entry ({reason}): the validator is clean now"
            )
    if warnings:
        notes.append(f"{len(warnings)} warnings, first: {warnings[0]}")
    if advice:
        notes.append(f"{len(advice)} advice, first: {advice[0]}")
    capped = [f"{label}: {error}" for error in errors[:3]]
    if len(errors) > 3:
        capped.append(f"{label}: +{len(errors) - 3} more errors")
    remark = "; ".join(notes)
    return capped, [f"WARN  {label}: {remark}"] if remark else [], remark or "clean"


def check_claude_marketplace_validate(
    repo_root: Path,
    *,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> tuple[list[str], list[str], str]:
    """Live: every declared Claude marketplace's cached manifest validates.

    Paths come from `claude plugin marketplace list --json` (installLocation), so a
    directory-sourced marketplace is validated where it really lives.
    """
    try:
        manifest = json.loads(
            (
                repo_root / "unix/home/.config/mise/assets/reviewer-plugins.json"
            ).read_text(encoding="utf-8")
        )
    except (OSError, ValueError) as exc:  # fmt: skip
        return (
            [
                "claude-marketplace-validate: cannot read reviewer-plugins.json "
                f"({type(exc).__name__})"
            ],
            [],
            "",
        )
    if not isinstance(manifest, dict):
        return (
            ["claude-marketplace-validate: reviewer-plugins.json is not an object"],
            [],
            "",
        )
    claude = manifest.get("claude")
    if claude is not None and not isinstance(claude, dict):
        return (
            [
                "claude-marketplace-validate: reviewer-plugins.json claude is not an object"
            ],
            [],
            "",
        )
    marketplaces = claude.get("marketplaces") if isinstance(claude, dict) else None
    if marketplaces is not None and not isinstance(marketplaces, dict):
        return (
            [
                "claude-marketplace-validate: reviewer-plugins.json "
                "claude.marketplaces is not an object"
            ],
            [],
            "",
        )
    declared = sorted(marketplaces or {})
    if not declared:
        return ["claude-marketplace-validate: no Claude marketplaces declared"], [], ""
    canary, facts = _canary_facts(repo_root, "claude.json")
    recorded: dict[str, Any] | None = None
    if canary:
        if not isinstance(facts, dict):
            return (
                [
                    "claude-marketplace-validate: canary claude.json is missing or invalid"
                ],
                [],
                "",
            )
        rows = facts.get("marketplaces")
        recorded = facts.get("validate")
        if not isinstance(recorded, dict) or rows is None:
            return (
                [
                    "claude-marketplace-validate: canary claude.json needs marketplaces and validate"
                ],
                [],
                "",
            )
        locations, shape = _harness_rows(rows, "installLocation", repo_root)
        if shape:
            return [f"claude-marketplace-validate: canary {shape}"], [], ""
        binary = ""
    else:
        if _live_host_skipped():
            return [], [], _skip_reason("live Claude marketplaces not validated")
        binary = (which or shutil.which)("claude")
        if not binary:
            return [], [], "SKIP: claude not on PATH"
        payload, failure, kind = _harness_json(
            [binary, "plugin", "marketplace", "list", "--json"],
            runner,
            AGY_PLUGIN_LIST_TIMEOUT_S,
        )
        if kind == "timeout":
            return [], [], f"SKIP: claude plugin marketplace list {failure}"
        if kind:
            return (
                [
                    f"claude-marketplace-validate: claude plugin marketplace list {failure}"
                ],
                [],
                "",
            )
        locations, shape = _harness_rows(payload, "installLocation", repo_root)
        if shape:
            return [f"claude-marketplace-validate: {shape}"], [], ""
    errors: list[str] = []
    warnings: list[str] = []
    validated = 0
    for name in declared:
        path = locations.get(name)
        if path is None:
            errors.append(
                f"claude-marketplace-validate: declared marketplace {name} is not configured"
            )
            continue
        if not path.is_dir():
            errors.append(
                f"claude-marketplace-validate: {name}: install location is not a directory"
            )
            continue
        if recorded is not None:
            if name not in recorded:
                errors.append(
                    "claude-marketplace-validate: canary has no recorded "
                    f"validation for {name}"
                )
                continue
            out, failure, kind = recorded[name], "", ""
        else:
            out, failure, kind = _harness_json(
                [binary, "plugin", "validate", str(path), "--strict", "--json"],
                runner,
                HARNESS_VALIDATE_TIMEOUT_S,
            )
        if kind:
            errors.append(f"claude-marketplace-validate: {name}: validate {failure}")
            continue
        errs, warns, _ = _marketplace_verdict(name, out)
        errors.extend(errs)
        warnings.extend(warns)
        validated += 1
    if errors:
        return errors, warnings, ""
    return (
        [],
        warnings,
        f"{validated} declared Claude marketplaces validated ({len(warnings)} warnings)",
    )


def check_skill_validate_claude(
    repo_root: Path,
    *,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> tuple[list[str], list[str], str]:
    """Repo scope: the canonical skills directory passes the strict Claude validator.

    Only validator errors fail. Warnings, advice and a timeout come from the host Claude
    version or host load, so they print as WARN/SKIP: a pre-push must depend on the branch,
    not on which Claude CLI the host installed.
    """
    skills = repo_root / "unix/home/.agents/skills"
    if not skills.is_dir():
        return ["skill-validate-claude: missing unix/home/.agents/skills"], [], ""
    binary = (which or shutil.which)("claude")
    if not binary:
        return [], [], "SKIP: claude not on PATH; canonical skills not validated"
    payload, failure, kind = _harness_json(
        [binary, "plugin", "validate", str(skills), "--strict", "--json"],
        runner,
        SKILL_VALIDATE_TIMEOUT_S,
    )
    if kind == "timeout":
        return [], [], f"SKIP: claude plugin validate {failure}"
    if kind:
        return [f"skill-validate-claude: claude plugin validate {failure}"], [], ""
    errors, warnings, advice, shape = claude_validate_sections(payload)
    if shape:
        return [f"skill-validate-claude: {shape}"], [], ""
    notes = [f"WARN  skill-validate-claude: {item}" for item in (*warnings, *advice)]
    if errors:
        return [f"skill-validate-claude: {error}" for error in errors], notes, ""
    summary = "canonical skills pass the strict Claude validator"
    if notes:
        summary += f" ({len(notes)} advisory)"
    return [], notes, summary


# A pin in the main checkout has no legitimate long life: every plan lives in a `worktree:new`
# worktree, and the pinned plan is injected into every prompt run from the main checkout. Same-day
# PR cycles are normal here, so 2 days of silence means the task ended or was abandoned; it is
# tighter than the 3-day `worktree-stale` window because a stale pin costs context on every prompt.
MAIN_PLAN_PIN_STALE_DAYS = 2
_PLAN_DATE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}-")
_PLAN_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _on_first_parent_chain(repo: Path, branch: str, ref: str) -> bool:
    """True when the branch tip is on ``ref``'s first-parent chain (never diverged).

    Fails closed: any git error or empty answer returns True, so no "landed" warning is raised.
    """
    try:
        tip = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", branch],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        chain = subprocess.run(
            ["git", "-C", str(repo), "rev-list", "--first-parent", ref],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return True
    if (
        tip.returncode
        or chain.returncode
        or not tip.stdout.strip()
        or not chain.stdout.strip()
    ):
        return True
    return tip.stdout.strip() in chain.stdout.split()


def _git_ok(repo: Path, *args: str) -> bool:
    try:
        return (
            subprocess.run(
                ["git", "-C", str(repo), *args],
                capture_output=True,
                check=False,
                timeout=15,
            ).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        return False


def _main_plan_pin(main_root: Path) -> str | None:
    try:
        data = tomllib.loads(
            (main_root / "mise.local.toml").read_text(encoding="utf-8")
        )
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):  # fmt: skip
        return None
    env = data.get("env")
    pin = env.get("PLAN_ID") if isinstance(env, dict) else None
    return pin.strip() if isinstance(pin, str) and pin.strip() else None


def check_stale_workaround(repo_root: Path) -> tuple[list[str], str]:
    """Warn-only: a watched upstream fix is in a release we pin, so its workaround can be removed."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "deps_watch", repo_root / "tasks" / "py" / "deps_watch.py"
    )
    if spec is None or spec.loader is None:
        return ["stale-workaround: cannot load tasks/py/deps_watch.py"], ""
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    try:
        warns = mod.stale_entries(repo_root)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return [f"stale-workaround: cannot read watched-issues.json: {exc}"], ""
    return [f"stale-workaround: {w}" for w in warns], "no watched workaround is stale"


def check_main_checkout_plan_pin(
    repo_root: Path, *, now: float | None = None
) -> tuple[list[str], str]:
    """Warn-only: the main checkout's git-ignored `mise.local.toml` must not pin a dead PLAN_ID.

    The planning-with-files UserPromptSubmit hook injects the pinned plan into every prompt, and
    agents work in `worktree:new` worktrees, never on main, so a pin left there keeps feeding a
    finished or abandoned plan to every session. Flags a pin whose plan dir is missing, untouched
    for MAIN_PLAN_PIN_STALE_DAYS days, or whose slug names a `wt/*` branch already merged.
    """
    if _live_host_skipped():
        return [], _skip_reason("main checkout plan pin not probed (live host check)")
    main_root = _main_checkout_root(repo_root)
    pin = _main_plan_pin(main_root)
    if pin is None:
        return [], "the main checkout pins no PLAN_ID"
    reasons: list[str] = []
    plan_dir = main_root / ".planning" / pin
    if not _PLAN_SLUG.fullmatch(pin) or not plan_dir.is_dir():
        reasons.append(f".planning/{pin}/ does not exist")
    else:
        try:
            mtimes = [p.stat().st_mtime for p in plan_dir.rglob("*") if p.is_file()]
            newest = max(mtimes, default=plan_dir.stat().st_mtime)
        except OSError:
            newest = None  # plan files changed mid-scan: advisory only, never fail
        if newest is not None:
            age_days = ((time.time() if now is None else now) - newest) / 86400
            if age_days > MAIN_PLAN_PIN_STALE_DAYS:
                reasons.append(
                    f"its plan files are {int(age_days)} days old (limit {MAIN_PLAN_PIN_STALE_DAYS})"
                )
    slug = _PLAN_DATE_PREFIX.sub("", pin)
    branch = f"refs/heads/wt/{slug}"
    if _PLAN_SLUG.fullmatch(slug) and _git_ok(
        main_root, "rev-parse", "-q", "--verify", branch
    ):
        # Landed = merged with a merge commit (the repo's --merge flow): the tip is an ancestor of main
        # but off its first-parent chain. A fresh commit-less branch sits on that chain, so it never
        # matches; squash or fast-forward merges are missed (a false negative, never a false alarm).
        for ref in ("refs/remotes/origin/main", "refs/heads/main"):
            if _git_ok(
                main_root, "merge-base", "--is-ancestor", branch, ref
            ) and not _on_first_parent_chain(main_root, branch, ref):
                reasons.append(f"worktree branch wt/{slug} already landed")
                break
    if not reasons:
        return [], f"main checkout pins active plan {pin}"
    return [
        f"main-checkout-plan-pin: {main_root.name}/mise.local.toml pins PLAN_ID={pin}: "
        + "; ".join(reasons)
        + ". The planning hook injects it into every prompt. Clear it: delete the PLAN_ID line from "
        "mise.local.toml in the main checkout (agents never pin a plan there; use "
        "`mise run worktree:new <slug>`)"
        + (
            f", then archive the plan: mv .planning/{pin} .planning/.archive/"
            if _PLAN_SLUG.fullmatch(pin) and plan_dir.is_dir()
            else ""
        )
    ], ""


# What `mise bootstrap plan` and the native status commands can observe, per service kind (mise 2026.11.16;
# the plan skips launchd agents/daemons and systemd user units, and nothing in bootstrap covers pitchfork).
# `probe` names the mise task that queries the kind's native `status` and the task file that defines it. The
# doctor check only verifies the file exists; tests/test_native_status_probes.py and test_pc_apply_system.py run each task against a fake
# `mise` and asserts it invokes the expected status argv, so no shell text is parsed here.
SERVICE_KIND_COVERAGE: dict[str, dict[str, Any]] = {
    "service": {"plan": True, "probe": None},
    "user-service": {"plan": True, "probe": None},
    "launchd-agent": {
        "plan": False,
        "status": "mise bootstrap macos launchd-agents status",
        "probe": {
            "task": "host:services",
            "path": "unix/home/.config/mise/tasks/host/services",
        },
    },
    "launchd-daemon": {
        "plan": False,
        "status": "mise bootstrap macos launchd-daemons status",
        "probe": None,
    },
    "systemd-unit": {
        "plan": False,
        "status": "mise bootstrap linux systemd-units status",
        "probe": {"task": "pc:apply-system", "path": "tasks/pc/apply-system"},
    },
    "pitchfork": {
        "plan": False,
        "status": "pitchfork list --json",
        "probe": None,  # host:prune lists daemons but swallows errors, so it is not a fail-closed probe
    },
}
SERVICE_COVERAGE_DOC = "docs/mise-services.md"


def _table(parent: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    """The sub-table `key` of `parent`, `{}` when absent; raises TypeError when present but not a table."""
    value = parent.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TypeError(f"{key} is {type(value).__name__}, not a table")
    return value


def _collect_mise_kinds(
    data: Mapping[str, Any], where: str, found: dict[str, list[str]]
) -> None:
    """Add the service kinds one parsed mise config declares; raises TypeError on a wrong TOML type."""
    boot = _table(data, "bootstrap")
    for name, entry in _table(boot, "services").items():
        user = isinstance(entry, dict) and (
            entry.get("scope") == "user" or "builtin" in entry or "command" in entry
        )
        kind = "user-service" if user else "service"
        found.setdefault(kind, []).append(f"{where}:{name}")
    nested = (
        ("linux", "systemd", "units", "systemd-unit"),
        ("macos", "launchd", "agents", "launchd-agent"),
        ("macos", "launchd", "daemons", "launchd-daemon"),
    )
    for first, second, third, kind in nested:
        table = _table(_table(_table(boot, first), second), third)
        if table:
            found.setdefault(kind, []).extend(f"{where}:{n}" for n in table)


def _declared_service_kinds(repo_root: Path) -> dict[str, list[str]]:
    """Service kinds declared in the managed mise configs and pitchfork config, with where."""
    mise_dir = repo_root / "unix/home/.config/mise"
    found: dict[str, list[str]] = {}
    try:
        paths = _mise_config_files().global_config_paths(mise_dir, environments=True)
    except (OSError, ValueError) as exc:
        found.setdefault("unreadable-config", []).append(f"conf.d: {exc}")
        paths = []
    for path in paths:
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):
            found.setdefault("unreadable-config", []).append(
                path.relative_to(mise_dir).as_posix()
            )
            continue
        where = path.relative_to(mise_dir).as_posix()
        try:
            _collect_mise_kinds(data, where, found)
        except (TypeError, ValueError):
            # A wrong TOML type (e.g. `services = 1`) is reported, never read as "no services".
            found.setdefault("unreadable-config", []).append(
                path.relative_to(mise_dir).as_posix()
            )
    pitchfork = repo_root / "unix/home/.config/pitchfork/config.toml"
    try:
        pf_data = tomllib.loads(pitchfork.read_text(encoding="utf-8"))
    except FileNotFoundError:
        pf_data = {}  # the optional pitchfork config may be absent
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):
        pf_data = {}
        found.setdefault("unreadable-config", []).append("pitchfork/config.toml")
    try:
        for name, daemon in _table(pf_data, "daemons").items():
            if isinstance(daemon, dict) and (
                daemon.get("boot_start") or daemon.get("cron")
            ):
                found.setdefault("pitchfork", []).append(
                    f"pitchfork/config.toml:{name}"
                )
    except (TypeError, ValueError):
        found.setdefault("unreadable-config", []).append("pitchfork/config.toml")
    return found


def check_native_status_coverage(
    repo_root: Path,
    coverage: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[list[str], str]:
    """Warn when a declared service kind is outside `mise bootstrap plan` and has no native status probe here."""
    table = SERVICE_KIND_COVERAGE if coverage is None else coverage
    declared = _declared_service_kinds(repo_root)
    try:
        doc = (repo_root / SERVICE_COVERAGE_DOC).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        doc = ""
    warnings: list[str] = []
    for bad in declared.pop("unreadable-config", []):
        warnings.append(
            f"native-status-coverage: cannot read, parse or validate {bad}, so its services are unchecked"
        )
    if not doc:
        warnings.append(f"native-status-coverage: cannot read {SERVICE_COVERAGE_DOC}")
    for kind, names in sorted(declared.items()):
        sample = ", ".join(names[:3]) + (", ..." if len(names) > 3 else "")
        info = table.get(kind)
        if info is None:
            warnings.append(
                f"native-status-coverage: service kind `{kind}` ({sample}) is not in SERVICE_KIND_COVERAGE; "
                "check what `mise bootstrap plan` and its status command observe for it, then add it"
            )
            continue
        if not re.search(rf"^\| `{re.escape(kind)}`", doc, re.MULTILINE):
            warnings.append(
                f"native-status-coverage: `{kind}` ({sample}) has no row in the coverage table of {SERVICE_COVERAGE_DOC}"
            )
        if info.get("plan"):
            continue
        probe = info.get("probe")
        status = info.get("status") or "its native status command"
        covered = bool(probe) and (repo_root / probe["path"]).is_file()
        if not covered:
            warnings.append(
                f"native-status-coverage: `{kind}` ({sample}) is invisible to `mise bootstrap plan` and nothing in "
                f"this repo queries `{status}` through a mise task; add a probe (fail closed when unreadable) "
                f"and record it in SERVICE_KIND_COVERAGE and {SERVICE_COVERAGE_DOC}"
            )
    if warnings:
        return warnings, ""
    return (
        [],
        f"{len(declared)} declared service kind(s) are in the plan or have a native status probe",
    )


def check_landed_plan_open_phases(
    repo_root: Path, *, runner: Callable[[list[str]], str] | None = None
) -> tuple[list[str], str]:
    """Warn-only: a main-checkout plan whose PR merged still has open phases.

    Runs `tasks/py/plan_audit.py --warn` (one `gh pr list` for the whole repo). It skips, and so
    stays quiet, in CI / repo scope, and when `gh` is missing or offline.
    """
    if _live_host_skipped():
        return [], _skip_reason("landed plans not probed (needs gh)")
    main_root = _main_checkout_root(repo_root)
    script = Path(__file__).resolve().with_name("plan_audit.py")
    cmd = [
        sys.executable,
        "-I",
        "-B",
        str(script),
        "--warn",
        "--main-root",
        str(main_root),
    ]
    try:
        if runner is not None:
            out = runner(cmd)
        else:
            out = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                stdin=subprocess.DEVNULL,
                timeout=45,
            ).stdout
    except (OSError, subprocess.SubprocessError):  # fmt: skip
        return [], "landed plans not probed (audit unavailable)"
    warnings = [
        line[len("WARN  ") :]
        for line in out.splitlines()
        if line.startswith("WARN  landed-plan-open-phases:")
    ]
    if warnings:
        return warnings, ""
    first = out.splitlines()[0] if out.strip() else "no audit output"
    return [], first


_CA_PROBE = (
    "import os, ssl\n"
    "c = ssl.create_default_context()\n"
    "v = ssl.get_default_verify_paths()\n"
    "d = v.capath and os.path.isdir(v.capath) and bool(os.listdir(v.capath))\n"
    "print(c.cert_store_stats()['x509_ca'], int(bool(d)))\n"
)
_PYTHON_NAME_RE = re.compile(r"python3(\.\d+)?")


HOST_DNS_NAME = "github.com"
HOST_DNS_TIMEOUT = 3.0
HOST_DNS_FALLBACK = "1.1.1.1"
MAGICDNS_IP = "100.100.100.100"


def _dns_system_lookup(name: str, timeout: float) -> bool:
    """Resolve through the system resolver; getaddrinfo has no timeout, so bound it with a daemon thread."""
    import socket
    import threading

    ok: list[bool] = []

    def work() -> None:
        try:
            socket.getaddrinfo(name, None, proto=socket.IPPROTO_TCP)
            ok.append(True)
        except OSError:
            pass

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout)
    return bool(ok)


def _dns_direct_lookup(server: str, name: str, timeout: float) -> bool:
    """One UDP A query straight to `server` (bypasses the system resolver).

    Destination note: this sends one query for the public name `name` (github.com) to the public
    resolver `server` (1.1.1.1), only after the system resolver already failed. It is the comparison
    that tells a MagicDNS stall from an uplink outage; the check is warn-only and skipped in CI.
    True only for a response (QR set) with a matching ID, RCODE 0 and at least one answer.
    """
    import secrets
    import socket
    import struct

    txid = secrets.randbits(16)
    qname = (
        b"".join(bytes([len(p)]) + p.encode("ascii") for p in name.split(".")) + b"\0"
    )
    query = (
        struct.pack(">HHHHHH", txid, 0x0100, 1, 0, 0, 0)
        + qname
        + struct.pack(">HH", 1, 1)
    )
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.connect(
                (server, 53)
            )  # the kernel then drops replies from any other source
            sock.send(query)
            data = sock.recv(512)
    except OSError:
        return False
    if len(data) < 12:
        return False
    ident, flags, _qd, ancount, _ns, _ar = struct.unpack(">HHHHHH", data[:12])
    question = query[12:]
    return (
        data[12 : 12 + len(question)].lower() == question.lower()
        and ident == txid
        and bool(flags & 0x8000)
        and (flags & 0x000F) == 0
        and ancount >= 1
    )


def _dns_system_servers() -> list[str]:
    """Resolver IPs the OS is configured with (scutil on macOS, /etc/resolv.conf elsewhere), bounded."""
    text = ""
    if sys.platform == "darwin":
        try:
            text = subprocess.run(
                ["scutil", "--dns"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
                stdin=subprocess.DEVNULL,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            text = ""
    else:
        try:
            text = Path("/etc/resolv.conf").read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            text = ""
    found = re.findall(r"nameserver(?:\[\d+\])?\s*:?\s*([0-9a-fA-F.:]+)", text)
    return list(dict.fromkeys(found))


HOST_LOAD_FACTOR = 2.0
HOST_LOAD_TOP = 15


def _repo_family(repo_root: Path) -> str:
    """The main checkout's directory name; worktrees are siblings named `<main>-<slug>`."""
    name = "dotfiles-v2"
    if repo_root.name == name or repo_root.name.startswith(name + "-"):
        return name
    return repo_root.name


def _load_top_worktrees(family: str) -> list[str]:
    """Checkout directories (`<family>` or `<family>-<slug>`) holding the busiest processes' cwd, summed %CPU."""
    try:
        listing = subprocess.run(
            ["ps", "-Ao", "pid=,pcpu="],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            stdin=subprocess.DEVNULL,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    rows: list[tuple[float, str]] = []
    for line in listing.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit():
            try:
                rows.append((float(parts[1]), parts[0]))
            except ValueError:
                continue
    totals: dict[str, float] = {}
    deadline = (
        time.monotonic() + 20.0
    )  # lsof is slowest exactly when this runs; stay inside the doctor timeout
    for cpu, pid in sorted(rows, reverse=True)[:HOST_LOAD_TOP]:
        if time.monotonic() > deadline:
            break
        try:
            cwd = subprocess.run(
                ["lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
                stdin=subprocess.DEVNULL,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        for field in cwd.splitlines():
            if field.startswith("n"):
                for part in Path(field[1:]).parts:
                    if part == family or part.startswith(family + "-"):
                        totals[part] = totals.get(part, 0.0) + cpu
                        break
    return [
        f"{name} {cpu:.0f}%"
        for name, cpu in sorted(totals.items(), key=lambda item: -item[1])[:5]
    ]


def check_host_load(
    repo_root: Path, *, load: float | None = None, cores: int | None = None
) -> tuple[list[str], str]:
    """Warn-only: the 1-minute load average is within HOST_LOAD_FACTOR x cores; else name the busiest worktrees."""
    if _live_host_skipped():
        return [], f"host-load skipped ({_skip_reason('live load probe')})"
    if load is None:
        try:
            load = os.getloadavg()[0]
        except OSError:
            return [], "host-load skipped (load average unavailable)"
    cores = cores or os.cpu_count() or 1
    if load <= HOST_LOAD_FACTOR * cores:
        return [], f"load average {load:.1f} on {cores} cores"
    top = _load_top_worktrees(_repo_family(repo_root))
    return [
        f"host-load: load average {load:.1f} on {cores} cores (limit {HOST_LOAD_FACTOR:g}x = "
        f"{HOST_LOAD_FACTOR * cores:.0f}); busiest worktrees: {', '.join(top) or 'none identified'}. "
        "Route heavy runs through `mise run gate:slot -- <cmd>` (py:test does this itself); "
        "`mise run gate:slot --status` shows who holds the lanes"
    ], ""


def check_host_dns(
    repo_root: Path,
    *,
    name: str = HOST_DNS_NAME,
    timeout: float = HOST_DNS_TIMEOUT,
) -> tuple[list[str], str]:
    """Warn-only: the system resolver answers within `timeout`; otherwise name the likely culprit."""
    del repo_root
    if _live_host_skipped():
        return [], f"host-dns skipped ({_skip_reason('live DNS probe')})"
    if _dns_system_lookup(name, timeout):
        return [], f"system resolver answered {name}"
    servers = _dns_system_servers()
    direct_ok = _dns_direct_lookup(HOST_DNS_FALLBACK, name, timeout)
    try:
        load = ", ".join(f"{x:.1f}" for x in os.getloadavg())
    except OSError:
        load = "unknown"
    if not direct_ok:
        verdict = (
            f"could not reach {HOST_DNS_FALLBACK} over UDP/53 either, so the cause is not "
            f"isolated (network down or UDP/53 blocked); resolvers {servers or 'unknown'}; "
            f"load average {load}"
        )
    elif MAGICDNS_IP in servers:
        verdict = (
            f"MagicDNS ({MAGICDNS_IP}) is configured; the public resolver {HOST_DNS_FALLBACK} "
            f"answered, so the local resolver path is the likely culprit (unconfirmed: scoped "
            f"resolvers are listed too; load average {load})"
        )
    else:
        verdict = (
            f"{HOST_DNS_FALLBACK} answered directly, so the local resolver path is at fault; "
            f"resolvers {servers or 'unknown'}; load average {load}"
        )
    return [
        f"host-dns: system resolver gave no answer for {name} within {timeout:g}s; {verdict}. "
        "Check `uptime`, then restart Tailscale if its extension is pegged"
    ], ""


def _path_pythons() -> list[Path]:
    """Distinct (by realpath) python3 / python3.N executables on PATH."""
    seen: dict[Path, Path] = {}
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        try:
            names = sorted(os.listdir(entry))
        except OSError:
            continue
        for name in names:
            exe = Path(entry) / name
            if not (_PYTHON_NAME_RE.fullmatch(name) and os.access(exe, os.X_OK)):
                continue
            real = exe.resolve(strict=False)
            # mise shims resolve to the mise binary, not a python: skip them (mise's own pythons are
            # python-build-standalone with a bundled CA path) so a shim never hides a real interpreter.
            if real.name.startswith("python"):
                seen.setdefault(real, exe)
    return list(seen.values())


def check_python_ca_bundle() -> tuple[list[str], str]:
    """Every python3 on PATH can verify TLS: python.org framework builds ship an empty openssl dir."""
    if _live_host_skipped():
        return [], _skip_reason("python3 CA bundle probes are live-host only")
    cert_file = os.environ.get("SSL_CERT_FILE", "")
    if cert_file and not (os.path.isfile(cert_file) and os.path.getsize(cert_file) > 0):
        return [f"python-ca-bundle: SSL_CERT_FILE={cert_file} is missing or empty"], ""
    exes = _path_pythons()
    # Probe without SSL_CERT_FILE: it only reaches mise-activated shells, so launchd jobs, GUI apps and
    # hooks started elsewhere still see the interpreter's own (possibly empty) store.
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("SSL_CERT_DIR", "SSL_CERT_FILE")
    }

    def probe(exe: Path) -> str | None:
        try:
            out = subprocess.run(
                [str(exe), "-I", "-B", "-c", _CA_PROBE],
                capture_output=True,
                text=True,
                timeout=10,
                env=env,
                check=False,
            ).stdout.split()
        except (OSError, subprocess.SubprocessError):  # fmt: skip
            return None
        if len(out) == 2 and out[0] == "0" and out[1] == "0":
            return str(exe)
        return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        bad = [b for b in pool.map(probe, exes) if b]
    if bad and cert_file:
        return [], (
            f"{len(bad)} python3 interpreter(s) rely on SSL_CERT_FILE={cert_file} "
            f"({', '.join(bad)}); programs launched outside a mise shell still lack a CA bundle"
        )
    if bad:
        return [
            f"python-ca-bundle: {exe} has zero CA certs and SSL_CERT_FILE is unset; "
            "TLS fails with CERTIFICATE_VERIFY_FAILED (set SSL_CERT_FILE=/etc/ssl/cert.pem "
            "or run the framework's 'Install Certificates.command')"
            for exe in bad
        ], ""
    return [], f"{len(exes)} distinct python3 interpreter(s) on PATH have a CA bundle"


_OUTDATED_NO_LATEST_RE = re.compile(
    r"Error getting latest version for (\S+): no latest version found", re.IGNORECASE
)
_OUTDATED_UNCHECKED_RE = re.compile(
    r"Could not check \d+ tools? for updates:\s*(.+)", re.IGNORECASE
)


def parse_outdated_stderr(stderr: str) -> tuple[list[str], list[str]]:
    """Split `mise outdated` warnings into (tools with no version source, tools that failed otherwise).

    "no latest version found" is structural (nothing to list versions from); any other
    "Could not check" tool failed for a transient reason (network, rate limit).
    """
    no_source = _OUTDATED_NO_LATEST_RE.findall(stderr)
    unchecked: list[str] = []
    for m in _OUTDATED_UNCHECKED_RE.finditer(stderr):
        unchecked.extend(t.strip() for t in m.group(1).split(",") if t.strip())
    return no_source, [t for t in unchecked if t not in no_source]


# Tracked outside `mise outdated`: Tailscale's release-candidate track has no version listing mise can
# read; deps:audit and Renovate follow it (docs/deps/renovate.md).
# Manual-bump http: tools with no latest-version source: tailscale (release-candidate
# track) and webclaw (a new upstream tag is not installable until this repo's
# webclaw-browser-release workflow publishes its +browser artifact).
OUTDATED_UNLISTED_HTTP_TOOLS = frozenset({"http:tailscale", "http:webclaw"})


def find_http_tools_without_version_source(config: Mapping[str, Any]) -> list[str]:
    """`http:` tools in one parsed mise config that cannot list versions (no version_list_url)."""
    tools = config.get("tools")
    if not isinstance(tools, Mapping):
        return []
    return sorted(
        name
        for name, spec in tools.items()
        if name.startswith("http:")
        and name not in OUTDATED_UNLISTED_HTTP_TOOLS
        and not (isinstance(spec, Mapping) and spec.get("version_list_url"))
    )


def check_mise_outdated_coverage(
    repo_root: Path, *, run: Any = None
) -> tuple[list[str], str]:
    """Every configured tool (project and global) must resolve a latest version for `mise outdated`.

    Committed part (fails): every `http:` tool in the repo's mise configs has a version_list_url.
    Live part (the host's resolved config, which lags a branch until synced): a tool with no
    latest version, a missing mise, a timeout or transient fetch failures warn; a non-zero exit
    or unparsable JSON fails.
    """
    errors = [
        f"mise-outdated-coverage: {rel}: {t} has no version_list_url, so `mise outdated` cannot "
        "check it (add version_list_url + version_json_path/version_regex)"
        for rel in (
            "mise.toml",
            *sorted(
                str(p.relative_to(repo_root))
                for p in (repo_root / "unix/home/.config/mise").glob("config*.toml")
            ),
        )
        if (repo_root / rel).is_file()
        for t in find_http_tools_without_version_source(
            tomllib.loads((repo_root / rel).read_text(encoding="utf-8"))
        )
    ]
    live_errors, msg = _check_mise_outdated_live(repo_root, run=run)
    return errors + live_errors, msg


def _check_mise_outdated_live(
    repo_root: Path, *, run: Any = None
) -> tuple[list[str], str]:
    run = run or subprocess.run
    env = {
        **{k: v for k, v in os.environ.items() if k != "MISE_QUIET"},
        "MISE_AUTO_INSTALL": "0",
        "MISE_NOT_FOUND_AUTO_INSTALL": "0",
        "MISE_LOG_LEVEL": "warn",
    }
    try:
        proc = run(
            ["mise", "outdated", "--bump", "--json"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=170,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return (
            [],
            f"WARNING mise-outdated-coverage: `mise outdated` did not run ({exc})",
        )
    if proc.returncode != 0:
        return [
            f"mise-outdated-coverage: `mise outdated` exited {proc.returncode}: "
            f"{(proc.stderr or '').strip()[-300:]}"
        ], ""
    try:
        json.loads(proc.stdout or "")
    except ValueError:
        return [
            "mise-outdated-coverage: `mise outdated --json` printed invalid JSON"
        ], ""
    no_source, transient = parse_outdated_stderr(proc.stderr or "")
    allowed = tuple(f"{t}@" for t in OUTDATED_UNLISTED_HTTP_TOOLS)
    no_source = [t for t in no_source if not t.startswith(allowed)]
    transient = [t for t in transient if not t.startswith(allowed)]
    if no_source or transient:
        return [], (
            "WARNING mise-outdated-coverage: `mise outdated` could not check "
            f"{', '.join(no_source + transient)} on this host (no latest version, or a transient "
            "fetch failure); sync the host config or add a version source"
        )
    return [], "every configured tool resolves a latest version for `mise outdated`"


def check_plugin_drift(repo_root: Path) -> tuple[list[str], str]:
    """Warn-only: report tracked plugins whose installed version trails the latest release.

    Never returns errors. GitHub lookups are cached for ~6h; offline or missing tools skip.
    """
    if _live_host_skipped():
        return [], _skip_reason("live plugin drift not checked")
    lib_dir = repo_root / "unix" / "home" / ".config" / "mise" / "lib"
    tracked_file = (
        repo_root
        / "unix"
        / "home"
        / ".config"
        / "mise"
        / "assets"
        / "plugins-tracked.json"
    )
    try:
        sys.path.insert(0, str(lib_dir))
        try:
            from plugins_update import drift
        finally:
            sys.path.remove(str(lib_dir))
        entries = json.loads(tracked_file.read_text(encoding="utf-8"))["plugins"]
    except (ImportError, OSError, ValueError, KeyError, TypeError) as exc:
        return [], f"WARN plugin-drift skipped: cannot load tracked list ({exc})"
    cache_file = drift.drift_cache_path(
        Path(os.environ["XDG_CACHE_HOME"]) if os.environ.get("XDG_CACHE_HOME") else None
    )
    stale: list[str] = []
    skipped: list[str] = []
    checked = 0

    def short_runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return drift.run_cmd(argv, timeout=15)

    for ent in entries:
        try:
            plugin, mkt, repo = ent["plugin"], ent["marketplace"], ent["repo"]
            latest = drift.cached_latest(
                repo,
                ent.get("tag_prefix", "v"),
                cache_file=cache_file,
                runner=short_runner,
            )
            installed: list[tuple[str, str]] = []
            if shutil.which("codex"):
                ver = drift.codex_installed_version(plugin, mkt, short_runner)
                if ver:
                    installed.append(("codex", ver))
            if shutil.which("claude"):
                inst = drift.claude_user_install(plugin, mkt, short_runner)
                if inst:
                    installed.append(("claude", inst[0]))
            checked += 1
            for harness, ver in installed:
                if drift.version_lt(ver, latest):
                    stale.append(f"{plugin}@{mkt} {harness} {ver} < {latest}")
        except (drift.LookupFailure, KeyError, TypeError) as exc:
            skipped.append(
                f"{ent.get('plugin', '?') if isinstance(ent, dict) else '?'}: {exc}"
            )
    parts: list[str] = []
    if stale:
        parts.append(
            "WARN plugin-drift: "
            + "; ".join(stale)
            + " (run `mise run plugins:update --apply`)"
        )
    if skipped:
        parts.append("plugin-drift skipped: " + "; ".join(skipped))
    if not parts:
        parts.append(f"{checked} tracked plugin(s) current")
    return [], " | ".join(parts)


def check_foreign_agent_hooks(repo_root: Path) -> tuple[list[str], str]:
    """Fail when denylisted foreign agent hooks (e.g. Orca) reappear in live harness configs."""
    asset = (
        repo_root
        / "unix"
        / "home"
        / ".config"
        / "mise"
        / "assets"
        / "foreign-agent-hooks.json"
    )
    lib_dir = repo_root / "unix" / "home" / ".config" / "mise" / "lib"
    try:
        sys.path.insert(0, str(lib_dir))
        try:
            from foreign_hooks import core
        finally:
            sys.path.remove(str(lib_dir))
        markers = core.load_markers(asset)
    except (ImportError, OSError, ValueError, KeyError, TypeError) as exc:
        return [f"foreign-agent-hooks: cannot load marker asset ({exc})"], ""
    if _live_host_skipped():
        return [], _skip_reason("live foreign agent hooks not scanned")
    hits, errors = core.scan(Path.home(), markers)
    out = [f"foreign-agent-hooks: {e}" for e in errors]
    out.extend(f"foreign-agent-hooks: foreign hook at {h}" for h in hits)
    if out:
        toml_only = bool(hits) and all(re.search(r"config\.toml:\d+$", h) for h in hits)
        if toml_only:
            out.append(
                "foreign-agent-hooks: edit ~/.codex/config.toml manually to delete "
                "the foreign hook lines (that file is never rewritten automatically)"
            )
        else:
            out.append(
                "foreign-agent-hooks: back up then remove with "
                "`mise run hooks:remove-foreign` (dry-run), then `--apply`"
            )
        return out, ""
    return [], f"no foreign agent hooks ({len(markers)} markers checked)"


_DEBIAN_EXACT_VERSION_RE = re.compile(
    r"^(?:[0-9]+:[0-9][0-9A-Za-z.+:~-]*|[0-9][0-9A-Za-z.+~-]*)$"
)


def check_apt_snapshot_age(
    repo_root: Path, now: float | None = None, max_days: int = 7
) -> tuple[list[str], str]:
    """Warn when APT::Snapshot is older than `max_days`: a snapshot pin freezes Ubuntu security fixes."""
    import datetime as dt

    rel = "unix/home/.config/mise/assets/container/apt-snapshot.conf"
    path = repo_root / rel
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return [f"apt-snapshot-age: cannot read {rel}: {exc}"], ""
    m = re.search(r'^APT::Snapshot\s+"(\d{8}T\d{6}Z)"\s*;', text, re.MULTILINE)
    if not m:
        return [
            f'apt-snapshot-age: {rel} has no APT::Snapshot "<YYYYMMDDTHHMMSSZ>"; line'
        ], ""
    try:
        stamp = dt.datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(
            tzinfo=dt.UTC
        )
    except ValueError:
        return [
            f"apt-snapshot-age: APT::Snapshot {m.group(1)} is not a valid UTC stamp"
        ], ""
    current = dt.datetime.fromtimestamp(now if now is not None else time.time(), dt.UTC)
    if stamp > current:
        return [f"apt-snapshot-age: APT::Snapshot {m.group(1)} is in the future"], ""
    elapsed = current - stamp
    age = elapsed.days
    if elapsed > dt.timedelta(days=max_days):
        return [
            f"apt-snapshot-age: APT::Snapshot {m.group(1)} is {age} days old (> {max_days}); "
            "Ubuntu security fixes are frozen until `mise run deps:apt-pin` moves it"
        ], ""
    return [], f"APT::Snapshot {m.group(1)} is {age} days old (<= {max_days})"


# G19 snapshot-outage resilience: the 10-retries apt.conf lines both container phases
# write, and the matching -o flags every Dockerfile `apt-get update` must pass.
APT_RETRY_CONF_LINES = (
    'Acquire::Retries "8";',
    'Acquire::Retries::Delay "true";',
    'Acquire::Retries::Delay::Maximum "60";',
    'APT::Update::Error-Mode "any";',
)
APT_UPDATE_FLAGS = (
    "-o Acquire::Retries=8",
    "-o Acquire::Retries::Delay::Maximum=60",
    "-o APT::Update::Error-Mode=any",
)
APT_SNAPSHOT_PREFLIGHT_RUNS = (
    "else bash /tmp/phase1-cpp/assets/container/apt-snapshot-preflight.sh "
    "/tmp/phase1-cpp/assets/container/apt-snapshot.conf; fi",
    "else bash /tmp/phase1/assets/container/apt-snapshot-preflight.sh "
    "/tmp/phase1/assets/container/apt-snapshot.conf; fi",
)
# Every phase 1a package bootstrap runs under the deadline guard (pool .deb outages, #520).
APT_GUARD_BOOTSTRAP_RE = re.compile(
    r"APT_SNAPSHOT_DEADLINE=\"\$\{DOTFILES_APT_DEADLINE\}\" bash \S+/apt-snapshot-guard\.sh"
    r"\s+\S+/apt-snapshot\.conf\s+"
    r"mise -E \"\$\{envs\}\" bootstrap --only [\w,]*packages"
)
APT_PACKAGES_BOOTSTRAP_RE = re.compile(r"\bmise -E \S+ bootstrap --only [\w,]*packages")


def check_cpp26_core(repo_root: Path) -> list[str]:
    """Verify container C++26 config, Dockerfile layers, cache routing, and runtime flags."""
    errors: list[str] = []
    mise_dir = repo_root / "unix" / "home" / ".config" / "mise"
    cpp_cfg_path = mise_dir / "config.container-cpp.toml"
    cache_cfg_path = mise_dir / "config.ubuntu-cache.toml"
    dockerfile_path = repo_root / "docker" / "ubuntu" / "Dockerfile"
    container_up_path = repo_root / "tasks" / "container" / "up"

    for cfg_name in ("config.container.toml", "config.container-cpp.toml"):
        cfg_path = mise_dir / cfg_name
        cfg_txt = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
        try:
            snap_entry: object = tomllib.loads(cfg_txt)
            for key in ("bootstrap", "files", "/etc/apt/apt.conf.d/50-snapshot"):
                snap_entry = (
                    snap_entry.get(key, {}) if isinstance(snap_entry, dict) else {}
                )
        except tomllib.TOMLDecodeError:
            snap_entry = {}
        if (
            not isinstance(snap_entry, dict)
            or snap_entry.get("source") != "./assets/container/apt-snapshot.conf"
        ):
            errors.append(
                f'cpp26-core: {cfg_name} [bootstrap.files."/etc/apt/apt.conf.d/50-snapshot"] '
                'must have source = "./assets/container/apt-snapshot.conf"'
            )
    if '[bootstrap.files."/etc/apt/apt.conf.d/10-retries"]' not in (
        (mise_dir / "config.container.toml").read_text(encoding="utf-8")
        if (mise_dir / "config.container.toml").is_file()
        else ""
    ):
        errors.append("cpp26-core: config.container.toml missing the 10-retries file")
    # Both phases write the same file; a later phase that drops CaInfo leaves apt
    # unable to verify https://snapshot.ubuntu.com (hashed cert dir is absent).
    for cfg_name in ("config.container.toml", "config.container-cpp.toml"):
        cfg_file = mise_dir / cfg_name
        if (
            cfg_file.is_file()
            and 'Acquire::https::CaInfo "/etc/ssl/certs/ca-certificates.crt"'
            not in (cfg_file.read_text(encoding="utf-8"))
        ):
            errors.append(
                f"cpp26-core: {cfg_name} 10-retries must keep Acquire::https::CaInfo "
                "(the later phase overwrites the same file)"
            )
    # G19: apt's default 5 retries back off only ~31 s in total, and the default
    # APT::Update::Error-Mode "persistent" turns an index 5xx left after retries
    # into a warning, so a degraded snapshot surfaced as "Unable to locate package".
    for cfg_name in ("config.container.toml", "config.container-cpp.toml"):
        cfg_file = mise_dir / cfg_name
        cfg_body = cfg_file.read_text(encoding="utf-8") if cfg_file.is_file() else ""
        for needle in APT_RETRY_CONF_LINES:
            if needle not in cfg_body:
                errors.append(
                    f"cpp26-core: {cfg_name} 10-retries must keep {needle!r} "
                    "(snapshot outage backoff, G19)"
                )

    if not cpp_cfg_path.is_file():
        errors.append(
            "cpp26-core: missing unix/home/.config/mise/config.container-cpp.toml"
        )
    else:
        try:
            cpp_cfg = tomllib.loads(cpp_cfg_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:  # fmt: skip
            errors.append(
                f"cpp26-core: invalid TOML in config.container-cpp.toml: {exc}"
            )
        else:
            if cpp_cfg.get("tools"):
                errors.append(
                    "cpp26-core: config.container-cpp.toml must declare zero [tools] (put shared tools in config.toml)"
                )
            bootstrap = cpp_cfg.get("bootstrap")
            if not isinstance(bootstrap, dict):
                errors.append(
                    "cpp26-core: config.container-cpp.toml missing or invalid [bootstrap] table"
                )
            else:
                apt_cfg = bootstrap.get("apt")
                sources = apt_cfg.get("sources") if isinstance(apt_cfg, dict) else None
                if isinstance(sources, dict) and (
                    "llvm" in sources or "apt.llvm.org" in str(sources)
                ):
                    errors.append(
                        "cpp26-core: config.container-cpp.toml must not add an apt.llvm.org source "
                        "(LLVM 23 comes from the Dockerfile llvm-tarball stage)"
                    )
                pkgs = bootstrap.get("packages")
                if not isinstance(pkgs, dict):
                    errors.append(
                        "cpp26-core: config.container-cpp.toml missing [bootstrap.packages]"
                    )
                else:
                    for forbidden in (
                        "apt:gcc",
                        "apt:g++",
                        "apt:gcc:amd64",
                        "apt:gcc:arm64",
                        "apt:g++:amd64",
                        "apt:g++:arm64",
                        "gcc",
                        "g++",
                    ):
                        if forbidden in pkgs:
                            errors.append(
                                f"cpp26-core: config.container-cpp.toml must not install {forbidden!r} (pulls GCC 15)"
                            )
                    required_ubuntu = (
                        "binutils",
                        "cppcheck",
                        "doxygen",
                        "g++-16",
                        "gcc-16",
                        "gdb",
                        "libcap2-bin",
                        "linux-perf",
                        "make",
                        "pkg-config",
                        "python3",
                        "tar",
                        "unzip",
                        "valgrind",
                        "xz-utils",
                        "zip",
                    )
                    for pkg in required_ubuntu:
                        key = f"apt:{pkg}"
                        if key not in pkgs and not (
                            f"{key}:amd64" in pkgs and f"{key}:arm64" in pkgs
                        ):
                            errors.append(
                                f"cpp26-core: config.container-cpp.toml missing Ubuntu package {key!r}"
                            )
                    for key in pkgs:
                        if re.search(r"-23(-|$|:)", key) or re.match(
                            r"apt:(clang|lld|lldb|llvm|libclang|libomp|bolt|libc\+\+|python3-lldb|libllvm|libfuzzer)",
                            key,
                        ):
                            errors.append(
                                f"cpp26-core: config.container-cpp.toml must not install apt LLVM package {key!r} "
                                "(the llvm-tarball stage owns the toolchain)"
                            )
                    for key, raw in pkgs.items():
                        # A pin is an exact string or an inline table whose
                        # `version` is an exact string (`os` is arch metadata).
                        ver = raw.get("version") if isinstance(raw, dict) else raw
                        if (
                            not isinstance(ver, str)
                            or ver != ver.strip()
                            or ver.endswith("-")
                            or not _DEBIAN_EXACT_VERSION_RE.fullmatch(ver)
                        ):
                            errors.append(
                                f"cpp26-core: {key!r} must use plain exact string version pin (got {ver!r})"
                            )

    if not cache_cfg_path.is_file():
        errors.append(
            "cpp26-core: missing unix/home/.config/mise/config.ubuntu-cache.toml"
        )
    else:
        cache_txt = cache_cfg_path.read_text(encoding="utf-8")
        for needle in (
            "/etc/apt/apt.conf.d/39-apt-cache-proxy",
            "/etc/apt/apt.conf.d/40-apt-cache-routes",
            'Acquire::https::Proxy "DIRECT";',
            'Acquire::Snapshots::URI::Origin::Ubuntu "http://HTTPS///snapshot.ubuntu.com/ubuntu/@SNAPSHOTID@/";',
            "Acquire::Snapshots::URI::Host::security.ubuntu.com",
        ):
            if needle not in cache_txt:
                errors.append(
                    f"cpp26-core: config.ubuntu-cache.toml missing {needle!r}"
                )
        for banned in ('Acquire::By-Hash "no"', 'APT::Snapshot "', "apt.llvm.org"):
            if banned in cache_txt:
                errors.append(
                    f"cpp26-core: config.ubuntu-cache.toml must not set {banned!r}"
                )

    if not dockerfile_path.is_file():
        errors.append("cpp26-core: missing docker/ubuntu/Dockerfile")
    else:
        df_txt = dockerfile_path.read_text(encoding="utf-8")
        from_matches = re.findall(
            r"^FROM\s+ubuntu:26\.10@(sha256:[a-f0-9]{64})\b",
            df_txt,
            re.MULTILINE,
        )
        label_match = re.search(
            r'org\.opencontainers\.image\.base\.digest="?(sha256:[a-f0-9]{64})"?',
            df_txt,
        )
        if not from_matches:
            errors.append(
                "cpp26-core: Dockerfile missing digest-pinned FROM ubuntu:26.10@sha256:..."
            )
        elif not label_match or label_match.group(1) != from_matches[-1]:
            errors.append(
                "cpp26-core: Dockerfile org.opencontainers.image.base.digest label missing or mismatches final FROM digest"
            )
        for arch_var in ("LLVM_SHA256_AMD64", "LLVM_SHA256_ARM64"):
            if not re.search(rf"^ARG {arch_var}=[a-f0-9]{{64}}$", df_txt, re.MULTILINE):
                errors.append(
                    f"cpp26-core: Dockerfile {arch_var} must be a 64-hex sha256"
                )
        if not re.search(r"^ARG LLVM_SRC_SHA256=[a-f0-9]{64}$", df_txt, re.MULTILINE):
            errors.append(
                "cpp26-core: Dockerfile LLVM_SRC_SHA256 must be a 64-hex sha256"
            )
        for needle in (
            "AS offload-runtimes",
            "FROM llvm-tarball AS offload-runtimes",
            "offload-runtimes: pc-cuda is amd64-only",
            "COPY --from=offload-runtimes --chown=0:0 /offload-out/ /",
            '-DLIBOMPTARGET_PLUGINS_TO_BUILD="host;cuda"',
            "-DLLVM_DEFAULT_TARGET_TRIPLE=nvptx64-nvidia-cuda",
            "unresolved shared libraries in the offload runtimes:",
            "AS llvm-tarball",
            "LLVM_SHA256_AMD64=",
            "LLVM_SHA256_ARM64=",
            "sha256sum -c -",
            ".tar.zst",
            "COPY --from=llvm-tarball /out/ /",
            "/out/etc/ld.so.conf.d/llvm-23.conf",
            "RUN ldconfig",
            "unresolved shared libraries in the LLVM tarball:",
            "/etc/apt/sources.list.d/mise-*.sources",
            "setcap cap_perfmon,cap_sys_ptrace=ep /usr/bin/perf",
            "PATH=/home/dev/.config/agent-secrets/bin:/opt/mise/shims:/home/dev/.opencode/bin:/home/dev/.local/bin:",
            "/usr/lib/llvm-23/bin",
            "find /tmp/phase1b/locks -type f -exec chmod 0644",
            "COPY unix/home/.config/mise/assets/container/apt-snapshot.conf /tmp/phase1-cpp/assets/container/apt-snapshot.conf",
            "COPY unix/home/.config/mise/assets/container/apt-snapshot-preflight.sh /tmp/phase1-cpp/assets/container/apt-snapshot-preflight.sh",
            "COPY unix/home/.config/mise/assets/container/apt-snapshot-guard.sh /tmp/phase1-cpp/assets/container/apt-snapshot-guard.sh",
            "ARG DOTFILES_APT_DEADLINE=",
            *APT_SNAPSHOT_PREFLIGHT_RUNS,
        ):
            if needle not in df_txt:
                errors.append(f"cpp26-core: Dockerfile missing {needle!r}")
        # G19: every direct apt fetch keeps the long backoff, and every update fails
        # on a missing index instead of warning (the phase 1a bootstrap paths get the
        # same options from the 10-retries file checked above).
        # Join backslash continuations so `apt-get \` + `update` on the next line counts,
        # and match each flag exactly (`Retries=80` must not satisfy `Retries=8`).
        joined = re.sub(r"\\\n\s*", " ", df_txt)
        guarded = len(APT_GUARD_BOOTSTRAP_RE.findall(joined))
        bootstraps = len(APT_PACKAGES_BOOTSTRAP_RE.findall(joined))
        if bootstraps == 0 or guarded != bootstraps:
            errors.append(
                f"cpp26-core: {bootstraps - guarded} of {bootstraps} Dockerfile package "
                "bootstraps not wrapped in apt-snapshot-guard.sh (G19 deadline)"
            )
        for line in joined.splitlines():
            # Options may take a separate value (`-o Key=V`, `-c conf`, `-t suite`).
            for m in re.finditer(
                r"\bapt-get\s+(?:-[oct]\s+[^-\s]\S*\s+|-\S+\s+)*(update|install)\b",
                line,
            ):
                cmd = re.split(r"&&|;|\|", line[m.start() :], maxsplit=1)[0]
                flags = (
                    APT_UPDATE_FLAGS if m.group(1) == "update" else APT_UPDATE_FLAGS[:2]
                )
                for flag in flags:
                    if not re.search(re.escape(flag) + r"(?![\w.:])", cmd):
                        errors.append(
                            f"cpp26-core: Dockerfile apt-get line missing {flag!r} "
                            f"(snapshot outage backoff, G19): {cmd.strip()}"
                        )
        preflight = mise_dir / "assets" / "container" / "apt-snapshot-preflight.sh"
        preflight_txt = (
            preflight.read_text(encoding="utf-8") if preflight.is_file() else ""
        )
        for needle in (
            "--print-uris update",
            "download-file",
            '"${apt_helper}" cat-file',
            "unavailable (${reason}); retry later",
        ):
            if needle not in preflight_txt:
                errors.append(
                    "cpp26-core: assets/container/apt-snapshot-preflight.sh "
                    f"missing {needle!r} (G19 fail-fast snapshot probe)"
                )
        guard = mise_dir / "assets" / "container" / "apt-snapshot-guard.sh"
        guard_txt = guard.read_text(encoding="utf-8") if guard.is_file() else ""
        for needle in (
            "timeout -k",
            "Failed to fetch",
            "unavailable (too slow",
            "retry later",
        ):
            if needle not in guard_txt:
                errors.append(
                    "cpp26-core: assets/container/apt-snapshot-guard.sh "
                    f"missing {needle!r} (G19 package-install deadline)"
                )

    # D46: development guests are host-equivalent. One flag library feeds every
    # guest launcher; the functional cpp:cert probes prove the privileges work.
    flags_path = repo_root / "tasks/lib/guest-run-flags.sh"
    if not flags_path.is_file():
        errors.append("cpp26-core: missing tasks/lib/guest-run-flags.sh")
    else:
        # Code lines only: the header comment names flags it explains.
        flags_txt = "\n".join(
            line
            for line in flags_path.read_text(encoding="utf-8").splitlines()
            if not line.lstrip().startswith("#")
        )
        for needle in (
            "--init",
            "-e container=docker",
            "--privileged",
            "--security-opt seccomp=unconfined",
            "--security-opt apparmor=unconfined",
            "--pid host",
            "--ipc host",
            "--network host",
            "--cgroupns host",
            "--ulimit memlock=-1",
            "--ulimit nofile=1048576",
            "--ulimit core=-1",
            "--ulimit rtprio=99",
            '--hostname "${hostname}"',
            '--add-host "${hostname}:127.0.1.1"',
            "src=/sys/kernel/tracing,dst=/sys/kernel/tracing",
            "src=/sys/kernel/debug,dst=/sys/kernel/debug",
            "src=/sys/fs/bpf,dst=/sys/fs/bpf",
            "src=/sys/kernel/btf,dst=/sys/kernel/btf,readonly",
        ):
            if needle not in flags_txt:
                errors.append(
                    f"cpp26-core: tasks/lib/guest-run-flags.sh missing {needle!r}"
                )
        if "--uts" in flags_txt:
            errors.append(
                "cpp26-core: guests keep their own UTS namespace (no --uts=host)"
            )

    if not container_up_path.is_file():
        errors.append("cpp26-core: missing tasks/container/up")
    else:
        up_txt = container_up_path.read_text(encoding="utf-8")
        if 'source "${root}/tasks/lib/guest-run-flags.sh"' not in up_txt:
            errors.append(
                "cpp26-core: tasks/container/up must source tasks/lib/guest-run-flags.sh"
            )
        for retired in ("--cap-add", "seccomp_profile", "seccomp.json"):
            if retired in up_txt:
                errors.append(
                    f"cpp26-core: tasks/container/up still uses retired {retired!r}"
                )
        for function in ("preflight_image", "up_pc", "up_mac"):
            body = re.search(
                rf"^{function}\(\) \{{\n(.*?)^\}}", up_txt, re.MULTILINE | re.DOTALL
            )
            if body is None or '"${guest_flags[@]}"' not in body[1]:
                errors.append(
                    f"cpp26-core: {function} must launch with the guest-run-flags.sh flags"
                )
        if '-v "${name}-build:/build"' not in up_txt:
            errors.append(
                "cpp26-core: tasks/container/up missing '-v \"${name}-build:/build\"'"
            )

    return errors


PC_UPDATE_UNITS = {
    "pc-update-detect": "pc:update --detect",
    "pc-update-window": "pc:update --scheduled",
    "pc-update-resume": "pc:update --resume",
}
PC_UPDATE_STATE = "~/.local/state/dotfiles-v2/pc-update/detect.json"


def _load_pc_update_module(repo_root: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "pc_update_logic", repo_root / "tasks/py/pc_update.py"
    )
    if spec is None or spec.loader is None:
        raise ImportError("tasks/py/pc_update.py is not loadable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pc_update_declared(repo_root: Path) -> list[str]:
    """Committed facts: the three timers and units, the tracked runner Dockerfile and its Renovate coverage."""
    label = "pc-updates-current"
    path = repo_root / "unix/home/.config/mise/config.pc.toml"
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"{label}: cannot read {path.name}: {exc}"]
    units = (
        data.get("bootstrap", {}).get("linux", {}).get("systemd", {}).get("units", {})
    )
    errors: list[str] = []
    for unit, task in PC_UPDATE_UNITS.items():
        spec = units.get(unit) if isinstance(units, dict) else None
        if not isinstance(spec, dict) or task not in str(spec.get("exec_start", "")):
            errors.append(
                f"{label}: [bootstrap.linux.systemd.units.{unit}] must run `mise run {task}` in {path.name}; "
                "pc would stop receiving drivers and container-runtime updates"
            )
        elif unit != "pc-update-resume" and not (
            isinstance(units.get(f"{unit}-timer"), dict)
            and isinstance(units[f"{unit}-timer"].get("on_calendar"), str)
        ):
            errors.append(
                f"{label}: {unit}-timer needs an on_calendar schedule in {path.name}"
            )
    dockerfile = repo_root / "unix/home/.config/mise/assets/pc/gha-runner.Dockerfile"
    renovate = repo_root / ".github/renovate.json5"
    if not dockerfile.is_file():
        errors.append(
            f"{label}: unix/home/.config/mise/assets/pc/gha-runner.Dockerfile is not tracked; "
            "the runner image pins escape Renovate and deps:bulk"
        )
    elif not re.search(
        r"gha-runner\\+\.Dockerfile",
        renovate.read_text(encoding="utf-8") if renovate.is_file() else "",
    ):
        errors.append(
            f"{label}: .github/renovate.json5 has no manager for gha-runner.Dockerfile"
        )
    return errors


def _pc_update_state_text() -> tuple[str | None, str]:
    """The detector's state file: read locally on pc, over ssh elsewhere. (None, why) when it cannot be read."""
    if "pc" in os.environ.get("MISE_ENV", "").split(","):
        try:
            return Path(PC_UPDATE_STATE).expanduser().read_text(encoding="utf-8"), ""
        except OSError:
            return "", ""
    proc = subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            "pc",
            f"cat {PC_UPDATE_STATE}",
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    if proc.returncode == 255:
        return None, "pc is unreachable over ssh"
    return proc.stdout, ""


def check_pc_updates_current(repo_root: Path) -> list[str]:
    """pc is current: no relevant update pending past one nightly window plus grace, no reboot owed for 24 h."""
    errors = _pc_update_declared(repo_root)
    if errors or _live_host_skipped():
        return errors
    try:
        text, why = _pc_update_state_text()
    except (OSError, subprocess.TimeoutExpired) as exc:
        sys.stdout.write(f"pc-updates-current: skipped, cannot read pc state ({exc})\n")
        return []
    if text is None:
        sys.stdout.write(f"pc-updates-current: skipped, {why}\n")
        return []
    try:
        state = json.loads(text) if text.strip() else None
    except ValueError:
        state = None
    logic = _load_pc_update_module(repo_root)
    return [
        f"pc-updates-current: {p}"
        for p in logic.evaluate_state(state, int(time.time()))
    ]


_UNSHARE_VALUE_LONG_FLAGS = frozenset(
    {
        "--map-user",
        "--map-group",
        "--map-users",
        "--map-groups",
        "--root",
        "--wd",
        "--setuid",
        "--setgid",
        "--propagation",
        "--setgroups",
        "--monotonic",
        "--boottime",
        "--load-interp",
        "--owner",
        "--whitelist-env",
    }
)
_UNSHARE_VALUE_SHORT_FLAGS = frozenset({"S", "G", "R", "w", "l"})
_V2_TIMEOUT_STUB = """#!/bin/sh
while [ $# -gt 0 ]; do
  case "$1" in
    -k|-s|--kill-after|--signal)
      shift 2 2>/dev/null || exit 2
      ;;
    --)
      shift
      break
      ;;
    -*)
      shift
      ;;
    *)
      break
      ;;
  esac
done
[ $# -ge 2 ] || exit 2
shift
exec "$@"
"""
_V2_UNSHARE_STUB = """#!/bin/sh
printf '%s\\0' "$@" > "${UNSHARE_LOG:?}"
if [ "${UNSHARE_FAIL:-0}" = "1" ]; then
  echo "unshare: mount /proc failed: Operation not permitted" >&2
  exit 1
fi
echo 0
"""


def _ast_has_str(root_node: ast.AST, needle: str) -> bool:
    return any(
        isinstance(sub, ast.Constant)
        and isinstance(sub.value, str)
        and needle in sub.value
        for sub in ast.walk(root_node)
    )


def _check_pc_cdi_config(mise_dir: Path, label: str) -> list[str]:
    errors: list[str] = []
    pc_cfg_path = mise_dir / "config.pc.toml"
    if not pc_cfg_path.is_file():
        errors.append(f"{label}: missing unix/home/.config/mise/config.pc.toml")
    else:
        try:
            pc_cfg = tomllib.loads(pc_cfg_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            errors.append(f"{label}: invalid TOML in config.pc.toml: {exc}")
        else:
            bootstrap = pc_cfg.get("bootstrap") if isinstance(pc_cfg, dict) else None
            dirs = bootstrap.get("directories") if isinstance(bootstrap, dict) else None
            files = bootstrap.get("files") if isinstance(bootstrap, dict) else None
            env_dir = (
                dirs.get("/etc/nvidia-container-toolkit")
                if isinstance(dirs, dict)
                else None
            )
            if (
                not isinstance(env_dir, dict)
                or env_dir.get("os") != "linux"
                or env_dir.get("state") == "absent"
            ):
                errors.append(
                    f'{label}: config.pc.toml must declare [bootstrap.directories."/etc/nvidia-container-toolkit"] '
                    'with os = "linux" and state != "absent"'
                )
            env_file = (
                files.get("/etc/nvidia-container-toolkit/nvidia-cdi-refresh.env")
                if isinstance(files, dict)
                else None
            )
            if (
                not isinstance(env_file, dict)
                or env_file.get("source") != "assets/pc/nvidia-cdi-refresh.env"
                or env_file.get("os") != "linux"
                or env_file.get("state") == "absent"
            ):
                errors.append(
                    f'{label}: config.pc.toml must declare [bootstrap.files."/etc/nvidia-container-toolkit/nvidia-cdi-refresh.env"] '
                    'with source = "assets/pc/nvidia-cdi-refresh.env", os = "linux", and state != "absent"'
                )

    env_asset = mise_dir / "assets/pc/nvidia-cdi-refresh.env"
    if not env_asset.is_file():
        errors.append(
            f"{label}: missing unix/home/.config/mise/assets/pc/nvidia-cdi-refresh.env"
        )
        return errors
    try:
        env_text = env_asset.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        errors.append(
            f"{label}: unreadable unix/home/.config/mise/assets/pc/nvidia-cdi-refresh.env: {exc}"
        )
        return errors

    disabled_hooks: list[str] = []
    for raw_line in env_text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        if key.strip() == "NVIDIA_CTK_CDI_GENERATE_DISABLED_HOOKS":
            cleaned = val.strip().strip('"').strip("'")
            disabled_hooks = [
                item.strip() for item in cleaned.split(",") if item.strip()
            ]
    if "disable-device-node-modification" not in disabled_hooks:
        errors.append(
            f"{label}: unix/home/.config/mise/assets/pc/nvidia-cdi-refresh.env must set "
            "NVIDIA_CTK_CDI_GENERATE_DISABLED_HOOKS including disable-device-node-modification"
        )
    return errors


def _check_pc_stack_doctor_cdi(pc_doctor_path: Path, label: str) -> list[str]:
    if not pc_doctor_path.is_file():
        return [f"{label}: missing tasks/py/pc_stack_doctor.py"]
    try:
        tree = ast.parse(pc_doctor_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        return [f"{label}: unreadable or invalid tasks/py/pc_stack_doctor.py: {exc}"]

    req_values: set[str] = set()
    gpu_cdi_checks_hook = False
    gpu_cdi_registered = False
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and any(
                isinstance(t, ast.Name) and t.id == "PC_BOOTSTRAP_REQUIRED"
                for t in node.targets
            )
            and isinstance(node.value, ast.Set)
        ):
            req_values = {
                elt.value
                for elt in node.value.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            }
        elif isinstance(node, ast.FunctionDef) and node.name == "gpu_cdi":
            gpu_cdi_checks_hook = _ast_has_str(node, "/run/cdi/nvidia.yaml") and any(
                isinstance(sub, ast.If)
                and _ast_has_str(sub.test, "disable-device-node-modification")
                and any(
                    isinstance(stmt, ast.Raise)
                    for body_stmt in sub.body
                    for stmt in ast.walk(body_stmt)
                )
                for sub in ast.walk(node)
            )
        elif isinstance(node, ast.FunctionDef) and node.name == "main":
            gpu_cdi_registered = any(
                isinstance(sub, ast.Tuple)
                and len(sub.elts) == 2
                and isinstance(sub.elts[0], ast.Constant)
                and sub.elts[0].value == "gpu-cdi"
                and isinstance(sub.elts[1], ast.Name)
                and sub.elts[1].id == "gpu_cdi"
                for sub in ast.walk(node)
            )

    errors: list[str] = []
    if "/etc/nvidia-container-toolkit/nvidia-cdi-refresh.env" not in {
        item.removeprefix("file:") for item in req_values if item.startswith("file:")
    }:
        errors.append(
            f"{label}: tasks/py/pc_stack_doctor.py PC_BOOTSTRAP_REQUIRED must require "
            "file:/etc/nvidia-container-toolkit/nvidia-cdi-refresh.env"
        )
    if not gpu_cdi_checks_hook or not gpu_cdi_registered:
        errors.append(
            f"{label}: tasks/py/pc_stack_doctor.py must register ('gpu-cdi', gpu_cdi) in main() "
            "and reject disable-device-node-modification in /run/cdi/nvidia.yaml"
        )
    return errors


def _unshare_argv_has_mount_proc(argv: list[str]) -> bool:
    """Return True iff unshare's own option prefix specifies user, pid, fork, and --mount-proc."""
    has_user = False
    has_pid = False
    has_fork = False
    has_mount_proc = False
    i = 0
    n = len(argv)
    while i < n:
        tok = argv[i]
        if tok == "--" or not tok.startswith("-") or tok == "-":
            break
        if tok.startswith("--"):
            if tok == "--mount-proc" or tok.startswith("--mount-proc="):
                has_mount_proc = True
            elif tok in {"--user", "--map-root-user"} or tok.startswith("--user="):
                has_user = True
            elif tok == "--pid" or tok.startswith("--pid="):
                has_pid = True
            elif tok == "--fork":
                has_fork = True
            elif tok in _UNSHARE_VALUE_LONG_FLAGS:
                i += 1
            i += 1
            continue

        skip_next = False
        for k, ch in enumerate(tok[1:]):
            if ch in _UNSHARE_VALUE_SHORT_FLAGS:
                if k + 1 == len(tok[1:]):
                    skip_next = True
                break
            if ch in {"U", "r"}:
                has_user = True
            elif ch == "p":
                has_pid = True
            elif ch == "f":
                has_fork = True
        i += 2 if skip_next else 1
    return has_user and has_pid and has_fork and has_mount_proc


def _check_v2_probe_executes_mount_proc(probes_path: Path, label: str) -> list[str]:
    if not probes_path.is_file():
        return [f"{label}: missing docker/ubuntu/cpp-cert/ubuntu-probes.sh"]
    bash_bin = shutil.which("bash")
    if bash_bin is None:
        return [f"{label}: missing bash required to verify ubuntu-probes.sh V2"]

    with tempfile.TemporaryDirectory(prefix="pc-cdi-v2-") as td:
        root = Path(td)
        bindir = root / "bin"
        probes_dir = root / "probes"
        bindir.mkdir()
        probes_dir.mkdir()
        (probes_dir / ".keep").write_text("", encoding="utf-8")
        for name, body in (
            ("timeout", _V2_TIMEOUT_STUB),
            ("unshare", _V2_UNSHARE_STUB),
            ("ldd", "#!/bin/sh\necho 'ldd (stub) 2.40'\n"),
        ):
            stub = bindir / name
            stub.write_text(body, encoding="utf-8")
            stub.chmod(0o755)

        log_path = root / "unshare.argv"
        base_path = os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin"
        cmd = [
            bash_bin,
            str(probes_path),
            "--only",
            "V2",
            "--probes",
            str(probes_dir),
        ]
        base_env = {
            **os.environ,
            "PATH": f"{bindir}{os.pathsep}{base_path}",
            "UNSHARE_LOG": str(log_path),
            "CERT_TARGET": "pc",
        }
        try:
            pass_run = subprocess.run(
                cmd,
                env={**base_env, "UNSHARE_FAIL": "0"},
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return [f"{label}: failed executing ubuntu-probes.sh V2: {exc}"]

        argv = (
            [arg for arg in log_path.read_bytes().split(b"\0")[:-1]]
            if log_path.is_file()
            else []
        )
        decoded_argv = [arg.decode("utf-8", errors="replace") for arg in argv]
        if pass_run.returncode != 0 or not _unshare_argv_has_mount_proc(decoded_argv):
            return [
                f"{label}: docker/ubuntu/cpp-cert/ubuntu-probes.sh V2 probe must execute "
                "unshare --user/--map-root-user --pid --fork --mount-proc"
            ]

        log_path.unlink(missing_ok=True)
        try:
            fail_run = subprocess.run(
                cmd,
                env={**base_env, "UNSHARE_FAIL": "1"},
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return [f"{label}: failed fail-closed V2 probe check: {exc}"]

        if fail_run.returncode == 0:
            return [
                f"{label}: docker/ubuntu/cpp-cert/ubuntu-probes.sh V2 probe must fail "
                "when unshare --mount-proc returns non-zero"
            ]
    return []


def check_pc_cdi_userns_proc(repo_root: Path) -> list[str]:
    """Verify pc CDI config skips disable-device-node-modification so userns mount proc succeeds."""
    label = "pc-cdi-userns-proc"
    mise_dir = repo_root / "unix/home/.config/mise"
    return [
        *_check_pc_cdi_config(mise_dir, label),
        *_check_pc_stack_doctor_cdi(repo_root / "tasks/py/pc_stack_doctor.py", label),
        *_check_v2_probe_executes_mount_proc(
            repo_root / "docker/ubuntu/cpp-cert/ubuntu-probes.sh", label
        ),
    ]


def _report(label: str, errors: list[str], ok_msg: str) -> int:
    if errors:
        sys.stderr.write("\n".join(errors) + "\n")
        return 1
    sys.stdout.write(f"{label}: {ok_msg}\n")
    return 0


ADVISORY_CHECKS = {
    "reviewer-plugins-auth": check_reviewer_plugins_auth,
    "main-checkout-plan-pin": check_main_checkout_plan_pin,
    "apt-snapshot-age": check_apt_snapshot_age,
    "native-status-coverage": check_native_status_coverage,
    "landed-plan-open-phases": check_landed_plan_open_phases,
    "host-dns": check_host_dns,
    "host-load": check_host_load,
    "stale-workaround": check_stale_workaround,
    "codex-catalog-cache": check_codex_catalog_cache,
}

# Mixed-severity checks: fail non-zero on hard errors and exit 0 with WARN
# stdout on advisories (which `mise doctor project` hides on pass).
# `list-advisories` includes them so `doctor:matrix` replays their WARN lines
# once while preserving non-zero failure propagation.
MIXED_ADVISORY_CHECKS: tuple[str, ...] = (
    "agent-tab-health",
    "mise-outdated-coverage",
    "agent-tabs-launched-right",
    "roster-state-drift",
    "codex-doctor",
    "agy-plugin-validate",
    "claude-marketplace-validate",
    "mise-prune-health",
)
ADVISORY_TIMEOUT_EXIT = 124
ADVISORY_KILL_GRACE_SECONDS = 5


def _doctor_timeout_seconds(repo_root: Path, name: str) -> float:
    """Return the `[doctor.checks.<name>].timeout` from the repo mise config."""
    data = _mise_config_files().project_config(repo_root)
    spec = data.get("doctor", {}).get("checks", {}).get(name)
    raw = spec.get("timeout") if isinstance(spec, dict) else None
    match = (
        re.fullmatch(r"(\d+(?:\.\d+)?)(ms|s|m)", raw) if isinstance(raw, str) else None
    )
    if not match:
        raise ValueError(f"[doctor.checks.{name}] needs a timeout such as '60s'")
    value, unit = float(match[1]), match[2]
    return value / 1000 if unit == "ms" else value * 60 if unit == "m" else value


def _run_advisory(repo_root: Path, name: str) -> int:
    """Replay one advisory check for doctor:matrix under its mise doctor timeout."""
    if name not in (*ADVISORY_CHECKS, *MIXED_ADVISORY_CHECKS):
        sys.stderr.write(f"run-advisory: {name!r} is not an advisory check\n")
        return 2
    try:
        timeout = _doctor_timeout_seconds(repo_root, name)
    except (OSError, tomllib.TOMLDecodeError, ValueError) as exc:
        sys.stderr.write(f"run-advisory: {exc}\n")
        return 2
    proc = subprocess.Popen(
        [sys.executable, "-I", "-B", str(Path(__file__).resolve()), name],
        cwd=repo_root,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )

    def cancel(signum: int, _frame: object) -> None:
        # Ctrl-C or a CI SIGTERM on this wrapper never reaches the child's own
        # session, so route it through the same group teardown as a timeout.
        _reap_advisory_group(proc)
        raise SystemExit(128 + signum)

    previous = {
        sig: signal.signal(sig, cancel) for sig in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _reap_advisory_group(proc)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    sys.stderr.write(f"run-advisory: {name} exceeded its {timeout:g}s doctor timeout\n")
    return ADVISORY_TIMEOUT_EXIT


def _reap_advisory_group(proc: subprocess.Popen[bytes]) -> None:
    """Tear down an advisory check's process group: SIGTERM, grace, then SIGKILL."""
    # SIGTERM first: agent-tab-health then kills its own probe sessions (each
    # probe runs in a new session, outside this group).
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=ADVISORY_KILL_GRACE_SECONDS)
    # Kill what is left of the group even when the check itself has exited:
    # a TERM-resistant descendant could otherwise keep matrix's output pipe open.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(ChildProcessError):
        proc.wait()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fast deterministic dotfiles-v2 gates")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("no-project-tools")
    sub.add_parser("packslip-mise-pin")
    sub.add_parser("mise-lock-integrity")
    sub.add_parser("mise-lock-fresh")
    sub.add_parser("mise-lock-envs")
    p_host = sub.add_parser("host-option-a")
    p_host.add_argument("--strict-host", action="store_true")
    sub.add_parser("mise-doctor-clean")
    sub.add_parser("host-hygiene")
    sub.add_parser("reviewer-plugins")
    for name in ADVISORY_CHECKS:
        sub.add_parser(name)
    sub.add_parser("mcp-policy")
    sub.add_parser("claude-permission-drift")
    sub.add_parser("claude-ship-env")
    sub.add_parser("claude-model-routing")
    sub.add_parser("claude-where-line")
    sub.add_parser("board-pc-only")
    sub.add_parser("agentsview-pc-only")
    sub.add_parser("agents-config-links")
    sub.add_parser("codex-daemon-guest")
    sub.add_parser("codex-catalog-warmer")
    sub.add_parser("codex-doctor")
    sub.add_parser("agy-plugin-validate")
    sub.add_parser("claude-marketplace-validate")
    sub.add_parser("skill-validate-claude")
    sub.add_parser("pc-updates-current")
    sub.add_parser("renovate-canary-ignores")
    sub.add_parser("pc-cdi-userns-proc")
    sub.add_parser("ship-protocol")
    p_base = sub.add_parser(
        "gate-baseline",
        help="print GATE_INERT_BASELINE regenerated from the pinned hk (--check compares)",
    )
    p_base.add_argument(
        "--step",
        default=None,
        choices=sorted(GATE_STEPS),
        help="one gated step (default: every gated step)",
    )
    p_base.add_argument("--hk-version", default=None)
    p_base.add_argument("--check", action="store_true")
    sub.add_parser("python-ca-bundle")
    sub.add_parser("mise-outdated-coverage")
    sub.add_parser("jouet-rules")
    sub.add_parser("usage-lint")
    sub.add_parser("mise-prune-health")
    sub.add_parser("pitchfork-config")
    sub.add_parser("dockerignore-secret-guard")
    sub.add_parser("mac-build-disk-guard")
    sub.add_parser("hub-managed-paths")
    sub.add_parser("image-build-cache")
    sub.add_parser("ci-health-contract")
    sub.add_parser("ci-image-warnings")
    sub.add_parser("apt-mirror-pin")
    sub.add_parser("savant-agent")
    sub.add_parser("experiential-model-available")
    sub.add_parser("git-index-locks")
    sub.add_parser("main-checkout-on-main")
    sub.add_parser("roadmap-drift")
    sub.add_parser("mise-version-parity")
    sub.add_parser("config-hygiene")
    sub.add_parser("container-apt-pins")
    p_audit = sub.add_parser("mise-audit-fixable")
    p_audit.add_argument("--json-file", type=Path, required=True)
    p_audit.add_argument("--rc", type=int, default=0)
    p_audit.add_argument("--err-file", type=Path, default=None)
    sub.add_parser("herdr-app-bundle")
    sub.add_parser("codex-managed-config")
    sub.add_parser("codex-marketplaces")
    sub.add_parser("codex-hook-trust")
    sub.add_parser("agent-tab-health")
    sub.add_parser("agent-tabs-launched-right")
    sub.add_parser("roster-state-drift")
    run_advisory = sub.add_parser("run-advisory")
    run_advisory.add_argument("name")
    sub.add_parser("codex-hook-guard")
    sub.add_parser("mise-binary-integrity")
    sub.add_parser("plugin-drift")
    sub.add_parser("foreign-agent-hooks")
    p_rc = sub.add_parser("agy-rc-health")
    p_rc.add_argument("--strict-host", action="store_true")
    sub.add_parser("skills-6harness-parity")
    sub.add_parser("agents-skills-upstream")
    sub.add_parser("cpp26-core")
    sub.add_parser("post-commit-advisory")
    sub.add_parser("plugin-load-health")
    sub.add_parser("list-advisories")

    args = parser.parse_args(argv)
    repo_root = Path.cwd().resolve()

    if args.cmd == "list-advisories":
        sys.stdout.write(
            "".join(f"{name}\n" for name in (*ADVISORY_CHECKS, *MIXED_ADVISORY_CHECKS))
        )
        return 0

    if args.cmd == "no-project-tools":
        return _report(
            "no-project-tools",
            check_no_project_tools(repo_root),
            "root/project mise TOMLs and pyproject.toml clean",
        )
    if args.cmd == "mise-lock-integrity":
        return _report(
            "mise-lock-integrity",
            check_mise_lock_integrity(repo_root),
            "mise.lock and locks/ match config.toml across all platforms",
        )
    if args.cmd == "mise-lock-envs":
        sys.stdout.write(
            "".join(
                f"{env}\n"
                for env in mise_lock_envs(
                    repo_root / "unix" / "home" / ".config" / "mise"
                )
            )
        )
        return 0
    if args.cmd == "mise-lock-fresh":
        return _report(
            "mise-lock-fresh",
            check_mise_lock_fresh(repo_root),
            "isolated `mise lock --global` per env leaves mise.lock and every mise.<env>.lock unchanged",
        )
    if args.cmd == "host-option-a":
        errs, msg = check_host_option_a(repo_root, strict_host=args.strict_host)
        return _report("host-option-a", errs, msg)
    if args.cmd == "mise-doctor-clean":
        errs, msg = check_mise_doctor_clean(repo_root)
        return _report("mise-doctor-clean", errs, msg)
    if args.cmd == "host-hygiene":
        errs, msg = check_host_hygiene(repo_root)
        return _report("host-hygiene", errs, msg)
    if args.cmd == "jouet-rules":
        return _report(
            "jouet-rules", check_jouet_rules(repo_root), "all jouet rules passed"
        )
    if args.cmd == "usage-lint":
        return _report(
            "usage-lint", check_usage_lint(repo_root), "all #USAGE tasks valid"
        )
    if args.cmd == "mise-prune-health":
        errs, warns, msg = check_mise_prune_health(repo_root)
        for warning in warns:
            sys.stdout.write(f"WARN  {warning}\n")
        return _report("mise-prune-health", errs, msg or "warnings only")
    if args.cmd == "pitchfork-config":
        return _report(
            "pitchfork-config",
            check_pitchfork_config(repo_root),
            "pitchfork config valid",
        )
    if args.cmd == "git-index-locks":
        return _report(
            "git-index-locks",
            check_git_index_locks(repo_root),
            "hk read-only git calls skip optional locks; no stale index.lock",
        )
    if args.cmd == "main-checkout-on-main":
        errs, msg = check_main_checkout_on_main(repo_root)
        return _report("main-checkout-on-main", errs, msg)
    if args.cmd == "roadmap-drift":
        # Warn-only: a stale roadmap must never block a push or a doctor run.
        warnings, msg = check_roadmap_drift(repo_root)
        for warning in warnings:
            sys.stdout.write(f"WARN  {warning}\n")
        if not warnings:
            sys.stdout.write(f"roadmap-drift: {msg}\n")
        return 0
    if args.cmd == "hub-managed-paths":
        return _report(
            "hub-managed-paths",
            check_hub_managed_paths(repo_root),
            "hub installers leave [dotfiles]-managed ~/.local/bin paths alone",
        )
    if args.cmd == "dockerignore-secret-guard":
        return _report(
            "dockerignore-secret-guard",
            check_dockerignore_secret_guard(repo_root),
            ".dockerignore excludes local secrets and build residue",
        )
    if args.cmd == "mac-build-disk-guard":
        return _report(
            "mac-build-disk-guard",
            check_mac_build_disk_guard(repo_root),
            "every Mac Docker Desktop image build runs through tasks/py/mac_build_guard.py",
        )
    if args.cmd == "apt-mirror-pin":
        return _report(
            "apt-mirror-pin",
            check_apt_mirror_pin(repo_root),
            "apt inputs come from the digest-pinned apt mirror for APT::Snapshot (D87)",
        )
    if args.cmd == "savant-agent":
        savant_errors, savant_warnings, savant_msg = check_savant_agent(repo_root)
        for warning in savant_warnings:
            sys.stdout.write(f"WARN  {warning}\n")
        return _report("savant-agent", savant_errors, savant_msg)
    if args.cmd == "experiential-model-available":
        exp_errors, exp_warnings, exp_msg = check_experiential_model_available(
            repo_root
        )
        for warning in exp_warnings:
            sys.stdout.write(f"WARN  {warning}\n")
        return _report("experiential-model-available", exp_errors, exp_msg)
    if args.cmd == "ci-image-warnings":
        return _report(
            "ci-image-warnings",
            check_ci_image_warnings(repo_root),
            "Image Build has an exporter, no mount-cache saves and UV_LINK_MODE=copy",
        )
    if args.cmd == "image-build-cache":
        return _report(
            "image-build-cache",
            check_image_build_cache(repo_root),
            "Image Build reads the per-arch GHCR cache; only image-build-export writes it, with ignore-error",
        )
    if args.cmd == "ci-health-contract":
        return _report(
            "ci-health-contract",
            check_ci_health_contract(repo_root),
            "the Image Build health baseline is well formed and its job is read-only and wired to the script",
        )
    if args.cmd == "packslip-mise-pin":
        pin_errors, pin_warnings = check_packslip_mise_pin(repo_root)
        for warning in pin_warnings:
            sys.stdout.write(warning + "\n")
        if os.environ.get("CI") and pin_warnings:
            # CI has network: a skipped signer check must not pass as green.
            pin_errors = [
                *pin_errors,
                "packslip-mise-pin: signer verification was skipped in CI (strict mode)",
            ]
        return _report(
            "packslip-mise-pin",
            pin_errors,
            "offline pin checks passed"
            if pin_warnings
            else "PACKSLIP_MISE_PIN signs the pinned mise release",
        )
    if args.cmd == "mise-version-parity":
        return _report(
            "mise-version-parity",
            check_mise_version_parity(repo_root),
            "mise version parity verified",
        )
    if args.cmd == "config-hygiene":
        return _report(
            "config-hygiene",
            check_config_hygiene(repo_root),
            "configs and programs.json clean",
        )
    if args.cmd == "container-apt-pins":
        return _report(
            "container-apt-pins",
            check_container_apt_pins(repo_root) + check_p2996_host_tools(repo_root),
            "all apt:* entries in config.container*.toml use exact pins; p2996 host tools declared",
        )
    if args.cmd == "mise-audit-fixable":
        err_text = (
            args.err_file.read_text(encoding="utf-8").strip()
            if args.err_file is not None and args.err_file.is_file()
            else ""
        )
        try:
            data = json.loads(args.json_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:  # fmt: skip
            sys.stderr.write(f"FAIL  mise-audit: invalid JSON ({exc})\n")
            if err_text:
                sys.stderr.write(f"{err_text}\n")
            return 1
        fixable, advisories = evaluate_mise_audit_payload(data)
        for adv in advisories:
            sys.stdout.write(f"ADVISORY  mise-audit: {adv}\n")
        if fixable:
            for item in fixable:
                sys.stderr.write(f"FAIL  mise-audit: fixable {item}\n")
            if err_text:
                sys.stderr.write(f"{err_text}\n")
            return 1
        if args.rc != 0 and not (
            isinstance(data, dict) and data.get("vulnerabilities")
        ):
            sys.stderr.write(f"FAIL  mise-audit: exited {args.rc}\n")
            if err_text:
                sys.stderr.write(f"{err_text}\n")
            return 1
        sys.stdout.write("PASS  mise-audit (0 fixable advisories)\n")
        return 0
    if args.cmd == "herdr-app-bundle":
        errs, msg = check_herdr_app_bundle()
        return _report("herdr-app-bundle", errs, msg)
    if args.cmd == "codex-managed-config":
        errs, msg = check_codex_managed_config(repo_root)
        return _report("codex-managed-config", errs, msg)
    if args.cmd == "codex-marketplaces":
        errs, msg = check_codex_marketplaces(repo_root)
        return _report("codex-marketplaces", errs, msg)
    if args.cmd == "codex-doctor":
        errs, warns, msg = check_codex_doctor(repo_root)
        for warning in warns:
            sys.stdout.write(f"{warning}\n")
        return _report("codex-doctor", errs, msg)
    if args.cmd == "agy-plugin-validate":
        errs, warns, msg = check_agy_plugin_validate(repo_root)
        for warning in warns:
            sys.stdout.write(f"{warning}\n")
        return _report("agy-plugin-validate", errs, msg)
    if args.cmd == "claude-marketplace-validate":
        errs, warns, msg = check_claude_marketplace_validate(repo_root)
        for warning in warns:
            sys.stdout.write(f"{warning}\n")
        return _report("claude-marketplace-validate", errs, msg)
    if args.cmd == "skill-validate-claude":
        errs, warns, msg = check_skill_validate_claude(repo_root)
        for warning in warns:
            sys.stdout.write(f"{warning}\n")
        return _report("skill-validate-claude", errs, msg)
    if args.cmd == "agent-tab-health":
        if _live_host_skipped():
            return _report(args.cmd, [], _skip_reason("live agent tabs not probed"))
        sys.path.insert(0, str(repo_root / "unix/home/.config/mise/lib"))
        try:
            errors, warnings, quota_rows, message = importlib.import_module(
                "fleet.tab_health"
            ).check()
        finally:
            sys.path.pop(0)
        if quota_rows:
            sys.stdout.write(f"QUOTA {args.cmd}: harness window left reset\n")
            sys.stdout.writelines(f"QUOTA {args.cmd}: {row}\n" for row in quota_rows)
        for warning in warnings:
            sys.stdout.write(f"WARN {args.cmd}: {warning}\n")
        return _report(args.cmd, errors, message)
    if args.cmd == "agent-tabs-launched-right":
        errs, warns, msg = check_agent_tabs_launched_right(repo_root)
        for warning in warns:
            sys.stdout.write(f"WARN  {warning}\n")
        return _report(args.cmd, errs, msg)
    if args.cmd == "roster-state-drift":
        errs, warns, msg = check_roster_state_drift(repo_root)
        for warning in warns:
            sys.stdout.write(f"WARN  {warning}\n")
        return _report(args.cmd, errs, msg)
    if args.cmd == "run-advisory":
        return _run_advisory(repo_root, args.name)
    if args.cmd in {"codex-hook-trust", "codex-hook-guard"}:
        errs, msg = check_codex_hook_trust(repo_root)
        if errs and msg:
            sys.stderr.write(msg + "\n")
        return _report(args.cmd, errs, msg)
    if args.cmd == "plugin-drift":
        _errs, msg = check_plugin_drift(repo_root)
        return _report("plugin-drift", [], msg)
    if args.cmd == "foreign-agent-hooks":
        errs, msg = check_foreign_agent_hooks(repo_root)
        return _report("foreign-agent-hooks", errs, msg)
    if args.cmd == "mise-binary-integrity":
        errs, msg = check_mise_binary_integrity(repo_root)
        return _report("mise-binary-integrity", errs, msg)
    if args.cmd == "agy-rc-health":
        errs, msg = check_agy_rc_health(repo_root, strict_host=args.strict_host)
        return _report("agy-rc-health", errs, msg)
    if args.cmd == "plugin-load-health":
        errs, warns, msg = check_plugin_load_health(repo_root)
        for warning in warns:
            sys.stdout.write(f"{warning}\n")
        return _report("plugin-load-health", errs, msg)
    if args.cmd == "reviewer-plugins":
        errs, msg = check_reviewer_plugins(repo_root)
        return _report("reviewer-plugins", errs, msg)
    if args.cmd in ADVISORY_CHECKS:
        # Warn-only (like roadmap-drift): exit 0 so a host-auth or stale-pin note never fails doctor.
        warn_check = ADVISORY_CHECKS[args.cmd]
        warnings, msg = warn_check(repo_root)
        for warning in warnings:
            sys.stdout.write(f"WARN  {warning}\n")
        if not warnings:
            sys.stdout.write(f"{args.cmd}: {msg}\n")
        return 0
    if args.cmd == "mcp-policy":
        errs, msg = check_mcp_policy(repo_root)
        return _report("mcp-policy", errs, msg)
    if args.cmd == "claude-permission-drift":
        errs, msg = check_claude_permission_drift(repo_root)
        return _report("claude-permission-drift", errs, msg)
    if args.cmd == "claude-ship-env":
        errs, msg = check_claude_ship_env(repo_root)
        return _report("claude-ship-env", errs, msg)
    if args.cmd == "claude-model-routing":
        errs, msg = check_claude_model_routing(repo_root)
        return _report("claude-model-routing", errs, msg)
    if args.cmd == "board-pc-only":
        errs, msg = check_board_pc_only()
        return _report("board-pc-only", errs, msg)
    if args.cmd == "codex-daemon-guest":
        # Warn-only: env:doctor turns each WARN line into a visible WARN row per guest.
        warnings, msg = check_codex_daemon_guest()
        for warning in warnings:
            sys.stdout.write(f"WARN  {warning}\n")
        if not warnings:
            sys.stdout.write(f"codex-daemon-guest: {msg}\n")
        return 0
    if args.cmd == "pc-updates-current":
        return _report(
            "pc-updates-current",
            check_pc_updates_current(repo_root),
            "update timers declared, runner Dockerfile tracked, no relevant update pending past one window plus grace",
        )
    if args.cmd == "renovate-canary-ignores":
        return _report(
            "renovate-canary-ignores",
            check_renovate_canary_ignores(repo_root),
            "every doctor canary is outside Renovate's reach",
        )
    if args.cmd == "codex-catalog-warmer":
        return _report(
            "codex-catalog-warmer",
            check_codex_catalog_warmer(repo_root),
            "LaunchAgent declared in config.macos.toml (Mac host and Tart VM): every "
            f"{CODEX_CATALOG_WARMER_INTERVAL_S[0]}-{CODEX_CATALOG_WARMER_INTERVAL_S[1]}s, no login shell, no credentials",
        )
    if args.cmd == "agentsview-pc-only":
        errs, msg = check_agentsview_pc_only()
        return _report("agentsview-pc-only", errs, msg)
    if args.cmd == "agents-config-links":
        errs, msg = check_agents_config_links()
        return _report("agents-config-links", errs, msg)
    if args.cmd == "gate-baseline":
        version = args.hk_version or _pinned_hk_version(repo_root)
        if not version:
            sys.stderr.write("gate-baseline: cannot read pinned [tools].hk\n")
            return 1
        steps = [args.step] if args.step else list(GATE_STEPS)
        fresh: dict[str, dict[str, Any]] = {}
        try:
            for name in steps:
                fresh[name] = regenerate_inert_baseline(version, name)
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:  # fmt: skip
            sys.stderr.write(f"gate-baseline: {exc}\n")
            return 1
        if args.check:
            drifted = [n for n in steps if fresh[n] != GATE_INERT_BASELINE.get(n)]
            for name in drifted:
                sys.stderr.write(
                    f"gate-baseline: GATE_INERT_BASELINE[{name!r}] differs from hk {version} evaluated defaults;"
                    f" regenerate it with `{GATE_BASELINE_REGEN_CMD}`\n"
                )
            if drifted:
                return 1
            sys.stdout.write(f"gate-baseline: {', '.join(steps)} match hk {version}\n")
            return 0
        sys.stdout.write(f'GATE_INERT_BASELINE_HK = "{version}"\n')
        if args.step:
            sys.stdout.write(
                f"GATE_INERT_BASELINE[{args.step!r}] = {pformat(fresh[args.step], sort_dicts=False)}\n"
            )
        else:
            # Every step as one dict literal; paste it over GATE_INERT_BASELINE (an inlined argv is fine).
            sys.stdout.write(
                f"GATE_INERT_BASELINE = {pformat(fresh, sort_dicts=False)}\n"
            )
        return 0
    if args.cmd == "ship-protocol":
        errs, msg = check_ship_protocol(repo_root)
        return _report("ship-protocol", errs, msg)
    if args.cmd == "mise-outdated-coverage":
        errs, msg = check_mise_outdated_coverage(repo_root)
        return _report("mise-outdated-coverage", errs, msg)
    if args.cmd == "python-ca-bundle":
        errs, msg = check_python_ca_bundle()
        return _report("python-ca-bundle", errs, msg)
    if args.cmd == "skills-6harness-parity":
        errs, msg = check_skills_6harness_parity(repo_root)
        return _report("skills-6harness-parity", errs, msg)
    if args.cmd == "agents-skills-upstream":
        errs, infos, msg = check_agents_skills_upstream(repo_root)
        for info in infos:
            sys.stdout.write(f"{info}\n")
        return _report("agents-skills-upstream", errs, msg)
    if args.cmd == "cpp26-core":
        return _report(
            "cpp26-core",
            check_cpp26_core(repo_root),
            "container C++26 core config, Dockerfile, and runtime flags valid",
        )
    if args.cmd == "post-commit-advisory":
        return post_commit_advisory(repo_root)
    if args.cmd == "claude-where-line":
        errs, msg = check_claude_where_line(repo_root)
        return _report("claude-where-line", errs, msg)
    if args.cmd == "pc-cdi-userns-proc":
        return _report(
            "pc-cdi-userns-proc",
            check_pc_cdi_userns_proc(repo_root),
            "pc CDI refresh env, pc_stack_doctor, and cpp:cert V2 --mount-proc probe aligned",
        )

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
