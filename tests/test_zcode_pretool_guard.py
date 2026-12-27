"""Unit tests for shared fail-closed harness PreToolUse guard.

Tests branching logic in our own code (`unix/home/.config/mise/lib/harness_pretool_guard.py`
and `unix/home/.zcode/cli/pretool-guard.py`) using tmp_path fixtures: shell lexing and
fixed-ban matching (zero false positives + wrapper/path/flag bypasses), kernel-order
symlink/'..' path resolution, APFS case-folding, Grep/Glob secret-dir protection,
ApplyPatch/MultiEdit/fail-closed payload handling, live-guard write protection, and
fail-closed dcg + single-line recovery allowlist.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

import harness_pretool_guard as guard

ZCODE_ENTRYPOINT = (
    Path(__file__).resolve().parents[1] / "unix/home/.zcode/cli/pretool-guard.py"
)


@pytest.mark.parametrize(
    "cmd",
    [
        "git push",
        "git push origin main",
        "git -C /tmp/repo push origin wt/foo",
        "git 'push' origin main",
        "/usr/bin/git push origin main",
        "FOO=1 git push origin main",
        'FOO="1" git push origin main',
        "A='' fnox get API_KEY",
        'GH_HOST="evil.example" gh api user',
        "echo ok;>/dev/null git push origin main",
        "true&&</dev/null fnox get API_KEY",
        "bash <<'EOF'; true\ngit push origin main\nEOF",
        "sh <<'EOF' && :\nfnox get API_KEY\nEOF",
        'env --split-string="git push origin main"',
        'env -S"git push origin main"',
        'env -iS "git push origin main"',
        "env -S fnox get API_KEY",
        "env --split-string=git push origin main",
        "env -uS fnox get API_KEY",
        "env -C/tmp/S git push origin main",
        "cat << -EOF\nhi\n-EOF\nfnox get API_KEY",
        "fnox proxy run -- git push origin main",
        "fnox proxy -P research run -- git push origin main",
        "mise exec -- git push origin main",
        "mise --raw exec -- git push origin main",
        "mise exec -c 'git push origin main'",
        "mise x --command='fnox get API_KEY'",
        "mise x node -- gh repo delete example/stub --yes",
        "trap -- 'git push origin main' EXIT",
        "{ git push origin main; }",
        "! git push origin main",
        "if true; then git push origin main; fi",
        "git send-pack origin HEAD",
        "git http-push origin HEAD",
        "git-send-pack origin HEAD",
        "git-http-push origin HEAD",
        "git subtree push --prefix=sub origin main",
        "bash -c 'git push origin main'",
        "env FOO=1 git push origin main",
        "find . -exec git push origin main \\;",
        "echo 'git push' | bash",
        "gh repo delete example/stub --yes",
        "/opt/mise/shims/gh repo delete example/stub --yes",
        "FOO=1 gh repo delete example/stub --yes",
        "gh 'repo' delete example/stub --yes",
        "gh repo edit example/stub --visibility public",
        "gh secret set TOKEN",
        "gh -R example/stub secret list",
        "gh release create v1.0",
        "gh release delete v1.0",
        "gh pr merge 12 --admin",
        "gh pr -R example/stub merge 12 --admin",
        "gh pr close 12 -d",
        "gh pr -R example/stub close 12 -d",
        "gh pr close 12 -dc msg",
        "gh pr close 12 --delete-branch",
        "gh workflow run ci.yml",
        "GH_HOST=evil.example gh api user",
        "export GH_HOST=evil.example",
        "env GH_HOST=evil.example gh api user",
        "gh api --hostname evil.example user",
        "gh api -H 'Authorization: Bearer x' user",
        "gh api repos/o/r/git/refs -X POST -f ref=refs/heads/x",
        "gh api repos/o/r -X DELETE",
        "fnox get API_KEY",
        "/opt/mise/shims/fnox get API_KEY",
        "fnox -P infra export",
        "fnox env",
        "fnox list --values",
        "fnox list -V",
        "doppler secrets",
        "doppler secrets get FOO",
        "doppler secrets set FOO=bar",
        "doppler secrets delete FOO",
        "doppler run -- env",
        "/opt/mise/shims/doppler run -- env",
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
        'git commit -m "block direct push to main"',
        "git -C /tmp/repo commit -m 'block raw push'",
        "git log --grep push",
        "git grep push src/",
        "gh pr view 123 --json title",
        "gh issue list --limit 10",
        "gh -R owner/repo issue list --search secret",
        "gh pr create --body \"Blocks bash -c 'git push origin main'\"",
        'gh issue comment 1 -b "first time testing git push"',
        'gh pr comment 12 -b "the command gh secret is disallowed"',
        'gh pr close 123 --comment "superseded by -d fix"',
        "gh api repos/owner/repo --jq .default_branch",
        "fnox check",
        "fnox list",
        "fnox list -v",
        "fnox --non-interactive proxy run -- gcloud config get project",
        "fnox -c ~/.config/fnox/research.toml -P research --no-defaults proxy run -- curl https://example.com/get",
        "doppler secrets --only-names",
        "mise exec -- oxfmt --write README.md",
        "echo hello world",
        "~/.local/bin/dotfiles-sanctioned pr:ship",
    ],
)
def test_shell_bans_allow_benign_commands(cmd: str) -> None:
    assert guard.check_shell_bans(cmd) is None


def test_file_path_blocks_secrets_symlinks_traversal_and_live_guards(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    (home / ".config/fnox").mkdir(parents=True)
    (home / ".config/agentsview").mkdir(parents=True)
    (home / ".config/opencode/plugins").mkdir(parents=True)
    (home / ".config/dcg").mkdir(parents=True)
    (home / ".config/mise/lib").mkdir(parents=True)
    (home / ".ssh").mkdir(parents=True)
    (home / ".local/bin").mkdir(parents=True)
    (home / ".local/share/dotfiles-v2/trusted").mkdir(parents=True)
    (home / ".zcode/cli").mkdir(parents=True)
    ws.mkdir()

    age = home / ".config/fnox/age.txt"
    age.write_text("dummy")
    token = home / ".config/agentsview/server-token"
    token.write_text("dummy")
    pub_key = home / ".ssh/id_ed25519.pub"
    pub_key.write_text("ssh-ed25519 AAAA")
    fnox_cfg = home / ".config/fnox/config.toml"
    fnox_cfg.write_text("[providers]\n")

    link_file = ws / "innocent.txt"
    link_file.symlink_to(age)
    # Symlink + '..' traversal (kernel resolves symlink BEFORE '..')
    link_dir = ws / "dirlink"
    link_dir.symlink_to(home / ".config/fnox")
    link_bin = ws / "binlink"
    link_bin.symlink_to(home / ".local/bin")

    # Direct, symlinked, and symlink+'..' secret reads are denied
    assert guard.check_file_path("Read", str(ws / ".env"), str(ws), home) is not None
    assert guard.check_file_path("Read", ".env.local", str(ws), home) is not None
    assert guard.check_file_path("Read", ".ENV", str(ws), home) is not None
    assert guard.check_file_path("Read", str(age), str(ws), home) is not None
    assert (
        guard.check_file_path("Read", "~/./.config/fnox/age.txt", str(ws), home)
        is not None
    )
    assert guard.check_file_path("Read", str(link_file), str(ws), home) is not None
    assert (
        guard.check_file_path(
            "Read", "dirlink/../agentsview/server-token", str(ws), home
        )
        is not None
    )
    assert (
        guard.check_file_path("Read", "dirlink/../fnox/age.txt", str(ws), home)
        is not None
    )
    assert (
        guard.check_file_path(
            "Write", "binlink/../bin/dotfiles-sanctioned", str(ws), home
        )
        is not None
    )
    assert guard.check_file_path("Read", str(token), str(ws), home) is not None
    assert (
        guard.check_file_path("Read", str(home / ".ssh/id_ed25519"), str(ws), home)
        is not None
    )
    assert (
        guard.check_file_path("Read", str(home / ".ssh/id_rsa.pem"), str(ws), home)
        is not None
    )
    assert (
        guard.check_file_path("Read", str(home / ".ssh/id_ed25519.key"), str(ws), home)
        is not None
    )

    # macOS APFS case-insensitive matching
    assert (
        guard.check_file_path(
            "Read",
            str(home / ".config/fnox/AGE.txt"),
            str(ws),
            home,
            case_insensitive=True,
        )
        is not None
    )
    assert (
        guard.check_file_path(
            "Edit",
            str(home / ".local/bin/DOTFILES-SANCTIONED"),
            str(ws),
            home,
            case_insensitive=True,
        )
        is not None
    )

    # Grep/Glob targeting secret directories or home ancestor are denied; regular non-secret file ok
    assert (
        guard.check_file_path("Grep", str(home / ".config/fnox"), str(ws), home)
        is not None
    )
    assert guard.check_file_path("Grep", str(home / ".ssh"), str(ws), home) is not None
    assert guard.check_file_path("Grep", str(home), str(ws), home) is not None
    assert guard.check_file_path("Grep", str(fnox_cfg), str(ws), home) is None
    assert guard.check_file_path("Grep", str(pub_key), str(ws), home) is None
    assert guard.check_file_path("Grep", str(ws), str(ws), home) is None

    # Safe files are allowed
    assert (
        guard.check_file_path("Read", str(ws / ".env.example"), str(ws), home) is None
    )
    assert guard.check_file_path("Read", str(pub_key), str(ws), home) is None
    assert (
        guard.check_file_path("Write", str(tmp_path / "outside.txt"), str(ws), home)
        is None
    )

    # Protected live configs & guards: write denied, worktree copy allowed
    for protected in (
        home / ".local/bin/dotfiles-sanctioned",
        home / ".local/share/dotfiles-v2/trusted/bin",
        home / ".zcode/cli/setting.json",
        home / ".zcode/cli/pretool-guard.py",
        home / ".config/opencode/opencode.json",
        home / ".config/opencode/plugins/dcg-guard.js",
        home / ".config/opencode/plugins/dotfiles-guard.js",
        home / ".config/dcg/config.toml",
        home / ".config/mise/lib/harness_pretool_guard.py",
    ):
        assert guard.check_file_path("Edit", str(protected), str(ws), home) is not None
        assert guard.check_file_path("Write", str(protected), str(ws), home) is not None
    assert (
        guard.check_file_path(
            "Edit", str(ws / "unix/home/.zcode/cli/pretool-guard.py"), str(ws), home
        )
        is None
    )


def test_evaluate_handles_patch_multiedit_grep_and_fails_closed(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    (home / ".config/fnox").mkdir(parents=True)
    (home / ".zcode/cli").mkdir(parents=True)
    ws.mkdir()

    # Empty / unknown / malformed payloads fail closed
    assert guard.evaluate({}, home=home) is not None
    assert (
        guard.evaluate({"tool_name": "Read", "tool_input": "bad"}, home=home)
        is not None
    )
    assert (
        guard.evaluate({"tool_name": "Read", "tool_input": {}}, home=home) is not None
    )
    assert (
        guard.evaluate({"tool_name": "UnknownTool", "tool_input": {}}, home=home)
        is not None
    )
    # OpenCode allows non-file/non-shell tools (e.g. MCP), but checks command-bearing tools
    assert (
        guard.evaluate(
            {
                "tool_name": "probe_mcp_echo",
                "tool_input": {"msg": "hi"},
                "cwd": str(ws),
            },
            harness="opencode",
            home=home,
        )
        is None
    )
    assert (
        guard.evaluate(
            {
                "tool_name": "custom_runner",
                "tool_input": {"command": "git push"},
                "cwd": str(ws),
            },
            harness="opencode",
            home=home,
        )
        is not None
    )

    # Grep with omitted path + .env* glob fails closed
    assert (
        guard.evaluate(
            {
                "tool_name": "Grep",
                "tool_input": {"pattern": ".", "glob": ".env*"},
                "cwd": str(ws),
            },
            home=home,
        )
        is not None
    )
    # Grep with omitted path when cwd is ~ fails closed
    assert (
        guard.evaluate(
            {"tool_name": "Grep", "tool_input": {"pattern": "AGE"}, "cwd": str(home)},
            home=home,
        )
        is not None
    )
    # Glob with absolute, ~, or .. secret-dir prefix fails closed
    assert (
        guard.evaluate(
            {
                "tool_name": "Glob",
                "tool_input": {"pattern": "~/.ssh/*"},
                "cwd": str(ws),
            },
            home=home,
        )
        is not None
    )
    assert (
        guard.evaluate(
            {
                "tool_name": "Glob",
                "tool_input": {"pattern": "~/.s*/*"},
                "cwd": str(ws),
            },
            home=home,
        )
        is not None
    )
    assert (
        guard.evaluate(
            {
                "tool_name": "Glob",
                "tool_input": {"path": "~/work", "pattern": "../.config/*"},
                "cwd": str(ws),
            },
            home=home,
        )
        is not None
    )
    assert (
        guard.evaluate(
            {
                "tool_name": "Glob",
                "tool_input": {"path": "work", "pattern": "../.config/*"},
                "cwd": str(home),
            },
            home=home,
        )
        is not None
    )
    assert (
        guard.evaluate(
            {
                "tool_name": "Glob",
                "tool_input": {"pattern": f"{home}/.config/fnox/*"},
                "cwd": str(ws),
            },
            home=home,
        )
        is not None
    )
    work_under_home = home / "work"
    work_under_home.mkdir()
    assert (
        guard.evaluate(
            {
                "tool_name": "Glob",
                "tool_input": {
                    "path": str(work_under_home),
                    "pattern": "../.config/fnox/*",
                },
                "cwd": str(ws),
            },
            home=home,
        )
        is not None
    )
    assert (
        guard.evaluate(
            {
                "tool_name": "list",
                "tool_input": {"path": str(home / ".ssh")},
                "cwd": str(ws),
            },
            harness="opencode",
            home=home,
        )
        is not None
    )

    # ApplyPatch & OpenCode patch headers (including unified-diff tab timestamps) are inspected
    bad_patch = f"*** Begin Patch\n*** Update File: {home}/.zcode/cli/setting.json\n@@\n-a\n+b\n*** End Patch\n"
    assert (
        guard.evaluate(
            {
                "tool_name": "ApplyPatch",
                "tool_input": {"patch": bad_patch},
                "cwd": str(ws),
            },
            home=home,
        )
        is not None
    )
    tab_diff = "--- a/.env\t2026-12-27 00:00:00 +0000\n+++ b/.env\t2026-12-27 00:00:00 +0000\n@@ -1 +1 @@\n-a\n+b\n"
    assert (
        guard.evaluate(
            {
                "tool_name": "ApplyPatch",
                "tool_input": {"patch": tab_diff},
                "cwd": str(ws),
            },
            home=home,
        )
        is not None
    )
    tab_setting = (
        f"+++ {home}/.zcode/cli/setting.json\t2026-12-27 00:00:00 +0000\n@@ -1 +1 @@\n"
    )
    assert (
        guard.evaluate(
            {
                "tool_name": "patch",
                "tool_input": {"patchText": tab_setting},
                "cwd": str(ws),
            },
            harness="opencode",
            home=home,
        )
        is not None
    )
    assert (
        guard.evaluate(
            {
                "tool_name": "multiedit",
                "tool_input": {"edits": [{"path": str(ws / ".env")}]},
                "cwd": str(ws),
            },
            harness="opencode",
            home=home,
        )
        is not None
    )
    assert (
        guard.evaluate(
            {
                "tool_name": "patch",
                "tool_input": {"patchText": bad_patch},
                "cwd": str(ws),
            },
            harness="opencode",
            home=home,
        )
        is not None
    )
    good_patch = f"*** Begin Patch\n*** Add File: {ws}/hello.txt\n+hi\n*** End Patch\n"
    assert (
        guard.evaluate(
            {
                "tool_name": "patch",
                "tool_input": {"patchText": good_patch},
                "cwd": str(ws),
            },
            harness="opencode",
            home=home,
        )
        is None
    )

    # MultiEdit inspects edits array
    assert (
        guard.evaluate(
            {
                "tool_name": "MultiEdit",
                "tool_input": {
                    "edits": [{"file_path": str(ws / ".env"), "old": "a", "new": "b"}]
                },
                "cwd": str(ws),
            },
            home=home,
        )
        is not None
    )


def test_dcg_missing_fails_closed_except_single_line_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(guard, "_resolve_dcg_bin", lambda: None)
    assert guard.check_dcg("echo hello") is not None
    assert guard.check_dcg("mise install") is None
    assert guard.check_dcg("mise doctor project") is None
    assert guard.check_dcg("mise self-update 2026.12.18 --yes") is None
    assert guard.check_dcg("mise install; echo pwn") is not None
    # Multiline recovery bypasses MUST fail closed
    assert guard.check_dcg("mise install\nrm -rf /tmp/x") is not None
    assert guard.check_dcg("mise install\rcat /etc/passwd") is not None
    assert guard.check_dcg("mise install\n") is not None


def test_dcg_verdict_parsing_and_fail_closed_on_empty_or_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(guard, "_resolve_dcg_bin", lambda: "/fake/dcg")

    def fake_run(stdout: str, rc: int = 0, stderr: str = ""):
        def _run(*_args, **_kwargs):
            return subprocess.CompletedProcess(["/fake/dcg"], rc, stdout, stderr)

        return _run

    monkeypatch.setattr(
        guard.subprocess, "run", fake_run('{"dcg_verdict":"allow"}\n', 0)
    )
    assert guard.check_dcg("echo ok") is None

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

    monkeypatch.setattr(guard.subprocess, "run", fake_run("", 0))
    assert guard.check_dcg("echo ok") is not None

    monkeypatch.setattr(guard.subprocess, "run", fake_run("", 1, "boom"))
    assert guard.check_dcg("echo ok") is not None
    assert guard.check_dcg("mise install") is None


@pytest.mark.parametrize("raw", ["", "not-json", "[]"])
def test_main_fails_closed_on_malformed_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], raw: str
) -> None:
    monkeypatch.setattr(guard.sys, "stdin", io.StringIO(raw))
    assert guard.main([]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_zcode_entrypoint_subprocess_blocks_push() -> None:
    payload = json.dumps(
        {
            "tool_name": "Bash",
            "tool_input": {"command": "/usr/bin/git push origin main"},
        }
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(ZCODE_ENTRYPOINT)],
        input=payload,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert data["hookSpecificOutput"]["permissionDecision"] == "deny"
