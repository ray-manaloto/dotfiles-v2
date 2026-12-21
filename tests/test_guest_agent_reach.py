"""Guest agents are reachable: launcher command, doctor judgement, known_hosts refresh (container:rc, G39)."""

from __future__ import annotations

import json
import os
import pty
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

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
    assert '"${HOME}/.local/bin/claude"' in line
    assert "-- 'do the thing; rm -rf x'" in line  # the prompt stays one quoted word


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
VM_SHELL = REPO_ROOT / "tasks/vm/shell"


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
    assert '"${HOME}/.local/bin/claude"' in result.stdout
    assert "-- 'a b; c'" in result.stdout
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


@pytest.mark.parametrize(
    "prompt",
    ["=ls", "=== check", "~root", "~/dev", "it's $HOME; rm -rf x"],
)
def test_vm_launch_quotes_zsh_metacharacters_literally(
    tmp_path: Path, prompt: str
) -> None:
    result = _vm_rc({"usage_dry_run": "true", "usage_prompt": prompt})
    assert result.returncode == 0, result.stderr
    launch_line = result.stdout.splitlines()[-1]
    _, quoted = launch_line.split(" -- ", 1)
    shells = ["/bin/bash"]
    if Path("/bin/zsh").is_file():
        shells.append("/bin/zsh")
    for shell in shells:
        done = subprocess.run(
            [shell, "-lc", f"printf '%s' {quoted}"],
            capture_output=True,
            text=True,
            check=True,
            env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        )
        assert done.stdout == prompt, (shell, prompt, quoted)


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


