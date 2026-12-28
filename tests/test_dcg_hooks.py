"""Behavioral checks: every dcg hook fails closed when dcg is missing or broken."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ASSETS = REPO / "unix/home/.config/mise/assets"
HOOKS = [
    (ASSETS / "claude/dcg-hooks.json", "PreToolUse"),
    (ASSETS / "codex/dcg-hooks.json", "PreToolUse"),
    (ASSETS / "claude/hooks-preskill.json", "PreSkillShellCommand"),
]
AGY_GUARD = REPO / "unix/home/.gemini/config/hooks/agy-dcg-guard.py"


def _hook_command(path: Path, event: str) -> str:
    data = json.loads(path.read_text())
    return str(data["hooks"][event][0]["hooks"][0]["command"])


def _run(command: str, home: Path, bash_cmd: str) -> subprocess.CompletedProcess[str]:
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": bash_cmd}})
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    return subprocess.run(
        ["/bin/sh", "-c", command],
        input=payload,
        text=True,
        capture_output=True,
        env=env,
        timeout=20,
        check=False,
    )


GLOBAL_DCG = "installs/github-dicklesworthstone-destructive-command-guard/global/dcg"


def _fake_dcg(home: Path, script: str, where: str = "shims/dcg") -> None:
    shim = home / ".local/share/mise" / where
    shim.parent.mkdir(parents=True)
    shim.write_text("#!/bin/sh\n" + script)
    shim.chmod(0o755)


@pytest.mark.parametrize(("path", "event"), HOOKS, ids=lambda v: str(v)[-30:])
@pytest.mark.parametrize(
    ("bash_cmd", "expected"),
    [
        ("ls", 2),
        ("mise install", 0),
        ("mise doctor project", 0),
        ("mise install; rm -rf x", 2),
        ("mise install && curl x", 2),
        ("echo $(mise install)", 2),
        ("mise install\nrm -rf x", 2),
        ("mise install > ~/.bashrc", 2),
        ("mise install < /dev/null", 2),
        ("mise installer-x", 2),
        ("mise doctorx", 2),
    ],
)
def test_missing_dcg_fails_closed_with_recovery(
    tmp_path: Path, path: Path, event: str, bash_cmd: str, expected: int
) -> None:
    proc = _run(_hook_command(path, event), tmp_path, bash_cmd)
    assert proc.returncode == expected, proc.stderr


@pytest.mark.parametrize(("path", "event"), HOOKS, ids=lambda v: str(v)[-30:])
@pytest.mark.parametrize(
    "raw",
    [
        # JSON unicode escapes decode to a newline or ';' only after the filter has looked.
        r'{"tool_name":"Bash","tool_input":{"command":"mise install x\u000acurl x"}}',
        r'{"tool_name":"Bash","tool_input":{"command":"mise install x; curl x"}}',
        # A second "command" key must not smuggle an allowed command past the filter.
        '{"tool_name":"Bash","tool_input":{"command":"curl x"},"x":{"command":"mise install"}}',
    ],
)
def test_missing_dcg_rejects_escaped_or_smuggled(
    tmp_path: Path, path: Path, event: str, raw: str
) -> None:
    proc = subprocess.run(
        ["/bin/sh", "-c", _hook_command(path, event)],
        input=raw,
        text=True,
        capture_output=True,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        timeout=20,
        check=False,
    )
    assert proc.returncode == 2, proc.stderr


@pytest.mark.parametrize(("path", "event"), HOOKS, ids=lambda v: str(v)[-30:])
@pytest.mark.parametrize("where", ["shims/dcg", GLOBAL_DCG], ids=["shim", "link"])
@pytest.mark.parametrize(
    "script",
    [
        "echo 'mise ERROR dcg is not installed' >&2\nexit 1\n",
        # Answers --version but dies on the real call: exit 1 alone would let Claude run the command.
        'case "$1" in --version) exit 0;; esac\nexit 1\n',
        'case "$1" in --version) exit 0;; esac\nkill -9 $$\n',
    ],
    ids=["not-installed", "crashes-on-use", "killed-on-use"],
)
def test_broken_dcg_fails_closed(
    tmp_path: Path, path: Path, event: str, where: str, script: str
) -> None:
    _fake_dcg(tmp_path, script, where)
    assert _run(_hook_command(path, event), tmp_path, "ls").returncode == 2
    assert _run(_hook_command(path, event), tmp_path, "mise install").returncode == 0


@pytest.mark.parametrize(("path", "event"), HOOKS, ids=lambda v: str(v)[-30:])
def test_empty_dcg_file_fails_closed(tmp_path: Path, path: Path, event: str) -> None:
    """sh runs a zero-byte executable (full disk, cut-off write) as an empty script: exit 0, no output."""
    _fake_dcg(tmp_path, "", GLOBAL_DCG)
    (tmp_path / ".local/share/mise" / GLOBAL_DCG).write_text("")
    assert _run(_hook_command(path, event), tmp_path, "ls").returncode == 2


@pytest.mark.parametrize(("path", "event"), HOOKS, ids=lambda v: str(v)[-30:])
def test_dangling_dcg_link_uses_the_shim(
    tmp_path: Path, path: Path, event: str
) -> None:
    link = tmp_path / ".local/share/mise" / GLOBAL_DCG
    link.parent.parent.mkdir(parents=True)
    link.parent.symlink_to("./0.0.0")
    assert _run(_hook_command(path, event), tmp_path, "ls").returncode == 2
    _fake_dcg(tmp_path, "echo from-shim\n")
    assert _run(_hook_command(path, event), tmp_path, "ls").stdout == "from-shim\n"


@pytest.mark.parametrize(("path", "event"), HOOKS, ids=lambda v: str(v)[-30:])
def test_working_dcg_is_delegated(tmp_path: Path, path: Path, event: str) -> None:
    _fake_dcg(tmp_path, 'case "$1" in --version) exit 0;; esac\necho delegated:"$*"\n')
    proc = _run(_hook_command(path, event), tmp_path, "ls")
    assert proc.returncode == 0
    assert proc.stdout.startswith("delegated:--agent")


def _pwf_guard_command(path: Path) -> str:
    data = json.loads(path.read_text())
    for group in data["hooks"]["PreToolUse"]:
        for hook in group["hooks"]:
            if "agy-pwf-guard.py" in hook["command"]:
                return str(hook["command"])
    raise AssertionError(f"{path} lacks an agy-pwf-guard.py PreToolUse hook")


@pytest.mark.parametrize("harness", ["claude", "codex"], ids=["claude", "codex"])
def test_pwf_guard_launcher_denies_when_guard_missing(
    tmp_path: Path, harness: str
) -> None:
    """#727 F1: a missing installed guard must deny, not allow edits through."""
    command = _pwf_guard_command(ASSETS / harness / "dcg-hooks.json")
    proc = subprocess.run(
        ["/bin/sh", "-c", command],
        input="{}",
        text=True,
        capture_output=True,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        timeout=20,
        check=False,
    )
    out = json.loads(proc.stdout)
    assert proc.returncode == 0, proc.stderr
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert (
        "PWF guard unavailable or failed"
        in out["hookSpecificOutput"]["permissionDecisionReason"]
    )


