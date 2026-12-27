"""Keep every test off the real home folder.

Tests drive real tasks (`worktree:rm` calls `mise -C ~ run host:trust`, mise postinstall hooks run
`bootstrap:skills`), so a test that inherits the real HOME can rewrite ~/.agents/skills, agy and
Codex trust, or other live state. On 2026-11-28 a full `hk check` deleted the real
~/.agents/skills/.mise-skills.json this way. Each test gets a throwaway HOME; mise keeps the real
data and cache dirs (read-mostly installs, no re-download) and trusts the repo checkout.
"""

from __future__ import annotations

import inspect
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import types
from functools import cache
from pathlib import Path

import pytest
from filelock import FileLock

REPO_ROOT = Path(__file__).resolve().parents[1]
_REAL_HOME = Path(os.environ.get("HOME", str(Path.home())))
_REAL_DATA = os.environ.get("MISE_DATA_DIR") or str(
    Path(os.environ.get("XDG_DATA_HOME") or _REAL_HOME / ".local" / "share") / "mise"
)
_REAL_CACHE = os.environ.get("MISE_CACHE_DIR") or str(
    Path(os.environ.get("XDG_CACHE_HOME") or _REAL_HOME / "Library" / "Caches") / "mise"
    if (_REAL_HOME / "Library" / "Caches").is_dir()
    else Path(os.environ.get("XDG_CACHE_HOME") or _REAL_HOME / ".cache") / "mise"
)


def _real_tool_dirs(
    tools: tuple[str, ...] = (
        "shipkit",
        "python3",
        "node",
        "jq",
        "usage",
        "docker",
        "betterleaks",
    ),
) -> list[str]:
    """Real install bin dirs for mise-managed tools the tests run by name.

    Under `mise run` these dirs come first on PATH; under plain hk they do not, and the mise shim
    then re-reads the real global config from inside the throwaway HOME, where it is not trusted
    ("Config files in ~/.config/mise/config.macos.toml are not trusted"). Resolve them once with
    the real environment, before any test changes HOME.

    Always ask `mise which` (the pin), never trust the first match on PATH: a shell started in a
    worktree that still pins an older release exports that release's real bin dir first, and the
    stale binary would hide the pinned one (shipkit 0.1.1 vs 0.1.2 failed 12 test_gates cases).
    """
    dirs: list[str] = []
    for tool in tools:
        if not shutil.which("mise"):
            continue
        try:
            found = subprocess.run(
                ["mise", "which", tool],
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
                stdin=subprocess.DEVNULL,
                cwd=REPO_ROOT / "unix/home/.config/mise"
                if tool in ("shipkit", "betterleaks")
                else REPO_ROOT,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            continue
        if found and Path(found).is_file():
            parent = str(Path(found).parent)
            if parent not in dirs:
                dirs.append(parent)
    return dirs


_REAL_TOOL_DIRS = _real_tool_dirs()


def _install_agent_free_ps(bin_dir: Path) -> None:
    """Give shipkit just the calling process chain up to this worker.

    The fake hc supplies the worktree occupants. Keep real parent links for
    self-land verification, without racing unrelated processes exiting between
    a machine-wide listing and shipkit's cwd lookup (shipkit#42).
    """
    real = shutil.which("ps")
    if not real:
        pytest.fail("no ps on PATH")
    if Path(real).parent == bin_dir:
        pytest.fail(f"{bin_dir} already holds a ps")
    real_ps = shlex.quote(real)
    ps = bin_dir / "ps"
    ps.write_text(
        f"""#!/bin/sh
set -eu
if [ "${{1-}}" != -A ]; then exec {real_ps} "$@"; fi
[ "$*" = "-A -o pid=,ppid=,stat=,comm=" ] || exit 2
pid=$PPID
while [ "$pid" -gt 1 ]; do
    if [ "$pid" -eq {os.getpid()} ]; then
        printf '%s 1 S pytest\\n' "$pid"
        exit 0
    fi
    parent=$({real_ps} -p "$pid" -o ppid=)
    printf '%s %s S fixture\\n' "$pid" "$parent"
    pid=${{parent##* }}
done
""",
        encoding="utf-8",
    )
    ps.chmod(0o755)


@pytest.fixture
def agent_free_ps(tmp_path) -> Path:
    """A directory to put first on a shipkit fixture's PATH; see `_install_agent_free_ps`."""
    bin_dir = tmp_path / "agent-free-ps"
    bin_dir.mkdir()
    _install_agent_free_ps(bin_dir)
    return bin_dir


@pytest.fixture
def empty_herdr_inventory(tmp_path, monkeypatch):
    """Isolate disposable worktree-removal fixtures from live Herdr sessions and other agents' processes."""
    bin_dir = tmp_path / "herdr-tools"
    bin_dir.mkdir()
    hc = bin_dir / "hc"
    hc.write_text("#!/bin/sh\n[ \"$1 $2\" = 'ls --json' ] || exit 1\necho '[]'\n")
    hc.chmod(0o755)
    _install_agent_free_ps(bin_dir)
    monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)


