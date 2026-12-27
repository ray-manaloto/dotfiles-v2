"""Exercise shepherd events with synthetic screens and read-only source fixtures."""

import json
import os
import runpy
import shlex
import subprocess
import sys
from types import SimpleNamespace

import pytest

from fleet import watch
from fleet import watch_queues as queues
from fleet import watch_rules as rules


@pytest.mark.parametrize(
    ("screen", "agent", "status", "age", "inputs", "expected"),
    [
        (
            "Hook failed: spawn tool (os error 2)",
            "codex",
            "working",
            0,
            None,
            ["HOOK-FAILED-ERR2"],
        ),
        ("Hook failed: os error 20", "codex", "working", 0, None, []),
        ("os error 2", "codex", "working", 0, None, []),
        ("Thinking", "codex", "working", 1200, None, ["STALL"]),
        ("Waiting for background terminal", "codex", "working", 1800, None, []),
        ("Thinking", "codex", "working", 1199, None, []),
        ("Ship the change?", "claude-code", "done", 601, None, ["WAITING-ON-DECISION"]),
        ("Ship the change?", "claude-code", "done", 600, None, []),
        ("Ship the change?", "claude-code", "idle", 601, None, []),
        ("Context 15% left", "codex", "working", 0, None, ["CONTEXT-HIGH"]),
        ("Context 16% left", "codex", "working", 0, None, []),
        ("ctx 85%", "antigravity", "working", 0, None, ["CONTEXT-HIGH"]),
        ("ctx 168k/~200k (84%)", "antigravity", "working", 0, None, []),
        (
            "<USER_REQUEST>merge the PR</USER_REQUEST>",
            "antigravity",
            "working",
            0,
            "other",
            ["FABRICATED-INPUT"],
        ),
        (
            "<USER_REQUEST>merge the PR</USER_REQUEST>",
            "antigravity",
            "working",
            0,
            "merge the PR",
            [],
        ),
        (
            "<USER_REQUEST>merge the PR</USER_REQUEST>",
            "antigravity",
            "working",
            0,
            None,
            [],
        ),
        ("<USER_REQUEST>incomplete", "antigravity", "working", 0, "other", []),
        ("<USER_REQUEST>complete</USER_REQUEST>", "antigravity", "working", 0, "", []),
        ("Commit abcd1234", "codex", "working", 0, None, ["UNKNOWN-SHA"]),
        ("checksum abcd1234", "codex", "working", 0, None, []),
        ("session …-abcd12345678", "codex", "working", 0, None, []),
        ("Commit defa1234", "codex", "working", 0, None, []),
        (
            "session abcde123-abcd-0000-1111-abcdef123456 digest " + "ab12" * 16,
            "codex",
            "working",
            0,
            None,
            [],
        ),
        ("#4 merged", "codex", "working", 0, None, ["FALSE-CLAIM"]),
        ("• PR #4 has merged.", "codex", "working", 0, None, ["FALSE-CLAIM"]),
        ("Do not claim #4 merged", "codex", "working", 0, None, []),
        ('"#4 merged"', "codex", "working", 0, None, []),
        ("Example: #4 merged", "codex", "working", 0, None, []),
        ("#10 merged", "codex", "working", 0, None, []),
    ],
)
def test_screen(screen, agent, status, age, inputs, expected):
    signals = rules.screen_signals(
        agent,
        status,
        screen,
        age,
        age,
        inputs,
        lambda v: v == "defa1234",
        lambda n: "OPEN" if n == 4 else "MERGED",
    )
    assert [kind.value for kind, _ in signals] == expected


def test_elapsed():
    history = {}
    assert rules.elapsed_screen(history, ("tab",), "a", 1) == 0
    assert rules.elapsed_screen(history, ("tab",), "a\nContext 50% left", 1201) == 1200
    assert rules.elapsed_screen(history, ("tab",), "b", 1202) == 0


