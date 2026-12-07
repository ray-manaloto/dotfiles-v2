"""Guest agents are reachable: launcher command, doctor judgement, known_hosts refresh (container:rc, G39)."""

from __future__ import annotations

import os
import pty
import runpy
import subprocess
from pathlib import Path

import pytest
from test_container_up_preflight import REPO_ROOT

RC = REPO_ROOT / "tasks/container/rc"
DOCTOR = runpy.run_path(str(REPO_ROOT / "tasks/doctor/guest-agent-rc"))
HOSTKEY = runpy.run_path(str(REPO_ROOT / "tasks/container/hostkey"))
KEY_A = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
)
KEY_B = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
)


def test_launch_names_the_session_and_registers_remote_control() -> None:
    result = subprocess.run(
        [str(RC)],
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": "/usr/bin:/bin",
            "usage_project": "ray-manaloto/Skills",
            "usage_dry_run": "true",
            "usage_prompt": "do the thing; rm -rf x",
        },
    )
    assert result.returncode == 0, result.stderr
    line = result.stdout
    assert "--name skills-claude --remote-control skills-claude" in line
    assert "env -u CLAUDE_CODE_OAUTH_TOKEN" in line
    assert ".local/bin/claude" in line
    assert "do\\ the\\ thing" in line  # the prompt stays one quoted word


@pytest.mark.parametrize("name", ["", "bad name", "a;b", "-x"])
def test_launch_rejects_unsafe_names(name: str) -> None:
    result = subprocess.run(
        [str(RC)],
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": "/usr/bin:/bin",
            "usage_project": "ray-manaloto/x",
            "usage_dry_run": "true",
            "usage_name": name or "-",
        },
    )
    assert result.returncode == 1
    assert "--name" in result.stderr


def test_doctor_judges_reachability() -> None:
    judge = DOCTOR["judge"]
    assert judge("") == ("no live agent", [])
    summary, problems = judge("agent|a|yes|yes\n")
    assert problems == [] and "registered for remote control" in summary
    _, problems = judge(
        "agent|hand-rolled|no|no\n"
    )  # known bad: started without the flag
    assert len(problems) == 1 and "without --remote-control" in problems[0]
    _, problems = judge("agent|a|yes|no\n")
    assert len(problems) == 1 and "full-scope" in problems[0]


def test_hostkey_decisions() -> None:
    decide = HOSTKEY["decide"]
    assert decide({KEY_A}, KEY_A, False) == "current"
    assert decide(set(), KEY_A, False) == "add"
    assert decide({KEY_B}, KEY_A, True) == "replace"
    assert decide({KEY_B}, KEY_A, False) == "refuse"
    assert (
        decide({"ssh-rsa AAAA"}, KEY_A, False) == "add"
    )  # another key type is no conflict


def _run_hostkey(
    monkeypatch: pytest.MonkeyPatch, known_hosts: Path, *, recreated: bool
) -> int:
    monkeypatch.setitem(
        HOSTKEY["main"].__globals__, "guest_public_key", lambda *_: KEY_A
    )
    for key, value in {
        "usage_project": "ray-manaloto/x",
        "usage_known_hosts": str(known_hosts),
        "usage_recreated": "true" if recreated else "false",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("sys.argv", ["hostkey"])
    return HOSTKEY["main"]()


def test_hostkey_recreated_guest_is_refreshed_and_stale_one_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text(f"proj-x-pc {KEY_B}\nother-host {KEY_B}\n")
    assert _run_hostkey(monkeypatch, known_hosts, recreated=False) == 1  # refused
    assert KEY_B in known_hosts.read_text() and KEY_A not in known_hosts.read_text()
    assert _run_hostkey(monkeypatch, known_hosts, recreated=True) == 0  # replaced
    text = known_hosts.read_text()
    assert f"proj-x-pc {KEY_A}" in text and f"proj-x-pc {KEY_B}" not in text
    assert f"other-host {KEY_B}" in text  # other hosts untouched


def test_container_rc_passes_selected_host_to_guest_mcp_auth(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "mise.log"
    fake_mise = bin_dir / "mise"
    fake_mise.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' "$*" >> "$RC_MISE_LOG"\n'
        'case "$*" in\n'
        '  *"doctor:guest-mcp-auth"*)\n'
        "    printf 'proj-skills: ok\\nproject guests=1 needing mcp login=0\\n'\n"
        "    ;;\n"
        "esac\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_mise.chmod(0o755)
    master, slave = pty.openpty()
    try:
        result = subprocess.run(
            [str(RC)],
            stdin=slave,
            stdout=slave,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
            check=False,
            env={
                "PATH": f"{bin_dir}{os.pathsep}/usr/bin:/bin",
                "RC_MISE_LOG": str(log),
                "usage_project": "ray-manaloto/Skills",
                "usage_host": "alternate",
                "usage_target": "pc",
                "usage_dry_run": "false",
            },
        )
    finally:
        os.close(slave)
        os.close(master)
    assert result.returncode == 0, result.stderr
    calls = log.read_text(encoding="utf-8").splitlines()
    mcp_calls = [line for line in calls if "doctor:guest-mcp-auth" in line]
    assert len(mcp_calls) == 1, calls
    assert "--host alternate" in mcp_calls[0]
    assert "--guest proj-skills" in mcp_calls[0]
