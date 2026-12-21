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
import types
from pathlib import Path

import pytest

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


# Names shipkit's live-agent scan treats as agents (shipkit `is_managed_agent`), plus the Claude native
# installer's version-named executable (Linux `ps` prints e.g. `2.1.353`), which the scan inspects via /proc.
_AGENT_PS_FILTER = (
    r'{ n = $NF; sub(".*/", "", n) } '
    r"n !~ /^(claude|claude-code|codex|agy|antigravity|opencode)$/ && n !~ /^[0-9][^ ]*\.[^ ]*$/"
)


def _install_agent_free_ps(bin_dir: Path) -> None:
    """Put a `ps` in `bin_dir` that hides agent-named processes from shipkit's live-agent scan.

    The scan lists every process in the machine (`ps -A`) and reads /proc/<pid>/cwd of each agent-named one.
    Under the gate, that table is shared with every other xdist worker and gate: their short-lived
    `claude`/`codex` stubs exit between the listing and the read, and the scan refuses with "cannot inspect
    cwd for PID ..." (shipkit#42). A fixture's own worktree never holds a native agent process (its occupants
    come from the fake `hc`), so the hidden lines carry no signal for these tests; every other line is the
    real `ps` output, so caller-ancestry checks still see the real process tree.
    """
    real = shutil.which("ps")
    if not real:
        pytest.fail("no ps on PATH")
    if Path(real).parent == bin_dir:
        pytest.fail(f"{bin_dir} already holds a ps")
    ps = bin_dir / "ps"
    ps.write_text(
        "#!/bin/bash\nset -o pipefail\n"
        f"{shlex.quote(real)} \"$@\" | awk '{_AGENT_PS_FILTER}'\n",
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


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "real_home: keep the real HOME (read-only use only; the test must not write under it)",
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
_PLATFORM_CACHE: dict[object, bool] = {}


def _source_of(func: object) -> str:
    try:
        return inspect.getsource(func)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    except (OSError, TypeError):
        return ""


def _refs_platform(func: object, namespace: dict, seen: set[int]) -> bool:
    """True when `func`, or a function it names in `namespace` (transitively, same file only), mentions the platform."""
    if id(func) in seen:
        return False
    seen.add(id(func))
    source = _source_of(func)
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
