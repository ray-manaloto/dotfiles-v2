"""Unit tests for the lease helper (tasks/py/lease.py)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time

import pytest
from tasks_py_loader import load_module

lease = load_module("lease")


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("LEASE_STATE_DIR", str(tmp_path / "leases"))


def _start(monkeypatch, capsys, command="sleep 60", deadline="60s"):
    assert (
        lease.main(["start", "--name", "t", "--deadline", deadline, "--cmd", command])
        == 0
    )
    return capsys.readouterr().out.strip()


def test_parse_duration():
    assert lease.parse_duration("90") == 90
    assert lease.parse_duration("90s") == 90
    assert lease.parse_duration("15m") == 900
    assert lease.parse_duration("1h") == 3600
    with pytest.raises(SystemExit):
        lease.parse_duration("bogus")


def test_start_status_kill_round_trip(capsys):
    lease_id = _start(None, capsys)
    record = lease.load(lease_id)
    assert lease.alive(record)
    assert lease.main(["status", "--id", lease_id, "--json"]) == 0
    view = json.loads(capsys.readouterr().out)[0]
    assert view["alive"] is True and view["pid"] == record["pid"]
    assert lease.main(["kill", "--id", lease_id]) == 0
    assert not lease.alive(record)
    assert lease.all_leases() == []


def test_kill_never_signals_a_reused_pid(capsys):
    lease_id = _start(None, capsys, command="sleep 60")
    path = lease.lease_path(lease_id)
    record = json.loads(path.read_text())
    original = int(record["pid"])
    keeper = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        record.update(
            pid=keeper.pid, pgid=keeper.pid, started="Thu Jan  1 00:00:00 1970"
        )
        path.write_text(json.dumps(record))
        assert lease.main(["kill", "--id", lease_id]) == 0
        assert keeper.poll() is None  # the stranger survived
        assert not path.exists()
    finally:
        keeper.kill()
        os.kill(original, signal.SIGTERM)


def test_sweep_check_flags_then_kills_an_expired_lease(capsys, monkeypatch):
    # Deterministic: no real child, watcher or signal. A real `sleep` raced the lease's own
    # watchdog (which killed it first and left an unreaped zombie, so macOS killpg failed with EPERM).
    me = os.getpid()
    monkeypatch.setattr(lease, "ps_zombie", lambda pid: True)
    assert lease.pid_state({"pid": me, "started": lease.ps_start(me)}) == "gone"
    monkeypatch.setattr(lease, "ps_zombie", lambda pid: False)
    assert lease.pid_state({"pid": me, "started": lease.ps_start(me)}) == "alive"

    killed = []
    monkeypatch.setattr(
        lease.os, "killpg", lambda pgid, sig: killed.append((pgid, sig))
    )
    monkeypatch.setattr(lease, "pid_state", lambda rec: "gone" if killed else "alive")
    record = {
        "id": "deadbeef",
        "name": "t",
        "pid": 4242,
        "pgid": 4242,
        "started": "x",
        "deadline": time.time() - 1,
    }
    lease.save(record)
    assert lease.main(["sweep", "--check"]) == 1
    assert "EXPIRED deadbeef" in capsys.readouterr().out
    assert killed == []
    assert lease.main(["sweep"]) == 0
    assert killed == [(4242, signal.SIGTERM)]
    assert lease.all_leases() == []


def test_watchdog_enforces_the_deadline(capsys):
    lease_id = _start(None, capsys, command="sleep 60", deadline="1s")
    record = lease.load(lease_id)
    deadline = time.time() + 10
    while time.time() < deadline and lease.alive(record):
        time.sleep(0.2)
    assert not lease.alive(record)
