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


VM_RC = REPO_ROOT / "tasks/vm/rc"


def _vm_rc(env: dict[str, str], **kwargs):
    return subprocess.run(
        [str(VM_RC)],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin", **env},
        **kwargs,
    )


def test_vm_launch_defaults_to_vm_claude_and_shares_the_container_command() -> None:
    result = _vm_rc({"usage_dry_run": "true", "usage_prompt": "a b; c"})
    assert result.returncode == 0, result.stderr
    assert "--name vm-claude --remote-control vm-claude" in result.stdout
    assert (
        "env -u CLAUDE_CODE_OAUTH_TOKEN -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN"
        in result.stdout
    )
    assert r"a\ b\;\ c" in result.stdout
    # D103: one launcher. The command line is the container launcher's, minus the project plumbing.
    container = subprocess.run(
        [str(RC)],
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": "/usr/bin:/bin",
            "usage_project": "ray-manaloto/x",
            "usage_name": "vm-claude",
            "usage_dry_run": "true",
            "usage_prompt": "a b; c",
        },
    )
    assert result.stdout.splitlines()[-1] == container.stdout.splitlines()[-1]


@pytest.mark.parametrize("name", ["bad name", "a;b", "-x"])
def test_vm_launch_rejects_unsafe_names(name: str) -> None:
    result = _vm_rc({"usage_dry_run": "true", "usage_name": name})
    assert result.returncode == 1 and "vm:rc: --name" in result.stderr


def test_vm_launch_that_cannot_probe_the_vm_exits_1_not_2(tmp_path: Path) -> None:
    fake_mise = tmp_path / "bin/mise"
    fake_mise.parent.mkdir()
    fake_mise.write_text("#!/bin/sh\nexit 1\n")  # VM stopped: every vm:shell fails
    fake_mise.chmod(0o755)
    master, slave = pty.openpty()
    try:
        result = subprocess.run(
            [str(VM_RC)],
            stdin=slave,
            stdout=slave,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            env={"PATH": f"{fake_mise.parent}:/usr/bin:/bin"},
        )
    finally:
        os.close(master)
        os.close(slave)
    assert result.returncode == 1 and "vm:up" in result.stderr


def test_vm_launch_needs_a_tty() -> None:
    result = _vm_rc({}, stdin=subprocess.DEVNULL)
    assert result.returncode == 1 and "needs a TTY" in result.stderr


@pytest.mark.parametrize(("login_rc", "expected"), [("1", 2), ("4", 1), ("2", 1)])
def test_vm_launch_exit_2_only_for_a_parsed_not_logged_in_verdict(
    tmp_path: Path, login_rc: str, expected: int
) -> None:
    fake_mise = tmp_path / "bin/mise"
    fake_mise.parent.mkdir()
    # the VM answers the prerequisite probe, but the login probe fails: a token-only login
    fake_mise.write_text(
        '#!/bin/sh\ncase "$*" in *"command -v jq"*) exit 0;; esac\nexit "${LOGIN_RC:-1}"\n'
    )
    fake_mise.chmod(0o755)
    master, slave = pty.openpty()
    try:
        result = subprocess.run(
            [str(VM_RC)],
            stdin=slave,
            stdout=slave,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            env={"PATH": f"{fake_mise.parent}:/usr/bin:/bin", "LOGIN_RC": login_rc},
        )
    finally:
        os.close(master)
        os.close(slave)
    assert result.returncode == expected
    assert "exec " not in result.stderr  # never launched
    if expected == 2:
        assert "mise run vm:shell" in result.stderr and "auth login" in result.stderr
    else:
        assert "could not read" in result.stderr and "auth login" not in result.stderr


def test_vm_doctor_probe_judges_a_macos_agent_through_ps(tmp_path: Path) -> None:
    """No /proc on macOS: the probe reads `ps`, and still ignores a process that is not claude."""
    import json
    import sys

    sessions = tmp_path / ".claude/sessions"
    sessions.mkdir(parents=True)
    sleeper = "import time; time.sleep(30)"
    # argv[0] is `claude`, so ps (and /proc on Linux) shows a Claude agent started with --remote-control.
    agent = subprocess.Popen(
        ["claude", "-c", sleeper, "--remote-control"], executable=sys.executable
    )
    other = subprocess.Popen(["-c", sleeper], executable=sys.executable)
    # the flag only counts before `--`: a prompt that mentions it must not make the agent look reachable
    prompt = subprocess.Popen(
        ["claude", "-c", sleeper, "--", "--remote-control"], executable=sys.executable
    )
    try:
        for pid, name in (
            (agent.pid, "vm-claude"),
            (other.pid, "not-claude"),
            (prompt.pid, "prompted"),
        ):
            (sessions / f"{pid}.json").write_text(
                json.dumps(
                    {
                        "pid": pid,
                        "kind": "interactive",
                        "name": name,
                        "bridgeSessionId": "b",
                    }
                )
            )
        done = subprocess.run(
            [sys.executable, "-I", "-c", DOCTOR["PROBE"]],
            env={"HOME": str(tmp_path)},
            capture_output=True,
            text=True,
            check=True,
        )
    finally:
        agent.kill()
        other.kill()
        prompt.kill()
    assert sorted(done.stdout.splitlines()) == [
        "agent|prompted|no|yes",
        "agent|vm-claude|yes|yes",
    ]


def test_vm_is_inspected_through_tart() -> None:
    command = DOCTOR["guest_command"]("dotfiles-v2-macos")
    assert command[:3] == ["tart", "exec", "dotfiles-v2-macos"]
    assert DOCTOR["guest_command"]("proj-x")[0] == "ssh"