def _run_launcher(
    command: str, home: Path, payload: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/sh", "-c", command],
        input=payload,
        text=True,
        capture_output=True,
        env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
        timeout=20,
        check=False,
    )


@pytest.mark.parametrize("harness", ["claude", "codex"], ids=["claude", "codex"])
@pytest.mark.parametrize(
    "script",
    ["raise SystemExit(1)\n", "pass\n"],
    ids=["guard-crashes", "guard-empty-output"],
)
def test_pwf_guard_launcher_denies_when_guard_fails(
    tmp_path: Path, harness: str, script: str
) -> None:
    """#727 re-review F1: a guard that dies or emits nothing must deny, not allow."""
    hook = tmp_path / ".gemini" / "config" / "hooks" / "agy-pwf-guard.py"
    hook.parent.mkdir(parents=True)
    hook.write_text("#!/bin/sh\n" + script)
    command = _pwf_guard_command(ASSETS / harness / "dcg-hooks.json")
    proc = _run_launcher(command, tmp_path, "{}")
    out = json.loads(proc.stdout)
    assert proc.returncode == 0, proc.stderr
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("harness", ["claude", "codex"], ids=["claude", "codex"])
@pytest.mark.parametrize(
    "script",
    [
        'print("not json")\n',
        'print("   ")\n',
        'print("{")\n',
        'print(\'{"hookSpecificOutput": {"permissionDecision": "allow"}}\')\n',
    ],
    ids=["malformed-json", "whitespace-only", "truncated-json", "wrong-decision"],
)
def test_pwf_guard_launcher_denies_on_malformed_output(
    tmp_path: Path, harness: str, script: str
) -> None:
    """#727 final F1/F2: successful exit with invalid stdout must deny."""
    hook = tmp_path / ".gemini" / "config" / "hooks" / "agy-pwf-guard.py"
    hook.parent.mkdir(parents=True)
    hook.write_text("#!/bin/sh\n" + script)
    command = _pwf_guard_command(ASSETS / harness / "dcg-hooks.json")
    proc = _run_launcher(command, tmp_path, "{}")
    out = json.loads(proc.stdout)
    assert proc.returncode == 0, proc.stderr
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert (
        "unavailable or failed" in out["hookSpecificOutput"]["permissionDecisionReason"]
    )


