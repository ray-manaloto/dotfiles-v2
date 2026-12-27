"""Unit tests for ZCode PreToolUse guard (`unix/home/.zcode/cli/pretool-guard.py`).

Tests branching logic in our own code using tmp_path fixtures: secret/protected path
resolution (including symlinks), shell fixed-ban matching, fail-closed dcg handling,
recovery allowlist, and malformed input rejection.
"""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
from pathlib import Path

import pytest

GUARD_PATH = (
    Path(__file__).resolve().parents[1] / "unix/home/.zcode/cli/pretool-guard.py"
)


def _load_guard():
    spec = importlib.util.spec_from_file_location("zcode_pretool_guard", GUARD_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard = _load_guard()


@pytest.mark.parametrize(
    "cmd",
    [
        "git push",
        "git push origin main",
        "git -C /tmp/repo push origin wt/foo",
        "git 'push' origin main",
        "git send-pack origin HEAD",
        "git http-push origin HEAD",
        "git subtree push --prefix=sub origin main",
        "bash -c 'git push origin main'",
        "env FOO=1 git push origin main",
        "gh repo delete example/stub --yes",
        "gh repo edit example/stub --visibility public",
        "gh secret set TOKEN",
        "gh -R example/stub secret list",
        "gh release create v1.0",
        "gh release delete v1.0",
        "gh pr merge 12 --admin",
        "gh pr close 12 -d",
        "gh pr close 12 --delete-branch",
        "gh workflow run ci.yml",
        "GH_HOST=evil.example gh api user",
        "gh api --hostname evil.example user",
        "fnox get API_KEY",
        "fnox -P infra export",
        "fnox list --values",
        "doppler secrets get FOO",
        "doppler run -- env",
    ],
)
def test_shell_bans_block_fixed_repo_prohibitions(cmd: str) -> None:
    reason = guard.check_shell_bans(cmd)
    assert reason is not None and "Blocked by zcode pretool-guard" in reason


@pytest.mark.parametrize(
    "cmd",
    [
        "git status --short",
        "git diff HEAD",
        "gh pr view 123 --json title",
        "gh issue list --limit 10",
        "fnox check",
        "fnox list",
        "fnox proxy run -- curl -fsS https://example.com/get",
        "doppler secrets --only-names",
        "echo hello world",
        "~/.local/bin/dotfiles-sanctioned pr:ship",
    ],
)
def test_shell_bans_allow_benign_commands(cmd: str) -> None:
    assert guard.check_shell_bans(cmd) is None


def test_file_path_blocks_secrets_symlinks_and_protected_writes(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    (home / ".config/fnox").mkdir(parents=True)
    (home / ".config/agentsview").mkdir(parents=True)
    (home / ".ssh").mkdir(parents=True)
    (home / ".local/bin").mkdir(parents=True)
    (home / ".local/share/dotfiles-v2/trusted").mkdir(parents=True)
    ws.mkdir()

    age = home / ".config/fnox/age.txt"
    age.write_text("dummy")
    link = ws / "innocent.txt"
    link.symlink_to(age)

    # Direct and symlinked secret reads are denied
    assert guard.check_file_path("Read", str(ws / ".env"), str(ws), home) is not None
    assert guard.check_file_path("Read", ".env.local", str(ws), home) is not None
    assert guard.check_file_path("Read", str(age), str(ws), home) is not None
    assert guard.check_file_path("Read", str(link), str(ws), home) is not None
    assert (
        guard.check_file_path(
            "Read", str(home / ".config/agentsview/server-token"), str(ws), home
        )
        is not None
    )
    assert (
        guard.check_file_path("Read", str(home / ".ssh/id_ed25519"), str(ws), home)
        is not None
    )
    assert guard.check_file_path("Grep", str(age), str(ws), home) is not None

    # Safe files are allowed
    assert (
        guard.check_file_path("Read", str(ws / ".env.example"), str(ws), home) is None
    )
    assert (
        guard.check_file_path("Read", str(home / ".ssh/id_ed25519.pub"), str(ws), home)
        is None
    )
    assert (
        guard.check_file_path("Write", str(tmp_path / "outside.txt"), str(ws), home)
        is None
    )

    # Protected sanctioned binary and trusted dir: read ok, edit/write denied
    sanctioned = str(home / ".local/bin/dotfiles-sanctioned")
    trusted = str(home / ".local/share/dotfiles-v2/trusted/bin")
    assert guard.check_file_path("Read", sanctioned, str(ws), home) is None
    assert guard.check_file_path("Edit", sanctioned, str(ws), home) is not None
    assert guard.check_file_path("Write", trusted, str(ws), home) is not None


def test_dcg_missing_fails_closed_except_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(guard, "_resolve_dcg_bin", lambda: None)
    assert guard.check_dcg("echo hello") is not None
    assert guard.check_dcg("mise install") is None
    assert guard.check_dcg("mise doctor project") is None
    assert guard.check_dcg("mise self-update 2026.12.18 --yes") is None
    assert guard.check_dcg("mise install; echo pwn") is not None


def test_dcg_verdict_parsing_and_fail_closed_on_empty_or_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(guard, "_resolve_dcg_bin", lambda: "/fake/dcg")

    def fake_run(stdout: str, rc: int = 0, stderr: str = ""):
        def _run(*_args, **_kwargs):
            return subprocess.CompletedProcess(["/fake/dcg"], rc, stdout, stderr)

        return _run

    # Explicit allow verdict -> passes
    monkeypatch.setattr(
        guard.subprocess, "run", fake_run('{"dcg_verdict":"allow"}\n', 0)
    )
    assert guard.check_dcg("echo ok") is None

    # Deny verdict -> blocked with reason
    deny_json = json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": "BLOCKED by dcg test",
            }
        }
    )
    monkeypatch.setattr(guard.subprocess, "run", fake_run(deny_json + "\n", 0))
    assert guard.check_dcg("git reset --hard") == "BLOCKED by dcg test"

    # Empty stdout (no explicit allow) -> fail closed
    monkeypatch.setattr(guard.subprocess, "run", fake_run("", 0))
    assert guard.check_dcg("echo ok") is not None

    # Non-zero exit -> fail closed (except recovery)
    monkeypatch.setattr(guard.subprocess, "run", fake_run("", 1, "boom"))
    assert guard.check_dcg("echo ok") is not None
    assert guard.check_dcg("mise install") is None


@pytest.mark.parametrize("raw", ["", "not-json", "[]"])
def test_main_fails_closed_on_malformed_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], raw: str
) -> None:
    monkeypatch.setattr(guard.sys, "stdin", io.StringIO(raw))
    assert guard.main() == 0
    data = json.loads(capsys.readouterr().out)
    assert data["hookSpecificOutput"]["permissionDecision"] == "deny"
