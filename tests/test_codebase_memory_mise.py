"""codebase-memory-mcp is mise-managed on every environment (mac, pc, containers, VM)."""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

import pytest
from tasks_py_loader import load_module

REPO = Path(__file__).resolve().parents[1]
MISE = REPO / "unix/home/.config/mise"
TOOL = "github:DeusData/codebase-memory-mcp"
HOOK_PATH = "$HOME/.local/share/codebase-memory-mcp/bin/codebase-memory-mcp"
PLATFORMS = ("macos-arm64", "linux-arm64", "linux-x64")

sys.path.insert(0, str(MISE / "lib"))
from mise_config_files import global_config  # noqa: E402


def _config() -> dict:
    return global_config(MISE)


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


def test_postinstall_keeps_installer_hook_path_stable() -> None:
    post = _config()["tools"][TOOL]["postinstall"]
    assert post["when"] == "always"
    assert ".local/share/codebase-memory-mcp/bin" in post["run"]
    assert "ln -sfn" in post["run"]


def test_doctor_check_covers_hook_binary_on_all_targets() -> None:
    check = _config()["doctor"]["checks"]["codebase-memory-mcp-hook-bin"]
    assert "os" not in check
    assert HOOK_PATH in check["run"]
    assert "-L" in check["run"] and "-x" in check["run"]


def test_lockfile_pins_every_platform_checksum() -> None:
    version = _config()["tools"][TOOL]["version"]
    lock = tomllib.loads((MISE / "mise.lock").read_text())
    entries = lock["tools"][TOOL]
    for platform in PLATFORMS:
        key = f"platforms.{platform}"
        assert any(
            e["version"] == version and e[key]["checksum"].startswith("sha256:")
            for e in entries
            if key in e
        ), platform
