"""Exercise the watcher's refusal paths without touching real worktrees or notifying a lead."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path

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
    tab = {
        "address": "remote/t1" if case == "remote" else "t1",
        "state": "finished" if case == "finished" else "live",
        "status": "done",
        "where": "s / demo" if case == "slug" else "s / shell",
        "cwd": str(tree) if case in {"launch", "finished", "remote"} else sibling,
    }
    detail = {
        **tab,
        "foreground": {"cwd": str(tree / "src") if case == "nested" else sibling},
    }
    if case == "unknown":
        detail["foreground"] = {}
    monkeypatch.setattr(
        watch,
        "output",
        lambda root, hc, action, *a: json.dumps(
            {"terminals": [tab]} if action == "ls" else detail
        ),
    )

    def refs(*args):
        if case == "incomplete":
            raise PermissionError
        yield "PID 1 cwd", tree / "src" if case == "process" else Path(sibling)

    monkeypatch.setattr(watch.mise_staging_prune, "_mac_process_refs", refs)
    monkeypatch.setattr(watch.mise_staging_prune, "_linux_process_refs", refs)
    if case in {"unknown", "incomplete"}:
        with pytest.raises((KeyError, PermissionError)):
            watch.occupied(tree, "demo")
    else:
        assert watch.occupied(tree, "demo") == (
            case in {"nested", "launch", "slug", "process"}
        )


@pytest.fixture
def merged(tmp_path, monkeypatch):
    root, tree = tmp_path.resolve() / "main", tmp_path.resolve() / "linked"
    root.mkdir()
    tree.mkdir()
    state = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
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
        "lease",
        "moved",
        "unreadable",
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
    if case != "absent":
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
    if case == "unreadable":

        def unavailable(*args):
            raise subprocess.TimeoutExpired("hc", 60)

        monkeypatch.setattr(watch, "occupied", unavailable)
    if case == "finish":
        with watch.pr_finish.land_claim(tree, 42):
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
    elif case == "unreadable":
        assert watch.sweep(root) == 1 and "TimeoutExpired" in sent[0]
    else:
        assert watch.sweep(root) == watch.sweep(root) == 0
        assert len(sent) == 1 and "PR #42" in sent[0]
        if case in {"absent", "stale", "other", "owing"}:
            assert "Missing current post-task-learn" in sent[0]
    assert tree.exists() == (case != "removed")
    assert watch.git(root, "rev-parse", "HEAD") == watch.git(root, "rev-parse", BRANCH)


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
    sw = watch.sync_red.sync_watch
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(sw, "remote_sha", lambda *_: HEAD)
    monkeypatch.setattr(sw, "decide", lambda *_: (False, False))
    monkeypatch.setitem(sys.modules, "sync_land", watch)
    monkeypatch.setattr(watch, "sweep", lambda *_: pytest.fail("unexpected land"))
    assert sw.check(tmp_path, ref, mode, dry, land_merged=True) == 0
