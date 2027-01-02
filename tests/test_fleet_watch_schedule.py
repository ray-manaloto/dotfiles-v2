"""Exercise scheduled scans with disposable queues and synthetic Herdr data."""

import json
import os
import subprocess
import time
from types import SimpleNamespace

import pytest

from fleet import core, watch, watch_alarm, watch_rules
from herdr_roll import herdr


def put(queue, filename, seconds, requester="worker"):
    path = queue / (filename + ".json")
    path.write_text(json.dumps({"requester_tab": requester, "brief": "private brief"}))
    os.utime(path, (seconds, seconds))


def test_current_review_per_slug_and_queue(tmp_path):
    put(tmp_path, "api-ui-12345678", 10)
    put(tmp_path, "api-ui-87654321.claimed-t1", 20)
    put(tmp_path, "api-ui-87654321.result", 21)
    put(tmp_path, "api-12345678", 200)
    put(tmp_path, "api-abcdefab.withdrawn", 201)
    put(tmp_path, "ui-12345678", 1)
    put(tmp_path, "ui-22222222", 201)
    events = watch_rules.queue_signals(tmp_path, 1, 2000)
    assert [msg for kind, msg in events if kind == "REVIEW-UNCLAIMED"] == [
        "api-12345678"
    ]
    assert [msg for kind, msg in events if kind == "NEW-REVIEW-REQUEST"] == [
        "api-12345678",
        "ui-22222222",
    ]
    assert "withdrawn" not in events[0][1] and "api-ui" not in events[0][1]


def test_late_result_does_not_supersede_new_request(tmp_path):
    put(tmp_path, "service-11111111.claimed-t4", 10)
    put(tmp_path, "service-22222222", 20)
    put(tmp_path, "service-11111111.result", 30)
    events = watch_rules.queue_signals(tmp_path, 1, 1820, {"worker": ("t2", 3000)})
    assert ("REVIEW-UNCLAIMED", "service-22222222") in events
    assert ("REVIEW-RESULT-UNREAD", "service-11111111 t2") in events
    # A requester's identity never comes from the filename or another link.
    path = tmp_path / "service-11111111.claimed-t4.json"
    path.write_text("{}")
    os.utime(path, (10, 10))
    events = watch_rules.queue_signals(tmp_path, 1, 1820, {"service": ("t2", 3000)})
    assert not any(kind == "REVIEW-RESULT-UNREAD" for kind, _ in events)
    path.unlink()
    path.symlink_to(tmp_path / "service-22222222.json")
    with pytest.raises(OSError):
        watch_rules.queue_signals(tmp_path, 1, 1820)


