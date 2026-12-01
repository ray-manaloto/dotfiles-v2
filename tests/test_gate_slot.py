"""gate:slot acquire, wait, release, status and reap-dead, with a temp slot dir and a stubbed load average."""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tasks/gate/slot"


def env_for(slots: Path, load: int, **usage: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("usage_", "DOTFILES_GATE"))
    }
    env.update(
        DOTFILES_GATE_SLOTS_DIR=str(slots),
        DOTFILES_GATE_LOAD=str(load),
        DOTFILES_GATE_POLL="1",
    )
    env.update({f"usage_{k}": v for k, v in usage.items()})
    return env


def start(slots: Path, load: int, *cmd: str, **usage: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        ["bash", str(SCRIPT)],
        env=env_for(slots, load, cmd=shlex.join(cmd), who="tester", **usage),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def run(
    slots: Path, load: int, *cmd: str, **usage: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT)],
        env=env_for(slots, load, **({"cmd": shlex.join(cmd)} if cmd else {}), **usage),
        capture_output=True,
        text=True,
        timeout=60,
    )


def wait_for(path: Path, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.05)


def test_runs_command_and_releases_slot(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    res = run(slots, 5, "bash", "-c", f"cat {slots}/s1/owner; exit 7")
    assert res.returncode == 7
    assert "who=" in res.stdout and "pid=" in res.stdout and "token=" in res.stdout
    assert not (slots / "s1").exists()


@pytest.mark.parametrize(
    ("load", "slot"), [(59, "s1"), (45, "s1"), (25, "s1"), (10, "s1")]
)
def test_picks_first_free_slot_by_load(tmp_path: Path, load: int, slot: str) -> None:
    slots = tmp_path / "slots"
    res = run(slots, load, "bash", "-c", f"ls {slots}")
    assert res.stdout.split() == [slot]


def test_high_load_waits_then_times_out_without_running(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    marker = tmp_path / "ran"
    res = run(slots, 80, "touch", str(marker), timeout="2")
    assert res.returncode == 75
    assert not marker.exists()


def test_never_touches_a_foreign_slot(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    foreign = slots / "s1"
    foreign.mkdir(parents=True)
    (foreign / "owner").write_text(
        "token=foreign\npid=1\nwho=other\nstarted=1\ncmd=x\n"
    )
    # Only s1 is eligible at load 50; it is taken, so we time out and the foreign slot stays intact.
    res = run(slots, 50, "true", timeout="2")
    assert res.returncode == 75
    assert (foreign / "owner").read_text().startswith("token=foreign")
    # At load 25 s2 is eligible; the foreign s1 is still untouched afterwards.
    res = run(slots, 25, "true")
    assert res.returncode == 0
    assert (foreign / "owner").exists()


def test_ownerless_slot_is_never_removed(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    (slots / "s1").mkdir(parents=True)
    assert run(slots, 50, "true", timeout="2").returncode == 75
    assert run(slots, 0, reap_dead="true").returncode == 0
    assert (slots / "s1").is_dir()
    assert "ownerless" in run(slots, 0, status="true").stdout


def test_two_concurrent_acquirers_get_distinct_slots(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    gate = tmp_path / "gate"
    holders = [
        start(slots, 5, "bash", "-c", f"while [ ! -e {gate} ]; do sleep 0.05; done")
        for _ in range(3)
    ]
    try:
        deadline = time.monotonic() + 15
        while len([p for p in slots.glob("s*/owner")]) < 2:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        held = sorted(p.parent.name for p in slots.glob("s*/owner"))
        assert len(set(held)) == len(held)
    finally:
        gate.write_text("go")
        for p in holders:
            p.communicate(timeout=30)
    assert not list(slots.glob("s*"))


def test_waiter_gets_slot_after_release(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    gate = tmp_path / "gate"
    # Load 50 admits only s1.
    first = start(
        slots, 50, "bash", "-c", f"while [ ! -e {gate} ]; do sleep 0.05; done"
    )
    wait_for(slots / "s1/owner")
    second = start(slots, 50, "echo", "second-ran")
    time.sleep(1.5)
    assert second.poll() is None
    assert (slots / "s1/owner").read_text().count("token=") == 1
    gate.write_text("go")
    out, _ = second.communicate(timeout=30)
    first.communicate(timeout=30)
    assert "second-ran" in out
    assert not (slots / "s1").exists()


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_signal_releases_slot_and_stops_child(
    tmp_path: Path, sig: signal.Signals
) -> None:
    slots = tmp_path / "slots"
    proc = start(slots, 5, "sleep", "300")
    wait_for(slots / "s1/owner")
    proc.send_signal(sig)
    proc.communicate(timeout=30)
    assert not (slots / "s1").exists()


def test_does_not_release_a_slot_that_changed_hands(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    owner = slots / "s1/owner"
    script = f"printf 'token=other\\npid=1\\nwho=x\\nstarted=1\\ncmd=y\\n' > {owner}"
    res = run(slots, 5, "bash", "-c", script)
    assert res.returncode == 0
    assert owner.read_text().startswith("token=other")


def test_status_and_reap_dead(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    (slots / "s1").mkdir(parents=True)
    (slots / "s1/owner").write_text(
        f"token=t\npid={dead.pid}\nwho=ghost\nstarted=1\ncmd=gate\n"
    )
    live = start(
        slots, 25, "sleep", "300"
    )  # takes s2 because s1 is held and load 25 < 30
    try:
        wait_for(slots / "s2/owner")
        status = run(slots, 25, status="true").stdout
        assert "s1" in status and "DEAD" in status and "ghost" in status
        assert "s2" in status and "alive" in status and "tester" in status
        assert "s3" in status and "free" in status
        reaped = run(slots, 25, reap_dead="true").stdout
        assert "reaped" in reaped and "s1" in reaped and "ghost" in reaped
        assert not (slots / "s1").exists()
        assert (slots / "s2/owner").exists()
    finally:
        live.terminate()
        live.communicate(timeout=30)
    assert not (slots / "s2").exists()


def test_requires_a_command(tmp_path: Path) -> None:
    assert run(tmp_path / "slots", 5).returncode == 2
