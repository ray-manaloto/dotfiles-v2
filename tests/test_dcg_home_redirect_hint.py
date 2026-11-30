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


# (id, command template with {h} = fake home, expected reason or None for no hint).
# Verdicts mirror `dcg test --stdin` on real home paths (Stage 2 script).
CASES = [
    ("gt-existing", "echo a > {h}/dev/existing.txt", "exists"),
    ("fd2-existing", "echo a 2> {h}/dev/existing.txt", "exists"),
    ("clobber-existing", "echo a >| {h}/dev/existing.txt", "exists"),
    ("ampgt-existing", "echo a &> {h}/dev/existing.txt", "exists"),
    ("gtamp-existing", "echo a >&{h}/dev/existing.txt", "exists"),
    ("single-quoted-existing", "echo a > '{h}/dev/existing.txt'", "exists"),
    ("tilde-existing", "echo a > ~/dev/existing.txt", "exists"),
    ("missing-parent", "echo a > {h}/dev/nodir/new.txt", "no-parent"),
    (
        "mkdir-then-redirect",
        "mkdir -p {h}/dev/brainstorm && cat > {h}/dev/brainstorm/topic.md <<'EOF'\nhi\nEOF",
        "no-parent",
    ),
    ("dotdot-through-missing", "echo a > {h}/dev/nodir/../new.txt", "no-parent"),
    ("backslash-absent", "echo a > {h}/dev/zz\\-new.txt", "special"),
    ("double-quoted-absent", 'echo a > "{h}/dev/zz-new.txt"', None),
    ("mixed-quotes-absent", 'echo a > "{h}/dev"/zz-new.txt', "special"),
    ("empty-quotes-suffix", 'echo a > {h}/dev/zz-new.txt""', "special"),
    ("quoted-space-absent", "echo a > '{h}/dev/zz new.txt'", "special"),
    ("quoted-tilde", 'echo a > "~/dev/zz-new.txt"', "special"),
    ("glob-absent", "echo a > {h}/dev/zz*", "special"),
    ("brace-absent", "echo a > {h}/dev/{{zz1,zz2}}", "special"),
    ("hash-absent", "echo a > {h}/dev/zz-new.txt#x", "special"),
    ("absent-with-parent", "echo a > {h}/dev/new.txt", None),
    ("single-quoted-absent", "echo a > '{h}/dev/new.txt'", None),
    ("trailing-slash-absent", "echo a > {h}/dev/newdir/", None),
    ("trailing-slash-existing-dir", "echo a > {h}/dev/", "exists"),
    ("trailing-slash-tilde-home", "echo a > ~/", "exists"),
    ("trailing-slash-missing-parent", "echo a > {h}/dev/nodir/deeper/", "no-parent"),
    ("bang-absent", "echo a > {h}/dev/zz!x.txt", "special"),
    ("caret-absent", "echo a > {h}/dev/zz^x.txt", "special"),
    ("close-bracket-absent", "echo a > {h}/dev/zz]x.txt", "special"),
    ("single-quoted-glob", "echo a > '{h}/dev/zz*'", "special"),
    ("single-quoted-dollar", "echo a > '{h}/dev/zz$x'", "special"),
    ("single-quoted-backquote", "echo a > '{h}/dev/zz`x'", "special"),
    ("trailing-dot-absent", "echo a > {h}/dev/zznew/.", None),
    ("double-quoted-glob", 'echo a > "{h}/dev/zz*"', "special"),
    ("append", "echo a >> {h}/dev/existing.txt", None),
    ("tmp", "echo a > /tmp/x", None),
    ("relative", "echo a > relative.txt", None),
    ("dev-null", "echo a > /dev/null", None),
    ("fd-dup-then-tee", "cmd 2>&1 | tee -a {h}/dev/existing.txt", None),
    ("quoted-text", "echo '> {h}/dev/existing.txt'", None),
    ("heredoc-body", "cat <<'EOF'\necho a > {h}/dev/existing.txt\nEOF", None),
    ("procsub-in", "diff <(ls) > {h}/dev/new.txt", None),
    ("dynamic", "echo a > $OUT/x", None),  # the dynamic-path hint covers it
    ("read-write", "echo a <> {h}/dev/existing.txt", None),
    ("procsub-out", "tee >({h}/x) </dev/null", None),
    ("comment", "ls # > {h}/dev/existing.txt", None),
]


@pytest.mark.parametrize(
    ("template", "reason"),
    [(t, r) for _, t, r in CASES],
    ids=[i for i, _, _ in CASES],
)
def test_find_home_truncate(home: Path, template: str, reason: str | None) -> None:
    cmd = template.format(h=home)
    got = hint.find_home_truncate(cmd, home=str(home))
    assert (got[1] if got else None) == reason, cmd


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


@pytest.mark.parametrize(
    "name", ["tmp dir", "tmp;dir", "tmp(dir)", "tmp&dir", "tmp|d", "tmp*d", "t\x27q"]
)
def test_self_check_survives_unusual_tmpdir(tmp_path: Path, name: str) -> None:
    unusual = tmp_path / name
    unusual.mkdir()
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(HOOK), "--self-check"],
        capture_output=True,
        text=True,
        env={"TMPDIR": str(unusual), "PATH": "/usr/bin:/bin"},
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "home_truncate_redirects_hinted" in json.loads(proc.stdout)["checks"]


def test_self_check_covers_home_redirects() -> None:
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(HOOK), "--self-check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "home_truncate_redirects_hinted" in json.loads(proc.stdout)["checks"]
