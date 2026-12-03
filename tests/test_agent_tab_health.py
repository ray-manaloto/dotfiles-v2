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
        ("antigravity", "Neon | ctx 1.2M/~2.0M (92% · 160k left)", True, 0, "92% used"),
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


def test_doctor_tab_missing_hc(tmp_path: Path) -> None:
    env = dict(
        os.environ,
        PATH=str(tmp_path),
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
    assert result.returncode == 0, output
    assert "WARN agent-tab-health: Herdr hc unavailable" in output
    assert "Herdr hc unavailable; skipped live tab inspection" in output


def test_weekly_quota_skips_malformed_remaining_percent(tmp_path: Path) -> None:
    (tmp_path / "ls").write_text(json.dumps({"terminals": []}), encoding="utf-8")
    (tmp_path / "quota").write_text(
        json.dumps(
            {
                "readings": [
                    {
                        "harness": "codex",
                        "quota": {
                            "probe_ok": True,
                            "windows": [
                                {"label": "Weekly", "remaining_percent": None},
                            ],
                        },
                    },
                    {
                        "harness": "agy",
                        "quota": {
                            "probe_ok": True,
                            "windows": [
                                {"label": "Weekly", "remaining_percent": 12},
                            ],
                        },
                    },
                    {
                        "harness": "claude",
                        "quota": {
                            "probe_ok": True,
                            "windows": [
                                {"label": "Weekly", "remaining_percent": 80},
                            ],
                        },
                    },
                ]
            }
        ),
        encoding="utf-8",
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
    assert result.returncode == 0, output
    assert (
        "WARN agent-tab-health: codex Weekly quota unavailable; inspect env:quota"
        in output
    )
    assert "WARN agent-tab-health: agy Weekly quota 12.0% left" in output


@pytest.mark.parametrize(
    ("env_var", "value"),
    [("CI", "1"), ("DOTFILES_DOCTOR_SCOPE", "repo")],
)
def test_doctor_tab_skips_under_ci_and_repo_scope(
    tmp_path: Path, env_var: str, value: str
) -> None:
    env = dict(os.environ, PATH=str(tmp_path))
    env.pop("CI", None)
    env.pop("DOTFILES_DOCTOR_SCOPE", None)
    env[env_var] = value
    result = subprocess.run(
        [sys.executable, "-I", "-B", "tasks/py/doctor_checks.py", "agent-tab-health"],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "WARN" not in output
    assert "live agent tabs not probed" in output
