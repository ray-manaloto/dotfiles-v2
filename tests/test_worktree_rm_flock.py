"""Worktree retirement with a gate flock file left in the worktree's gitdir.

`tasks/py/local_gate_receipt.py` takes `fcntl.flock` on `<gitdir>/dotfiles-local-gates-v2.lock` (and the
pytest twin) and leaves the file behind when the gate exits. shipkit runs its retirement preflight, which
scans the gitdir for lock files, whenever it is about to close an agent tab in the worktree: the self-land
of `pr:land` and `--force-live-tabs`. shipkit 0.1.5 read any `*.lock` there as a held git lock and refused
(land logs 517, 526, 567); 0.1.6 counts such a file as held only while a process holds the flock.

These cases drive the real pinned shipkit (conftest points DOTFILES_SHIPKIT_BIN at the pin) through
`worktree rm --force-live-tabs`, the path that runs the same preflight without a landing terminal, with a
fake `hc` that reports one agent tab working in the worktree.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
from pathlib import Path

import pytest

GATE_LOCKS = ("dotfiles-local-gates-v2.lock", "dotfiles-local-pytest-v2.lock")

# One managed agent tab (t1) works in the worktree until `hc rm t1` closes it.
FAKE_HC = """#!/bin/sh
state="$FAKE_HC_STATE"
case "$1" in
  ls) if [ -e "$state/closed" ]; then echo '[]'; else
        echo '[{"address":"t1","agent":"claude","status":"working","where":"test / gated"}]'; fi ;;
  get) printf '%s\\n' "$FAKE_HC_DETAIL" ;;
  interrupt|kill) : ;;
  rm) : > "$state/closed" ;;
  *) exit 2 ;;
esac
"""
# shipkit records the tab's resume ID with `mise -C $HOME run -q roll:session <address>`.
FAKE_MISE = """#!/bin/sh
case "$*" in *roll:session*) echo resume01 ;; *) exit 2 ;; esac
"""


def _git(*args: str, cwd: Path, env: dict[str, str]) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def gated(tmp_path: Path, agent_free_ps: Path) -> dict:
    """A main repo plus a merged sibling worktree, clean, with one agent tab working in it."""
    shipkit = os.environ.get("DOTFILES_SHIPKIT_BIN")
    if not shipkit:
        pytest.fail(
            "pinned shipkit not installed: mise -C unix/home/.config/mise install --locked"
        )
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("GIT_", "HC_", "HERDR_", "SHIPKIT_"))
    }
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL="/dev/null",
        XDG_CONFIG_HOME="/dev/null",
        HK="0",
    )
    main_repo = tmp_path / "dotfiles-v2"
    main_repo.mkdir()
    _git("init", "-b", "main", str(main_repo), cwd=tmp_path, env=env)
    _git("config", "user.name", "Test", cwd=main_repo, env=env)
    _git("config", "user.email", "t@example.invalid", cwd=main_repo, env=env)
    (main_repo / "README").write_text("x\n", encoding="utf-8")
    _git("add", "README", cwd=main_repo, env=env)
    _git("commit", "-m", "init", cwd=main_repo, env=env)
    worktree = tmp_path / "dotfiles-v2-gated"
    _git(
        "worktree",
        "add",
        "-b",
        "wt/gated",
        str(worktree),
        "HEAD",
        cwd=main_repo,
        env=env,
    )
    gitdir = Path(_git("rev-parse", "--absolute-git-dir", cwd=worktree, env=env))

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("hc", FAKE_HC), ("mise", FAKE_MISE)):
        (bin_dir / name).write_text(body, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    hc_state = tmp_path / "hc-state"
    hc_state.mkdir()
    env.update(
        PATH=os.pathsep.join((str(bin_dir), str(agent_free_ps), env.get("PATH", ""))),
        HOME=str(tmp_path / "home"),
        XDG_STATE_HOME=str(tmp_path / "state"),
        FAKE_HC_STATE=str(hc_state),
        FAKE_HC_DETAIL=json.dumps(
            {
                "address": "t1",
                "state": "running",
                "foreground": {"argv": ["claude"], "cwd": str(worktree), "pid": 0},
            }
        ),
    )
    (tmp_path / "home").mkdir()
    return {
        "shipkit": shipkit,
        "env": env,
        "main_repo": main_repo,
        "worktree": worktree,
        "gitdir": gitdir,
        "hc_state": hc_state,
    }


def _leave_unheld(gitdir: Path, *names: str) -> None:
    """Exactly what local_gate_receipt.py leaves behind: a file opened for append, flocked, closed."""
    for name in names:
        with (gitdir / name).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _assert_retired(gated: dict, proc: subprocess.CompletedProcess[str]) -> None:
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (gated["hc_state"] / "closed").exists()
    assert not gated["worktree"].exists()
    assert not gated["gitdir"].exists()
    assert (
        _git("branch", "--list", "wt/gated", cwd=gated["main_repo"], env=gated["env"])
        == ""
    )


def _force_live_tabs_rm(gated: dict) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [gated["shipkit"], "worktree", "rm", "--force-live-tabs", "--", "gated"],
        cwd=gated["main_repo"],
        env=gated["env"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=120,
    )


def test_control_without_lock_files_retires(gated: dict) -> None:
    """The tab-closing retirement path works end to end in this fixture (green on every pin)."""
    _assert_retired(gated, _force_live_tabs_rm(gated))


@pytest.mark.parametrize(
    "names",
    [(GATE_LOCKS[0],), (GATE_LOCKS[1],), GATE_LOCKS],
    ids=["gates", "pytest", "both"],
)
def test_unheld_gate_lock_in_gitdir_does_not_block_retirement(
    gated: dict, names: tuple[str, ...]
) -> None:
    _leave_unheld(gated["gitdir"], *names)

    _assert_retired(gated, _force_live_tabs_rm(gated))


def test_held_gate_lock_in_gitdir_still_blocks_retirement(gated: dict) -> None:
    _leave_unheld(gated["gitdir"], *GATE_LOCKS)
    with (gated["gitdir"] / GATE_LOCKS[0]).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        proc = _force_live_tabs_rm(gated)

    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert GATE_LOCKS[0] in proc.stderr
    # Refused in the preflight, before any tab was closed.
    assert not (gated["hc_state"] / "closed").exists()
    assert gated["worktree"].is_dir()
    assert all((gated["gitdir"] / name).is_file() for name in GATE_LOCKS)
