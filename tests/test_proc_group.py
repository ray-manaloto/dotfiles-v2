"""Fixtures leave no orphaned processes: `run_in_group` kills a fake-git exec loop that `subprocess.run` would orphan.

The loop is the one that drove the Mac to 70%+ sys CPU: a fixture's fake `git` (first on PATH) execs `$REAL_GIT`;
when `$REAL_GIT` is a wrapper that drops its own directory from PATH and execs the next `git` it finds, it finds the
fake again and the pair re-exec each other forever. Killing only the direct child leaves that grandchild running.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

import pytest
from proc_group import kill_group, run_in_group

FAKE_GIT = '#!/bin/sh\nexec "$REAL_GIT" "$@"\n'
# A PATH-walking wrapper: skip my own directory, exec the next `git` on PATH (the old sanctioned shim's shape).
# No subshell: the loop is a single exec'ing process, so the group holds no short-lived forks to race the kill.
BOUNCE_GIT = """#!/bin/sh
self=${0%/*}
IFS=:
for d in $PATH; do
  [ "$d" = "$self" ] && continue
  [ -x "$d/git" ] && exec "$d/git" "$@"
done
exit 127
"""


def _exe(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(0o755)


def _loop_fixture(tmp_path: Path) -> tuple[list[str], dict[str, str]]:
    _exe(tmp_path / "fake/git", FAKE_GIT)
    _exe(tmp_path / "wrapper/git", BOUNCE_GIT)
    env = {
        "PATH": f"{tmp_path / 'fake'}:{tmp_path / 'wrapper'}:/usr/bin:/bin",
        "REAL_GIT": str(tmp_path / "wrapper/git"),
    }
    # The shell forks `git`, so the loop runs as a grandchild of the test, exactly like a fixture's script.
    return ["/bin/sh", "-c", "git status; echo unreachable"], env


def _group_alive(pgid: int, settle: float = 5.0) -> bool:
    """Whether any process is left in the group, after giving SIGKILL and the reaper `settle` seconds.

    A killed process stays a zombie group member until PID 1 reaps it: this assumes a reaping init (launchd on macOS,
    `--init` in the dotfiles-v2 containers). macOS answers EPERM for a group whose only members are zombies (a
    live member of our own uid always accepts signal 0), so EPERM counts as no live process."""
    deadline = time.monotonic() + settle
    while True:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):
            return False
        if time.monotonic() > deadline:
            return True
        time.sleep(0.1)


def test_killing_only_the_direct_child_orphans_the_loop(tmp_path: Path) -> None:
    """Control arm: the shape subprocess.run(timeout=...) uses leaves the looping grandchild alive."""
    argv, env = _loop_fixture(tmp_path)
    proc = subprocess.Popen(
        argv,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,  # only so this arm can clean up after itself
    )
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            proc.wait(timeout=1)
        proc.send_signal(signal.SIGKILL)  # what subprocess.run does on timeout
        proc.wait()
        assert _group_alive(proc.pid, settle=0.5), "the loop should outlive its parent"
    finally:
        kill_group(proc.pid)
    assert not _group_alive(proc.pid)


def test_run_in_group_leaves_no_process_after_a_timeout(tmp_path: Path) -> None:
    argv, env = _loop_fixture(tmp_path)
    pidfile = tmp_path / "pgid"
    argv[-1] = (
        f"echo $$ > '{pidfile}'; {argv[-1]}"  # the shell leads the new session: its pid is the group id
    )
    with pytest.raises(subprocess.TimeoutExpired):
        run_in_group(argv, env=env, timeout=1)
    assert not _group_alive(int(pidfile.read_text()))


def test_run_in_group_returns_like_subprocess_run_and_reaps_background_children(
    tmp_path: Path,
) -> None:
    pidfile = tmp_path / "pgid"
    proc = run_in_group(
        [
            "/bin/sh",
            "-c",
            f"echo $$ > '{pidfile}'; read x; echo \"out:$x\"; echo err >&2; "
            "(sleep 30 >/dev/null 2>&1 &); exit 3",
        ],
        input="hi\n",
        env={"PATH": "/usr/bin:/bin"},
        timeout=20,
    )
    assert (proc.returncode, proc.stdout, proc.stderr) == (3, "out:hi\n", "err\n")
    assert not _group_alive(
        int(pidfile.read_text())
    )  # the background sleep went with the group