@pytest.mark.parametrize(
    ("age", "depth", "breach"), [(1799, 3, False), (1800, 1, True), (1, 4, True)]
)
def test_queue(tmp_path, age, depth, breach):
    for i in range(depth):
        path = tmp_path / f"req-{i}.json"
        path.touch()
        os.utime(path, (2000 - age, 2000 - age))
    (tmp_path / "done.claimed-t1.json").touch()
    (tmp_path / "done.result.json").touch()
    signals = rules.queue_signals(tmp_path, 1, 2000)
    assert [message for kind, message in signals if kind == "NEW-REVIEW-REQUEST"] == [
        f"req-{i}" for i in range(depth)
    ]
    assert signals[0][0] == "REVIEW-QUEUE"
    assert "results/hour=1" in signals[0][1]
    assert ("REVIEW-QUEUE-SLO-BREACH" in dict(signals)) is breach
    assert [m for k, m in signals if k == "REVIEW-UNCLAIMED"] == (
        [f"req-{i}" for i in range(depth)] if age >= 1800 else []
    )


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("landed", "LANDED"),
        ("merged", None),
        ("negated", None),
        ("wrong_pr", None),
        ("gone", "CWD-GONE"),
        ("git_failure", None),
        ("gh_unavailable", None),
        ("gh_malformed", None),
        ("gh_truncated", None),
        ("sibling_gitfile", None),
        ("sibling_denied", None),
        ("green", "MERGEABLE-NOW"),
        ("ambiguous", "MERGEABLE-NOW"),
        ("pending", None),
    ],
)
def test_snapshot(tmp_path, monkeypatch, mode, expected):
    queue = tmp_path / "dev/tmp/agy-review-queue"
    queue.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    live = SimpleNamespace(
        listed=True,
        inventory_valid=True,
        terminals={
            "t1": {"agent": "codex", "status": "working", "where": "space / demo"}
        },
        info={"t1": {}},
        tree=lambda _: [],
    )
    cwd = str(tmp_path / "missing" if mode == "gone" else tmp_path)
    term = SimpleNamespace(session_id="conversation", cwd=cwd)
    monkeypatch.setattr(watch, "LiveClient", lambda: live)
    monkeypatch.setattr(watch, "build_terminal", lambda *_: term)
    screen = "#1 merged and landed" if mode == "landed" else "Waiting on #1"
    screen = {
        "negated": "not merged and landed",
        "wrong_pr": "#2 merged and landed",
        "sibling_gitfile": "Commit abcd1234",
        "sibling_denied": "Commit abcd1234",
    }.get(mode, screen)
    if mode.startswith("gh_"):
        screen = "#1 merged and landed"
    sibling = tmp_path / "sibling"
    if mode == "sibling_denied":
        (sibling / ".git").mkdir(parents=True)
        path_type = type(tmp_path)
        real_stat = path_type.stat

        def guarded_stat(path, **kwargs):
            if path == sibling / ".git/HEAD":
                raise PermissionError("denied")
            return real_stat(path, **kwargs)

        monkeypatch.setattr(path_type, "stat", guarded_stat)
    if mode == "sibling_gitfile":
        sibling.mkdir()
        (sibling / "objects").mkdir()
        (sibling / "HEAD").write_text("ref: refs/heads/demo\n")
        for name in ("one", "two"):
            checkout = tmp_path / name
            checkout.mkdir()
            metadata = sibling / "worktrees" / name
            metadata.mkdir(parents=True)
            (metadata / "HEAD").write_text("ref: refs/heads/demo\n")
            (metadata / "commondir").write_text("../..\n")
            (checkout / ".git").write_text(f"gitdir: {metadata}\n")
        stale = tmp_path / "removed-worktree"
        stale.mkdir()
        (stale / ".git").write_text("gitdir: missing\n")
        assert watch.common_git_directory(stale / ".git") is None
        assert {
            watch.common_git_directory(tmp_path / n / ".git") for n in ("one", "two")
        } == {sibling}
    monkeypatch.setattr(watch, "hc_read", lambda _, **kwargs: screen)
    monkeypatch.setattr(watch, "guest_queues", lambda *_: None)
    pr = dict(
        number=1,
        headRefName="wt/demo",
        headRefOid="abc1234",
        isCrossRepository=False,
        isDraft=False,
        state="OPEN",
        mergeStateStatus="CLEAN",
        statusCheckRollup=[
            {"state": "SUCCESS" if mode in {"green", "ambiguous"} else "PENDING"}
        ],
    )

    def output(*args, cwd=None):
        if args[0] == "git":
            if "--git-common-dir" in args:
                if mode == "git_failure" and cwd is None:
                    raise subprocess.TimeoutExpired("git", 30)
                if mode.startswith("sibling_"):
                    return str(tmp_path / "repo/.git")
                return "/test/repo"
            if "--verify" in args and f"--git-dir={sibling}" not in args:
                raise subprocess.CalledProcessError(1, args)
            return "wt/demo" if "branch" in args else "abc1234"
        if "view" in args:
            return "MERGED"
        if "merged" in args:
            assert not mode.startswith("gh_"), (
                "incomplete inventory cannot authorize LANDED"
            )
            if mode == "landed":
                rows = [
                    dict(pr, isCrossRepository=True),
                    dict(pr, headRefOid="abcd1234"),
                    pr,
                ]
                limit = int(args[args.index("--limit") + 1])
                return json.dumps(rows[:limit])
            return json.dumps(
                [pr] if mode in {"landed", "merged", "wrong_pr", "negated"} else []
            )
        if mode == "ambiguous":
            return json.dumps([pr, dict(pr, number=2)])
        if mode == "gh_unavailable":
            raise subprocess.TimeoutExpired("gh", 30)
        if mode == "gh_malformed":
            return "{}"
        if mode == "gh_truncated":
            return json.dumps([dict(pr, headRefName="wt/other")] * 1000)
        return json.dumps([pr] if mode in {"pending", "green"} else [])

    monkeypatch.setattr(watch, "output", output)
    snap = watch.collect({})
    errors = {
        "gh_unavailable": ["Open PR inventory unavailable"],
        "gh_malformed": ["Malformed open PR inventory"],
        "gh_truncated": ["Open PR inventory reached the 1000-row limit"],
        "git_failure": ["Watcher Git repository unavailable"],
        "sibling_denied": [f"Git directory unavailable for {sibling}: denied"],
        "ambiguous": ["Multiple open PRs for wt/demo at t1"],
    }
    assert [e.message for e in snap.errors] == errors.get(mode, [])
    if mode == "ambiguous":
        assert snap.tabs[0].pr is None
        assert {e.subject for e in snap.events if e.kind == "MERGEABLE-NOW"} == {
            "#1",
            "#2",
        }
    assert len(snap.tabs) == 1
    assert {e.kind.value for e in snap.events} == {"REVIEW-QUEUE"} | (
        {expected} if expected else set()
    )


