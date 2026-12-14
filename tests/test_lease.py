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
    # watchdog, which killed it first and left an unreaped zombie on which macOS killpg
    # fails with EPERM; both outcomes are injected here instead.
    killed = []

    def fake_killpg(pgid, sig):
        killed.append((pgid, sig))
        if pgid == 4343:
            raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(lease.os, "killpg", fake_killpg)
    monkeypatch.setattr(
        lease,
        "pid_state",
        lambda rec: "gone" if (rec["pgid"], signal.SIGTERM) in killed else "alive",
    )
    monkeypatch.setattr(lease, "ps_zombie", lambda pid: pid == 4343)
    expired = time.time() - 1
    for lease_id, pgid in (("aaaa0001", 4242), ("bbbb0002", 4343)):
        lease.save(
            {
                "id": lease_id,
                "name": "t",
                "pid": pgid,
                "pgid": pgid,
                "started": "x",
                "deadline": expired,
            }
        )
    assert lease.main(["sweep", "--check"]) == 1
    out = capsys.readouterr().out
    assert "EXPIRED aaaa0001" in out and "EXPIRED bbbb0002" in out
    assert killed == []
    assert lease.main(["sweep"]) == 0
    out = capsys.readouterr().out
    assert "aaaa0001: killed (expired)" in out
    # the zombie-only group (EPERM, leader is a zombie) counts as already gone
    assert "bbbb0002: already gone" in out
    assert killed == [(4242, signal.SIGTERM), (4343, signal.SIGTERM)]
    assert lease.all_leases() == []


def test_watchdog_enforces_the_deadline(capsys):
    lease_id = _start(None, capsys, command="sleep 60", deadline="1s")
    record = lease.load(lease_id)
    deadline = time.time() + 10
    while time.time() < deadline and lease.alive(record):
        time.sleep(0.2)
    assert not lease.alive(record)
