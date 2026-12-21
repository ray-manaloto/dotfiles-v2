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


def _fake_dcg(home: Path, script: str) -> None:
    shim = home / ".local/share/mise/shims/dcg"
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
def test_broken_dcg_shim_fails_closed(tmp_path: Path, path: Path, event: str) -> None:
    _fake_dcg(tmp_path, "echo 'mise ERROR dcg is not installed' >&2\nexit 1\n")
    proc = _run(_hook_command(path, event), tmp_path, "ls")
    assert proc.returncode == 2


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


def _guard_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("agy_dcg_guard", AGY_GUARD)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# #1136: Claude denies that agy command rules and Codex prefix rules cannot express, held by the hook's parity rules.
PARITY_DENY = [
    "git push origin main",
    "git -C /x push",
    "git -c a.b=c push",
    "git --no-pager push",
    "HK=0 git push",
    "/usr/bin/git push",
    "\\git push",
    "git p''ush",
    'bash -c "git push"',
    "bash -lc 'cd x && git push'",
    "eval git push",
    "sudo -u bob git -C x push",
    "env -u X git push",
    "env -S 'git push'",
    "timeout 30 git push",
    "xargs -n1 git push",
    "find . -exec git push \\;",
    "mise exec -- git push",
    "MISE_YES=1 mise run gate:slot -- git push",
    "echo $(git push)",
    "ls\ngit push",
    "git-send-pack x",
    "git subtree push --prefix x origin y",
    "git -c alias.p=push p",
    "git config --global alias.p '!git push'",
    'herdr-app do tab.new --argv \'["git","push"]\'',
    "herdr-app do tab.new --task 'git -C /x push origin main'",
    'herdr-app do tab.new --argv \'["sh","-c","git commit --no-verify"]\'',
    '/opt/bin/herdr-app do tab.new --argv \'["g""it","pu""sh"]\'',
    "gh -R a/b secret set X",
    "gh -R a/b workflow run x",
    "gh pr merge 1 --squash --admin",
    "gh pr close 1 --delete-branch",
    "gh release create v1",
    "gh repo delete a/b --yes",
    "gh -R a/b repo edit --visibility=private",
    "gh api -X PUT repos/a/b/contents/f",
    "gh api repos/a/b/dispatches -f event_type=x",
    "gh api --hostname evil.example user",
    "MISE_YES=1 GH_HOST=evil.example gh pr view 5",
    "fnox env",
    "fnox env --json",
    "git push 'unbalanced",
    # round 2: shell keywords and groups, continuations, exported GH_HOST, clustered flags, heredocs a shell reads
    "{ git push; }",
    "if true; then git push; fi",
    "while true; do git push; done",
    "! git push",
    "f() { git push; }; f",
    "git \\\npush",
    "export GH_HOST=x",
    "gh pr close 1 -dx",
    "git -C x lfs push",
    "cat <<EOF\n$(git push)\nEOF",
    'echo "`git push`"',
    "bash <<'EOF'\ngit push\nEOF",
    "cat <<'EOF' | sh\ngit push\nEOF",
    "ssh pc bash -s <<'EOF'\ngit -C x push\nEOF",
    "echo '<<EOF'\ngit push",  # `<<` inside quotes is not a heredoc that could hide the next line
    # round 3: fake heredoc operators keep later lines code; heredoc text a shell can read is code
    'echo "<<EOF"\ngit push',
    "echo $((1 << N))\ngit push",
    "echo hi # <<EOF\ngit push",
    "grep -e '<<EOF' f\ngh secret set X",
    "bash<<'EOF'\ngit push\nEOF",
    "cat <<'EOF' | ssh host\ngit push\nEOF",
    "cat <<'EOF' | $SHELL\ngit push\nEOF",
    "cat <<'EOF' |\nbash\ngit push\nEOF",
    "x=$(cat <<'EOF'\ngit push\nEOF\n); eval \"$x\"",
    "function f { git push; }; f",
    "coproc git push",
    "cat <<E.F\nx\nE.F\ngit push",
    "cat <<'EOF'\ngit push",
]
PARITY_ALLOW = [
    "git status",
    "git log --grep=push",
    "git commit -m 'document herdr-app rule: no git push from tabs'",
    "rg herdr-app docs; git log --grep=push",
    "herdr-app do tab.list && git status && echo pushed",
    'herdr-app do tab.new --argv \'["codex","--no-daemon","fix"]\'',
    "echo git push",
    "echo herdr-apps git push",
    "gh pr merge 1 --squash",
    "gh api repos/a/b/contents/f",
    "gh repo edit --description x",
    "fnox env --describe",
    "git config user.name",
    # quoted text is data; heredoc text that names no command is fine
    "git commit -m 'use `git push` rarely'",
    "gh issue comment 1 --body 'use `gh secret set` rarely'",
    "git stash push",
    "cat <<EOF\nplain git push text\nEOF",
    "git commit -F - <<'EOF'\nfix: the push path\nEOF",
    "cat <<<'hello'",
    "git commit -F /tmp/msg.txt",
    "git log --oneline 2>&1 | head",
    "ls >/dev/null 2>&1",
]