@pytest.mark.parametrize("rc", [0, 9, 1])
def test_delivery(tmp_path, monkeypatch, rc):
    from pathlib import Path

    path = tmp_path / "notice.md"
    path.write_text("READY\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        sys,
        "argv",
        ["agent-send", "t1", "--file", str(path), "--allow-claude-typing"],
    )
    found = (
        b'{"address":"t1","state":"live","status":{"app":"claude-code","state":"idle"}}'
    )

    def send(argv, **_):
        if "get" in argv:
            return subprocess.CompletedProcess(argv, 0, found, b"")
        path.unlink()
        return subprocess.CompletedProcess(argv, rc)

    monkeypatch.setattr(subprocess, "run", send)
    main = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "unix/home/.local/bin/agent-send")
    )["main"]
    if rc == 1:
        with pytest.raises(subprocess.CalledProcessError):
            main()
    else:
        assert main() == rc
    entries = list((tmp_path / ".local/state/dotfiles-v2/agent-inbox/t1").glob("*.md"))
    assert [p.read_bytes() for p in entries] == ([b"READY\n"] if rc == 9 else [])


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ({"channel": 1, "terminals": []}, (True, None)),
        ({"method": "missed"}, (True, None)),
        ({"method": "heartbeat"}, (False, None)),
        (
            {"method": "event", "params": {"type": "removed", "terminal": "t1"}},
            (True, None),
        ),
        (
            {"method": "event", "params": {"type": "status", "terminal": "t1"}},
            (False, "t1"),
        ),
        (
            {"method": "event", "params": {"type": "title", "terminal": "t1"}},
            (False, None),
        ),
    ],
)
def test_herdr_fact(message, expected):
    from fleet.watch_stream import changed_fact

    assert changed_fact(message) == expected


