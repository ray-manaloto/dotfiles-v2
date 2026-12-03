"""Exercise the project doctor command with a disposable terminal inventory."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("agent", "screen", "cwd_exists", "rc", "finding"),
    [
        ("codex", "ready", True, 0, ""),
        (
            "codex",
            "• Hook failed\n  └ No such file or directory (os error 2)",
            False,
            1,
            "hook failed",
        ),
        ("codex", "ready", False, 1, "close the landed tab"),
        (
            "codex",
            "• Hook failed: plugin contents changed",
            True,
            1,
            "restart this tab",
        ),
        ("claude-code", "  ⎿ PreToolUse:Bash hook error", True, 1, "hook failed"),
        ("codex", "Context 15% left", True, 0, "context 15% left"),
        ("codex", "Context 16% left", True, 0, ""),
        ("antigravity", "Neon | ctx 450k/~500k (90% · 50k left)", True, 0, "90% used"),
        ("antigravity", "Neon | ctx 89% | q:5%", True, 0, ""),
        ("antigravity", "Context 1% left", True, 0, ""),
        ("codex", "Neon | ctx 99%", True, 0, ""),
        ("codex", "Investigate the text 'Hook failed' in this report", True, 0, ""),
        ("codex", "", True, 1, "screen unavailable"),
    ],
)
def test_doctor_tab(tmp_path, agent, screen, cwd_exists, rc, finding):
    harness = {"codex": "codex", "antigravity": "agy", "claude-code": "claude"}[agent]
    quota = {
        "probe_ok": True,
        "windows": [{"label": "Weekly", "remaining_percent": 24}],
    }
    row = {
        "state": "live",
        "agent": agent,
        "address": "t1",
        "where": "space / reviewer",
        "cwd": str(tmp_path if cwd_exists else tmp_path / "landed"),
    }
    (tmp_path / "ls").write_text(json.dumps({"terminals": [row]}))
    (tmp_path / "read").write_text(screen)
    (tmp_path / "quota").write_text(
        json.dumps({"readings": [{"harness": harness, "quota": quota}]})
    )
    for name, file in (("hc", '"$1"'), ("mise", "quota")):
        binary = tmp_path / name
        binary.write_text(f'#!/bin/sh\ncd "$FIXTURE" && /bin/cat {file}\n')
        binary.chmod(0o755)
    env = dict(
        os.environ,
        PATH=str(tmp_path),
        FIXTURE=str(tmp_path),
        CI="",
        DOTFILES_DOCTOR_SCOPE="",
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", "tasks/py/doctor_checks.py", "agent-tab-health"],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == rc, output
    assert f"{harness} Weekly quota 24.0% left" in output
    if finding:
        assert "reviewer (t1)" in output and finding in output
    else:
        assert "reviewer (t1)" not in output
