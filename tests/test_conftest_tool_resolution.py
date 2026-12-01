"""`tests/conftest.py` must resolve mise-managed tools through the pin, not the first match on PATH."""

from __future__ import annotations

import importlib.util
from pathlib import Path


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
        f'[ "$1 $2" = "which shipkit" ] && echo "{pinned}/shipkit"',
    )
    monkeypatch.setenv("PATH", f"{stale}:{fake_mise}:/usr/bin:/bin")
    conftest = _load_conftest()
    assert conftest._real_tool_dirs() == [str(pinned)]