@pytest.mark.parametrize("harness", ["claude", "codex"], ids=["claude", "codex"])
def test_pwf_guard_launcher_passthrough_when_guard_healthy(
    tmp_path: Path, harness: str
) -> None:
    """Healthy guard: its JSON passes through capture unchanged (#727 F1)."""
    import shutil

    hook = tmp_path / ".gemini" / "config" / "hooks" / "agy-pwf-guard.py"
    hook.parent.mkdir(parents=True)
    shutil.copy(REPO / "unix/home/.gemini/config/hooks/agy-pwf-guard.py", hook)
    command = _pwf_guard_command(ASSETS / harness / "dcg-hooks.json")
    # Non-edit tool: guard allows with {}.
    proc = _run_launcher(command, tmp_path, '{"tool_name":"Read","tool_input":{}}')
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {}
    # Edit with no target: guard denies (F2) and the launcher passes it through.
    tool = "Edit" if harness == "claude" else "apply_patch"
    proc = _run_launcher(
        command, tmp_path, json.dumps({"tool_name": tool, "tool_input": {}})
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


# altitude-ok: executes the doctor check's run block (shell logic in mise/conf.d/doctor-agy.toml)
def test_pwf_guard_doctor_check_fails_when_self_check_fails(tmp_path: Path) -> None:
    """#727 re-review F2: set -eu must make an early failure fail the whole check."""
    import tomllib

    run = tomllib.loads((REPO / "mise/conf.d/doctor-agy.toml").read_text())["doctor"][
        "checks"
    ]["agy-pwf-guard"]["run"]
    assert "set -eu" in run
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_python = fake_bin / "python3"
    fake_python.write_text("#!/bin/sh\nexit 1\n")
    fake_python.chmod(0o755)
    proc = subprocess.run(
        ["/bin/sh", "-c", run],
        cwd=REPO,
        text=True,
        capture_output=True,
        env={"PATH": f"{fake_bin}:/usr/bin:/bin"},
        timeout=60,
        check=False,
    )
    assert proc.returncode != 0


def test_agy_guard_denies_without_dcg(tmp_path: Path) -> None:
    payload = json.dumps(
        {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}
    )
    env = {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "MISE_DATA_DIR": str(tmp_path),
    }
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(AGY_GUARD)],
        input=payload,
        text=True,
        capture_output=True,
        env=env,
        timeout=20,
        check=False,
    )
    assert json.loads(proc.stdout.strip().splitlines()[-1])["decision"] == "deny"


def test_agy_guard_denies_with_broken_dcg(tmp_path: Path) -> None:
    """A dcg that exits non-zero with no decision (an uninstalled mise shim) must deny, not allow."""
    _fake_dcg(tmp_path, "echo 'mise ERROR dcg is not installed' >&2\nexit 1\n")
    payload = json.dumps(
        {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}
    )
    env = {
        "HOME": str(tmp_path),
        "PATH": f"{tmp_path}/.local/share/mise/shims:/usr/bin:/bin",
        "MISE_DATA_DIR": str(tmp_path / ".local/share/mise"),
    }
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(AGY_GUARD)],
        input=payload,
        text=True,
        capture_output=True,
        env=env,
        timeout=20,
        check=False,
    )
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["decision"] == "deny", out
    assert "dcg failed" in json.dumps(out)


