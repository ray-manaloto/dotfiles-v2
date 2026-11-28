import json
import os
import subprocess
from pathlib import Path

import pytest

TIDY_TASK = Path(__file__).resolve().parents[1] / "tasks" / "herdr" / "tidy"


def term(
    address,
    *,
    agent="claude-code",
    status="done",
    cwd="",
    tab="lane",
):
    return {
        "address": address,
        "agent": agent,
        "status": status,
        "cwd": cwd,
        "where": f"space / {tab}",
    }


def _install_fake_hc(
    bin_dir: Path, terms: list[dict], *, ls_rc: int = 0, rm_rc: int = 0
) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    log_path = bin_dir / "hc.log"
    payload = json.dumps({"terminals": terms, "machines": [], "hidden_finished": 0})
    hc = bin_dir / "hc"
    hc.write_text(
        f"""#!/bin/sh
printf '%s\\n' "$*" >> '{log_path}'
if [ "$1" = "ls" ]; then
  if [ "{ls_rc}" -ne 0 ]; then
    echo "core down" >&2
    exit {ls_rc}
  fi
  printf '%s\\n' '{payload}'
  exit 0
fi
if [ "$1" = "rm" ] && [ "{rm_rc}" -ne 0 ]; then
  echo "nope" >&2
  exit {rm_rc}
fi
exit 0
""",
        encoding="utf-8",
    )
    hc.chmod(0o755)
    return log_path


@pytest.mark.parametrize(
    ("name", "spec", "closed"),
    [
        ("done", {"status": "done", "gone": True}, True),
        ("idle-agy", {"status": "idle", "agent": "antigravity", "gone": True}, False),
        ("blocked", {"status": "blocked", "gone": True}, False),
        ("remote", {"cwd": "/home/dev/wt"}, False),
        ("relative", {"cwd": "wt"}, False),
        ("working", {"status": "working", "gone": True}, False),
        ("shell", {"agent": None, "gone": True}, False),
        ("zsh", {"agent": "zsh", "gone": True}, False),
        ("live-cwd", {"gone": False}, False),
        ("kept", {"tab": "credits-claude", "gone": True}, False),
        ("self", {"address": "me", "gone": True}, False),
        ("no-cwd", {"cwd": ""}, False),
    ],
)
def test_sweep_rules(tmp_path: Path, name: str, spec: dict, closed: bool) -> None:
    home = tmp_path / "home"
    live_dir = home / "live"
    live_dir.mkdir(parents=True)
    gone_dir = home / "__herdr_tidy_gone__" / name
    cwd_val = spec.get("cwd")
    if cwd_val is None:
        cwd_val = str(gone_dir if spec.get("gone") else live_dir)
    row = term(
        spec.get("address", "a"),
        agent=spec.get("agent", "claude-code"),
        status=spec.get("status", "done"),
        cwd=cwd_val,
        tab=spec.get("tab", "lane"),
    )
    if row["agent"] is None:
        del row["agent"]
    log = _install_fake_hc(tmp_path / "bin", [row])
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "HC_TERMINAL_ID": "me",
        "usage_apply": "true",
        "usage_keep": "credits-claude",
    }
    env.pop("HERDR_TERMINAL", None)
    env.pop("HERDR_TAB", None)

    proc = subprocess.run(
        ["bash", str(TIDY_TASK)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = log.read_text(encoding="utf-8").splitlines()
    if closed:
        assert calls == ["ls --json", "kill a", "rm a"]
    else:
        assert calls == ["ls --json"]


def test_cwd_scopes_to_the_landed_worktree(tmp_path: Path) -> None:
    wt = tmp_path / "wt-a"
    (wt / "sub").mkdir(parents=True)
    sibling = tmp_path / "wt-ab"
    sibling.mkdir()
    link = tmp_path / "link"
    link.symlink_to(wt, target_is_directory=True)
    (link / "x").mkdir(exist_ok=True)
    terms = [
        term("in", cwd=str(wt)),
        term("sub", cwd=str(wt / "sub"), status="idle"),
        term("via-link", cwd=str(link / "x")),
        term("busy", cwd=str(wt), status="working"),
        term("sibling", cwd=str(sibling)),
    ]
    log = _install_fake_hc(tmp_path / "bin", terms)
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
    }
    for k in ("HC_TERMINAL_ID", "HERDR_TERMINAL", "HERDR_TAB"):
        env.pop(k, None)

    proc = subprocess.run(
        ["shipkit", "herdr", "tidy", "--apply", "--cwd", str(wt)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = log.read_text(encoding="utf-8").splitlines()
    assert calls == [
        "ls --json",
        "kill in",
        "rm in",
        "kill sub",
        "rm sub",
        "kill via-link",
        "rm via-link",
    ]


def test_task_keep_and_self(tmp_path: Path) -> None:
    gone = tmp_path / "gone"
    terms = [
        term("me", cwd=str(gone)),
        term("k", tab="credits-claude", cwd=str(gone)),
        term("a", cwd=str(gone)),
    ]
    log = _install_fake_hc(tmp_path / "bin", terms)
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "HC_TERMINAL_ID": "me",
        "usage_apply": "true",
        "usage_keep": "credits-claude,x",
    }
    proc = subprocess.run(
        ["bash", str(TIDY_TASK)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [
        "ls --json",
        "kill a",
        "rm a",
    ]


def test_task_dry_run_closes_nothing(tmp_path: Path) -> None:
    gone = tmp_path / "gone"
    log = _install_fake_hc(tmp_path / "bin", [term("a", cwd=str(gone))])
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
    }
    for k in (
        "usage_apply",
        "usage_keep",
        "HC_TERMINAL_ID",
        "HERDR_TERMINAL",
        "HERDR_TAB",
    ):
        env.pop(k, None)
    proc = subprocess.run(
        ["bash", str(TIDY_TASK)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert log.read_text(encoding="utf-8").splitlines() == ["ls --json"]
    assert "would close lane (a)" in proc.stdout


def test_task_apply_and_failure(tmp_path: Path) -> None:
    gone = tmp_path / "gone"
    terms = [term("a", cwd=str(gone))]
    log = _install_fake_hc(tmp_path / "bin", terms)
    base_env = {
        **os.environ,
        "HOME": str(tmp_path),
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "usage_apply": "true",
    }
    for k in ("usage_keep", "HC_TERMINAL_ID", "HERDR_TERMINAL", "HERDR_TAB"):
        base_env.pop(k, None)
    ok = subprocess.run(
        ["bash", str(TIDY_TASK)],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0
    assert log.read_text(encoding="utf-8").splitlines() == [
        "ls --json",
        "kill a",
        "rm a",
    ]

    _install_fake_hc(tmp_path / "bin", terms, rm_rc=1)
    fail = subprocess.run(
        ["bash", str(TIDY_TASK)],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert fail.returncode == 1
    assert "FAILED lane (a)" in fail.stderr


def test_task_hc_ls_failure_exits_2(tmp_path: Path) -> None:
    _install_fake_hc(tmp_path / "bin", [], ls_rc=1)
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
    }
    for k in ("usage_apply", "usage_keep"):
        env.pop(k, None)
    proc = subprocess.run(
        ["bash", str(TIDY_TASK)], env=env, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 2
