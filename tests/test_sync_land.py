"""Exercise the watcher's refusal paths without touching real worktrees or notifying a lead."""

from __future__ import annotations

import fcntl
import json
import os
import select
import shlex
import signal
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from tasks_py_loader import load_module

watch = load_module("sync_land")
HEAD = "a" * 40
MERGED = "b" * 40
BRANCH = "wt/demo"


def pr_row():
    return {
        "number": 42,
        "state": "MERGED",
        "headRefName": BRANCH,
        "baseRefName": "main",
        "headRefOid": HEAD,
        "isCrossRepository": False,
        "mergeCommit": {"oid": MERGED},
        "commits": {"nodes": [{"commit": {"committedDate": "1970-01-01T00:00:01Z"}}]},
    }


@pytest.mark.parametrize(
    "case",
    [
        "exact",
        "fork",
        "stack",
        "open",
        "ahead",
        "ambiguous",
        "truncated",
        "wrong-repo",
        "error",
    ],
)
def test_only_exact_merged_main_pr(tmp_path, monkeypatch, case):
    row = pr_row()
    row.update(
        {
            "fork": {"isCrossRepository": True},
            "stack": {"baseRefName": "wt/parent"},
            "ahead": {"headRefOid": "c" * 40},
        }.get(case, {})
    )
    nodes = [row]
    if case in {"ambiguous", "open"}:
        nodes.append(dict(row, number=43, state="OPEN" if case == "open" else "MERGED"))
    repo = {
        "nameWithOwner": "x/y" if case == "wrong-repo" else watch.REPO,
        "b0": {"nodes": nodes, "pageInfo": {"hasNextPage": case == "truncated"}},
    }
    result = {
        "data": {"repository": repo},
        "errors": ["partial"] if case == "error" else [],
    }
    monkeypatch.setattr(watch, "output", lambda *a: json.dumps(result))
    prs = watch.merged_prs(tmp_path, {BRANCH: (tmp_path, HEAD)})
    if case in {"wrong-repo", "error"}:
        with pytest.raises(ValueError):
            list(prs)
    else:
        assert list(prs) == (
            [(42, BRANCH, tmp_path, HEAD, MERGED, 1_000_000_000)]
            if case == "exact"
            else []
        )


def test_only_linked_unlocked_wt_branches(tmp_path, monkeypatch):
    root = tmp_path.resolve()

    def row(name, branch, extra=""):
        return f"worktree {root / name}\0HEAD {HEAD}\0branch refs/heads/{branch}\0{extra}\0"

    records = (
        row("", "main")
        + row("de\nmo", BRANCH)
        + row("x", "wt/x", "locked test\0")
        + row("y", "fix/y")
        + row("z", "wt/z", "prunable gone\0")
    )
    monkeypatch.setattr(watch, "git", lambda *a: records)
    assert watch.worktrees(root) == {BRANCH: (root / "de\nmo", HEAD)}
    with pytest.raises(ValueError, match="primary"):
        watch.worktrees(root / "de\nmo")


