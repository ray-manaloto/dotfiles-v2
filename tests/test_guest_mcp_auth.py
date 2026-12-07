"""guest-mcp-auth: a project guest's OAuth MCP servers each hold a completed login (owner ruling 2026-12-06)."""

from __future__ import annotations

import json
import os
import runpy
import subprocess
import sys

from test_container_up_preflight import REPO_ROOT

DOCTOR = runpy.run_path(str(REPO_ROOT / "tasks/doctor/guest-mcp-auth"))
judge = DOCTOR["judge"]
owner_step = DOCTOR["owner_step"]
CODERABBIT = "plugin:coderabbit:coderabbit"
GRAPHIFY = "plugin:graphify:graphify"
# Build the fake token from pieces so secret scanners see no literal.
FAKE_TOKEN = "not" + "-a-real-token"


def test_ok_report_has_no_problems() -> None:
    assert judge("state=ok\n", "proj-shipkit") == []


def test_each_server_needing_login_gets_its_own_owner_step() -> None:
    problems = judge(
        f"state=ok\nneeds={CODERABBIT}\nneeds={GRAPHIFY}\n", "proj-shipkit"
    )
    assert len(problems) == 2
    assert f'claude mcp login "{CODERABBIT}" --no-browser' in problems[0]
    assert "--project ray-manaloto/shipkit" in problems[0]
    # The native binary with the long-lived token variables removed, like container:rc.
    assert "env -u CLAUDE_CODE_OAUTH_TOKEN" in problems[1]


def test_silent_or_unreadable_probe_fails_closed() -> None:
    assert judge("", "proj-x")
    assert judge("state=unreadable\n", "proj-x")


def test_odd_server_name_is_not_placed_in_a_shell_line() -> None:
    step = owner_step("x; rm -rf /", "proj-x")
    assert "rm -rf" not in step
    assert "/mcp" in step


def test_odd_server_name_is_never_echoed_in_the_verdict() -> None:
    # A name read from guest files (shell metacharacters, terminal escapes) is reported by a fixed line only.
    hostile = "x$(touch /tmp/pwn)\x1b[2J"
    problems = judge(f"state=ok\nneeds={hostile}\n", "proj-x")
    assert len(problems) == 1
    assert "touch" not in problems[0]
    assert "\x1b" not in problems[0]
    assert "/mcp" in problems[0]


def test_expected_servers_are_the_policy_plugins() -> None:
    policy = (REPO_ROOT / "unix/home/.config/mise/assets/mcp-policy.json").read_text()
    for server in DOCTOR["EXPECTED"]:
        assert server.split(":")[1] in policy


def _probe(tmp_path, creds: dict | None, cache: dict | None) -> str:
    root = tmp_path / ".claude"
    root.mkdir()
    if creds is not None:
        (root / ".credentials.json").write_text(json.dumps(creds))
    if cache is not None:
        (root / "mcp-needs-auth-cache.json").write_text(json.dumps(cache))
    env = {"HOME": str(tmp_path), "CLAUDE_CONFIG_DIR": str(root), "PATH": os.defpath}
    return subprocess.run(
        [sys.executable, "-I", "-c", DOCTOR["probe_source"]()],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_probe_red_stub_login_and_flagged_cache_need_login(tmp_path) -> None:
    stub = {"serverName": GRAPHIFY, "accessToken": "", "discoveryState": {}}
    out = _probe(
        tmp_path,
        {"mcpOAuth": {f"{GRAPHIFY}|abc": stub}},
        {CODERABBIT: {"timestamp": 1}},
    )
    assert out.splitlines() == ["state=ok", f"needs={CODERABBIT}", f"needs={GRAPHIFY}"]


def test_probe_green_when_every_flagged_server_holds_a_token(tmp_path) -> None:
    done = {"serverName": GRAPHIFY, "accessToken": FAKE_TOKEN}
    other = {"serverName": CODERABBIT, "accessToken": FAKE_TOKEN}
    out = _probe(
        tmp_path,
        {"mcpOAuth": {f"{GRAPHIFY}|a": done, f"{CODERABBIT}|b": other}},
        {CODERABBIT: {"timestamp": 1}},
    )
    assert out == "state=ok\n"
    assert FAKE_TOKEN not in out


def test_probe_with_no_files_at_all_still_demands_the_expected_servers(
    tmp_path,
) -> None:
    out = _probe(tmp_path, None, None)
    assert out.splitlines() == ["state=ok", f"needs={CODERABBIT}", f"needs={GRAPHIFY}"]


def test_probe_bare_signed_name_clears_its_plugin_form(tmp_path) -> None:
    both = {
        f"{n}|h": {"serverName": n, "accessToken": FAKE_TOKEN}
        for n in ("coderabbit", "graphify")
    }
    out = _probe(tmp_path, {"mcpOAuth": both}, None)
    assert out == "state=ok\n"


def test_probe_same_tail_under_another_plugin_does_not_hide_the_expected_server(
    tmp_path,
) -> None:
    other = {
        "plugin:x:graphify|h": {
            "serverName": "plugin:x:graphify",
            "accessToken": FAKE_TOKEN,
        }
    }
    out = _probe(tmp_path, {"mcpOAuth": other}, None)
    assert f"needs={GRAPHIFY}" in out.splitlines()


def test_probe_non_object_credentials_are_unreadable(tmp_path) -> None:
    root = tmp_path / ".claude"
    root.mkdir()
    (root / ".credentials.json").write_text("[]")
    env = {"HOME": str(tmp_path), "CLAUDE_CONFIG_DIR": str(root), "PATH": os.defpath}
    out = subprocess.run(
        [sys.executable, "-I", "-c", DOCTOR["probe_source"]()],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out == "state=unreadable\n"


def test_probe_adds_a_flagged_server_that_is_not_expected(tmp_path) -> None:
    extra = "plugin:repowise:repowise"
    out = _probe(tmp_path, None, {extra: {}})
    assert f"needs={extra}" in out.splitlines()


def test_probe_unreadable_credentials_say_so(tmp_path) -> None:
    root = tmp_path / ".claude"
    root.mkdir()
    (root / ".credentials.json").write_text("{not json")
    env = {"HOME": str(tmp_path), "CLAUDE_CONFIG_DIR": str(root), "PATH": os.defpath}
    out = subprocess.run(
        [sys.executable, "-I", "-c", DOCTOR["probe_source"]()],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out == "state=unreadable\n"