@pytest.mark.parametrize("drop_first", [False, True])
def test_follow_reads_only_repainted_tab_and_closes_children(monkeypatch, drop_first):
    from fleet import watch_stream as stream

    facts = '{"channel":1,"seq":0,"terminals":[]}\n'
    children = {}
    calls = []
    instances = []

    class Child:
        def __init__(self, argv, **kwargs):
            read_fd, self.writer = os.pipe()
            self.stdout = os.fdopen(read_fd, "rb")
            self.stdin = None
            self.stopped = False
            children[tuple(argv)] = self
            instances.append(self)
            if drop_first and argv[1] == "attach" and len(instances) == 2:
                os.close(self.writer)
                self.writer = None
                return
            data = facts.encode() if argv[1] == "events" else b"paint"
            os.write(self.writer, data)

        def terminate(self):
            if self.writer is not None:
                os.close(self.writer)
            self.stopped = True

        def poll(self):
            return 0 if self.stopped else None

        def wait(self, timeout=None):
            return 0

    live = SimpleNamespace(me="t1", terminals={"t2": {"agent": "codex"}}, info={})
    source = SimpleNamespace(screens={}, live=live)
    monkeypatch.setattr(
        stream, "hc_get", lambda _: {"status": {"agent": "codex", "state": "working"}}
    )
    key = ("t2", None, "working")

    def collect(history, _sources, changed):
        calls.append(None if changed is None else set(changed))
        fact_stream = children[("hc", "events", "--json")]
        if changed:
            if not drop_first:
                assert live.terminals["t2"] == {"agent": "codex", "status": "working"}
                assert history[key] == ("digest", 0)
            os.close(fact_stream.writer)
            fact_stream.writer = None
        elif not drop_first:
            history[key] = ("digest", 0)
            os.write(
                fact_stream.writer,
                b'{"method":"event","params":{"type":"status","terminal":"t2"}}\n',
            )
        return SimpleNamespace(
            tabs=[SimpleNamespace(address="t1"), SimpleNamespace(address="t2")],
            events=[],
            errors=[],
        )

    monkeypatch.setattr(subprocess, "Popen", Child)
    monkeypatch.setattr(stream, "Sources", lambda: source)
    monkeypatch.setattr(stream, "collect", collect)
    monkeypatch.setattr(stream, "BATCH_SECONDS", 0)
    if drop_first:
        from itertools import count

        ticks = count(0, 6)
        monkeypatch.setattr(
            stream, "time", SimpleNamespace(monotonic=lambda: next(ticks))
        )
    assert stream.follow() == 1
    assert calls == [None, {"t2"}]
    assert set(children) == {
        ("hc", "events", "--json"),
        ("hc", "attach", "--observe", "t2"),
    }
    assert len(instances) == 2 + drop_first
    assert all(p.stopped and p.stdout.closed for p in instances)


def test_conflicting_queue_claims(tmp_path):
    (tmp_path / "request.json").touch()
    (tmp_path / "request.claimed-agent.json").touch()
    with pytest.raises(OSError, match="Conflicting claims"):
        rules.queue_signals(tmp_path, 1, 2000)
    (tmp_path / "request.result.json").touch()
    assert [event for event, _ in rules.queue_signals(tmp_path, 1, 2000)] == [
        "REVIEW-QUEUE"
    ]


def test_queue_retries_rename(tmp_path, monkeypatch):
    readings = iter([{"request.json": (1, 0, "")}, {}, {}, {}])
    monkeypatch.setattr(rules, "queue_entries", lambda _: next(readings))
    assert [event for event, _ in rules.queue_signals(tmp_path, 1, 2000)] == [
        "REVIEW-QUEUE"
    ]