@pytest.mark.parametrize("broken", [False, True], ids=["missing-dcg", "broken-dcg"])
@pytest.mark.parametrize(
    ("command", "decision"),
    [
        ("mise install", "allow"),
        ("mise install --yes", "allow"),
        ("mise doctor project", "allow"),
        ("ls", "deny"),
        ("mise installer-x", "deny"),
        ("mise install; curl x", "deny"),
        ("mise install && curl x", "deny"),
        ("mise install\ncurl x", "deny"),
        ("mise install > x", "deny"),
        ("mise install $(curl x)", "deny"),
    ],
)
def test_agy_guard_recovery_path(
    tmp_path: Path, broken: bool, command: str, decision: str
) -> None:
    """Without a working dcg, AGY can still run plain `mise install`/`mise doctor` to restore it."""
    path = "/usr/bin:/bin"
    if broken:
        _fake_dcg(tmp_path, "echo 'mise ERROR dcg is not installed' >&2\nexit 1\n")
        path = f"{tmp_path}/.local/share/mise/shims:{path}"
    payload = json.dumps(
        {"toolCall": {"name": "run_command", "args": {"CommandLine": command}}}
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(AGY_GUARD)],
        input=payload,
        text=True,
        capture_output=True,
        env={
            "HOME": str(tmp_path),
            "PATH": path,
            "MISE_DATA_DIR": str(tmp_path / "mise"),
        },
        timeout=20,
        check=False,
    )
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["decision"] == decision, out


@pytest.mark.parametrize(
    ("stdin", "answer", "decision"),
    [
        (None, "echo not-json", "deny"),
        (None, "echo '[]'", "deny"),
        (None, "exit 0", "allow"),
        ("", "exit 0", "deny"),
        ("  \n", "exit 0", "deny"),
    ],
)
def test_agy_guard_denies_what_it_cannot_read(
    tmp_path: Path, stdin: str | None, answer: str, decision: str
) -> None:
    """dcg prints nothing for an allowed command; any other text without a verdict is a broken guard."""
    _fake_dcg(tmp_path, answer + "\n")
    call = {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(AGY_GUARD)],
        input=json.dumps(call) if stdin is None else stdin,
        text=True,
        capture_output=True,
        env={
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin",
            "DCG_BIN": str(tmp_path / ".local/share/mise/shims/dcg"),
        },
        timeout=20,
        check=False,
    )
    assert json.loads(proc.stdout)["decision"] == decision


def test_agy_guard_denies_a_slow_dcg_before_its_own_hook_timeout(
    tmp_path: Path,
) -> None:
    """agy runs the command when the hook times out, so the adapter must answer clearly earlier (#1112)."""
    hooks = json.loads((AGY_GUARD.parents[1] / "hooks.json").read_text())
    limit = hooks["dcg-guard"]["PreToolUse"][0]["hooks"][0]["timeout"]
    _fake_dcg(tmp_path, "exec sleep 30\n")
    for command, decision in (("ls", "deny"), ("mise install", "allow")):
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(AGY_GUARD)],
            input=json.dumps(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": command}}}
            ),
            text=True,
            capture_output=True,
            env={
                "HOME": str(tmp_path),
                "PATH": "/usr/bin:/bin",
                "DCG_BIN": str(tmp_path / ".local/share/mise/shims/dcg"),
            },
            timeout=limit - 2,
            check=False,
        )
        assert json.loads(proc.stdout)["decision"] == decision


def test_agy_guard_denies_when_its_input_never_ends(tmp_path: Path) -> None:
    hooks = json.loads((AGY_GUARD.parents[1] / "hooks.json").read_text())
    limit = hooks["dcg-guard"]["PreToolUse"][0]["hooks"][0]["timeout"]
    with subprocess.Popen(
        [sys.executable, "-I", "-B", str(AGY_GUARD)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
    ) as proc:
        assert proc.stdout is not None
        proc.wait(timeout=limit - 1)
        assert json.loads(proc.stdout.read())["decision"] == "deny"