@pytest.mark.parametrize(
    ("login_rc", "expected"), [("42", 2), ("1", 1), ("3", 1), ("5", 1), ("127", 1)]
)
def test_vm_launch_exit_2_only_for_a_parsed_not_logged_in_verdict(
    tmp_path: Path, login_rc: str, expected: int
) -> None:
    fake_mise = tmp_path / "bin/mise"
    fake_mise.parent.mkdir()
    # the VM answers the prerequisite probe, and the login probe exits with LOGIN_RC.
    fake_mise.write_text(
        '#!/bin/sh\ncase "$*" in *"command -v jq"*) exit 0;; esac\nexit "${LOGIN_RC:-42}"\n'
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
        assert (
            "mise run vm:shell --tty" in result.stderr and "auth login" in result.stderr
        )
    else:
        assert "could not read" in result.stderr and "auth login" not in result.stderr


@pytest.mark.parametrize(("login_rc", "expected"), [("42", 2), ("1", 1), ("3", 1)])
def test_container_rc_exit_2_only_for_a_parsed_not_logged_in_verdict(
    tmp_path: Path, login_rc: str, expected: int
) -> None:
    fake_mise = tmp_path / "bin/mise"
    fake_mise.parent.mkdir()
    fake_mise.write_text('#!/bin/sh\nexit "${LOGIN_RC:-42}"\n')
    fake_mise.chmod(0o755)
    master, slave = pty.openpty()
    try:
        result = subprocess.run(
            [str(RC)],
            stdin=slave,
            stdout=slave,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            env={
                "PATH": f"{fake_mise.parent}:/usr/bin:/bin",
                "usage_project": "ray-manaloto/x",
                "usage_target": "mac",
                "LOGIN_RC": login_rc,
            },
        )
    finally:
        os.close(master)
        os.close(slave)
    assert result.returncode == expected
    assert "exec " not in result.stderr
    if expected == 2:
        assert (
            "mise run container:shell" in result.stderr
            and "auth login" in result.stderr
        )
    else:
        assert "could not read" in result.stderr and "auth login" not in result.stderr


def test_login_probe_distinguishes_verdict_from_probe_failures(tmp_path: Path) -> None:
    jq_bin = shutil.which("jq")
    assert jq_bin is not None
    probe_out = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f'source "{REPO_ROOT / "tasks/lib/guest-rc.sh"}" && guest_rc_login_probe',
        ],
        capture_output=True,
        text=True,
        check=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    probe = probe_out.stdout
    fake_claude = tmp_path / ".local/bin/claude"
    fake_claude.parent.mkdir(parents=True)
    fake_claude.write_text(
        "#!/bin/sh\n"
        'if [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ] || [ -n "${ANTHROPIC_API_KEY:-}" ] || [ -n "${ANTHROPIC_AUTH_TOKEN:-}" ]; then\n'
        "  exit 9\n"
        "fi\n"
        'printf "%s" "${FAKE_CLAUDE_OUT:-}"\n'
        'exit "${FAKE_CLAUDE_RC:-0}"\n',
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)
    shells = ["/bin/bash"]
    if Path("/bin/zsh").is_file():
        shells.append("/bin/zsh")
    cases = [
        (
            "0",
            '{"loggedIn": true, "authMethod": "claude.ai", "apiProvider": "firstParty"}',
            0,
        ),
        (
            "0",
            '{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}',
            42,
        ),
        (
            "0",
            '{"loggedIn": true, "authMethod": "api_key", "apiProvider": "firstParty"}',
            42,
        ),
        (
            "0",
            '{"loggedIn": true, "authMethod": "api_key_helper", "apiProvider": "firstParty"}',
            42,
        ),
        (
            "0",
            '{"loggedIn": true, "authMethod": "third_party", "apiProvider": "bedrock"}',
            42,
        ),
        (
            "0",
            '{"loggedIn": true, "authMethod": "claude.ai", "apiProvider": "gateway"}',
            42,
        ),
        (
            "1",
            '{"loggedIn": false, "authMethod": "none", "apiProvider": "firstParty"}',
            42,
        ),
        (
            "0",
            '{"loggedIn": true, "authMethod": "future_method", "apiProvider": "firstParty"}',
            3,
        ),
        (
            "0",
            '{"loggedIn": true, "authMethod": "claude.ai", "apiProvider": "future_provider"}',
            3,
        ),
        ("0", '{"loggedIn": true, "authMethod": "claude.ai"}', 3),
        ("1", "", 3),
        ("0", "{broken", 5),
        ("0", "{}", 3),
        ("0", '{"loggedIn": true}', 3),
        (
            "1",
            '{"loggedIn": true, "authMethod": "claude.ai", "apiProvider": "firstParty"}',
            3,
        ),
        ("42", '{"loggedIn": false}', 3),
        ("2", '{"loggedIn": false}', 2),
    ]
    probe_env_base = {
        "HOME": str(tmp_path),
        "PATH": f"{Path(jq_bin).parent}{os.pathsep}/usr/bin:/bin",
        "CLAUDE_CODE_OAUTH_TOKEN": "should-be-unset",
        "ANTHROPIC_API_KEY": "should-be-unset",
        "ANTHROPIC_AUTH_TOKEN": "should-be-unset",
    }
    for shell in shells:
        for fake_rc, fake_out, want_rc in cases:
            done = subprocess.run(
                [shell, "-c", probe],
                capture_output=True,
                text=True,
                check=False,
                env={
                    **probe_env_base,
                    "FAKE_CLAUDE_RC": fake_rc,
                    "FAKE_CLAUDE_OUT": fake_out,
                },
            )
            assert done.returncode == want_rc, (shell, fake_rc, fake_out, done.stderr)
        short_circuit = subprocess.run(
            [shell, "-c", f"false && {probe}"],
            capture_output=True,
            text=True,
            check=False,
            env={
                **probe_env_base,
                "FAKE_CLAUDE_RC": "1",
                "FAKE_CLAUDE_OUT": '{"loggedIn": false, "authMethod": "none"}',
            },
        )
        assert short_circuit.returncode == 1, shell


