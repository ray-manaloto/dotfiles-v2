"""sync:watch and the reusable event source: decision table, emit plus hooks, one real check against a local origin."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from tasks_py_loader import load_module

REPO = Path(__file__).resolve().parents[1]

event_source = load_module("event_source")
sync_watch = load_module("sync_watch")

A, B = "a" * 40, "b" * 40


@pytest.mark.parametrize(
    ("sha", "seen", "good", "mode", "expected"),
    [
        (B, A, A, "event", (True, True)),  # main moved and is not yet synced
        (B, B, A, "event", (False, False)),  # nothing new since the last check
        (
            B,
            A,
            B,
            "event",
            (True, False),
        ),  # moved but already verified everywhere: nothing dirty
        (B, B, A, "fallback", (False, True)),  # failed or missed run is retried
        (B, B, B, "fallback", (False, False)),  # fully synced: no retrigger
        (B, B, B, "force", (False, True)),  # sync:now always triggers
    ],
)
def test_decide(sha, seen, good, mode, expected):
    assert sync_watch.decide(sha, seen, good, mode) == expected


def test_emit_appends_event_and_runs_hooks(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    hooks = tmp_path / "hooks"
    monkeypatch.setenv("DOTFILES_EVENT_HOOKS_DIR", str(hooks))
    for sub, name, body in (
        (
            "dev.test.changed.d",
            "10-ok",
            'cat > "$OUT/ok.json"; echo "$DOTFILES_EVENT_TYPE" > "$OUT/ok.type"',
        ),
        ("dev.test.changed.d", "20-bad", "exit 3"),
        ("all.d", "30-all", 'cat > "$OUT/all.json"'),
        ("other.d", "40-not-run", 'cat > "$OUT/other.json"'),
    ):
        (hooks / sub).mkdir(parents=True, exist_ok=True)
        hook = hooks / sub / name
        hook.write_text(f"#!/bin/sh\n{body}\n")
        hook.chmod(0o755)
    (hooks / "dev.test.changed.d" / "50-not-exec").write_text("#!/bin/sh\nexit 9\n")
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("OUT", str(out))

    event = event_source.emit("dev.test.changed", "subj", {"sha": A})

    logged = (
        (tmp_path / "state/dotfiles-v2/events/events.jsonl").read_text().splitlines()
    )
    assert [json.loads(line) for line in logged] == [event]
    assert event["specversion"] == "1.0"
    assert event["type"] == "dev.test.changed"
    assert event["data"] == {"sha": A}
    assert json.loads((out / "ok.json").read_text()) == event
    assert (out / "ok.type").read_text().strip() == "dev.test.changed"
    assert json.loads((out / "all.json").read_text()) == event
    assert not (out / "other.json").exists()  # another event type's hooks never run
    # A failing hook did not stop the later one, and is reported by rc.
    assert ("dev.test.changed.d/20-bad", 3) in event_source.run_hooks(event)


def _git(*args, cwd):
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        },
    )


def test_check_triggers_once_per_new_main(tmp_path, monkeypatch):
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    _git("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    _git("clone", "-q", str(origin), str(work), cwd=tmp_path)
    (work / "f").write_text("1")
    _git("add", "f", cwd=work)
    _git("commit", "-q", "-m", "one", cwd=work)
    _git("push", "-q", "origin", "main", cwd=work)
    # A fake lockstep script records the trigger instead of syncing anything.
    (work / "tasks/py").mkdir(parents=True)
    (work / "tasks/py/lockstep_sync.py").write_text(
        "import sys, pathlib\npathlib.Path(sys.argv[0]).with_name('calls').open('a').write(' '.join(sys.argv[1:]) + '\\n')\n"
    )
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("DOTFILES_EVENT_HOOKS_DIR", str(tmp_path / "nohooks"))
    calls = work / "tasks/py/calls"

    assert sync_watch.check(work, "main", "event", dry_run=False) == 0
    assert len(calls.read_text().splitlines()) == 1
    assert (
        sync_watch.check(work, "main", "event", dry_run=False) == 0
    )  # main unchanged: no second trigger or event
    assert len(calls.read_text().splitlines()) == 1
    events = (
        (tmp_path / "state/dotfiles-v2/events/events.jsonl").read_text().splitlines()
    )
    assert len(events) == 1
    assert json.loads(events[0])["type"] == "dev.dotfiles-v2.main.changed"
    assert sync_watch.check(work, "main", "force", dry_run=False) == 0  # sync:now
    assert len(calls.read_text().splitlines()) == 2
