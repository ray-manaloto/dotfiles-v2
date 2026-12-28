"""Unit tests for the lease helper (tasks/py/lease.py)."""

from __future__ import annotations

import fcntl
import json
import os
import select
import shlex
import signal
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from tasks_py_loader import load_module

lease = load_module("lease")


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DOTFILES_SYNC_WATCH_LAND", raising=False)
    monkeypatch.setenv("LEASE_STATE_DIR", str(tmp_path / "leases"))
    children = []
    spawn = subprocess.Popen

    def observe(*args, **kwargs):
        child = spawn(*args, **kwargs)
        if kwargs.get("start_new_session"):
            children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", observe)
    yield
    for child in children:
        if child.poll() is None:
            child.terminate()
        child.wait(timeout=10)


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


@pytest.mark.parametrize("action", ["kill", "sweep", "rollback"])
def test_disabled_watcher_keeps_cleanup_group_scoped(
    tmp_path, monkeypatch, capsys, action
):
    """An unrelated PID disappearing during a global census cannot block local cleanup."""
    (tmp_path / ".git").write_text("gitdir: fixture\n")
    monkeypatch.setenv("DOTFILES_SYNC_WATCH_LAND", "0")
    spawn = subprocess.Popen
    scans = []

    def observe(argv, **kwargs):
        if argv[0] == "ps" and "-A" in argv:
            scans.append(argv)
        return spawn(argv, **kwargs)

    def vanished(_):
        raise ProcessLookupError("unrelated PID exited")

    monkeypatch.setattr(subprocess, "Popen", observe)
    monkeypatch.setattr(lease.os, "getsid", vanished)
    if action == "rollback":
        monkeypatch.setattr(lease, "ps_command", vanished)
        with pytest.raises(SystemExit, match="startup failed"):
            _start(None, capsys)
    else:
        lease_id = _start(None, capsys)
        if action == "sweep":
            record = lease.load(lease_id)
            record["deadline"] = time.time() - 1
            lease.save(record)
            assert lease.main(["sweep"]) == 0
        else:
            assert lease.main(["kill", "--id", lease_id]) == 0
    assert not lease.all_leases()
    assert not scans


def test_provisional_lease_needs_confirmed_group_exit_when_watcher_off(monkeypatch):
    record = {
        "pid": 201,
        "pgid": 201,
        "sid": 201,
        "started": None,
        "worktrees": ["1:2"],
    }
    groups = iter(([201], [202], None, []))
    monkeypatch.setattr(lease, "live_members", lambda *_: next(groups))
    assert [lease.pid_state(record) for _ in range(4)] == [
        "unknown",  # No verified start time. Never signal the leader.
        "unknown",  # A child in the group still holds the reservation.
        "unknown",  # Unreadable group.
        "gone",
    ]