def test_login_probe_ignores_the_project_mise_floor(tmp_path: Path) -> None:
    """Replays proj-hk-config, 2026-12-19: the guest's jq is a mise shim, and the project checkout the guest
    shell starts in pinned a mise floor above the guest's mise, so the shim exited 1 there and a logged-out
    guest was reported as unreadable. The payloads carry the field set Claude 2.1.353 prints."""
    jq_bin = shutil.which("jq")
    assert jq_bin is not None
    probe = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f'source "{REPO_ROOT / "tasks/lib/guest-rc.sh"}" && guest_rc_login_probe',
        ],
        capture_output=True,
        text=True,
        check=True,
        env={"PATH": "/usr/bin:/bin"},
    ).stdout
    fake_claude = tmp_path / "home/.local/bin/claude"
    fake_claude.parent.mkdir(parents=True)
    fake_claude.write_text(
        '#!/bin/sh\nprintf "%s" "${FAKE_CLAUDE_OUT:-}"\nexit "${FAKE_CLAUDE_RC:-0}"\n',
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)
    project = tmp_path / "project"
    project.mkdir()
    (project / "mise.toml").write_text('min_version = "9999.1.1"\n', encoding="utf-8")
    shim = tmp_path / "shims/jq"
    shim.parent.mkdir()
    shim.write_text(
        "#!/bin/sh\n"
        'if [ -f mise.toml ] || [ -n "${FAKE_JQ_BROKEN:-}" ]; then\n'
        '  echo "mise ERROR mise version 9999.1.1 is required" >&2\n'
        "  exit 1\n"
        "fi\n"
        f'exec "{jq_bin}" "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    common = {
        "analyticsDisabled": False,
        "projectsDirectory": "/home/dev/.claude/projects",
        "configDirectory": "/home/dev/.claude",
        "consoleProfileSignInOffered": False,
        "apiProvider": "firstParty",
    }
    logged_out = json.dumps(
        {**common, "loggedIn": False, "authMethod": "none", "loginExpiresAt": None}
    )
    logged_in = json.dumps(
        {
            **common,
            "loggedIn": True,
            "authMethod": "claude.ai",
            "loginExpiresAt": "2027-01-01T00:00:00Z",
            "subscriptionType": "max",
            "storedClaudeAiLogin": True,
            "aFieldALaterClaudeAdds": {"nested": [1]},
        }
    )
    env_base = {
        "HOME": str(tmp_path / "home"),
        "PATH": f"{shim.parent}{os.pathsep}/usr/bin:/bin",
    }
    shells = ["/bin/bash"]
    if Path("/bin/zsh").is_file():
        shells.append("/bin/zsh")
    for shell in shells:
        for fake_rc, fake_out, broken, want_rc in [
            ("1", logged_out, "", 42),
            ("0", logged_in, "", 0),
            # a jq that cannot run anywhere is a probe failure with its reason shown, never a verdict.
            ("1", logged_out, "1", 1),
            ("0", logged_in, "1", 1),
        ]:
            done = subprocess.run(
                [shell, "-c", probe],
                capture_output=True,
                text=True,
                check=False,
                cwd=project,
                env={
                    **env_base,
                    "FAKE_CLAUDE_RC": fake_rc,
                    "FAKE_CLAUDE_OUT": fake_out,
                    "FAKE_JQ_BROKEN": broken,
                },
            )
            assert done.returncode == want_rc, (shell, fake_rc, broken, done.stderr)
            assert ("mise ERROR" in done.stderr) == bool(broken), (shell, done.stderr)
            assert done.stdout == "", shell


