"""codebase-memory-mcp is mise-managed on macOS only; pc keeps its own pinned install."""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MISE = REPO / "unix/home/.config/mise"
TOOL = "github:DeusData/codebase-memory-mcp"
HOOK_PATH = "$HOME/.local/share/codebase-memory-mcp/bin/codebase-memory-mcp"

sys.path.insert(0, str(MISE / "lib"))
from pc_hub import CODEBASE_MEMORY_MCP_VERSION  # noqa: E402


def _config() -> dict:
    return tomllib.loads((MISE / "config.toml").read_text())


def test_tool_is_macos_only_and_matches_pc_version() -> None:
    spec = _config()["tools"][TOOL]
    assert spec["os"] == ["macos"], (
        "pc installs its own linux tarball; no double install"
    )
    assert spec["version"] == CODEBASE_MEMORY_MCP_VERSION
    assert "macos-arm64" in spec["platforms"]


def test_postinstall_keeps_installer_hook_path_stable() -> None:
    post = _config()["tools"][TOOL]["postinstall"]
    assert post["when"] == "always"
    assert ".local/share/codebase-memory-mcp/bin" in post["run"]
    assert "ln -sfn" in post["run"]


def test_doctor_check_covers_hook_binary() -> None:
    check = _config()["doctor"]["checks"]["codebase-memory-mcp-hook-bin"]
    assert check["os"] == "macos"
    assert HOOK_PATH in check["run"]
    assert "-L" in check["run"] and "-x" in check["run"]


def test_lockfile_pins_macos_arm64_checksum() -> None:
    lock = tomllib.loads((MISE / "mise.lock").read_text())
    entries = lock["tools"][TOOL]
    assert any(
        e["version"] == CODEBASE_MEMORY_MCP_VERSION
        and e["platforms.macos-arm64"]["checksum"].startswith("sha256:")
        for e in entries
        if "platforms.macos-arm64" in e
    )
