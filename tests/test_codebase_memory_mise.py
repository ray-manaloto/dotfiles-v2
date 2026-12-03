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
from pc_hub import CODEBASE_MEMORY_MCP_VERSION  # noqa: E402


def _config() -> dict:
    return global_config(MISE)


def test_tool_covers_every_platform_and_matches_pc_version() -> None:
    spec = _config()["tools"][TOOL]
    assert "os" not in spec, "owner scope: every environment, not macOS only"
    assert spec["version"] == CODEBASE_MEMORY_MCP_VERSION
    assert set(spec["platforms"]) == set(PLATFORMS)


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
    lock = tomllib.loads((MISE / "mise.lock").read_text())
    entries = lock["tools"][TOOL]
    for platform in PLATFORMS:
        key = f"platforms.{platform}"
        assert any(
            e["version"] == CODEBASE_MEMORY_MCP_VERSION
            and e[key]["checksum"].startswith("sha256:")
            for e in entries
            if key in e
        ), platform


def test_hub_up_pins_the_same_linux_x64_asset_as_the_global_config() -> None:
    pattern = _config()["tools"][TOOL]["platforms"]["linux-x64"]["asset_pattern"]
    assert f"[asset_pattern={pattern}]" in (REPO / "tasks/hub/up").read_text()
