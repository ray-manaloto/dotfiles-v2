"""Firecrawl Local on pc: pins, systemd user units, health probe, OpenCode MCP wiring."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

from tasks_py_loader import load_module

ROOT = Path(__file__).resolve().parents[1]
MISE = ROOT / "unix/home/.config/mise"
PORT = "3002"


def _pc_cfg() -> dict:
    return tomllib.loads((MISE / "config.pc.toml").read_text(encoding="utf-8"))


def _units() -> dict:
    return _pc_cfg()["bootstrap"]["linux"]["systemd"]["units"]


def _serve_port(exec_start: str) -> str:
    match = re.search(r"--port (\d+)", exec_start)
    assert match, exec_start
    return match.group(1)


# --------------------------------------------------------------------- pins


def test_firecrawl_local_and_rust_pins() -> None:
    tools = _pc_cfg()["tools"]
    assert tools["cargo:firecrawl-local"]["version"] == "0.1.1"
    # Exact rust pin: mise installs it before cargo tools (cargo backend requirement).
    assert re.fullmatch(r"\d+\.\d+\.\d+", str(tools["rust"]["version"]))
    settings = tomllib.loads((MISE / "config.toml").read_text(encoding="utf-8"))[
        "settings"
    ]
    assert "cargo" in settings["enable_backends"]


# --------------------------------------------------------------------- units


def test_serve_unit_is_loopback_only_with_cloud_off() -> None:
    unit = _units()["firecrawl-local"]
    assert unit["type"] == "simple"
    assert unit["restart"] == "on-failure"
    assert unit["restart_sec"]
    exec_start = unit["exec_start"]
    assert exec_start.startswith("~/.local/share/mise/shims/firecrawl-local serve ")
    assert "--host 127.0.0.1" in exec_start
    assert _serve_port(exec_start) == PORT
    env = unit["environment"]
    assert env["FIRECRAWL_CLOUD"] == "off"
    assert env["FIRECRAWL_LOCAL_HOME"] == "%h/.local/state/firecrawl-local"


def test_state_directory_is_declared_private() -> None:
    dirs = _pc_cfg()["bootstrap"]["directories"]
    entry = dirs["~/.local/state/firecrawl-local"]
    assert entry["mode"] == "0700"
    assert entry["os"] == "linux"


def test_health_probe_targets_the_serve_port() -> None:
    units = _units()
    health = units["firecrawl-local-health"]
    assert health["type"] == "oneshot"
    assert health["start"] is False
    assert health["wanted_by"] == []
    exec_start = health["exec_start"]
    assert exec_start.startswith("/usr/bin/curl ")
    assert "--fail" in exec_start
    assert "--max-time 5" in exec_start
    url = re.search(r"http://127\.0\.0\.1:(\d+)/health", exec_start)
    assert url and url.group(1) == PORT
    assert url.group(1) == _serve_port(units["firecrawl-local"]["exec_start"])


def test_health_timer_points_at_the_health_unit_without_service_keys() -> None:
    timer = _units()["firecrawl-local-health-timer"]
    assert timer["unit"] == "firecrawl-local-health"
    assert timer["on_boot_sec"]
    assert timer["on_unit_inactive_sec"]
    # Timer entries reject service keys (mise writes them as .timer units).
    assert "exec_start" not in timer
    assert "restart" not in timer


# --------------------------------------------------------------------- MCP


def test_opencode_mcp_points_at_the_loopback_service() -> None:
    cfg = json.loads(
        (ROOT / "unix/home/.config/opencode/opencode.json").read_text(encoding="utf-8")
    )
    server = cfg["mcp"]["servers"]["firecrawl"]
    assert server["type"] == "local"
    assert server["command"] == [
        "mise",
        "x",
        "npm:firecrawl-mcp",
        "--",
        "firecrawl-mcp",
    ]
    # The version comes from the mise pin/lock, never an ad-hoc npx resolution.
    tools = tomllib.loads((MISE / "config.toml").read_text(encoding="utf-8"))["tools"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", str(tools["npm:firecrawl-mcp"]["version"]))
    assert server["environment"]["FIRECRAWL_API_URL"] == f"http://127.0.0.1:{PORT}"


def test_mcp_policy_keeps_opencode_local_and_cli_elsewhere() -> None:
    doctor = load_module("doctor_checks")
    rules = doctor._mcp_policy_rules(MISE / "assets/mcp-policy.json")
    assert rules[("opencode", "server", "firecrawl")] == "keep"
    for harness in ("agy", "claude", "codex"):
        assert rules[(harness, "server", "firecrawl")] == "cli"