# Every heredoc body is checked as code (lead ruling of 2026-12-20 on #1136): text that holds a command line is
# refused even when it is only a commit or PR message; such text goes in a file written with the editor tool.
PARITY_HEREDOC_OVERBLOCK = [
    "git commit -F - <<'EOF'\ngit push is rare\nEOF",
    "gh pr create --title t --body \"$(cat <<'EOF'\nuse `gh secret set` never\nEOF\n)\"",
    "cat > x.sh <<'EOF'\ngit push\nEOF",
]

# round 4: here-strings, xargs-completed commands, leading redirections
PARITY_DENY_R4 = [
    "cat <<<'EOF'\ngit push\nEOF",
    "cat <<< EOF\ngit push\nEOF",
    "xargs git <<'EOF'\npush origin main\nEOF",
    "cat <<'EOF' | xargs git\npush\nEOF",
    "cat <<'EOF' | xargs -n1 gh\nsecret set A\nEOF",
    ">/dev/null git push",
    "2>&1 git push",
    "</dev/null git push",
    "2>/dev/null gh secret set A",
]


@pytest.mark.parametrize("command", PARITY_DENY_R4)
def test_parity_rule_denies_round_4_forms(command: str) -> None:
    assert _guard_module().parity_violation(command)


@pytest.mark.parametrize("command", PARITY_HEREDOC_OVERBLOCK)
def test_heredoc_text_is_checked_as_code(command: str) -> None:
    found = _guard_module().parity_violation(command)
    assert found and "--body-file <file>" in found  # the refusal names the file route


@pytest.mark.parametrize("command", PARITY_DENY)
def test_parity_rule_denies(command: str) -> None:
    assert _guard_module().parity_violation(command)


@pytest.mark.parametrize("command", PARITY_ALLOW)
def test_parity_rule_allows(command: str) -> None:
    assert _guard_module().parity_violation(command) is None


@pytest.mark.parametrize(
    ("command", "decision"),
    [("git -C /x push", "deny"), ("herdr-app do tab.list", "allow"), ("ls", "allow")],
)
def test_agy_guard_applies_the_parity_rule(
    tmp_path: Path, command: str, decision: str
) -> None:
    """The agy entry refuses a parity violation even when dcg allows everything."""
    _fake_dcg(tmp_path, 'cat >/dev/null\necho "{}"\n')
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
            "PATH": "/usr/bin:/bin",
            "MISE_DATA_DIR": str(tmp_path / ".local/share/mise"),
        },
        timeout=20,
        check=False,
    )
    assert json.loads(proc.stdout.strip().splitlines()[-1])["decision"] == decision


def _codex_parity_command() -> str:
    hooks = json.loads((ASSETS / "codex/dcg-hooks.json").read_text())["hooks"][
        "PreToolUse"
    ]
    found = [
        h["command"]
        for e in hooks
        for h in e["hooks"]
        if "--parity-only --harness codex" in h["command"]
    ]
    assert len(found) == 1, found
    return found[0]


@pytest.mark.parametrize("hook", ["real", "missing", "crashing"])
@pytest.mark.parametrize(
    ("command", "decision"),
    [
        ("git -C /x push", "deny"),
        ('herdr-app do tab.new --argv \'["git","push"]\'', "deny"),
        ("git status", "allow"),
        ("ls -la", "allow"),
    ],
)
def test_codex_entry_applies_the_parity_rule(
    tmp_path: Path, hook: str, command: str, decision: str
) -> None:
    """The Codex entry runs the same rule. Without the hook, or when it fails, it refuses every git, gh,
    herdr-app or fnox line (fails closed) and lets other commands run so `mise install` can restore it."""
    target = tmp_path / ".gemini/config/hooks/agy-dcg-guard.py"
    if hook != "missing":
        target.parent.mkdir(parents=True)
        target.write_text(
            AGY_GUARD.read_text() if hook == "real" else "raise SystemExit(1)\n"
        )
    proc = _run(_codex_parity_command(), tmp_path, command)
    out = json.loads(proc.stdout.strip() or "{}")
    got = out.get("hookSpecificOutput", {}).get("permissionDecision", "allow")
    if hook != "real" and "git" in command:
        assert got == "deny"
    else:
        assert got == decision