def test_vm_doctor_probe_preserves_argv_boundaries(tmp_path: Path) -> None:
    """Uses KERN_PROCARGS2 on macOS and /proc on Linux: rejects live non-claude and ignores quoted prompt flags."""
    sessions = tmp_path / ".claude/sessions"
    sessions.mkdir(parents=True)
    sleeper = "import time; time.sleep(30)"
    # argv[0] is `claude`, so KERN_PROCARGS2 (macOS) and /proc (Linux) preserve exact NUL-delimited boundaries.
    agent = subprocess.Popen(
        ["claude", "-c", sleeper, "--remote-control"], executable=sys.executable
    )
    long_agent = subprocess.Popen(
        ["claude", "-c", sleeper, "--model", "x" * 160, "--remote-control"],
        executable=sys.executable,
    )
    other = subprocess.Popen(["python", "-c", sleeper], executable=sys.executable)
    # A single quoted prompt argument mentioning --remote-control must NOT look like a flag even without `--`.
    quoted_prompt = subprocess.Popen(
        ["claude", "-c", sleeper, "say --remote-control in prompt"],
        executable=sys.executable,
    )
    # Also verify flags after explicit `--` are ignored.
    prompt = subprocess.Popen(
        ["claude", "-c", sleeper, "--", "--remote-control"], executable=sys.executable
    )
    procs = (agent, long_agent, other, quoted_prompt, prompt)
    try:
        for pid, name in (
            (agent.pid, "vm-claude"),
            (long_agent.pid, "long-vm-claude"),
            (other.pid, "not-claude"),
            (quoted_prompt.pid, "quoted-prompt"),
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
        assert all(p.poll() is None for p in procs)
        done = subprocess.run(
            [sys.executable, "-I", "-c", DOCTOR["PROBE"]],
            env={
                "HOME": str(tmp_path),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            },
            capture_output=True,
            text=True,
            check=True,
        )
        # Confirm every process (including non-Claude `other`) stayed live across the probe.
        assert all(p.poll() is None for p in procs)
    finally:
        for proc in procs:
            proc.kill()
            proc.wait()
    assert sorted(done.stdout.splitlines()) == [
        "agent|long-vm-claude|yes|yes",
        "agent|prompted|no|yes",
        "agent|quoted-prompt|no|yes",
        "agent|vm-claude|yes|yes",
    ]


def test_kern_procargs2_parser_preserves_boundaries_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    ns: dict[str, Any] = {}
    exec(DOCTOR["PROBE"], ns)
    parse = ns["parse_kern_procargs2"]
    assert callable(parse)

    def make_buf(args: list[str], env_bytes: bytes = b"SECRET=ignore\0") -> bytes:
        header = len(args).to_bytes(4, sys.byteorder, signed=True)
        exec_path = b"/Users/dev/.local/bin/claude\0\0\0"
        body = b"".join(a.encode("utf-8") + b"\0" for a in args)
        return header + exec_path + body + env_bytes

    assert parse(make_buf(["claude", "--model", "x" * 160, "--remote-control"])) == [
        "claude",
        "--model",
        "x" * 160,
        "--remote-control",
    ]
    assert parse(make_buf(["claude", "say --remote-control in prompt"])) == [
        "claude",
        "say --remote-control in prompt",
    ]
    assert parse(make_buf(["claude", "", "--remote-control"])) == [
        "claude",
        "",
        "--remote-control",
    ]
    assert parse(make_buf([])) == []

    for bad in (
        b"\x01\x00",
        (-1).to_bytes(4, sys.byteorder, signed=True) + b"x\0",
        (1).to_bytes(4, sys.byteorder, signed=True) + b"no-nul-exec",
        (2).to_bytes(4, sys.byteorder, signed=True) + b"exec\0onlyone\0",
        (2).to_bytes(4, sys.byteorder, signed=True) + b"exec\0one\0unterminated",
    ):
        with pytest.raises(ValueError):
            parse(bad)

    if sys.platform == "darwin":

        class _FakeLibc:
            def sysctl(self, *_args):
                import ctypes

                ctypes.set_errno(1)  # EPERM
                return -1

        monkeypatch.setitem(ns, "_libc", lambda: _FakeLibc())
        with pytest.raises(PermissionError):
            ns["darwin_argv"](12345)
    else:
        sessions = tmp_path / ".claude/sessions"
        sessions.mkdir(parents=True)
        (sessions / "12345.json").write_text(
            json.dumps(
                {
                    "pid": 12345,
                    "kind": "interactive",
                    "name": "vm-claude",
                    "bridgeSessionId": "b",
                }
            )
        )
        done = subprocess.run(
            [sys.executable, "-I", "-c", DOCTOR["PROBE"]],
            env={"HOME": str(tmp_path), "PROC_ROOT": str(tmp_path / "no-proc")},
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode != 0 and "no /proc" in done.stderr


def test_vm_is_inspected_through_tart() -> None:
    command = DOCTOR["guest_command"]("dotfiles-v2-macos")
    assert command[:3] == ["tart", "exec", "dotfiles-v2-macos"]
    assert DOCTOR["guest_command"]("proj-x")[0] == "ssh"


def test_vm_state_classifies_tart_list_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        DOCTOR["vm_state"].__globals__["shutil"], "which", lambda _: None
    )
    assert DOCTOR["vm_state"]() == ("absent", "")

    monkeypatch.setattr(
        DOCTOR["vm_state"].__globals__["shutil"],
        "which",
        lambda _: "/opt/homebrew/bin/tart",
    )
    vm_state_globals = DOCTOR["vm_state"].__globals__
    for raw, want in [
        ("[]", "absent"),
        ('[{"Name": "other", "Running": true, "State": "running"}]', "absent"),
        (
            '[{"Name": "dotfiles-v2-macos", "Running": false, "State": "stopped"}]',
            "stopped",
        ),
        ('[{"Name": "dotfiles-v2-macos", "State": "suspended"}]', "stopped"),
        (
            '[{"Name": "dotfiles-v2-macos", "Running": true, "State": "running"}]',
            "running",
        ),
        (
            '[{"Name": "dotfiles-v2-macos", "Running": true, "State": "stopped"}]',
            "error",
        ),
        (
            '[{"Name": "dotfiles-v2-macos", "Running": false, "State": "running"}]',
            "error",
        ),
        (
            '[{"Name": "dotfiles-v2-macos", "Running": true, "State": 123}]',
            "error",
        ),
        (
            '[{"Name": "dotfiles-v2-macos", "State": "running"}, {"Name": "dotfiles-v2-macos", "State": "stopped"}]',
            "error",
        ),
        ('[{"Name": "dotfiles-v2-macos", "State": "starting"}]', "error"),
        ("{}", "error"),
        ("[1]", "error"),
        ("{bad", "error"),
    ]:
        monkeypatch.setitem(vm_state_globals, "output", lambda _, _r=raw: _r)
        assert DOCTOR["vm_state"]()[0] == want, raw

    def boom(_cmd: list[str]) -> str:
        raise subprocess.TimeoutExpired(["tart", "list"], 30)

    monkeypatch.setitem(vm_state_globals, "output", boom)
    state, detail = DOCTOR["vm_state"]()
    assert state == "error" and "TimeoutExpired" in detail


def test_doctor_main_fails_closed_when_running_vm_exec_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    main_globals = DOCTOR["main"].__globals__
    monkeypatch.setattr(
        main_globals["shutil"], "which", lambda _: "/opt/homebrew/bin/tart"
    )

    def fake_output(cmd: list[str]) -> str:
        if cmd[0] == "ssh":
            return ""
        if cmd[:2] == ["tart", "list"]:
            return json.dumps(
                [{"Name": "dotfiles-v2-macos", "Running": True, "State": "running"}]
            )
        raise subprocess.TimeoutExpired(cmd, 30)

    monkeypatch.setitem(main_globals, "output", fake_output)
    rc = DOCTOR["main"]()
    out = capsys.readouterr().out
    assert rc == 1
    assert "dotfiles-v2-macos: probe failed: TimeoutExpired" in out
    assert "guests=1 failing=1" in out

    def stopped_output(cmd: list[str]) -> str:
        if cmd[0] == "ssh":
            return ""
        return json.dumps(
            [{"Name": "dotfiles-v2-macos", "Running": False, "State": "stopped"}]
        )

    monkeypatch.setitem(main_globals, "output", stopped_output)
    assert DOCTOR["main"]() == 0
    assert "guests=0 failing=0" in capsys.readouterr().out

    def list_error(cmd: list[str]) -> str:
        if cmd[0] == "ssh":
            return ""
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setitem(main_globals, "output", list_error)
    assert DOCTOR["main"]() == 1
    err_out = capsys.readouterr().out
    assert (
        "dotfiles-v2-macos: probe failed: tart list failed: CalledProcessError"
        in err_out
    )
    assert "failing=1" in err_out


def test_vm_shell_allocates_pty_only_for_interactive_or_explicit_tty(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_uname = bin_dir / "uname"
    fake_uname.write_text("#!/bin/sh\necho Darwin\n", encoding="utf-8")
    fake_uname.chmod(0o755)
    argv_log = tmp_path / "tart-argv.log"
    fake_tart = bin_dir / "tart"
    fake_tart.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "exec" ] && [ "$2" = "dotfiles-v2-macos" ] && [ "$3" = "true" ]; then\n'
        "  exit 0\n"
        "fi\n"
        'printf "%s\\n" "$@" > "${TART_ARGV_LOG}"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    fake_tart.chmod(0o755)
    base_env = {
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin:/bin",
        "TART_ARGV_LOG": str(argv_log),
    }

    def run_under_pty(
        extra_env: dict[str, str],
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        argv_log.unlink(missing_ok=True)
        master, slave = pty.openpty()
        try:
            done = subprocess.run(
                [str(VM_SHELL)],
                stdin=slave,
                stdout=slave,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
                check=False,
                env={**base_env, **extra_env},
            )
        finally:
            os.close(master)
            os.close(slave)
        return done, argv_log.read_text(encoding="utf-8").splitlines()

    done, logged = run_under_pty({"usage_cmd": "echo hi"})
    assert done.returncode == 0, done.stderr
    assert logged[:5] == ["exec", "-i", "dotfiles-v2-macos", "/bin/zsh", "-lc"]

    done, logged = run_under_pty({"usage_cmd": "echo hi", "usage_tty": "true"})
    assert done.returncode == 0, done.stderr
    assert logged[:5] == ["exec", "-it", "dotfiles-v2-macos", "/bin/zsh", "-lc"]

    argv_log.unlink(missing_ok=True)
    no_tty = subprocess.run(
        [str(VM_SHELL)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
        env={**base_env, "usage_cmd": "echo hi", "usage_tty": "true"},
    )
    assert no_tty.returncode == 1
    assert "--tty requires a TTY" in no_tty.stderr
    assert not argv_log.exists()

    done, logged = run_under_pty({})
    assert done.returncode == 0, done.stderr
    assert logged[:5] == ["exec", "-it", "dotfiles-v2-macos", "/bin/zsh", "-lc"]
    assert logged[5].endswith("exec zsh -il")


def test_vm_rc_uses_tty_only_for_final_launch(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "mise.log"
    fake_mise = bin_dir / "mise"
    fake_mise.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "${RC_MISE_LOG}"\nexit 0\n',
        encoding="utf-8",
    )
    fake_mise.chmod(0o755)
    master, slave = pty.openpty()
    try:
        done = subprocess.run(
            [str(VM_RC)],
            stdin=slave,
            stdout=slave,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
            check=False,
            env={
                "PATH": f"{bin_dir}{os.pathsep}/usr/bin:/bin",
                "RC_MISE_LOG": str(log),
                "usage_name": "vm-claude",
                "usage_prompt": "hi",
            },
        )
    finally:
        os.close(master)
        os.close(slave)
    assert done.returncode == 0, done.stderr
    calls = log.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 3, calls
    assert "--tty" not in calls[0] and "(cd / && jq -n 1 >/dev/null)" in calls[0]
    assert "--tty" not in calls[1] and "auth status" in calls[1]
    assert "vm:shell --tty" in calls[2]
    assert "exec env -u CLAUDE_CODE_OAUTH_TOKEN" in calls[2]
    assert '"${HOME}/.local/bin/claude"' in calls[2]


def test_guest_rc_quotes_home_with_whitespace(tmp_path: Path) -> None:
    jq_bin = shutil.which("jq")
    assert jq_bin is not None
    space_home = tmp_path / "home with spaces"
    fake_claude = space_home / ".local/bin/claude"
    fake_claude.parent.mkdir(parents=True)
    fake_claude.write_text(
        "#!/bin/sh\n"
        'if [ "${1:-}" = "auth" ] && [ "${2:-}" = "status" ]; then\n'
        '  printf "%s" "${FAKE_CLAUDE_OUT:-}"\n'
        '  exit "${FAKE_CLAUDE_RC:-0}"\n'
        "fi\n"
        'printf "%s\\n" "$@"\n',
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)
    script_out = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f'source "{REPO_ROOT / "tasks/lib/guest-rc.sh"}" && '
            'printf "%s\\n" "$(guest_rc_login_probe)" && '
            'guest_rc_launch vm-claude "=ls"',
        ],
        capture_output=True,
        text=True,
        check=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    probe, launch = script_out.stdout.splitlines()
    shells = ["/bin/bash"]
    if Path("/bin/zsh").is_file():
        shells.append("/bin/zsh")
    env_base = {
        "HOME": str(space_home),
        "PATH": f"{Path(jq_bin).parent}{os.pathsep}/usr/bin:/bin",
    }
    for shell in shells:
        ok_probe = subprocess.run(
            [shell, "-c", probe],
            capture_output=True,
            text=True,
            check=False,
            env={
                **env_base,
                "FAKE_CLAUDE_RC": "0",
                "FAKE_CLAUDE_OUT": '{"loggedIn": true, "authMethod": "claude.ai", "apiProvider": "firstParty"}',
            },
        )
        assert ok_probe.returncode == 0, (shell, ok_probe.stderr)
        missing_probe = subprocess.run(
            [shell, "-c", probe],
            capture_output=True,
            text=True,
            check=False,
            env={
                **env_base,
                "FAKE_CLAUDE_RC": "1",
                "FAKE_CLAUDE_OUT": '{"loggedIn": false, "authMethod": "none", "apiProvider": "firstParty"}',
            },
        )
        assert missing_probe.returncode == 42, (shell, missing_probe.stderr)
        launched = subprocess.run(
            [shell, "-c", launch],
            capture_output=True,
            text=True,
            check=True,
            env=env_base,
        )
        assert launched.stdout.splitlines() == [
            "--name",
            "vm-claude",
            "--remote-control",
            "vm-claude",
            "--",
            "=ls",
        ], (shell, launched.stdout)
