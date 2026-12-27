"""The decisions of the native-health runner and of its jq filters."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tasks/py/native_health.py"
_spec = importlib.util.spec_from_file_location("native_health", SCRIPT)
assert _spec is not None and _spec.loader is not None
nh: Any = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nh)

# The aube filter is the smallest: `errors` must be an empty list.
ROW = {
    "id": "x",
    "timeout_s": 20,
    "output": "json",
    "exit_codes": [0],
    "verdict": "aube_doctor",
    "severity": "fail",
}
KNOWN = {
    "finding": "errors=[0-9]+",
    "issue": "https://github.com/o/r/issues/1",
    "note": "n",
}


@pytest.mark.parametrize(
    ("script", "row", "passed", "text"),
    [
        ("echo '{\"errors\": []}'", {}, True, "PASS  x (exit 0"),
        ("echo '{\"errors\": [1, 2]}'", {}, False, "errors=2"),
        ("echo '{\"errors\": [1]}'", {"severity": "warn"}, True, "WARN  x"),
        (
            "echo '{\"errors\": [1]}'",
            {"known": [KNOWN]},
            True,
            "known https://github.com/o/r/issues/1: errors=1",
        ),
        (
            'echo \'{"errors": "none"}\'',
            {"known": [KNOWN]},
            False,
            "unrecognised-output",
        ),
        ("echo '{\"errors\": []}'; exit 3", {}, False, "exit-3"),
        ("echo oops", {}, False, "invalid-json"),
        ("echo '[]'", {}, False, "unrecognised-output"),
        (":", {}, False, "empty-output"),
        (
            "echo '{\"errors\": []}'",
            {"verdict": "no_such_filter"},
            False,
            "unrecognised-output",
        ),
    ],
)
def test_verdicts(script: str, row: dict, passed: bool, text: str) -> None:
    ok, lines = nh.check_row(ROW | {"argv": ["sh", "-c", script]} | row, nh.REPO)
    assert ok is passed
    assert text in lines


def test_missing_tool_fails() -> None:
    ok, lines = nh.check_row(ROW | {"argv": ["no-such-tool-1409"]}, nh.REPO)
    assert not ok and "missing-tool" in lines


def test_guest_run_forces_file_token_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", "0")
    monkeypatch.setattr(nh, "environment", lambda: "container")
    code, out, failure = nh.run(
        ["sh", "-c", 'printf "%s" "$AGY_CLI_FORCE_FILE_TOKEN_STORAGE"'], 10
    )
    assert (code, out, failure) == (0, "1", "")


def test_a_tool_outside_path_is_found_in_its_installer_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sanctioned launcher's PATH has no ~/.opencode/bin and no Hermes folder (#1413)."""
    tool = tmp_path / ".opencode/bin/installed-tool-1413"
    tool.parent.mkdir(parents=True)
    tool.write_text("#!/bin/sh\necho '{\"errors\": []}'\n", encoding="utf-8")
    tool.chmod(0o755)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    ok, lines = nh.check_row(ROW | {"argv": [tool.name]}, nh.REPO)
    assert ok, lines


def test_timeout_fails_and_ends_the_whole_group() -> None:
    started = time.monotonic()
    ok, lines = nh.check_row(
        ROW | {"timeout_s": 1, "argv": ["sh", "-c", "sleep 30 & sleep 30"]}, nh.REPO
    )
    assert not ok and "timeout-1s" in lines
    assert time.monotonic() - started < 10


def test_retry_runs_a_failed_command_once_more(tmp_path: Path) -> None:
    script = (
        f"test -e {tmp_path}/seen && echo '{{\"errors\": []}}'; touch {tmp_path}/seen"
    )
    ok, _ = nh.check_row(ROW | {"argv": ["sh", "-c", script], "retries": 1}, nh.REPO)
    assert ok


@pytest.mark.parametrize(
    ("listing", "text"),
    [
        (
            '[{"name": "a", "path": "/x"}, {"name": "b", "path": null}]',
            "b: not-installed",
        ),
        ("[]", "no-items"),
        ("oops", "no-items"),
    ],
)
def test_items_that_are_missing_fail(listing: str, text: str) -> None:
    row = ROW | {
        "argv": ["echo", '{"errors": []}'],
        "each": {"argv": ["echo", listing], "items": "."},
    }
    ok, lines = nh.check_row(row, nh.REPO)
    assert not ok and text in lines


def test_known_finding_fails_in_another_environment() -> None:
    row = ROW | {
        "argv": ["echo", '{"errors": [1]}'],
        "known": [KNOWN | {"environments": ["mac"]}],
    }
    assert nh.check_row(row, nh.REPO, "mac")[0]
    assert not nh.check_row(row, nh.REPO, "pc")[0]


def test_no_verdict_fails_a_warn_row() -> None:
    row = ROW | {"severity": "warn"}
    assert nh.check_row(row | {"argv": ["sh", "-c", "echo '{}'; exit 9"]}, nh.REPO)[0]
    for argv in (["no-such-tool-1409"], ["true"], ["echo", "text"]):
        assert not nh.check_row(row | {"argv": argv}, nh.REPO)[0]