def test_linked_tree_protected_during_a_lease_even_after_chdir(
    tmp_path, monkeypatch, capsys
):
    marker = tmp_path / ".git"
    marker.write_text("gitdir: fixture\n")
    subdir = tmp_path / "subdir"
    subdir.mkdir()
    monkeypatch.chdir(subdir)
    children = []
    spawn = subprocess.Popen
    start = lease.ps_start

    def check_reservation(pid):
        (reserved,) = lease.all_leases()
        assert reserved["sid"] == os.getsid(pid) == pid
        assert reserved["started"] is None
        return start(pid)

    def observe(*args, **kwargs):
        child = spawn(*args, **kwargs)
        if kwargs.get("start_new_session"):
            children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", observe)
    monkeypatch.setattr(lease, "ps_start", check_reservation)
    with marker.open("rb") as watcher:
        fcntl.flock(watcher, fcntl.LOCK_EX)
        with pytest.raises(SystemExit, match="sync:watch"):
            _start(None, capsys)
        assert not children
        fcntl.flock(watcher, fcntl.LOCK_UN)
        lease_id = _start(None, capsys, "sh -c 'cd / && exec sleep 30'", "30s")
        try:
            assert lease.alive(lease.load(lease_id))
            assert lease.protects_worktree(marker.stat())
            with pytest.raises(BlockingIOError):
                fcntl.flock(watcher, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            lease.main(["kill", "--id", lease_id])
            for child in children:
                child.wait(timeout=5)
        assert not lease.protects_worktree(marker.stat())
        fcntl.flock(watcher, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize(
    "failure", ["save", "watchdog", "identity", "metadata", "rename", "early"]
)
def test_watchdog_startup_failure_reaps_child_outside_tree(
    tmp_path, monkeypatch, capsys, failure
):
    marker = tmp_path / ".git"
    marker.write_text("gitdir: fixture\n")
    monkeypatch.chdir(tmp_path)
    children = []
    spawn = subprocess.Popen

    def broken(*_):
        raise OSError("injected startup failure")

    def observe(argv, **kwargs):
        if not kwargs.get("start_new_session"):
            return spawn(argv, **kwargs)
        if "_watch" in argv:
            broken()
        kwargs["stdout"] = subprocess.PIPE
        child = spawn(argv, **kwargs)
        children.append(child)
        assert child.stdout is not None
        assert select.select([child.stdout], [], [], 10)[0]
        assert child.stdout.readline() == b"outside\n"
        return child

    monkeypatch.setattr(subprocess, "Popen", observe)
    if failure == "save":
        save = lease.save

        def fail_registration(record):
            if record["pid"]:
                broken()
            save(record)

        monkeypatch.setattr(lease, "save", fail_registration)
    if failure == "rename":
        monkeypatch.setattr(lease.os, "replace", broken)
    if failure == "identity":
        monkeypatch.setattr(lease, "ps_start", broken)
    if failure == "metadata":
        monkeypatch.setattr(lease, "ps_command", broken)
    if failure == "early":
        monkeypatch.setattr(lease, "ps_start", lambda _: None)
    try:
        with pytest.raises(SystemExit, match="startup"):
            _start(None, capsys, "sh -c 'cd / && echo outside && exec sleep 30'", "30s")
        if failure == "rename":
            assert not children  # Cannot reserve the tree before launch.
        else:
            assert len(children) == 1 and children[0].returncode is not None
        assert not lease.all_leases()
        assert not list(lease.state_dir().glob("*.tmp.*"))
        with marker.open("rb") as watcher:
            fcntl.flock(watcher, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=10)
            child.stdout.close()


def test_launch_error_clears_only_its_own_reservation(tmp_path, monkeypatch, capsys):
    marker = tmp_path / ".git"
    marker.write_text("gitdir: fixture\n")
    with pytest.raises(SystemExit, match="startup failed"):
        _start(None, capsys, "./missing-lease-command")
    assert not lease.protects_worktree(marker.stat())
    assert not list(lease.state_dir().iterdir())
    monkeypatch.setattr(lease.secrets, "token_hex", lambda _: "reserved")
    existing = lease.state_dir() / "reserved.log"
    existing.write_text("previous run")
    with pytest.raises(SystemExit, match="already in use"):
        _start(None, capsys)
    assert existing.read_text() == "previous run"
    record = {
        "id": "reserved",
        "pid": 0,
        "worktrees": [lease.worktree_key(marker.stat())],
    }
    lease.save(record)
    with pytest.raises(SystemExit, match="already in use"):
        _start(None, capsys)
    assert lease.load("reserved") == record
    assert lease.protects_worktree(marker.stat())


@pytest.mark.parametrize("failure", ["watchdog", "identity", "unknown"])
def test_failed_start_keeps_worktree_protected_until_group_exit(
    tmp_path, monkeypatch, capsys, failure
):
    marker = tmp_path / ".git"
    marker.write_text("gitdir: fixture\n")
    spawn = subprocess.Popen
    leaders = []

    def observe(argv, **kwargs):
        if not kwargs.get("start_new_session"):
            return spawn(argv, **kwargs)
        if "_watch" in argv:
            if failure == "unknown":
                monkeypatch.setattr(lease, "live_members", lambda *_: None)
            raise OSError("watchdog unavailable")
        kwargs.update(stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        child = spawn(argv, **kwargs)
        leaders.append(child)
        assert child.stdout is not None
        assert select.select([child.stdout], [], [], 10)[0]
        assert child.stdout.readline() == b"outside\n"
        return child

    # A successful group signal can reach only the leader. The descendant
    # below has no inherited lock or cwd inside the tree to protect it.
    def partial_signal(pgid, sig):
        assert pgid == leaders[0].pid and sig == signal.SIGKILL
        os.kill(pgid, sig)

    monkeypatch.setattr(subprocess, "Popen", observe)
    if failure == "identity":
        monkeypatch.setattr(lease, "ps_start", lambda _: None)
    if failure != "unknown":
        monkeypatch.setattr(lease.os, "killpg", partial_signal)
    program = """
import os, signal
signal.alarm(20)
if os.fork() == 0:
    signal.alarm(20)
    os.chdir("/")
    os.closerange(3, 65536)
    print("outside", flush=True)
os.read(0, 1)
"""
    try:
        with pytest.raises(SystemExit, match="cannot confirm group exit"):
            _start(None, capsys, shlex.join([sys.executable, "-I", "-c", program]))
        assert leaders[0].returncode is not None
        assert lease.protects_worktree(marker.stat())
        (record,) = lease.all_leases()
        assert lease.pid_state(record) == (
            "alive" if failure == "watchdog" else "unknown"
        )
    finally:
        for child in leaders:
            child.stdin.close()
            child.wait(timeout=10)
            assert select.select([child.stdout], [], [], 10)[0]
            assert not child.stdout.read()
            child.stdout.close()


@pytest.mark.parametrize(
    "case",
    [
        "command",
        "status",
        "warning",
        "missing-self",
        "malformed",
        "sid",
        "vanished",
        "live",
        "exited",
    ],
)
def test_session_census_must_prove_vacancy(tmp_path, monkeypatch, case):
    monkeypatch.setenv("DOTFILES_SYNC_WATCH_LAND", "1")
    marker = tmp_path / ".git"
    marker.touch()
    record = {
        "id": "session",
        "pid": 324,
        "pgid": 324,
        "sid": 324,
        "started": "start",
        "worktrees": [lease.worktree_key(marker.stat())],
    }
    lease.save(record)
    monkeypatch.setattr(lease, "live_members", lambda *_: [])
    observer = os.getpid()
    other = observer + 1

    def census(*args, **kwargs):
        if case == "command":
            raise OSError("ps unavailable")
        table = "" if case == "missing-self" else f"{observer} S\n"
        table += "truncated\n" if case == "malformed" else f"{other} S\n"
        table += f"{other + 1} Z\n{other + 2} R\n"
        return nullcontext(
            SimpleNamespace(
                pid=other + 2,
                returncode=int(case == "status"),
                communicate=lambda **_: (table, "partial" if case == "warning" else ""),
            )
        )

    def getsid(pid):
        assert pid in (observer, other)  # Exited ps and zombies do not occupy the tree.
        if pid == other:
            if case == "sid":
                raise PermissionError
            if case == "vanished":
                raise ProcessLookupError
            if case == "live":
                return 324
        return 111

    monkeypatch.setattr(subprocess, "Popen", census)
    monkeypatch.setattr(lease.os, "getsid", getsid)
    assert lease.protects_worktree(marker.stat()) == (case != "exited")
    assert lease.pid_state(record) == ("gone" if case == "exited" else "unknown")


@pytest.mark.parametrize("signal_error", [None, ProcessLookupError, PermissionError])
def test_kill_cannot_drop_another_group_in_the_lease_session(monkeypatch, signal_error):
    monkeypatch.setenv("DOTFILES_SYNC_WATCH_LAND", "1")
    record = {
        "id": "linked",
        "pid": 201,
        "pgid": 201,
        "sid": 201,
        "started": "start",
        "worktrees": ["1:2"],
    }
    lease.save(record)
    members = [201]

    def terminate(group, sig):
        assert (group, sig) == (201, signal.SIGTERM)
        members.clear()
        if signal_error is not None:
            raise signal_error

    monkeypatch.setattr(lease, "live_members", lambda *_: members)
    monkeypatch.setattr(lease, "can_release_after_group_exit", lambda _: False)
    monkeypatch.setattr(lease, "KILL_VERIFY_SECONDS", 0.0)
    monkeypatch.setattr(lease.os, "killpg", terminate)
    with pytest.raises(SystemExit, match="cannot confirm session exit"):
        lease.kill_lease(record, "requested")
    assert lease.load("linked") == record


def test_watchdog_tracks_group_members_after_leader_exit(monkeypatch):
    record = {
        "id": "linked",
        "pid": 201,
        "pgid": 201,
        "started": "start",
        "worktrees": [],
    }
    members = [202]
    signals = []

    def census(pgid, started):
        assert (pgid, started) == (201, "start")
        return members

    def stop(group, sig):
        signals.append((group, sig))
        members.clear()

    monkeypatch.setattr(lease.os, "getsid", lambda _: 201)
    monkeypatch.setattr(lease.os, "killpg", stop)
    monkeypatch.setattr(lease, "live_members", census)
    assert lease.alive(record)
    assert lease.kill_lease(record, "requested") == "killed (requested)"
    assert signals == [(201, signal.SIGTERM)] and not lease.alive(record)
    members.append(203)
    monkeypatch.setattr(lease.os, "getsid", lambda _: 999)
    with pytest.raises(SystemExit, match="refusing to signal"):
        lease.kill_lease(record, "requested")
    assert signals == [(201, signal.SIGTERM)]
    monkeypatch.setattr(lease, "live_members", lambda *_: None)
    assert lease.pid_state(record) == "unknown"


def test_kill_never_signals_a_reused_pid(capsys):
    lease_id = _start(None, capsys, command="sleep 60")
    path = lease.lease_path(lease_id)
    record = json.loads(path.read_text())
    original = int(record["pid"])
    keeper = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        record.update(
            pid=keeper.pid,
            pgid=keeper.pid,
            sid=keeper.pid,
            started="Thu Jan  1 00:00:00 1970",
        )
        path.write_text(json.dumps(record))
        assert lease.main(["kill", "--id", lease_id]) == 0
        assert keeper.poll() is None  # the stranger survived
        assert not path.exists()
    finally:
        keeper.kill()
        os.kill(original, signal.SIGTERM)


@pytest.mark.parametrize(
    "damage", [None, {}, {"pid": "private-input"}, {"deadline": float("nan")}]
)
def test_doctor_reports_unverifiable_leases(tmp_path, monkeypatch, capsys, damage):
    monkeypatch.chdir(Path(__file__).resolve().parents[1])
    monkeypatch.setenv("PATH", str(tmp_path))  # ps is unavailable
    doctor = load_module("lease_ownership_check")
    record = dict(id="test", name="job", pid=99999999, pgid=99999999, started="x")
    lease.save({**record, "deadline": time.time() + 60})
    assert doctor.main() == 0
    path = lease.lease_path("test")
    if damage is None:
        path.write_text("{")
    else:
        lease.save({**record, "deadline": 0, **damage})
    assert doctor.main() == 1
    error = capsys.readouterr().err
    assert ("UNKNOWN test" if damage == {} else "test.json") in error
    assert "private-input" not in error
    if not damage:
        assert lease.main(["sweep"]) == 0 and path.exists()


def test_sweep_check_flags_then_kills_an_expired_lease(capsys, monkeypatch):
    # Deterministic: no real child, watcher or signal. A real `sleep` raced the lease's own
    # watchdog, which killed it first and left an unreaped zombie on which macOS killpg
    # fails with EPERM; the outcomes are injected here instead.
    killed = []

    def fake_killpg(pgid, sig):
        killed.append((pgid, sig))
        if pgid in (4343, 4545) or (pgid == 4747 and sig == signal.SIGKILL):
            raise PermissionError(1, "Operation not permitted")

    def fake_group_live(pgid, started=None):
        sent = {sig for p, sig in killed if p == pgid}
        return {
            4242: signal.SIGTERM not in sent,  # exits within the grace period
            4343: False,  # zombie-only group
            4444: signal.SIGKILL not in sent,  # ignores TERM, dies to KILL
            4545: True,  # live members and a real EPERM
            4646: True,  # survives SIGKILL
            4747: True,  # SIGKILL refused with EPERM
        }[pgid]

    monkeypatch.setattr(lease.os, "killpg", fake_killpg)
    real_live_members = lease.live_members
    monkeypatch.setattr(lease, "group_live", fake_group_live)
    monkeypatch.setattr(
        lease,
        "live_members",
        lambda pgid, started=None: (
            [pgid + 1, pgid + 2] if fake_group_live(pgid) else []
        ),
    )
    monkeypatch.setattr(lease, "pid_state", lambda rec: "alive")
    monkeypatch.setattr(lease, "KILL_GRACE_SECONDS", 0.0)
    monkeypatch.setattr(lease, "KILL_VERIFY_SECONDS", 0.0)
    expired = time.time() - 1

    def add(pgid):
        record = {
            "id": f"lease{pgid}",
            "name": "t",
            "pid": pgid,
            "pgid": pgid,
            "worktrees": [],
            "started": "x",
            "deadline": expired,
        }
        lease.save(record)
        return record

    for pgid in (4242, 4343, 4444):
        add(pgid)
    assert lease.main(["sweep", "--check"]) == 1
    out = capsys.readouterr().out
    assert all(f"EXPIRED lease{p}" in out for p in (4242, 4343, 4444))
    assert killed == []
    assert lease.main(["sweep"]) == 0
    out = capsys.readouterr().out
    assert "lease4242: killed (expired)" in out
    assert "lease4343: already gone" in out  # EPERM on a zombie-only group
    assert "lease4444: killed (expired)" in out
    assert killed == [
        (4242, signal.SIGTERM),
        (4343, signal.SIGTERM),
        (4444, signal.SIGTERM),
        (4444, signal.SIGKILL),
    ]
    assert lease.all_leases() == []
    # an EPERM with live group members is a real failure, never "already gone"
    with pytest.raises(PermissionError):
        lease.kill_lease(add(4545), "test")
    # survivors after SIGKILL (still live, or SIGKILL refused): report them, keep the lease,
    # never claim `killed`
    for pgid in (4646, 4747):
        with pytest.raises(
            SystemExit,
            match=rf"still has live members after SIGKILL \(pids \[{pgid + 1}, {pgid + 2}\]\)"
            + ("; SIGKILL failed: .*Operation not permitted" if pgid == 4747 else ""),
        ):
            lease.kill_lease(add(pgid), "test")
        assert lease.lease_path(f"lease{pgid}").exists()
    lease.lease_path("lease4545").unlink()  # its EPERM was asserted above
    # the sweep reports the survivors and exits non-zero rather than claiming success
    assert lease.main(["sweep"]) == 1
    out = capsys.readouterr().out
    assert "lease4646: skipped" in out and "lease4747: skipped" in out
    assert "2 not killed" in out
    # a group id reused by an unrelated group (pid == pgid, different start time) is not ours;
    # members of our own group whose leader exited are
    ps_table = [
        f"{os.getpid()} 1 S Sun Dec  6 10:00:00 2026",
        "100 100 S Sun Dec  6 10:00:00 2026",
        "101 100 S Sun Dec  6 10:00:01 2026",
        "200 200 S Mon Dec  7 11:00:00 2026",
        "201 200 Z Mon Dec  7 11:00:01 2026",
        "301 300 S Sun Dec  6 09:00:00 2026",
    ]

    def fake_ps(*_a, **_k):
        return SimpleNamespace(returncode=0, stdout="\n".join(ps_table), stderr="")

    monkeypatch.setattr(lease, "live_members", real_live_members)
    monkeypatch.setattr(lease.subprocess, "run", fake_ps)
    assert lease.live_members(100, "Sun Dec 6 10:00:00 2026") == [100, 101]
    assert lease.live_members(100, "Sat Dec  5 08:00:00 2026") == []  # pgid reused
    assert lease.live_members(200, "Mon Dec 7 11:00:00 2026") == [200]  # zombie skipped
    assert lease.live_members(300, "Sun Dec  6 08:00:00 2026") == [301]  # leader gone
    assert lease.live_members(999) == []
    # an unreadable ps is unknown, and unknown means live
    monkeypatch.setattr(
        lease.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout=""),
    )
    assert lease.live_members(100) is None
    monkeypatch.undo()
    monkeypatch.setattr(lease, "live_members", lambda pgid, started=None: None)
    assert lease.group_live(100) is True


def test_watchdog_enforces_the_deadline(capsys):
    lease_id = _start(None, capsys, command="sleep 60", deadline="1s")
    record = lease.load(lease_id)
    deadline = time.time() + 10
    while time.time() < deadline and lease.alive(record):
        time.sleep(0.2)
    assert not lease.alive(record)


def test_watchdog_does_not_kill_early_after_a_transient_unknown(monkeypatch):
    record = {"id": "leased", "deadline": time.time() + 30}
    lease.save(record)
    states = iter(["unknown", "alive"])
    monkeypatch.setattr(lease, "pid_state", lambda _: next(states))
    monkeypatch.setattr(
        lease.time, "sleep", lambda _: lease.lease_path("leased").unlink()
    )
    monkeypatch.setattr(
        lease, "kill_lease", lambda *_: pytest.fail("killed before deadline")
    )
    assert lease.cmd_watch(SimpleNamespace(id="leased")) == 0
