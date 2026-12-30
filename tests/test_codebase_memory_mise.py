"""codebase-memory-mcp is mise-managed on every environment (mac, pc, containers, VM)."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from tasks_py_loader import load_module

REPO = Path(__file__).resolve().parents[1]
MISE = REPO / "unix/home/.config/mise"
TOOL = "github:DeusData/codebase-memory-mcp"


def test_tool_covers_every_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doctor = load_module("doctor_checks")
    monkeypatch.setattr(doctor, "_load_mise_registry_map", dict)
    root = tmp_path / MISE.relative_to(REPO)
    root.mkdir(parents=True)
    # Use an unmodified generated lock as input. Vary only the requested platforms.
    lock = MISE / "mise.lock"
    (root / "mise.lock").symlink_to(lock)
    entry = tomllib.loads(lock.read_text())["tools"][TOOL][0]
    present = next(k.split(".", 1)[1] for k in entry if k.startswith("platforms."))

    def errors(platforms: list[str]) -> list[str]:
        (root / "config.toml").write_text(
            f'[tools]\n"{TOOL}" = "{entry["version"]}"\n'
            f"[settings]\nlockfile_platforms = {platforms!r}\n"
        )
        return [e for e in doctor.check_mise_lock_integrity(tmp_path) if TOOL in e]

    assert errors([present]) == []
    assert errors([present, "linux-test"]) == [
        f"mise.lock missing platforms.linux-test for {TOOL} ({entry['version']})"
    ]
