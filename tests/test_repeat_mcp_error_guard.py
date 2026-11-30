"""repeat-mcp-error-guard: blocks the 3rd identical error-like MCP result per session and agent."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / "unix/home/.config/mise/assets/hooks/repeat-mcp-error-guard.py"
FRAGMENT = REPO / "unix/home/.config/mise/assets/claude/repeat-error-hooks.json"
# The exact repowise result subagents looped on: valid JSON, no isError flag.
REPOWISE_UNKNOWN = {
    "result": {
        "directive": {"status": "unknown", "headline": "This change touches no files."},
        "impacted_tests": {
            "status": "no_index",
            "summary": "No indexed repository; run `repowise init`.",
        },
    }
}


def _call(state: Path, payload: object, raw: str | None = None) -> dict:
    env = {**os.environ, "REPEAT_MCP_ERROR_GUARD_STATE_DIR": str(state)}
    out = subprocess.run(
        [sys.executable, "-I", "-B", str(HOOK)],
        input=raw if raw is not None else json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        check=True,
    ).stdout
    return json.loads(out)


def _payload(
    response: object,
    *,
    tool: str = "mcp__plugin_repowise_repowise__get_change_risk",
    agent: str = "a1",
    **extra: object,
) -> dict:
    return {
        "session_id": "s1",
        "agent_id": agent,
        "tool_name": tool,
        "tool_input": {},
        "tool_response": response,
        **extra,
    }


def test_third_identical_error_blocks(tmp_path: Path) -> None:
    p = _payload(REPOWISE_UNKNOWN)
    assert _call(tmp_path, p) == {}
    assert _call(tmp_path, p) == {}
    third = _call(tmp_path, p)
    assert third["decision"] == "block"
    assert "3 times" in third["reason"]
    assert _call(tmp_path, p)["decision"] == "block"


def test_iserror_flag_counts(tmp_path: Path) -> None:
    p = _payload({"isError": True, "content": [{"type": "text", "text": "boom"}]})
    assert [bool(_call(tmp_path, p)) for _ in range(3)] == [False, False, True]


def test_green_results_and_other_tools_never_block(tmp_path: Path) -> None:
    ok = _payload({"result": {"directive": {"status": "ok"}}})
    assert all(_call(tmp_path, ok) == {} for _ in range(5))
    bash = _payload(REPOWISE_UNKNOWN, tool="Bash")
    assert all(_call(tmp_path, bash) == {} for _ in range(5))


def test_different_input_agent_or_session_is_a_fresh_count(tmp_path: Path) -> None:
    p = _payload(REPOWISE_UNKNOWN)
    _call(tmp_path, p)
    _call(tmp_path, p)
    assert _call(tmp_path, _payload(REPOWISE_UNKNOWN, agent="a2")) == {}
    assert _call(tmp_path, {**p, "session_id": "s2"}) == {}
    assert _call(tmp_path, {**p, "tool_input": {"revspec": "HEAD"}}) == {}
    assert _call(tmp_path, p)["decision"] == "block"


def test_fails_open_on_garbage(tmp_path: Path) -> None:
    assert _call(tmp_path, None, raw="not json") == {}
    assert _call(tmp_path, None, raw="[1]") == {}
    assert _call(tmp_path, {"tool_name": 7}) == {}


def test_fragment_keeps_existing_post_tool_use_hooks_and_the_guard() -> None:
    # mise's JSON merge replaces arrays, so the fragment must carry every live PostToolUse entry.
    entries = json.loads(FRAGMENT.read_text(encoding="utf-8"))["hooks"]["PostToolUse"]
    commands = [h["command"] for e in entries for h in e["hooks"]]
    assert any("hook-augment" in c for c in commands)
    assert any("jouet hook claude post-tool-use" in c for c in commands)
    assert any("jouet hook claude post-edit" in c for c in commands)
    guard = [e for e in entries if "repeat-mcp-error-guard.py" in json.dumps(e)]
    assert len(guard) == 1 and guard[0]["matcher"] == "mcp__.*"


def test_status_payloads_with_failed_or_null_error_are_not_errors(
    tmp_path: Path,
) -> None:
    poll = _payload(
        {
            "status": "running",
            "failed": 0,
            "error": None,
            "note": "file not found in cache",
        }
    )
    assert all(_call(tmp_path, poll) == {} for _ in range(5))


def test_a_success_between_errors_resets_the_run(tmp_path: Path) -> None:
    bad = _payload(REPOWISE_UNKNOWN)
    ok = _payload({"result": {"directive": {"status": "ok"}}}, tool="mcp__x__y")
    _call(tmp_path, bad)
    _call(tmp_path, bad)
    assert _call(tmp_path, ok) == {}
    assert _call(tmp_path, bad) == {}
    assert _call(tmp_path, bad) == {}
    assert _call(tmp_path, bad)["decision"] == "block"


def test_error_key_and_leading_error_text_count(tmp_path: Path) -> None:
    keyed = _payload({"result": {"error": "Repository not found: /x"}})
    assert [bool(_call(tmp_path, keyed)) for _ in range(3)] == [False, False, True]
    text = _payload("Error: connection refused", tool="mcp__x__z")
    assert [bool(_call(tmp_path, text)) for _ in range(3)] == [False, False, True]
