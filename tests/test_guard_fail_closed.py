"""Guard hooks fail closed: a guard that crashes, times out or reads a bad payload must block.

Claude Code and Codex run a failed hook's tool call unless the handler sets
`onFailure: "block"`. agy (1.5.25 notes) runs the tool call when a PreToolUse hook
errors, so each agy guard turns a bad payload or a crash into an exit-0 deny itself.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ASSETS = REPO / "unix/home/.config/mise/assets"
AGY_CONFIG = REPO / "unix/home/.gemini/config"

DCG_HANDLERS = [
    (ASSETS / "claude/dcg-hooks.json", "PreToolUse"),
    (ASSETS / "codex/dcg-hooks.json", "PreToolUse"),
    (ASSETS / "claude/hooks-preskill.json", "PreSkillShellCommand"),
]

# agy PreToolUse hooks that only add hints; every other PreToolUse hook is a guard.
AGY_HINT_ONLY = {"heredoc-script-hint"}
AGY_GUARDS = {
    "agy-code-review-guard",
    "agy-hc-send-guard",
    "agy-interactive-questions",
    "agy-pwf-guard",
    "dcg-guard",
}

# Recursion deep enough to make json.loads raise RecursionError, not JSONDecodeError.
DEEP_JSON = '{"a":' + "[" * 200_000 + "]" * 200_000 + "}"
BAD_PAYLOADS = {
    "not-json": "{not json",
    "not-object": "[1, 2]",
    "recursion-crash": DEEP_JSON,
}


def _dcg_handler(path: Path, event: str) -> dict[str, object]:
    handler = json.loads(path.read_text())["hooks"][event][0]["hooks"][0]
    assert "dcg" in handler["command"]
    return handler


@pytest.mark.parametrize(("path", "event"), DCG_HANDLERS, ids=lambda v: str(v)[-30:])
def test_dcg_handler_blocks_on_failure(path: Path, event: str) -> None:
    handler = _dcg_handler(path, event)
    assert handler.get("onFailure") == "block", handler


@pytest.mark.parametrize(("path", "event"), DCG_HANDLERS, ids=lambda v: str(v)[-30:])
@pytest.mark.parametrize("broken", [False, True], ids=["missing-dcg", "broken-dcg"])
@pytest.mark.parametrize(
    "stdin",
    [
        "",
        "{not json",
        '{"tool_input":{"command":"ls"}}',
        '{"tool_input":{"command":"mise install"}}',
    ],
)
def test_dcg_wrapper_exits_only_0_or_2(
    tmp_path: Path, path: Path, event: str, broken: bool, stdin: str
) -> None:
    """With onFailure block, exit 1 also blocks, so the wrapper itself must never exit 1 to warn."""
    if broken:
        shim = tmp_path / ".local/share/mise/shims/dcg"
        shim.parent.mkdir(parents=True)
        shim.write_text(
            "#!/bin/sh\necho 'mise ERROR dcg is not installed' >&2\nexit 1\n"
        )
        shim.chmod(0o755)
    proc = subprocess.run(
        ["/bin/sh", "-c", str(_dcg_handler(path, event)["command"])],
        input=stdin,
        text=True,
        capture_output=True,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        timeout=20,
        check=False,
    )
    assert proc.returncode in (0, 2), proc.stderr


def _agy_pre_tool_use_commands() -> dict[str, str]:
    data = json.loads((AGY_CONFIG / "hooks.json").read_text())
    commands = {}
    for name, block in data.items():
        for group in block.get("PreToolUse", []):
            for hook in group.get("hooks", []):
                commands[name] = hook["command"]
    return commands


def test_every_agy_pre_tool_use_guard_is_covered() -> None:
    """A new agy PreToolUse hook must be classed as a guard (tested below) or a hint."""
    assert set(_agy_pre_tool_use_commands()) == AGY_GUARDS | AGY_HINT_ONLY


def _run_agy_hook(
    command: str, stdin: str, tmp_path: Path
) -> subprocess.CompletedProcess[str]:
    argv = shlex.split(command)
    assert argv[0] == "python3"
    script = [i for i, a in enumerate(argv) if a.startswith("./hooks/")]
    assert len(script) == 1, argv
    argv[script[0]] = str(AGY_CONFIG / argv[script[0]])
    argv[0] = sys.executable
    return subprocess.run(
        argv,
        input=stdin,
        text=True,
        capture_output=True,
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin",
            "MISE_DATA_DIR": str(tmp_path),
        },
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize("guard", sorted(AGY_GUARDS))
@pytest.mark.parametrize("payload", sorted(BAD_PAYLOADS))
def test_agy_guard_denies_bad_payload_with_exit_0(
    tmp_path: Path, guard: str, payload: str
) -> None:
    command = _agy_pre_tool_use_commands()[guard]
    proc = _run_agy_hook(command, BAD_PAYLOADS[payload], tmp_path)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["decision"] == "deny", out
    assert out["reason"], out


@pytest.mark.parametrize(
    "command",
    [
        "python3 -I -B ./hooks/agy-code-review-guard.py --event stop",
        "python3 -I -B ./hooks/agy-interactive-questions.py",
    ],
    ids=["code-review-stop", "interactive-questions-stop"],
)
@pytest.mark.parametrize("payload", sorted(BAD_PAYLOADS))
def test_agy_stop_hooks_still_let_the_session_stop(
    tmp_path: Path, command: str, payload: str
) -> None:
    """Stop hooks keep returning {} on bad input so a broken payload cannot trap a session."""
    proc = _run_agy_hook(command, BAD_PAYLOADS[payload], tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {}


def test_agy_stop_commands_match_hooks_json() -> None:
    data = json.loads((AGY_CONFIG / "hooks.json").read_text())
    stop = {
        entry["command"] for block in data.values() for entry in block.get("Stop", [])
    }
    assert "python3 -I -B ./hooks/agy-code-review-guard.py --event stop" in stop
    assert "python3 -I -B ./hooks/agy-interactive-questions.py" in stop