# tasks/pr/* resolve shipkit via `mise which`, which cannot work from the throwaway HOME or beside a fake `mise`;
# DOTFILES_SHIPKIT_BIN is their explicit override.
_REAL_SHIPKIT = next(
    (
        str(Path(d) / "shipkit")
        for d in _REAL_TOOL_DIRS
        if (Path(d) / "shipkit").is_file()
    ),
    shutil.which("shipkit"),
)


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    # Concurrent gates can both clean the same pytest-of-*/garbage-* tree
    # (pytest#15435). Set the controller's base before pytest creates its
    # temp factory. Respect explicit roots and xdist's per-worker bases.
    if (
        os.environ.get("DOTFILES_GATE_HELD")
        and config.option.basetemp is None
        and not os.environ.get("PYTEST_DEBUG_TEMPROOT")
    ):
        scratch = tempfile.TemporaryDirectory(prefix="gate-")
        config.add_cleanup(scratch.cleanup)
        config.option.basetemp = str(Path(scratch.name) / "pytest")
    # Every test gets a new HOME, so hk would fetch hk.pkl's hk-config pin again for each one (#1379).
    # xdist workers inherit the controller's directory.
    if not hasattr(config, "workerinput"):
        hk_cache = tempfile.TemporaryDirectory(prefix="hk-cache-")
        config.add_cleanup(hk_cache.cleanup)
        os.environ["HK_CACHE_DIR"] = hk_cache.name
    config.addinivalue_line(
        "markers",
        "real_home: keep the real HOME (read-only use only; the test must not write under it)",
    )


@pytest.fixture(scope="session")
def hk_config_fetched() -> None:
    """Fetch the committed hk.pkl's imports once per run, with retries; a failure fails, never skips."""
    if shutil.which("hk") is None:
        return
    # Session fixtures run once per worker. Share only a successful fetch in this run's cache.
    directory = Path(os.environ["HK_CACHE_DIR"])
    fetched = directory / "baseline-ok"
    with FileLock(directory / "fetch.lock"):
        if fetched.is_file():
            return
        for wait in (2, 5, 10, 0):
            try:
                subprocess.run(
                    ["hk", "validate"],
                    capture_output=True,
                    text=True,
                    check=True,
                    cwd=REPO_ROOT,
                    timeout=30,
                )
                fetched.touch()
                return
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                error = f"{exc}\n{exc.stderr or ''}"
            time.sleep(wait)
    pytest.fail(
        f"hk cannot load hk.pkl (it fetches hk-config from github.com): {error}"
    )


LAUNCHER = REPO_ROOT / "unix/home/.local/bin/dotfiles-sanctioned"
# Launcher-pinned names a test keeps: the isolation below pins the first five to its own values, and
# PYTHONDONTWRITEBYTECODE names no path and changes no verdict. Every other launcher-pinned name is removed,
# so a name added to `build_env` later is scrubbed by default.
_KEPT_LAUNCHER_ENV = frozenset(
    {
        "HOME",
        "PATH",
        "MISE_DATA_DIR",
        "MISE_CACHE_DIR",
        "MISE_TRUSTED_CONFIG_PATHS",
        "PYTHONDONTWRITEBYTECODE",
    }
)


def launcher_pinned_env(launcher: Path = LAUNCHER) -> frozenset[str]:
    """Every variable dotfiles-sanctioned's `build_env` sets itself, read from the launcher, not copied.

    The launcher's allowlisted caller values (ENV_EXACT, ENV_PREFIX) are excluded: they are the caller's own.
    The paths passed in are never read beyond `is_dir`/`is_relative_to`, so the call has no side effects.
    """
    module = types.ModuleType("dotfiles_sanctioned_env")
    module.__file__ = str(launcher)
    exec(
        compile(launcher.read_text(encoding="utf-8"), str(launcher), "exec"),
        module.__dict__,
    )
    fake = Path("/nonexistent-dotfiles-sanctioned")
    env = module.build_env(
        fake / "export", str(fake / "mise"), fake / "caller", fake / "home"
    )
    return frozenset(
        k
        for k in env
        if k not in module.ENV_EXACT and not k.startswith(module.ENV_PREFIX)
    )