@pytest.fixture
def scan(tmp_path, monkeypatch):
    from fleet import watch_run

    time = SimpleNamespace(now=10_000, pid=10, fraction=0)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / ".local/state"))

    def timestamp():
        return time.now * 10**9 + time.fraction

    monkeypatch.setattr(watch_run, "time_ns", timestamp)
    monkeypatch.setattr(
        watch,
        "now_ns_pair",
        lambda: ("20261227T000000.000000000+0000", timestamp()),
    )
    local = core.FleetHost.PC
    monkeypatch.setattr(core, "detect_local_host", lambda _: local)
    queue = tmp_path / "guest/dev/tmp/agy-review-queue"
    queue.mkdir(parents=True)
    rows = {"t1": ["worker", "idle", 1000], "t2": ["other", "working", 1000]}
    screens = {"t1": "private output", "t2": "private Work"}
    reads = []

    def inventory(argv):
        assert argv == ["hc", "ls", "--json"]
        return {
            "terminals": [
                {
                    "address": tab,
                    "where": f"space / {name}",
                    "state": "live",
                    "agent": "codex",
                }
                for tab, (name, *_) in {**rows, "mac/t3": ["worker"]}.items()
            ]
            + [{"address": "mac/t4", "state": "live"}]
        }

    def get(tab):
        assert "/" not in tab
        _, status, since = rows[tab]
        return {"status": {"app": "codex", "state": status}, "status_ms": since}

    def read(tab, **kwargs):
        reads.append(tab)
        return screens[tab]

    def docker(argv, timeout):
        assert "ssh" not in argv
        if "ps" in argv:
            return 0, json.dumps({"Names": "proj-demo", "ID": "b" * 64}), ""
        if "inspect" in argv:
            return 0, "ray-manaloto/demo", ""
        pos = argv.index("exec")
        assert argv[pos + 1 : pos + 4] == ["--user", "dev", "b" * 64]
        p = subprocess.run(
            argv[pos + 4 :],
            env={"HOME": str(tmp_path / "guest"), "PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        assert "private" not in p.stdout
        return p.returncode, p.stdout, p.stderr

    monkeypatch.setattr(core, "default_runner", docker)
    monkeypatch.setattr(herdr, "run_json", inventory)
    monkeypatch.setattr(herdr, "herdr_app_ls", lambda: [])
    monkeypatch.setattr(herdr, "hc_get", get)
    monkeypatch.setattr(herdr, "processes", dict)
    monkeypatch.setattr(watch, "hc_read", read)
    monkeypatch.setattr(
        watch,
        "build_terminal",
        lambda *_: SimpleNamespace(session_id="private id", cwd=None, fg_pid=time.pid),
    )
    monkeypatch.setattr(
        watch, "output", lambda *_: pytest.fail("scheduled git or GitHub query")
    )
    lines = []
    monkeypatch.setattr(watch_alarm, "send", lambda _, line: lines.append(line) is None)
    return SimpleNamespace(
        lines=lines,
        run=watch_run.run,
        state=tmp_path / ".local/state/dotfiles-v2/fleet-watch/pc.json",
        queue=queue,
        rows=rows,
        screens=screens,
        reads=reads,
        time=time,
    )


def test_still_clock_is_status_time_not_screen_age(scan, capsys, monkeypatch):
    scan.rows["t1"][2] = (scan.time.now - 900) * 1000 + 1
    assert scan.run(check=False) == 0
    assert not scan.lines
    scan.time.fraction = 1_000_000
    assert scan.run(check=False) == 0
    assert scan.lines == ["STANDS-STILL pc/t1 idle for 15 min"]
    scan.screens["t1"] = "private statusline changed"
    since = scan.rows["t1"][2]
    scan.rows["t1"][2] = None
    assert scan.run(check=False) == 2
    assert scan.run(check=True) == 1
    scan.rows["t1"][2] = since
    policy = scan.state.parent / "parked.json"
    wait = {"tab": "pc/t1", "reason": {"until": scan.time.now + 30, "why": "wait"}}
    policy.write_text(json.dumps({"parked": [wait]}))
    assert scan.run(check=False) == 0
    with monkeypatch.context() as mp:
        mp.setattr(herdr, "run_json", lambda _: {})
        assert scan.run(check=False) == 2
    capsys.readouterr()
    for seconds in (300, 6899):
        scan.time.now += seconds
        assert scan.run(check=False) == 0
        assert not capsys.readouterr().out.count("STANDS-STILL")
    assert len(scan.lines) == 1
    scan.time.now += 1
    assert scan.run(check=False) == 0
    assert scan.lines[1] == "STANDS-STILL pc/t1 idle for 135 min"
    # A new episode at the same address starts its own reminder clock.
    scan.rows["t1"][1:] = ["error", (scan.time.now - 901) * 1000]
    assert scan.run(check=False) == 0
    assert scan.lines[2] == "STANDS-STILL pc/t1 error for 15 min"


@pytest.mark.parametrize("next_state", ["working", "idle", "inventory", "metadata"])
def test_missed_delivery_survives_restart_and_recovery(
    scan, capsys, monkeypatch, next_state
):
    with monkeypatch.context() as mp:
        mp.setattr(watch_alarm, "send", lambda *_: False)
        assert scan.run(check=False) == 0
    assert scan.run(check=True) == 0
    assert "alarm delivery pending" in capsys.readouterr().out
    assert json.loads(scan.state.read_text())["alarms"][0]["sent_at"] is None
    scan.time.now += 300
    unavailable = next_state in {"inventory", "metadata"}
    with monkeypatch.context() as mp:
        if next_state == "inventory":
            mp.setattr(herdr, "run_json", lambda _: {})
        elif next_state == "metadata":
            mp.setattr(herdr, "hc_get", lambda _: {})
        else:
            scan.rows["t1"][1] = next_state
        assert scan.run(check=False) == (2 if unavailable else 0)
    assert "ERROR DELIVERY-MISS pc/t1" in capsys.readouterr().out
    assert "DELIVERY-MISS" in scan.lines[0]
    assert scan.lines[0].startswith(
        "STANDS-STILL" if next_state == "idle" else "DELIVERY-MISS"
    )
    assert ("unavailable" in scan.lines[0]) == unavailable
    assert scan.run(check=False) == 0
    # A notice without a status is not the alarm for a stop that goes on.
    assert [line.split()[0] for line in scan.lines[1:]] == (
        ["STANDS-STILL"] if unavailable else []
    )
    assert "private" not in scan.state.read_text()


def test_notice_about_an_excused_stop_does_not_delay_the_real_alarm(scan, monkeypatch):
    with monkeypatch.context() as mp:
        mp.setattr(watch_alarm, "send", lambda *_: False)
        assert scan.run(check=False) == 0
    policy = scan.state.parent / "parked.json"
    wait = {"tab": "pc/t1", "reason": {"until": scan.time.now + 301, "why": "wait"}}
    policy.write_text(json.dumps({"parked": [wait]}))
    for _ in range(2):
        scan.time.now += 300
        assert scan.run(check=False) == 0
    assert [line.split()[0] for line in scan.lines] == ["DELIVERY-MISS", "STANDS-STILL"]


def test_scheduled_queue(scan, capsys):
    put(scan.queue, "service-10101010", 1)
    put(scan.queue, "service-abcdef00.claimed-t4", 3)
    put(scan.queue, "service-abcdef00.result", 4)
    put(scan.queue, "other-12345678", 7, "other")
    put(scan.queue, "other-12345678.result", 8)
    put(scan.queue, "pending-11111111", 8200)
    assert scan.run(check=False) == 0
    output = capsys.readouterr().out
    assert output.count("REVIEW-RESULT-UNREAD") == 1
    assert "REVIEW-RESULT-UNREAD pc/proj-demo abcdef00 t1" in output
    assert output.count("REVIEW-UNCLAIMED") == 1
    assert "pc/proj-demo" in output and "private" not in output
    assert set(scan.reads) == {"t1", "t2"}
    scan.rows["t2"][0] = "worker"
    assert scan.run(check=False) == 0
    assert "REVIEW-RESULT-UNREAD" not in capsys.readouterr().out


@pytest.mark.parametrize("stuck", [False, True])
def test_rollout_pause_is_one_bounded_wait(scan, monkeypatch, capsys, stuck):
    guests = {str(i) * 64: f"proj-demo-{i}" for i in range(8)}
    reads = dict.fromkeys(guests, 0)
    waits = []

    def docker(argv, timeout):
        if "ps" in argv:
            assert not waits, "retry the original IDs without a second inventory"
            return 0, json.dumps([{"Names": n, "ID": c} for c, n in guests.items()]), ""
        if "inspect" in argv:
            return 0, "ray-manaloto/" + guests[argv[-1]][5:], ""
        cid = argv[argv.index("exec") + 3]
        reads[cid] += 1
        if stuck or sum(waits) < 9:
            message = (
                f"Error response from daemon: Container {cid} is paused, "
                "unpause the container before exec"
            )
            return 1, "", message
        return 0, "pending-11111111.json\t1\t1\t\0", ""

    monkeypatch.setattr(core, "default_runner", docker)
    monkeypatch.setattr(time, "sleep", waits.append)
    assert scan.run(check=False) == (2 if stuck else 0)
    assert scan.run(check=True) == (1 if stuck else 0)
    assert len(waits) == 1 and 9 <= waits[0] <= 15
    output = capsys.readouterr().out
    for cid, name in guests.items():
        assert reads[cid] == (2 if stuck else 3)
        assert cid not in output
        if stuck:
            assert f"pc/{name}: container paused" in output
        else:
            assert output.count(f"REVIEW-UNCLAIMED pc/{name} ") == 1


@pytest.mark.parametrize(("rc", "reason"), [(1, "failed (exit 1)"), (124, "timed out")])
def test_unreadable_guest_fails_the_scan(scan, monkeypatch, capsys, rc, reason):
    run = core.default_runner

    def docker(argv, timeout):
        if "exec" in argv:
            return rc, "", "private daemon diagnostic"
        return run(argv, timeout)

    monkeypatch.setattr(core, "default_runner", docker)
    monkeypatch.setattr(
        time, "sleep", lambda _: pytest.fail("unrelated failure retried")
    )
    assert scan.run(check=False) == 2
    assert scan.run(check=True) == 1
    output = capsys.readouterr().out
    assert f"pc/proj-demo: docker exec {reason}" in output
    assert "private" not in output


def test_scheduled_errors_omit_untrusted_text(scan, monkeypatch, capsys):
    scan.rows["private\ntab"] = scan.rows["t2"]
    scan.screens["private\ntab"] = ""

    def unavailable():
        raise OSError("private queue path")

    monkeypatch.setattr(watch, "review_queue", unavailable)
    assert scan.run(check=False) == 2
    output = capsys.readouterr().out
    assert "Screen unavailable for unknown tab" in output
    assert "Local review queue unavailable" in output
    assert "private" not in output


@pytest.mark.parametrize(
    ("status", "since", "expected"),
    [
        ("idle", 3999, True),
        ("idle", 4000, False),
        ("idle", 4001, False),
        ("idle", None, False),
        ("idle", 0, False),
        ("working", 1000, False),
        ("done", 1000, False),
    ],
)
def test_idle_before_result_only(scan, capsys, status, since, expected):
    scan.rows["t1"][1:] = [status, since]
    put(scan.queue, "review-11111111", 2, "pc/t1")
    put(scan.queue, "review-11111111.result", 4)
    assert scan.run(check=False) == (0 if since else 2)
    assert ("REVIEW-RESULT-UNREAD" in capsys.readouterr().out) == expected


def test_manual_snapshot_matches_qualified_requester(scan, monkeypatch):
    put(scan.queue, "review-11111111", 2, "pc/t1")
    put(scan.queue, "review-11111111.result", 4)
    live = SimpleNamespace(
        listed=True,
        inventory_valid=True,
        terminals={"t1": {"agent": "codex", "name": "worker", "status": "idle"}},
        info={"t1": {"status_ms": 1000}},
    )
    monkeypatch.setattr(
        watch, "output", lambda *args: "[]" if args[0] == "gh" else "/repo"
    )
    snap = watch.collect({}, watch.Sources(live))
    assert [e.message for e in snap.events if e.kind == "REVIEW-RESULT-UNREAD"] == [
        "review-11111111 t1"
    ]


@pytest.mark.parametrize(
    ("where", "name", "expected"),
    [
        (None, None, "t1"),
        (None, "worker", "worker"),
        ("space / demo", None, "demo"),
        (7, "worker", None),
        (["x"], "worker", None),
    ],
)
def test_tab_name_without_place_label(scan, monkeypatch, where, name, expected):
    row = {"address": "t1", "state": "live", "agent": "codex", "where": where}
    monkeypatch.setattr(
        herdr, "run_json", lambda _: {"terminals": [row | {"name": name}]}
    )
    snap = watch.collect({}, scheduled_host=core.FleetHost.PC)
    assert [tab.name for tab in snap.tabs] == ([expected] if expected else [])
    malformed = "hc ls unavailable or malformed" in [e.message for e in snap.errors]
    assert malformed == (expected is None)


def test_open_menu_is_reported_until_it_is_gone(scan, capsys):
    """The scan of 27 December ended at its first finding, and one esc left a menu open."""
    menu = "Switch to gpt-6-luna for lower credit usage?\n  enter select · esc back"
    for screen, expected in [(menu, 1), (menu, 1), ("resumed", 0), (menu, 1)]:
        scan.screens["t1"] = screen
        assert scan.run(check=False) == 0
        assert capsys.readouterr().out.count("QUOTA-MENU t1") == expected
        scan.time.now += 300


def test_first_check_window_cannot_slide(scan, tmp_path, capsys):
    assert scan.run(check=True) == 0
    assert "WARN:" in capsys.readouterr().out
    scan.time.now += 599
    assert scan.run(check=True) == 0
    assert not list((tmp_path / ".local/state").rglob("*.json"))
    scan.time.now += 1
    assert scan.run(check=True) == 1
    assert not scan.reads
    assert scan.run(check=False) == 0
    assert scan.run(check=True) == 0


def test_competing_first_checks_publish_one_timestamp(scan, monkeypatch):
    from fleet import watch_run

    now = watch_run.time_ns

    def competing_check():
        # Another check completes while this one is preparing its timestamp.
        monkeypatch.setattr(watch_run, "time_ns", now)
        assert scan.run(check=True) == 0
        scan.time.now += 1
        return now()

    monkeypatch.setattr(watch_run, "time_ns", competing_check)
    assert scan.run(check=True) == 0
    scan.time.now += 599
    assert scan.run(check=True) == 1


@pytest.mark.parametrize(("missed", "stalled"), [({1, 2, 3}, False), ({3}, True)])
def test_inventory_gap_uses_last_observation(
    scan, monkeypatch, capsys, missed, stalled
):
    inventory = herdr.run_json
    last_seen = scan.time.now
    for tick in range(5):
        if tick in missed:
            bad = {"terminals": [{}]} if tick == 2 else {}
            monkeypatch.setattr(herdr, "run_json", lambda _, bad=bad: bad)
            assert scan.run(check=False) == 2
            assert scan.run(check=True) == 1
        else:
            monkeypatch.setattr(herdr, "run_json", inventory)
            assert scan.run(check=False) == 0
            last_seen = scan.time.now
        assert (
            json.loads(scan.state.read_text())["timestamp_unix_ns"] == last_seen * 10**9
        )
        scan.time.now += 300
    assert ("STALL t2" in capsys.readouterr().out) == stalled


def test_persistent_progress_and_freshness(scan, tmp_path, capsys):
    # Float seconds round this instant into the next second. Persist the
    # integer second or the old row will look future-dated on the next scan.
    scan.time.now = 1766851200
    scan.time.fraction = 999_999_999
    scan.rows["t1"][1] = "blocked"
    scan.screens["t1"] = "Do you want to proceed?\n❯ 1. Yes\n  2. No"
    for tick in range(5):
        assert scan.run(check=False) == 0
        text = capsys.readouterr().out
        assert "PERMISSION-REQUEST t1" in text
        assert ("STALL t2" in text) == (tick == 4)
        assert scan.run(check=True) == 0
        scan.time.now += 300
    scan.time.pid += 1
    assert scan.run(check=False) == 0
    assert "STALL" not in capsys.readouterr().out
    assert all(
        "private" not in file.read_text()
        for file in (tmp_path / ".local/state").rglob("*.json")
    )
    scan.time.now += 601
    assert scan.run(check=True) == 1
    assert scan.run(check=False) == 0
    assert scan.run(check=True) == 0
    scan.time.now -= 1
    assert scan.run(check=True) == 1
    scan.screens["t2"] = ""
    assert scan.run(check=False) == 2
    assert scan.run(check=True) == 1
