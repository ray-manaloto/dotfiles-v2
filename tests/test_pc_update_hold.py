"""tasks/py/pc_update_hold.py: a sync or build and pc:update never run at the same time on pc (#1480)."""

from __future__ import annotations

import importlib.util
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import IO

import pytest

HOLD = Path(__file__).resolve().parents[1] / "tasks/py/pc_update_hold.py"
needs_flock = pytest.mark.skipif(
    not shutil.which("flock"), reason="the lock is util-linux flock on pc"
)


@pytest.fixture
def run(tmp_path):
    env = {
        **os.environ,
        "MISE_ENV": "linux,pc",  # on pc: no ssh
        "XDG_RUNTIME_DIR": str(tmp_path),
        "HOME": str(tmp_path),
    }

    def start(*command, wait="0", **extra):
        return subprocess.Popen(
            [sys.executable, "-I", "-B", str(HOLD), "--wait", wait, "--", *command],
            env={**env, **extra},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    return start


def _line(stream: IO[str] | None) -> str:
    assert stream is not None
    return stream.readline()


def _update(tmp_path, *command):
    """What `omarchy-update-lock run` does: an exclusive, non-blocking flock for the whole command."""
    lock = str(tmp_path / "omarchy-update.lock")
    return ["flock", "--exclusive", "--nonblock", lock, *command]


@needs_flock
def test_an_update_and_a_sync_exclude_each_other_and_syncs_do_not(run, tmp_path):
    sync = run("sh", "-c", "[ $1 = -- ] && echo up; read _; exit 7", "sh", "--")
    assert _line(sync.stdout) == "up\n"
    assert subprocess.run(_update(tmp_path, "true"), check=False).returncode == 1
    assert run("true").wait(timeout=20) == 0  # a second sync shares the lock
    sync.communicate("\n", timeout=20)
    assert sync.returncode == 7  # the command's own status
    update = subprocess.Popen(
        _update(tmp_path, "sh", "-c", "echo up; read _"),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert _line(update.stdout) == "up\n"
    late = run("echo", "started")
    out, err = late.communicate(timeout=20)
    assert (late.returncode, out) == (75, "")
    assert "pc:update still runs" in err
    waiting = run("echo", "started", wait="1")
    assert "waiting for pc:update" in _line(waiting.stderr)
    update.communicate("\n", timeout=20)
    assert waiting.communicate(timeout=20)[0] == "started\n"


@needs_flock
def test_a_stopped_sync_frees_the_lock_after_its_command(run, tmp_path):
    sync = run("sh", "-c", "trap 'echo cleaned; exit 3' TERM; echo up; read _")
    assert _line(sync.stdout) == "up\n"
    sync.send_signal(signal.SIGTERM)
    assert (
        sync.wait(timeout=20) == 3
    )  # its stdin is still open: only the signal ends it
    assert sync.communicate(timeout=20)[0] == "cleaned\n"
    assert subprocess.run(_update(tmp_path, "true"), check=False).returncode == 0


@pytest.mark.parametrize(
    ("phase", "uptime", "waits"),
    [("rebooting", 9999, True), ("draining", 30, True), ("draining", 9999, False)],
)
def test_the_resume_after_a_restart_gets_the_lock_first(
    run, tmp_path, phase, uptime, waits
):
    state = tmp_path / ".local/state/dotfiles-v2/pc-update/run.json"
    state.parent.mkdir(parents=True)
    state.write_text(f'{{\n  "phase": "{phase}"\n}}\n')
    cut = tmp_path / "cut"  # reads /proc/uptime
    cut.write_text(f"#!/bin/sh\necho {uptime}\n")
    cut.chmod(0o755)
    path = f"{tmp_path}{os.pathsep}{os.environ['PATH']}"
    late = run("echo", "started", PATH=path)
    out = late.communicate(timeout=20)[0]
    assert (tmp_path / "omarchy-update.lock").exists() is not waits
    if waits:
        assert (late.returncode, out) == (75, "")


def test_an_offline_pc_starts_nothing(run, tmp_path):
    ssh = tmp_path / "ssh"
    ssh.write_text("#!/bin/sh\nexit 255\n")
    ssh.chmod(0o755)
    path = f"{tmp_path}{os.pathsep}{os.environ['PATH']}"
    late = run("echo", "started", wait="60", MISE_ENV="", PATH=path)
    assert late.communicate(timeout=20)[0] == ""
    assert late.returncode == 4


@pytest.mark.parametrize(
    ("second", "expected"), [("LOCKED", (0, "done\n")), ("BUSY", (75, ""))]
)
def test_a_lost_session_is_replaced_or_the_command_stops(
    run, tmp_path, second, expected
):
    """The first session answers and ends; the command outlives it only with a new lock."""
    ssh = tmp_path / "ssh"
    ssh.write_text(
        f"#!/bin/sh\n[ -e {tmp_path}/first ] || {{ : >{tmp_path}/first; echo LOCKED; exit; }}\n"
        f"echo {second}; read _\n"
    )
    ssh.chmod(0o755)
    path = f"{tmp_path}{os.pathsep}{os.environ['PATH']}"
    late = run("sh", "-c", "sleep 3; echo done", MISE_ENV="", PATH=path)
    out = late.communicate(timeout=30)[0]
    assert (late.returncode, out) == expected


def test_a_host_that_never_answers_is_offline(monkeypatch):
    spec = importlib.util.spec_from_file_location("pc_update_hold", HOLD)
    assert spec and spec.loader
    hold = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hold)
    monkeypatch.setattr(hold, "REPLY_S", 0.2)
    silent = subprocess.Popen(
        ["sleep", "30"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    monkeypatch.setattr(hold, "session", lambda host: silent)
    started = time.monotonic()
    assert hold.acquire("pc", 60) == hold.EX_OFFLINE
    assert time.monotonic() - started < 15
