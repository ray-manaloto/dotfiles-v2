"""heredoc-script-hint names dcg's redirect-truncate-root-home shape before the command runs (#prop-3f42488ef1f5).

dcg blocks a truncating redirect (`>`, `>|`, `N>`, `&>`) to a literal path under $HOME when the
target already exists or its parent directory does not exist yet. A `mkdir -p` earlier in the same
command does not help: dcg checks before anything runs. Verdicts below were checked with
`dcg test --stdin` (Stage 2).
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = (
    Path(__file__).resolve().parents[1]
    / "unix/home/.gemini/config/hooks/heredoc-script-hint.py"
)
_spec = importlib.util.spec_from_file_location("heredoc_script_hint_home", HOOK)
assert _spec and _spec.loader
hint = importlib.util.module_from_spec(_spec)
sys.modules["heredoc_script_hint_home"] = hint
_spec.loader.exec_module(hint)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    (tmp_path / "dev").mkdir()
    (tmp_path / "dev" / "existing.txt").write_text("x\n")
    return tmp_path


def cases(h: Path) -> list[tuple[str, str | None]]:
    """(command, expected reason or None for no hint)."""
    return [
        (f"echo a > {h}/dev/existing.txt", "exists"),
        (f"echo a 2> {h}/dev/existing.txt", "exists"),
        (f"echo a >| {h}/dev/existing.txt", "exists"),
        (f"echo a &> {h}/dev/existing.txt", "exists"),
        (f"echo a > '{h}/dev/existing.txt'", "exists"),
        ("echo a > ~/dev/existing.txt", "exists"),
        (f"echo a > {h}/dev/nodir/new.txt", "no-parent"),
        (
            f"mkdir -p {h}/dev/brainstorm && cat > {h}/dev/brainstorm/topic.md <<'EOF'\nhi\nEOF",
            "no-parent",
        ),
        (f"echo a > {h}/dev/new.txt", None),  # absent target, parent exists: allowed
        (f"echo a >> {h}/dev/existing.txt", None),  # append
        ("echo a > /tmp/x", None),
        ("echo a > relative.txt", None),
        ("echo a > /dev/null", None),
        (f"cmd 2>&1 | tee -a {h}/dev/existing.txt", None),
        (f"echo '> {h}/dev/existing.txt'", None),  # quoted, not a redirect
        (f"cat <<'EOF'\necho a > {h}/dev/existing.txt\nEOF", None),  # heredoc body
        (f"diff <(ls) > {h}/dev/new.txt", None),
        ("echo a > $OUT/x", None),  # dynamic: the existing dynamic-path hint covers it
        (
            f"echo a > {h}/dev/nodir/../new.txt",
            "no-parent",
        ),  # raw path, as dcg checks it
        (f"echo a > {h}/dev/exist\\ing.txt", "exists"),  # backslash escape
        (f"echo a >&{h}/dev/existing.txt", "exists"),
        (f"echo a <> {h}/dev/existing.txt", None),  # read-write open
        (f"tee >({h}/x) </dev/null", None),  # output process substitution
        (f"ls # > {h}/dev/existing.txt", None),  # comment
    ]


CASE_IDS = range(24)


@pytest.mark.parametrize("idx", CASE_IDS)
def test_find_home_truncate(home: Path, idx: int) -> None:
    cmd, reason = cases(home)[idx]
    got = hint.find_home_truncate(cmd, home=str(home))
    assert (got[1] if got else None) == reason, cmd


def test_case_ids_cover_all(home: Path) -> None:
    assert len(cases(home)) == len(CASE_IDS)


def test_tilde_user_target(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        hint.os.path, "expanduser", lambda p: str(home) + p[len("~me") :]
    )
    got = hint.find_home_truncate("echo a > ~me/dev/existing.txt", home=str(home))
    assert got == ("~me/dev/existing.txt", "exists")


def test_post_tool_use_stays_quiet(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(home))
    raw = json.dumps(
        {
            "tool_name": "Bash",
            "tool_input": {"command": f"echo a > {home}/dev/existing.txt"},
        }
    )
    assert hint.run_hook(raw, "codex", "post-tool-use") == {}


@pytest.mark.parametrize("harness", ["claude", "codex", "agy"])
def test_hook_entry_hints_through_stdin_contract(home: Path, harness: str) -> None:
    cmd = f"mkdir -p {home}/dev/b && cat > {home}/dev/b/t.md <<'EOF'\nhi\nEOF"
    payload = (
        {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
        if harness == "agy"
        else {"tool_name": "Bash", "tool_input": {"command": cmd}}
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(HOOK), "--harness", harness],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
        check=False,
    )
    assert proc.returncode == 0
    out = proc.stdout
    assert "redirect-truncate-root-home" in out and "deny" not in out


def test_hook_quiet_for_allowed_redirect(home: Path) -> None:
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": f"echo a > {home}/dev/new.txt"},
    }
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(HOOK), "--harness", "claude"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
        check=False,
    )
    assert proc.returncode == 0 and json.loads(proc.stdout) == {}


def test_self_check_covers_home_redirects() -> None:
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(HOOK), "--self-check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "home_truncate_redirects_hinted" in json.loads(proc.stdout)["checks"]