def test_a_stopped_runner_ends_its_commands(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    code = (
        "import signal, sys; sys.path.insert(0, sys.argv[1]); import native_health as n;"
        "signal.signal(signal.SIGTERM, n.stop);"
        "n.run(['sh', '-c', 'echo $$ > ' + sys.argv[2] + '; exec sleep 60'], 60)"
    )
    argv = [sys.executable, "-B", "-c", code, str(SCRIPT.parent), str(pid_file)]
    runner = subprocess.Popen(argv)
    deadline = time.monotonic() + 10
    while not (pid_file.is_file() and pid_file.read_text().strip()):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    runner.terminate()
    assert runner.wait(10) == 128 + signal.SIGTERM
    child = int(pid_file.read_text())
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    raise AssertionError("the command outlived the runner")


def codex(status: str = "ok", overall: str = "ok", **fields: Any) -> dict:
    sandbox = {"approval policy": "Never", "filesystem sandbox": "unrestricted"}
    checks = {
        "sandbox.helpers": {
            "id": "sandbox.helpers",
            "status": "ok",
            "details": sandbox,
        },
        "state.rollout_db_parity": {
            "id": "state.rollout_db_parity",
            "category": "threads",
            "status": status,
        }
        | fields,
    }
    return {"schemaVersion": 1, "overallStatus": overall, "checks": checks}


CAPPED = {"rollout DB scan cap reached": "true", "rollout DB missing active rows": "0"}
PARITY = "threads/state.rollout_db_parity"
DOCUMENT = {
    "type": "document",
    "path": "/h/.config/opencode/opencode.json",
    "info": {"a": 1},
}
CLAUDE = {"success": True, "manifest": {"errors": [], "warnings": []}, "contents": []}
CLAUDE_SKILLS_CLEAN = {
    "success": True,
    "manifest": None,
    "contents": [],
    "strict": True,
    "target": "skills",
}
SKILL = {"file": "/s/demo/SKILL.md", "errors": [], "warnings": [{"path": "name"}]}
AGY = {"name": "p", "findings": [{"severity": "note", "file": "f"}]}
UNKNOWN = ["unrecognised-output"]


@pytest.mark.parametrize(
    ("verdict", "output", "findings"),
    [
        ("codex_doctor", codex(), []),
        (
            "codex_doctor",
            codex("warning", details=CAPPED),
            [f"{PARITY}=warning(scan-capped)"],
        ),
        (
            "codex_doctor",
            codex("warning", details=CAPPED | {"rollout DB missing active rows": "2"}),
            [f"{PARITY}=warning"],
        ),
        ("codex_doctor", codex("broken"), [f"{PARITY}=broken"]),
        ("codex_doctor", codex(overall="fail"), ["unexplained-failure"]),
        ("codex_doctor", codex(overall="error"), ["overallStatus"]),
        ("codex_doctor", codex() | {"checks": {}}, ["checks"]),
        ("claude_validate", CLAUDE, []),
        ("claude_skills", CLAUDE, []),
        ("claude_skills", CLAUDE_SKILLS_CLEAN, []),
        ("claude_validate", CLAUDE_SKILLS_CLEAN, UNKNOWN),
        ("claude_validate", {"success": True}, UNKNOWN),
        ("claude_skills", {"success": True}, UNKNOWN),
        ("claude_validate", {"success": True, "manifest": {"errors": []}}, UNKNOWN),
        ("claude_skills", {"success": True, "manifest": None}, UNKNOWN),
        ("claude_validate", {"success": True, "contents": []}, UNKNOWN),
        ("claude_skills", {"success": True, "contents": []}, UNKNOWN),
        ("claude_validate", CLAUDE | {"contents": {}}, UNKNOWN),
        ("claude_skills", CLAUDE_SKILLS_CLEAN | {"contents": "none"}, UNKNOWN),
        ("claude_validate", CLAUDE | {"manifest": "bad"}, UNKNOWN),
        ("claude_skills", CLAUDE_SKILLS_CLEAN | {"manifest": []}, UNKNOWN),
        ("claude_validate", CLAUDE | {"manifest": {}}, UNKNOWN),
        ("claude_validate", CLAUDE | {"contents": ["bad"]}, UNKNOWN),
        ("claude_skills", CLAUDE_SKILLS_CLEAN | {"contents": [1]}, UNKNOWN),
        ("claude_skills", CLAUDE_SKILLS_CLEAN | {"contents": [{}]}, UNKNOWN),
        ("claude_validate", CLAUDE | {"contents": [SKILL | {"errors": "x"}]}, UNKNOWN),
        (
            "claude_skills",
            CLAUDE_SKILLS_CLEAN | {"contents": [SKILL | {"errors": "x"}]},
            UNKNOWN,
        ),
        (
            "claude_skills",
            CLAUDE_SKILLS_CLEAN | {"contents": [SKILL | {"file": 123, "warnings": []}]},
            UNKNOWN,
        ),
        ("claude_validate", CLAUDE | {"manifest": {"errors": ["bad"]}}, UNKNOWN),
        (
            "claude_skills",
            CLAUDE_SKILLS_CLEAN | {"contents": [SKILL | {"warnings": ["bad"]}]},
            UNKNOWN,
        ),
        ("claude_validate", [], UNKNOWN),
        ("claude_skills", [], UNKNOWN),
        ("claude_validate", CLAUDE | {"success": False}, ["unexplained-failure"]),
        (
            "claude_validate",
            CLAUDE
            | {
                "success": False,
                "manifest": {
                    "errors": [],
                    "warnings": [{"path": "metadata.description", "message": "warn"}],
                },
            },
            [],
        ),
        ("claude_validate", CLAUDE | {"manifest": {"errors": "x"}}, UNKNOWN),
        (
            "claude_validate",
            CLAUDE | {"directory": {"findings": [{"severity": "fatal"}]}},
            UNKNOWN,
        ),
        ("claude_validate", CLAUDE | {"directory": "bad"}, UNKNOWN),
        ("claude_validate", CLAUDE | {"directory": {"findings": "bad"}}, UNKNOWN),
        (
            "claude_validate",
            CLAUDE
            | {
                "directory": {
                    "findings": [
                        {
                            "code": "dir-block",
                            "blocking": True,
                            "severity": "warning",
                        }
                    ]
                }
            },
            ["dir-block=error"],
        ),
        (
            "claude_validate",
            CLAUDE
            | {
                "manifest": {
                    "errors": [
                        {
                            "path": "plugins[0].name",
                            "message": "Plugin name claude-x is reserved (raw secret /tmp/p)",
                        }
                    ],
                    "warnings": [],
                }
            },
            ["plugins[0].name=reserved-name"],
        ),
        ("claude_validate", CLAUDE | {"contents": [SKILL]}, []),
        (
            "claude_skills",
            CLAUDE_SKILLS_CLEAN | {"contents": [SKILL]},
            ["demo/SKILL.md: name=warning"],
        ),
        (
            "claude_validate",
            CLAUDE | {"contents": [SKILL | {"errors": [{"path": "name"}]}]},
            ["demo/SKILL.md: name=error"],
        ),
        ("agy_validate", AGY, []),
        ("agy_validate", AGY | {"name": None}, UNKNOWN),
        (
            "agy_validate",
            AGY | {"findings": [{"severity": "fatal", "file": "f"}]},
            ["f=fatal"],
        ),
        ("agy_source", [{"name": "code-review"}], UNKNOWN),
        (
            "agy_source",
            [
                {"name": "gmail", "source": "antigravity"},
                {"name": "skills", "source": "claude-code"},
            ],
            [],
        ),
        ("opencode_config", [DOCUMENT], []),
        ("opencode_config", [DOCUMENT | {"path": None}], ["no-config-document"]),
        ("opencode_config", [DOCUMENT | {"info": {}}], ["config-ignored"]),
        ("dcg_opencode", {"checks": []}, ["opencode_plugin=null"]),
        ("mbx_doctor", {"checks": [{"name": "cargo", "severity": "pass"}]}, []),
        ("tailscale_status", {"BackendState": "Running", "Health": []}, []),
        (
            "tailscale_status",
            {"BackendState": "Stopped", "Health": ["x"]},
            ["BackendState=Stopped", "Health=1"],
        ),
    ],
)
def test_json_filters(verdict: str, output: Any, findings: list[str]) -> None:
    found, failure = nh.judge(verdict, json.dumps(output), "json", nh.REPO)
    assert (found or ([failure] if failure else [])) == findings


@pytest.mark.parametrize(
    ("verdict", "output", "findings"),
    [
        (
            "claude_doctor",
            "Claude Code doctor\nRunning: native\nNo installation issues found.",
            [],
        ),
        ("apm_doctor", "| git | [+] | x |\n| network            | [+]    | y |", []),
        ("apm_doctor", "Environment Diagnostics", UNKNOWN),
        ("hermes_config", "  Config version: 54 ✓", []),
        ("agy_login", "Signed in as user@example.invalid (Google OAuth).\n", []),
        ("agy_login", "Signed in as user@example.invalid.\n", []),
        ("agy_login", "Error: not signed in\n", UNKNOWN),
    ],
)
def test_text_filters(verdict: str, output: str, findings: list[str]) -> None:
    assert nh.judge(verdict, output, "text", nh.REPO) == (findings, "")


@pytest.mark.parametrize(
    ("finding", "passes"),
    [
        ("reachability/network.provider_reachability=fail", True),
        ("websocket/network.websocket_reachability=warning", True),
        ("auth/auth.credentials=fail", False),
        ("websocket/other=fail", False),
    ],
)
def test_codex_network_findings_only_warn(finding: str, *, passes: bool) -> None:
    rows = json.loads((nh.REPO / nh.TABLE).read_text(encoding="utf-8"))["rows"]
    known = next(r["known"] for r in rows if r["id"] == "codex-doctor")
    assert any(re.fullmatch(k["finding"], finding) for k in known) == passes