@pytest.mark.parametrize(
    "case",
    [
        "nested",
        "launch",
        "slug",
        "nested-space",
        "nested-prefix",
        "detail-launch",
        "different-launch",
        "unverified-status",
        "unknown-launch",
        "bad-address",
        "bad-inventory",
        "finished",
        "remote",
        "sibling",
        "process",
        "unknown",
        "incomplete",
    ],
)
def test_live_tabs_and_processes(tmp_path, monkeypatch, case):
    tree = tmp_path / "demo"
    sibling = str(tmp_path / "demo-copy")
    tab: dict[str, object] = {
        "address": "remote/t1" if case == "remote" else "t1",
        "state": "finished" if case == "finished" else "live",
        "status": "done",
        "where": "s / demo" if case == "slug" else "s / shell",
        "cwd": str(tree) if case in {"launch", "finished", "remote"} else sibling,
    }
    detail: dict[str, object] = {
        **tab,
        "foreground": {"cwd": str(tree / "src") if case == "nested" else sibling},
    }
    if case == "unknown":
        detail["foreground"] = {}
    if case == "nested-space":
        tab["where"] = "a / b / demo"
        detail["name"] = "demo"
    if case == "nested-prefix":
        tab["where"] = "a / b / demo"
    if case == "detail-launch":
        tab.pop("cwd")
        detail["cwd"] = str(tree)
    if case == "different-launch":
        detail["cwd"] = str(tree)
    if case == "unverified-status":
        detail["state"] = "finished"
    if case == "unknown-launch":
        tab["cwd"] = detail["cwd"] = None
    if case == "bad-address":
        tab["address"] = "-invalid"
    inventory = {"terminals": {} if case == "bad-inventory" else [tab]}
    monkeypatch.setattr(
        watch,
        "output",
        lambda root, hc, action, *a: json.dumps(
            inventory if action == "ls" else detail
        ),
    )

    def refs(*args):
        if case == "incomplete":
            raise PermissionError
        yield "PID 1 cwd", tree / "src" if case == "process" else Path(sibling)

    monkeypatch.setattr(watch.mise_staging_prune, "_mac_process_refs", refs)
    monkeypatch.setattr(watch.mise_staging_prune, "_linux_process_refs", refs)
    if case in {
        "unknown",
        "incomplete",
        "bad-address",
        "bad-inventory",
        "unknown-launch",
        "unverified-status",
    }:
        with pytest.raises((KeyError, PermissionError, ValueError)):
            watch.occupied(tree, "demo")
    else:
        assert watch.occupied(tree, "demo") == (
            case
            in {
                "nested",
                "launch",
                "slug",
                "nested-space",
                "nested-prefix",
                "detail-launch",
                "different-launch",
                "process",
            }
        )


