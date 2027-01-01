"""`tests/conftest.py` must resolve mise-managed tools through the pin and keep the launcher's pins out of tests."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_conftest():
    spec = importlib.util.spec_from_file_location(
        "dotfiles_conftest_under_test", Path(__file__).with_name("conftest.py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tool(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def test_real_tool_dirs_prefers_pin_over_stale_real_binary_on_path(
    tmp_path: Path, monkeypatch
) -> None:
    """A stale real `shipkit` first on PATH (not a shim) must not hide the pinned one."""
    stale, pinned, fake_mise = (tmp_path / n for n in ("stale", "pinned", "mise-bin"))
    for d in (stale, pinned, fake_mise):
        d.mkdir()
    _tool(stale / "shipkit", "echo 0.1.1")
    _tool(pinned / "shipkit", "echo 0.1.2")
    _tool(
        fake_mise / "mise",
        f'[ "$1 $2" = "which shipkit" ] && [ -d "$MISE_STATE_DIR" ] || exit 1\n'
        f'case "$MISE_TRUSTED_CONFIG_PATHS" in "{REPO_ROOT}"*) echo "{pinned}/shipkit" ;; esac',
    )
    # Never the caller's state folder: each checkout would leave records there (#1563).
    monkeypatch.setenv(
        "MISE_STATE_DIR", str(tmp_path / "host-state-that-must-not-be-used")
    )
    monkeypatch.setenv("PATH", f"{stale}:{fake_mise}:/usr/bin:/bin")
    conftest = _load_conftest()
    assert conftest._real_tool_dirs() == [str(pinned)]
    # An xdist worker takes the controller's answer; a run without PYTEST_XDIST_WORKER asks mise itself.
    monkeypatch.setenv("DOTFILES_TEST_TOOL_DIRS", f"{stale}{os.pathsep}")
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    assert [str(stale)] == _load_conftest()._REAL_TOOL_DIRS
    monkeypatch.delenv("PYTEST_XDIST_WORKER")
    assert [str(pinned)] == _load_conftest()._REAL_TOOL_DIRS


def test_launcher_pins_are_scrubbed_from_every_test() -> None:
    """The scrub list is read from dotfiles-sanctioned's build_env and covers the names behind #567 and #332."""
    conftest = _load_conftest()
    assert {
        "DOTFILES_TRUSTED_ROOT",
        "DOTFILES_CALLER_DIR",
        "MISE_IGNORED_CONFIG_PATHS",
        "DOTFILES_DOCTOR_SCOPE",
    } <= conftest._SCRUBBED_ENV
    assert not conftest._SCRUBBED_ENV & conftest._KEPT_LAUNCHER_ENV


def test_a_name_the_launcher_starts_pinning_is_scrubbed_by_default(
    tmp_path: Path,
) -> None:
    conftest = _load_conftest()
    source = conftest.LAUNCHER.read_text(encoding="utf-8")
    anchor = '"DOTFILES_CALLER_DIR": str(caller),'
    assert source.count(anchor) == 1
    launcher = tmp_path / "dotfiles-sanctioned"
    launcher.write_text(
        source.replace(anchor, f'{anchor} "DOTFILES_NEW_PIN": "x",'), encoding="utf-8"
    )
    pinned = conftest.launcher_pinned_env(launcher)
    assert "DOTFILES_NEW_PIN" in pinned
    assert "DOTFILES_NEW_PIN" not in conftest._KEPT_LAUNCHER_ENV
    # The launcher's allowlisted caller values are the caller's own and stay out of the list.
    assert not pinned & {"PLAN_ID", "MISE_YES", "GH_TOKEN"}


def test_no_launcher_pin_reaches_a_test() -> None:
    """Under `dotfiles-sanctioned pr:ship` the suite inherits these; the autouse fixture must have removed them."""
    conftest = _load_conftest()
    assert not {name for name in conftest._SCRUBBED_ENV if name in os.environ}


@pytest.mark.parametrize(
    "home", ["isolated", pytest.param("real", marks=pytest.mark.real_home)]
)
def test_no_test_gets_the_real_mise_data_folder(
    home: str, request: pytest.FixtureRequest
) -> None:
    # `mise install` from a throwaway HOME removes every installs/<tool>/global link there (#1918).
    # The running conftest, not a fresh copy: a copy would read the value this test already sees.
    running = request.config.pluginmanager.get_plugin(
        str(Path(__file__).with_name("conftest.py"))
    )
    assert running
    real = Path(running._REAL_DATA).resolve()
    data = Path(os.environ["MISE_DATA_DIR"]).resolve()
    assert data != real
    assert not data.is_relative_to(real) and not real.is_relative_to(data)
