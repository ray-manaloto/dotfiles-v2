"""The codex-hook-monitor and openwiki-ingestion LaunchAgents run managed wrapper scripts."""

from __future__ import annotations

import stat
import tomllib
from pathlib import Path

import pytest

from mise_config_files import global_config

ROOT = Path(__file__).resolve().parents[1]
MISE = ROOT / "unix/home/.config/mise"
SHIMS = "{{ env.HOME }}/.local/share/mise/shims:"


@pytest.fixture
def macos_cfg() -> dict:
    return tomllib.loads((MISE / "config.macos.toml").read_text())


@pytest.mark.parametrize(
    ("label", "wrapper"),
    [
        ("codex-hook-monitor", "codex-hook-monitor"),
        ("openwiki-ingestion", "openwiki-ingest"),
    ],
)
def test_launchd_agent_runs_a_dotfiles_managed_wrapper(
    macos_cfg: dict, label: str, wrapper: str
) -> None:
    agent = macos_cfg["bootstrap"]["macos"]["launchd"]["agents"][label]
    # launchd does not inherit the shell PATH: the declaration carries mise shims first.
    assert agent["program"] == f"{{{{ env.HOME }}}}/.local/bin/{wrapper}"
    assert agent["environment"]["PATH"].startswith(SHIMS)
    script = ROOT / "unix/home/.local/bin" / wrapper
    assert script.stat().st_mode & stat.S_IXUSR, script
    assert f"~/.local/bin/{wrapper}" in global_config(MISE)["dotfiles"]
