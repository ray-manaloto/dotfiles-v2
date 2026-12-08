"""The managed Claude statusline caches subscription rate limits for agent-tab-health."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATUSLINE = ROOT / "unix/home/.claude/statusline.sh"
sys.path.insert(0, str(ROOT / "unix/home/.config/mise/lib"))

from fleet import tab_health  # noqa: E402

# macOS ships /bin/bash 3.2 (no printf %()T); Linux hosts run bash 5.
BASHES = sorted({p for p in ("/bin/bash", shutil.which("bash")) if p})
pytestmark = pytest.mark.skipif(not shutil.which("jq"), reason="statusline needs jq")


def _payload(five: float = 12.5, week: float = 40) -> dict:
    now = int(time.time())
    return {
        "model": {"display_name": "Opus"},
        "session_id": "s" + "-not-a-real-id",
        "rate_limits": {
            "five_hour": {"used_percentage": five, "resets_at": now + 3600},
            "seven_day": {"used_percentage": week, "resets_at": now + 86400},
        },
    }


def _render(bash: str, home: Path, payload: dict) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [bash, str(STATUSLINE)],
        input=json.dumps(payload),
        # Pin XDG_CACHE_HOME to the tmp home: the statusline honours it, and
        # the ambient env must not leak the real cache dir into the test.
        env={
            **os.environ,
            "HOME": str(home),
            "XDG_CACHE_HOME": str(home / ".cache"),
        },
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )


@pytest.mark.parametrize("bash", BASHES)
def test_payload_with_rate_limits_writes_usage_file(bash, tmp_path, monkeypatch):
    _render(bash, tmp_path, _payload(week=93))
    path = tmp_path / ".cache/claude-usage.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert set(data) == {"five_hour", "seven_day", "written_at", "written_at_unix_ns"}
    assert data["seven_day"]["used_percentage"] == 93
    assert abs(data["written_at_unix_ns"] / 1e9 - time.time()) < 60
    # Repo timestamp form: YYYYmmddTHHMMSS.NNNNNNNNN±HHMM, matching the ns field.
    stamp = data["written_at"]
    assert len(stamp) == 30 and stamp[15] == "." and stamp[16:25].isdigit()
    assert stamp[16:25] == str(data["written_at_unix_ns"])[-9:]
    assert "not-a-real-id" not in path.read_text(encoding="utf-8")
    assert not list(path.parent.glob("*.tmp.*"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / ".cache"))
    rows, warnings = tab_health.claude_quota()
    assert len(rows) == 2
    assert warnings == [
        "claude Weekly quota 7.0% left; check capacity before assigning reviews"
    ]


@pytest.mark.parametrize("bash", BASHES)
def test_payload_without_rate_limits_leaves_file_untouched(bash, tmp_path):
    path = tmp_path / ".cache/claude-usage.json"
    path.parent.mkdir()
    path.write_text("previous\n", encoding="utf-8")
    payload = _payload()
    del payload["rate_limits"]
    _render(bash, tmp_path, payload)
    payload["rate_limits"] = {"five_hour": {"used_percentage": "n/a"}}
    _render(bash, tmp_path, payload)
    assert path.read_text(encoding="utf-8") == "previous\n"


@pytest.mark.parametrize("bash", BASHES)
def test_unchanged_values_are_not_rewritten_within_a_minute(bash, tmp_path):
    path = tmp_path / ".cache/claude-usage.json"
    # One payload for both renders: _payload() derives resets_at from the clock,
    # so building it twice can cross a second boundary and change the values.
    payload = _payload()
    _render(bash, tmp_path, payload)
    first = path.read_text(encoding="utf-8")
    _render(bash, tmp_path, payload)
    assert path.read_text(encoding="utf-8") == first
    payload["rate_limits"]["five_hour"]["used_percentage"] = 50
    _render(bash, tmp_path, payload)
    assert json.loads(path.read_text(encoding="utf-8"))["five_hour"] == {
        "used_percentage": 50,
        "resets_at": json.loads(first)["five_hour"]["resets_at"],
    }


@pytest.mark.parametrize("bash", BASHES)
def test_stale_file_is_refreshed_and_stale_file_warns(bash, tmp_path, monkeypatch):
    path = tmp_path / ".cache/claude-usage.json"
    _render(bash, tmp_path, _payload())
    data = json.loads(path.read_text(encoding="utf-8"))
    data["written_at_unix_ns"] -= 20 * 60 * 10**9
    path.write_text(json.dumps(data, separators=(",", ":")) + "\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / ".cache"))
    _, warnings = tab_health.claude_quota()
    assert any(w.startswith("claude quota stale") for w in warnings), warnings
    _render(bash, tmp_path, _payload())
    assert tab_health.claude_quota()[1] == []
