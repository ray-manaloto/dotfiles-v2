"""Keep every test off the real home folder.

Tests drive real tasks (`worktree:rm` calls `mise -C ~ run host:trust`, mise postinstall hooks run
`bootstrap:skills`), so a test that inherits the real HOME can rewrite ~/.agents/skills, agy and
Codex trust, or other live state. On 2026-11-28 a full `hk check` deleted the real
~/.agents/skills/.mise-skills.json this way. Each test gets a throwaway HOME; mise keeps the real
data and cache dirs (read-mostly installs, no re-download) and trusts the repo checkout.
"""

from __future__ import annotations

import os
import shutil
import subprocess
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
        except OSError, subprocess.SubprocessError:
            continue
        if found and Path(found).is_file():
            parent = str(Path(found).parent)
            if parent not in dirs:
                dirs.append(parent)
    return dirs


_REAL_TOOL_DIRS = _real_tool_dirs()


@pytest.fixture
def empty_herdr_inventory(tmp_path, monkeypatch):
    """Isolate disposable worktree-removal fixtures from live Herdr sessions."""
    bin_dir = tmp_path / "herdr-tools"
    bin_dir.mkdir()
    hc = bin_dir / "hc"
    hc.write_text("#!/bin/sh\n[ \"$1 $2\" = 'ls --json' ] || exit 1\necho '[]'\n")
    hc.chmod(0o755)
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


@pytest.fixture(autouse=True)
def _no_inherited_doctor_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    # DOTFILES_DOCTOR_SCOPE=repo belongs on the `mise doctor project` command line only. Inherited from a shell
    # that exported it, it flips host-scope assertions and failed 14 tests (#332). Tests that need it set it.
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)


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