@pytest.fixture
def merged(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DOTFILES_SYNC_WATCH_LAND", "1")
    monkeypatch.delenv("container", raising=False)
    root, tree = tmp_path.resolve() / "main", tmp_path.resolve() / "linked"
    root.mkdir()
    tree.mkdir()
    state = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv("LEASE_STATE_DIR", str(state / "leases"))
    monkeypatch.delenv("PLAN_ID", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for args in [
        ["init", "-q", "-b", "main"],
        [
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "base",
        ],
        ["worktree", "add", "-q", "-b", BRANCH, str(tree)],
    ]:
        watch.git(root, *args)
    (root / ".git/info/exclude").write_text(".planning/\nmise.local.toml\n")
    (tree / "mise.local.toml").write_text('[env]\nPLAN_ID = "plan"\n')
    plan = tree / ".planning/plan/task_plan.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("# Evidence\n")
    head = watch.git(tree, "rev-parse", "HEAD")
    candidate = (42, BRANCH, tree, head, head, 100)
    monkeypatch.setattr(watch, "merged_prs", lambda *_: [candidate])
    monkeypatch.setattr(watch, "occupied", lambda *_: False)
    monkeypatch.setattr(watch, "land", lambda *_: pytest.fail("must not land"))
    ledger = state / "agy-learn/reviews.jsonl"
    ledger.parent.mkdir(parents=True)
    sent = []
    monkeypatch.setattr(
        watch.sync_red,
        "notify_lead",
        lambda path: sent.append(Path(path).read_text()) or "sent",
    )
    return root, tree, ledger, sent


@pytest.mark.parametrize("value", [None, "0", "true", "invalid"])
def test_disabled_sweep_never_probes_or_lands(merged, monkeypatch, value):
    root, tree, ledger, sent = merged
    if value is None:
        monkeypatch.delenv("DOTFILES_SYNC_WATCH_LAND")
    else:
        monkeypatch.setenv("DOTFILES_SYNC_WATCH_LAND", value)
    ledger.write_text(
        json.dumps({"plan_id": "plan", "outcome": "proposed", "timestamp_unix_ns": 100})
        + "\n"
    )
    monkeypatch.setattr(
        watch,
        "worktrees",
        lambda *_: pytest.fail("disabled watcher inspected worktrees"),
    )
    assert watch.sweep(root) == 0
    assert tree.exists() and not sent
    assert watch.git(root, "rev-parse", BRANCH) == watch.git(tree, "rev-parse", "HEAD")


def test_disabled_land_stops_before_resolving_commands(tmp_path, monkeypatch):
    monkeypatch.delenv("DOTFILES_SYNC_WATCH_LAND", raising=False)
    monkeypatch.setattr(
        watch.shutil,
        "which",
        lambda *_: pytest.fail("disabled land resolved a command"),
    )
    assert (
        watch.land(tmp_path, tmp_path / "linked", 42, "plan", BRANCH, MERGED, ()) == 1
    )


@pytest.mark.parametrize(
    "case",
    [
        "absent",
        "stale",
        "other",
        "owing",
        "dirty",
        "handoff",
        "locked",
        "removed",
        "finish",
        "other-finish",
        "runner",
        "raced-runner",
        "occupied-unreviewed",
        "lease",
        "moved",
        "unreadable",
        "denied",
        "retry",
    ],
)
def test_preserve_or_retry_merged_tree(merged, monkeypatch, case):
    root, tree, ledger, sent = merged
    row = {"plan_id": "plan", "outcome": "no_new_proposals", "timestamp_unix_ns": 100}
    row.update(
        {
            "other": {"plan_id": "other"},
            "owing": {"outcome": "owing_learn"},
            "stale": {"timestamp_unix_ns": 99},
        }.get(case, {})
    )
    if case not in {"absent", "occupied-unreviewed"}:
        ledger.write_text(json.dumps(row) + "\n")
    if case == "dirty":
        (tree / "unsaved").touch()
    if case == "handoff":
        watch.pr_land_handoff.journal(42).write_text("{}")
    if case == "locked":
        watch.git(root, "worktree", "lock", str(tree))
    if case == "removed":
        watch.git(root, "worktree", "remove", str(tree))
    if case == "moved":

        def locked_during_scan(*args):
            watch.git(root, "worktree", "lock", str(tree))
            return False

        monkeypatch.setattr(watch, "occupied", locked_during_scan)
    if case in {"unreadable", "denied"}:

        def unavailable(*args):
            if case == "denied":
                raise PermissionError
            raise subprocess.TimeoutExpired("hc", 60)

        monkeypatch.setattr(watch, "occupied", unavailable)
    if case == "occupied-unreviewed":
        monkeypatch.setattr(watch, "occupied", lambda *_: True)
        assert watch.sweep(root) == 0 and not sent
        monkeypatch.setattr(watch, "occupied", lambda *_: False)
        assert watch.sweep(root) == 0 and "Missing current post-task-learn" in sent[0]
    elif case in {"runner", "raced-runner"}:
        lock = ledger.parents[1] / "dotfiles-v2/lockstep/runner.lock"
        lock.parent.mkdir(parents=True)
        with lock.open("a") as file:

            def begin_sync(*_):
                fcntl.flock(file, fcntl.LOCK_EX)
                return False

            if case == "runner":
                begin_sync()
            else:
                monkeypatch.setattr(watch, "occupied", begin_sync)
            assert watch.sweep(root) == 0 and not sent
    elif case in {"finish", "other-finish"}:
        with watch.pr_finish.land_claim(tree, 42 if case == "finish" else 77):
            assert watch.sweep(root) == 0 and not sent
    elif case == "lease":
        with (tree / ".git").open("rb") as file:
            fcntl.flock(file, fcntl.LOCK_SH)
            assert watch.sweep(root) == 0 and not sent
    elif case == "retry":
        monkeypatch.setattr(watch, "occupied", lambda *_: True)
        assert watch.sweep(root) == 0 and not sent
        monkeypatch.setattr(watch, "occupied", lambda *_: False)
        calls = []
        monkeypatch.setattr(watch, "land", lambda *args: calls.append(args[2]) or 0)
        assert watch.sweep(root) == 0 and calls == [42]
    elif case in {"locked", "removed", "moved"}:
        assert watch.sweep(root) == 0 and not sent
    elif case in {"unreadable", "denied"}:
        expected = "PermissionError" if case == "denied" else "TimeoutExpired"
        assert watch.sweep(root) == 1 and expected in sent[0]
    else:
        assert watch.sweep(root) == watch.sweep(root) == 0
        assert len(sent) == 1 and "PR #42" in sent[0]
        if case in {"absent", "stale", "other", "owing"}:
            assert "Missing current post-task-learn" in sent[0]
    assert tree.exists() == (case != "removed")
    assert watch.git(root, "rev-parse", "HEAD") == watch.git(root, "rev-parse", BRANCH)


@pytest.mark.parametrize("terminate", [False, True])
def test_single_land_holds_runner_lock_then_hands_off_pending_sync(
    merged, monkeypatch, terminate
):
    root, tree, ledger, sent = merged
    ledger.write_text(
        json.dumps(
            {"plan_id": "plan", "outcome": "no_new_proposals", "timestamp_unix_ns": 100}
        )
        + "\n"
    )
    other = tree.with_name("second")
    watch.git(root, "worktree", "add", "-q", "-b", "wt/second", str(other))
    (other / "mise.local.toml").write_text('[env]\nPLAN_ID = "plan"\n')
    plan = other / ".planning/plan/task_plan.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("# Evidence\n")
    head = watch.git(tree, "rev-parse", "HEAD")
    candidates = [
        (42, BRANCH, tree, head, head, 100),
        (43, "wt/second", other, head, head, 100),
    ]
    monkeypatch.setattr(watch, "merged_prs", lambda *_: candidates)
    sync = sys.modules["lockstep_sync"]
    sequence = []
    original = signal.getsignal(signal.SIGTERM)

    def handoff(_root, ref, fd, **kwargs):
        assert sync.runner_active()
        sequence.append(("sync", ref))
        return True

    def land(root, tree, pr, *_):
        assert sync.runner_active()
        sequence.append(("land", pr))
        sync.dirty_path().write_text(sync._dirty_payload(head, root, "main"))
        assert not sent
        if terminate:
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler) and handler is not original
            handler(signal.SIGTERM, None)
        return 0

    monkeypatch.setattr(sync, "_spawn_runner_with_fd", handoff)
    monkeypatch.setattr(watch, "land", land)
    if terminate:
        with pytest.raises(SystemExit) as exc:
            watch.sweep(root)
        assert exc.value.code == 143
    else:
        assert watch.sweep(root) == 0
    assert signal.getsignal(signal.SIGTERM) == original
    assert sequence == [("land", 42), ("sync", "main")]
    assert not sync.runner_active()


def test_guest_never_sweeps_even_from_python_entry_point(merged, monkeypatch):
    root, _, _, _ = merged
    monkeypatch.setenv("container", "docker")
    monkeypatch.setattr(
        watch, "worktrees", lambda *_: pytest.fail("guest inspected worktrees")
    )
    assert watch.sweep(root) == 0


def test_retry_hands_off_sync_left_by_a_killed_watcher(merged, monkeypatch):
    root, _, _, _ = merged
    sync = watch.lockstep_sync
    sync.dirty_path().parent.mkdir(parents=True, exist_ok=True)
    sync.dirty_path().write_text(sync._dirty_payload(HEAD, root, "main"))
    handed_off = []

    def queue(checkout, ref, fd, **kwargs):
        assert sync.runner_active()
        handed_off.append((checkout, ref))
        return True

    monkeypatch.setattr(sync, "_spawn_runner_with_fd", queue)
    assert watch.sweep(root) == 0
    assert handed_off == [(root, "main")]


def test_failed_launch_defers_land_until_last_session_member_exits(merged, monkeypatch):
    root, tree, ledger, sent = merged
    ledger.write_text(
        json.dumps({"plan_id": "plan", "outcome": "proposed", "timestamp_unix_ns": 100})
        + "\n"
    )
    # The linked-tree fixture has no other sessions. This child leaves both
    # the launch directory and the original process group, but not its SID.
    command = """
import os, signal
signal.alarm(60)
if os.fork() == 0:
    signal.alarm(60)
    os.setpgid(0, 0)
    os.closerange(3, 65536)
    os.chdir("/")
    print(os.getpid(), flush=True)
os.read(0, 1)
"""
    spawn = subprocess.Popen
    leaders = []
    members = []
    calls = []

    def fixture_processes(argv, **kwargs):
        # Exercise the real session and process group without racing unrelated
        # host jobs. The census error cases have their own refusal tests.
        if argv == ["ps", "-A", "-o", "pid=,stat="]:
            argv = ["ps", "-p", f"{os.getpid()},{members[0]}", "-o", "pid=,stat="]
        return spawn(argv, **kwargs)

    def fail_watchdog(argv, **kwargs):
        if not kwargs.get("start_new_session"):
            return fixture_processes(argv, **kwargs)
        if "_watch" in argv:
            raise OSError("watchdog launch failed")
        kwargs.update(stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        proc = spawn(argv, **kwargs)
        leaders.append(proc)
        assert proc.stdout is not None
        assert select.select([proc.stdout], [], [], 10)[0]
        members.append(int(proc.stdout.readline(32)))
        return proc

    monkeypatch.setattr(subprocess, "Popen", fixture_processes)
    monkeypatch.setattr(watch, "land", lambda *args: calls.append(args[2]) or 0)
    try:
        with monkeypatch.context() as launch:
            launch.chdir(tree)
            launch.setattr(subprocess, "Popen", fail_watchdog)
            with pytest.raises(SystemExit, match="startup failed"):
                watch.lease.main(
                    [
                        "start",
                        "--name",
                        "other-group",
                        "--deadline",
                        "60s",
                        "--cmd",
                        shlex.join([sys.executable, "-I", "-c", command]),
                    ]
                )
        (leader,) = leaders
        (member,) = members
        assert leader.returncode is not None
        assert os.getpgid(member) == member and os.getsid(member) == leader.pid
        assert watch.sweep(root) == 0
        assert calls == [] and tree.exists() and not sent
        (record,) = watch.lease.all_leases()
        assert record["sid"] == leader.pid
        assert watch.lease.protects_worktree((tree / ".git").stat())
        watch.lease.cmd_sweep(SimpleNamespace(check=False))
        assert watch.lease.lease_path(record["id"]).exists()
    finally:
        for proc in leaders:
            with proc.stdin, proc.stdout:
                proc.stdin.close()
                proc.wait(timeout=10)
                assert select.select([proc.stdout], [], [], 10)[0]
                assert not proc.stdout.read(1)
    # EOF can precede final exit. A complete post-exit census permits a retry.
    for _ in range(10):
        assert watch.sweep(root) == 0
        if calls:
            break
    assert calls == [42] and not sent


def test_unresolved_lease_at_deadline_prevents_removal_after_watchdog_exit(
    merged, monkeypatch
):
    root, tree, ledger, sent = merged
    lease = watch.lease

    monkeypatch.setenv("LEASE_STATE_DIR", str(root.parent / "leases"))
    ledger.write_text(
        json.dumps({"plan_id": "plan", "outcome": "proposed", "timestamp_unix_ns": 100})
        + "\n"
    )
    marker = (tree / ".git").stat()
    lease.save(
        {
            "id": "unfinished",
            "deadline": 1,
            "worktrees": [f"{marker.st_dev}:{marker.st_ino}"],
        }
    )
    monkeypatch.setattr(lease, "pid_state", lambda _: "unknown")
    assert lease.cmd_watch(SimpleNamespace(id="unfinished")) == 0
    assert watch.sweep(root) == 0 and tree.exists()
    monkeypatch.setattr(lease, "pid_state", lambda _: "alive")
    assert watch.sweep(root) == 0 and tree.exists()
    monkeypatch.setattr(lease, "pid_state", lambda _: "gone")
    called = []
    monkeypatch.setattr(watch, "land", lambda *_: called.append(True) or 0)
    assert watch.sweep(root) == 0 and called and not sent
    assert lease.lease_path("unfinished").is_file()  # cleanup belongs to lease sweep


def test_killed_watcher_keeps_bounded_claims_out_of_mise(merged, monkeypatch):
    """Kill only the watcher after the command starts. Its supervisor must still own the locks."""
    root, tree, _, _ = merged
    monkeypatch.chdir(tree)
    adapter = root / "mise"
    adapter.write_text(
        """#!/usr/bin/env python3
import os, socket
with socket.socket(socket.AF_UNIX) as control:
    control.settimeout(20)
    control.connect("control")
    marker = os.stat(".git")
    inherited = False
    for fd in range(3, 256):
        try:
            inherited |= os.path.samestat(marker, os.fstat(fd))
        except OSError:
            pass
    control.sendall(b"L" if inherited else b"C")
    control.recv(1)
"""
    )
    adapter.chmod(0o755)
    monkeypatch.setenv("PATH", str(root) + os.pathsep + os.environ["PATH"])
    run = """from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
import sync_land as w
root, tree = Path(sys.argv[2]), Path.cwd()
head = w.git(tree, "rev-parse", "HEAD")
w.merged_prs = lambda *_: [(42, "wt/demo", tree, head, head, 100)]
w.occupied = lambda *_: False
w.reviewed_plan = lambda *_: "plan"
w.flag_lead = lambda *_: None
sys.exit(w.sweep(root))
"""
    with socket.socket(socket.AF_UNIX) as server:
        assert watch.__file__
        server.settimeout(20)
        server.bind("control")
        server.listen()
        args = [
            sys.executable,
            "-I",
            "-B",
            "-c",
            run,
            str(Path(watch.__file__).parent),
            str(root),
        ]
        with subprocess.Popen(args, stdin=subprocess.DEVNULL) as watcher:
            try:
                control, _ = server.accept()
                with control:
                    control.settimeout(20)
                    assert control.recv(1) == b"C"
                    watcher.kill()
                    watcher.wait(timeout=5)
                    with (
                        pytest.raises(watch.pr_finish.LandClaimed),
                        watch.pr_finish.land_claim(root, 42),
                    ):
                        pytest.fail(
                            "watcher killed, but its unfinished land lost the claim"
                        )
                    assert watch.lockstep_sync.runner_active()
                    with (
                        (tree / ".git").open("rb") as f,
                        pytest.raises(BlockingIOError),
                    ):
                        fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    control.sendall(b"X")
                    assert not control.recv(1)
            finally:
                if watcher.poll() is None:
                    watcher.kill()


def test_resumed_worker_waits_before_mutating_its_journal(merged, monkeypatch):
    root, _, _, _ = merged
    handoff = watch.pr_land_handoff
    path = handoff.journal(77)
    path.write_text(json.dumps({"pr": 77, "main": str(root), "status": "prepared"}))
    seen = []
    flock = fcntl.flock

    def check(handle, mode):
        if mode & fcntl.LOCK_SH:
            seen.append((mode, json.loads(path.read_text())["status"]))
        return flock(handle, mode)

    monkeypatch.setattr(fcntl, "flock", check)
    monkeypatch.setattr(handoff.os, "dup2", lambda *_: None)
    monkeypatch.setattr(handoff, "finish", lambda *_: None)
    assert handoff.work(path, "shipkit", False) == 0
    assert seen == [(fcntl.LOCK_SH, "prepared")]


def test_outliving_handoff_still_excludes_watcher(merged, monkeypatch):
    root, tree, _, _ = merged
    handoff = watch.pr_land_handoff
    path = handoff.journal(77)
    path.write_text(json.dumps({"pr": 77, "main": str(root), "status": "prepared"}))

    def during_worker(*_):
        with (
            pytest.raises(watch.pr_finish.LandClaimed, match="already claimed main"),
            watch.pr_finish.land_claim(tree, 42, watcher=True),
        ):
            pytest.fail("an unrelated watcher could land during the Herdr handoff")

    monkeypatch.setattr(handoff, "finish", during_worker)
    monkeypatch.setattr(handoff.os, "dup2", lambda *_: None)
    assert handoff.work(path, "shipkit", False) == 0
    with watch.pr_finish.land_claim(tree, 42, watcher=True):
        pass


@pytest.mark.parametrize(
    ("mode", "dry", "ref"),
    [
        ("force", False, "main"),
        ("fallback", False, "main"),
        ("event", True, "main"),
        ("event", False, "test"),
    ],
)
def test_only_normal_main_tick_can_land(tmp_path, monkeypatch, mode, dry, ref):
    monkeypatch.setenv("DOTFILES_SYNC_WATCH_LAND", "1")
    sw = watch.sync_red.sync_watch
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(sw, "remote_sha", lambda *_: HEAD)
    monkeypatch.setattr(sw, "decide", lambda *_: (False, False))
    monkeypatch.setitem(sys.modules, "sync_land", watch)
    monkeypatch.setattr(watch, "sweep", lambda *_: pytest.fail("unexpected land"))
    assert sw.check(tmp_path, ref, mode, dry, land_merged=True) == 0


def test_tick_starting_sync_defers_land_until_next_check(tmp_path, monkeypatch):
    monkeypatch.setenv("DOTFILES_SYNC_WATCH_LAND", "1")
    sw = watch.sync_red.sync_watch
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(sw, "remote_sha", lambda *_: HEAD)
    monkeypatch.setitem(sys.modules, "sync_land", watch)
    actions = []

    def trigger(argv, **kwargs):
        actions.append(argv[4])
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(sw.subprocess, "run", trigger)
    monkeypatch.setattr(watch, "sweep", lambda *_: actions.append("land") or 0)
    monkeypatch.setattr(sw, "decide", lambda *_: (False, True))
    assert sw.check(tmp_path, "main", "event", False, land_merged=True) == 0
    assert actions == ["trigger"]
    monkeypatch.setattr(sw, "decide", lambda *_: (False, False))
    assert sw.check(tmp_path, "main", "event", False, land_merged=True) == 0
    assert actions == ["trigger", "land"]


@pytest.mark.parametrize(
    "case", ["missing-tool", "tree", "branch", "off-main", "ancestry"]
)
def test_failed_postconditions_need_the_lead(tmp_path, monkeypatch, case):
    monkeypatch.setenv("DOTFILES_SYNC_WATCH_LAND", "1")
    tree = tmp_path / "tree"
    if case == "tree":
        tree.mkdir()
    alerts = []
    monkeypatch.setattr(
        watch, "flag_lead", lambda pr, reason: alerts.append((pr, reason))
    )
    monkeypatch.setattr(
        watch.shutil,
        "which",
        lambda tool: None if case == "missing-tool" else "/bin/" + tool,
    )

    def run(argv, **kwargs):
        assert case != "missing-tool"
        assert kwargs["start_new_session"]
        return subprocess.CompletedProcess(argv, 0)

    def git(root, cmd, *args):
        if cmd == "branch":
            return BRANCH if case == "branch" else ""
        if cmd == "symbolic-ref":
            return "refs/heads/other" if case == "off-main" else "refs/heads/main"
        assert cmd == "merge-base" and case == "ancestry"
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(watch.subprocess, "run", run)
    monkeypatch.setattr(watch, "git", git)
    assert watch.land(tmp_path, tree, 42, "plan", BRANCH, MERGED, ()) == 1
    assert len(alerts) == 1 and alerts[0][0] == 42
