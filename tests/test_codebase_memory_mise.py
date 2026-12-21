"""codebase-memory-mcp is mise-managed on every environment (mac, pc, containers, VM)."""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MISE = REPO / "unix/home/.config/mise"
TOOL = "github:DeusData/codebase-memory-mcp"
HOOK_PATH = "$HOME/.local/share/codebase-memory-mcp/bin/codebase-memory-mcp"
PLATFORMS = ("macos-arm64", "linux-arm64", "linux-x64")

sys.path.insert(0, str(MISE / "lib"))
from mise_config_files import global_config  # noqa: E402


def _config() -> dict:
    return global_config(MISE)


def test_tool_covers_every_platform() -> None:
    config = _config()
    assert "os" not in config["tools"][TOOL], "owner scope: every environment"
    assert set(config["settings"]["lockfile_platforms"]) == set(PLATFORMS)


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