# Under `dotfiles-sanctioned pr:ship` the whole suite inherits the launcher's pins. DOTFILES_TRUSTED_ROOT then
# points push_would_pass at the real export's guard instead of a fixture's, which failed 8 receipt tests (#567).
_SCRUBBED_ENV = (launcher_pinned_env() - _KEPT_LAUNCHER_ENV) | {
    # DOTFILES_DOCTOR_SCOPE=repo belongs on the `mise doctor project` command line only. Inherited from a shell
    # that exported it, it flips host-scope assertions and failed 14 tests (#332).
    "DOTFILES_DOCTOR_SCOPE",
    # Synthetic receipts must opt into the Codex review route themselves.
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
}


@pytest.fixture(autouse=True)
def _no_inherited_launcher_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # Tests that need one of these set it with monkeypatch.
    for name in sorted(_SCRUBBED_ENV):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _no_lock_reaping(monkeypatch: pytest.MonkeyPatch) -> None:
    # Every test, `real_home` ones included: lockstep_sync.reap_locks would otherwise reap git locks in the real
    # checkout the suite runs from (#1117). A reaper test that drives the entry point removes it on a scratch repo.
    monkeypatch.setenv("DOTFILES_LOCK_REAPER", "0")


@pytest.fixture(autouse=True)
def _isolated_home(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if request.node.get_closest_marker("real_home"):
        return
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    # These would point a test back at the real config, state, or harness homes.
    for var in (
        "XDG_DATA_HOME",
        "MISE_STATE_DIR",
        "MISE_CONFIG_DIR",
        "MISE_GLOBAL_CONFIG_FILE",
        "MISE_CONFIG_FILE",
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MISE_DATA_DIR", _REAL_DATA)
    monkeypatch.setenv("MISE_CACHE_DIR", _REAL_CACHE)
    if _REAL_TOOL_DIRS:
        monkeypatch.setenv(
            "PATH", os.pathsep.join([*_REAL_TOOL_DIRS, os.environ.get("PATH", "")])
        )
    if _REAL_SHIPKIT:
        monkeypatch.setenv("DOTFILES_SHIPKIT_BIN", _REAL_SHIPKIT)
    trusted = os.environ.get("MISE_TRUSTED_CONFIG_PATHS", "")
    monkeypatch.setenv(
        "MISE_TRUSTED_CONFIG_PATHS",
        os.pathsep.join(p for p in (str(REPO_ROOT), trusted) if p),
    )


# --- macos_host selection -------------------------------------------------------------------------------------
# The ship gate runs everything on a Linux guest, so a test that takes a platform branch (it passes on Linux by
# taking the other branch, or skips there) would never run on macOS. Any test whose own source, whose fixtures, or
# whose same-package helpers it calls mention the platform gets `macos_host`; the shipping Mac runs that subset
# (tasks/py/local_gate_receipt.py). Hand markers cover what this cannot see.
_PLATFORM_REF = re.compile(
    r"sys\.platform|platform\.system|platform\.uname|os\.uname|\bdarwin\b|Darwin|IN_GUEST|\bIS_MAC\b"
)
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _source_of(func: object) -> str:
    try:
        return inspect.getsource(func)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    except (OSError, TypeError):
        return ""


# Fixtures and parametrized tests share functions, but traversal depends on the namespace and cycles.
_function_source = cache(_source_of)


def _refs_platform(func: object, namespace: dict, seen: set[int]) -> bool:
    """True when `func`, or a function it names in `namespace` (transitively, same file only), mentions the platform."""
    if id(func) in seen:
        return False
    seen.add(id(func))
    source = _function_source(func) if inspect.isfunction(func) else _source_of(func)
    if _PLATFORM_REF.search(source):
        return True
    home = getattr(func, "__code__", None)
    home_file = home.co_filename if home else None
    for name in set(_NAME.findall(source)):
        target = namespace.get(name)
        if (
            callable(target)
            and getattr(getattr(target, "__code__", None), "co_filename", None)
            == home_file
            and _refs_platform(target, namespace, seen)
        ):
            return True
    return False


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        func = getattr(item, "function", None)
        module = getattr(item, "module", None)
        if func is None or module is None:
            continue
        namespace = vars(module)
        found = _refs_platform(func, namespace, set())
        if not found:
            info = getattr(item, "_fixtureinfo", None)
            for defs in (getattr(info, "name2fixturedefs", None) or {}).values():
                for definition in defs:
                    fixture = getattr(definition, "func", None)
                    if fixture is not None and _refs_platform(
                        fixture, vars(inspect.getmodule(fixture) or module), set()
                    ):
                        found = True
                        break
                if found:
                    break
        if found:
            item.add_marker(pytest.mark.macos_host)
    _function_source.cache_clear()