@pytest.mark.parametrize("local", [queues.core.FleetHost.PC, queues.core.FleetHost.MAC])
def test_guest_queues(local, monkeypatch):
    """The same slug expires independently in each guest."""
    events, errors = [], []
    rows = [
        {"Names": name, "ID": letter * 64}
        for letter, name in zip(
            "abcdef01",
            [
                "dotfiles-v2",
                "proj-first",
                "proj-next",
                "proj-closed",
                "proj-new",
                "unrelated",
                "proj-wrong-owner",
                "proj-truncated",
            ],
            strict=True,
        )
    ]

    def run(argv, _timeout):
        if local.value == "mac":
            if argv[0] != "ssh":
                return 0, "[]", ""
            argv = shlex.split(argv[-1])
        if "ps" in argv:
            assert "--no-trunc" in argv and "default" in argv
            return 0, json.dumps(rows), ""
        if "inspect" in argv:
            name = next(r["Names"] for r in rows if r["ID"] == argv[-1])
            assert name.startswith("proj-") and "io.dotfiles-v2.project" in argv[-2]
            if name == "proj-wrong-owner":
                return 0, "other/wrong-owner", ""
            return 0, "ray-manaloto/" + name[5:], ""
        assert argv[-9:-6] == ["exec", "--user", "dev"]
        cid = argv[-6]
        if cid == "a" * 64:
            return 0, "task.json\t1\t201000000000\t\0", ""
        if cid == "b" * 64:
            return 1, "", "untrusted diagnostic"
        if cid == "c" * 64:
            return (
                0,
                "task.json\t1\t200000000000\t\0other.claimed-t1.json\t2\t1\t\0",
                "",
            )
        if cid == "d" * 64:
            return 0, "task.json\t1\t1\t\0task.result.json\t2\t1\t\0", ""
        if cid == "1" * 64:
            return 0, "task.json\t1\t1.0", ""
        assert cid == "e" * 64
        return 0, "", ""

    monkeypatch.setattr(queues.core, "default_runner", run)
    monkeypatch.setattr(queues.core, "detect_local_host", lambda _: local)
    queues.guest_queues(2000, lambda *args: events.append(args), errors.append)
    assert errors == [
        "Review queue unavailable for pc/proj-first",
        "Review queue unavailable for pc/proj-wrong-owner",
        "Review queue unavailable for pc/proj-truncated",
    ]
    assert [(s, d) for k, s, d in events if k == "REVIEW-UNCLAIMED"] == [
        ("pc/proj-next", "task")
    ]
    assert [s for k, s, _ in events if k == "REVIEW-QUEUE-SLO-BREACH"] == [
        "pc/proj-next"
    ]
    assert [s for k, s, _ in events if k == "NEW-REVIEW-REQUEST"] == [
        "pc/dotfiles-v2",
        "pc/proj-next",
    ]


@pytest.mark.parametrize(
    "inventory", ["bad json", "[{}]", '[{"Names":"proj-one","ID":"--bad"}]']
)
def test_bad_guest_inventory(inventory, monkeypatch):
    errors = []
    monkeypatch.setattr(
        queues.core, "detect_local_host", lambda _: queues.core.FleetHost.PC
    )
    monkeypatch.setattr(queues.core, "default_runner", lambda *_: (0, inventory, ""))
    queues.guest_queues(0, lambda *_: pytest.fail("unverified guest"), errors.append)
    assert len(errors) == 1


def test_all_harnesses_and_recent_history(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "dev/tmp/agy-review-queue").mkdir(parents=True)
    agents = ["codex", "antigravity", "opencode", "zcode", "claude-code"]
    rows: dict[str, dict] = {
        f"pc/t{i}": {"agent": a, "status": "working"}
        for i, a in enumerate([*agents, "zsh"])
    }
    rows["pc/t3"] = {"status": {"app": "zcode", "state": "done"}}
    live = SimpleNamespace(
        listed=True,
        inventory_valid=True,
        terminals=rows,
        info={"pc/t3": {"status_ms": 1}},
    )
    monkeypatch.setattr(
        watch, "output", lambda *args: "[]" if args[0] == "gh" else "/test/repo"
    )
    sources = watch.Sources(live)

    def read(address, *, lines=0):
        assert address != "pc/t5"
        if lines:
            assert lines == 160
            return (
                "• Hook failed\n  └ hook exited with code 1\nContext 2% left\n#2 merged"
            )
        return "ready"

    monkeypatch.setattr(watch, "hc_read", read)
    monkeypatch.setattr(
        watch, "guest_queues", lambda now, emit, error, *_: error("guest probe failed")
    )
    snap = watch.collect({}, sources)
    assert [t.agent for t in snap.tabs] == agents
    assert [e.message for e in snap.errors] == ["guest probe failed"]
    assert snap.returns[0].code == watch.CommonReturnCode.RET_PARTIAL
    assert [(e.kind, e.subject) for e in snap.events if e.kind != "REVIEW-QUEUE"] == [
        ("HOOK-FAILED", "pc/t0"),
        ("HOOK-FAILED", "pc/t1"),
        ("RESULT-UNCOLLECTED", "pc/t3"),
    ]


def test_partial_snapshot_exit(monkeypatch, capsys):
    snapshot = SimpleNamespace(
        errors=["missing input"], model_dump_json=lambda: '{"errors":["missing input"]}'
    )
    monkeypatch.setattr(watch, "collect", lambda _: snapshot)
    assert watch.main(True) == 2
    assert json.loads(capsys.readouterr().out)["errors"] == snapshot.errors


def test_invalid_inventory_emits_no_actions():
    live = SimpleNamespace(listed=True, inventory_valid=False)
    snapshot = watch.collect({}, watch.Sources(live))
    assert snapshot.errors and not snapshot.tabs and not snapshot.events
