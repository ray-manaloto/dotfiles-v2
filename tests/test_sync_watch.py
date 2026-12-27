"""sync:watch and the reusable event source: decision table, emit plus hooks, one real check against a local origin."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from tasks_py_loader import load_module

REPO = Path(__file__).resolve().parents[1]

event_source = load_module("event_source")
sync_watch = load_module("sync_watch")

A, B = "a" * 40, "b" * 40


@pytest.mark.parametrize(
    ("sha", "seen", "triggered", "good", "mode", "expected"),
    [
        (B, A, A, A, "event", (True, True)),  # main moved, not yet synced
        (
            A,
            B,
            A,
            B,
            "event",
            (True, True),
        ),  # rolled back to an old, already-triggered sha
        (B, B, B, A, "event", (False, False)),  # nothing new since the last check
        (B, B, A, A, "event", (False, True)),  # the last trigger failed: retried
        (
            B,
            A,
            A,
            B,
            "event",
            (True, False),
        ),  # already verified everywhere: nothing dirty
        (B, B, B, A, "fallback", (False, True)),  # failed or missed run is retried
        (B, B, B, B, "fallback", (False, False)),  # fully synced: no retrigger
        (B, B, B, B, "force", (False, True)),  # sync:now always triggers
    ],
)
def test_decide(sha, seen, triggered, good, mode, expected):
    assert sync_watch.decide(sha, seen, triggered, good, mode) == expected


@pytest.mark.parametrize(
    "gate",
    [
        None,
        1,
        "not-checked (manual run)",
        "bypassed",
        "verified: ci run 5 concluded success at bbbbbbbbbbbb",
        "verified: ci run 5 concluded success at aaaaaaaaaaaa0",
        "verified: ci run 0 concluded success at aaaaaaaaaaaa",
    ],
)
def test_fallback_requires_matching_ci_proof(tmp_path, monkeypatch, capsys, gate):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(sync_watch, "remote_sha", lambda *_: A)
    saved = sync_watch.lockstep_dir() / "last-success.json"
    saved.parent.mkdir(parents=True)
    receipt = {"sha": A}
    if gate is not None:
        receipt["ci_gate"] = gate
    saved.write_text(json.dumps(receipt))
    for require_ci in ("0", "1"):
        monkeypatch.setenv("DOTFILES_LOCKSTEP_REQUIRE_CI", require_ci)
        assert sync_watch.check(tmp_path, "main", "fallback", dry_run=True) == 0
        assert f"trigger={require_ci == '1'}" in capsys.readouterr().out


def test_seen_legacy_success_stays_idle_until_fallback(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("DOTFILES_LOCKSTEP_REQUIRE_CI", "1")
    monkeypatch.setattr(sync_watch, "remote_sha", lambda *_: A)
    saved = sync_watch.lockstep_dir() / "last-success.json"
    saved.parent.mkdir(parents=True)
    saved.write_text(json.dumps({"sha": A}))
    state = event_source.events_dir() / "sync-watch.json"
    state.write_text(json.dumps({"seen_sha": A}))
    for mode, trigger in (("event", False), ("fallback", True)):
        assert sync_watch.check(tmp_path, "main", mode, dry_run=True) == 0
        assert f"event=False trigger={trigger}" in capsys.readouterr().out
    for extra in ({"explicit_targets": True}, {"ci_gate": "bypassed"}):
        saved.write_text(json.dumps({"sha": A, **extra}))
        assert sync_watch.check(tmp_path, "main", "event", dry_run=True) == 0
        assert "event=False trigger=True" in capsys.readouterr().out


@pytest.mark.parametrize("mode", ["event", "fallback"])
def test_watch_ignores_historical_explicit_success(tmp_path, monkeypatch, capsys, mode):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(sync_watch, "remote_sha", lambda *_: A)
    saved = sync_watch.lockstep_dir() / "last-success.json"
    saved.parent.mkdir(parents=True)
    receipt = {"sha": A, "ci_gate": f"verified: ci run 5 concluded success at {A[:12]}"}
    if mode == "fallback":
        state = event_source.events_dir() / "sync-watch.json"
        state.write_text(json.dumps({"seen_sha": A, "triggered_sha": A}))
    for explicit in (True, False):
        saved.write_text(json.dumps({**receipt, "explicit_targets": explicit}))
        assert sync_watch.check(tmp_path, "main", mode, dry_run=True) == 0
        assert f"trigger={explicit}" in capsys.readouterr().out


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
        "import sys, pathlib\n"
        "sha = sys.argv[sys.argv.index('--sha') + 1]\n"
        "pathlib.Path(sys.argv[0]).with_name('calls').open('a').write(sha + '\\n')\n"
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
    assert calls.read_text().splitlines() == [json.loads(events[0])["data"]["sha"], ""]


def test_daemonising_hook_cannot_block_emit(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("DOTFILES_EVENT_HOOKS_DIR", str(tmp_path / "hooks"))
    folder = tmp_path / "hooks" / "dev.test.changed.d"
    folder.mkdir(parents=True)
    hook = folder / "10-daemon"
    hook.write_text("#!/bin/sh\nsleep 20 &\nexit 0\n")
    hook.chmod(0o755)
    writable = folder / "20-writable"
    writable.write_text("#!/bin/sh\nexit 7\n")
    writable.chmod(0o777)
    start = time.monotonic()
    event = event_source.make_event("dev.test.changed", "s", {})
    results = event_source.run_hooks(event)
    assert time.monotonic() - start < 5
    assert results == [
        ("dev.test.changed.d/10-daemon", 0)
    ]  # the group-writable hook is skipped


def test_emit_rejects_path_like_type(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    with pytest.raises(ValueError):
        event_source.emit("../../x", "s")


def test_public_url_rewrites_ssh_origin(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git("init", "-q", cwd=repo)
    _git("remote", "add", "origin", "git@github.com:o/r.git", cwd=repo)
    assert sync_watch.public_url(repo) == "https://github.com/o/r.git"


def test_event_named_all_runs_global_hooks_once(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    hooks = tmp_path / "hooks"
    monkeypatch.setenv("DOTFILES_EVENT_HOOKS_DIR", str(hooks))
    (hooks / "all.d").mkdir(parents=True)
    hook = hooks / "all.d" / "10-count"
    hook.write_text(f'#!/bin/sh\necho x >> "{tmp_path}/count"\n')
    hook.chmod(0o755)
    results = event_source.run_hooks(event_source.make_event("all", "s", {}))
    assert len(results) == 1
    assert (tmp_path / "count").read_text() == "x\n"


def test_public_url_strips_embedded_credentials(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git("init", "-q", cwd=repo)
    _git(
        "remote",
        "add",
        "origin",
        "https://" + "user" + ":" + "not" + "-a-real-one" + "@github.com/o/r.git",
        cwd=repo,
    )
    assert sync_watch.public_url(repo) == "https://github.com/o/r.git"


def test_writable_hook_directory_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    hooks = tmp_path / "hooks"
    monkeypatch.setenv("DOTFILES_EVENT_HOOKS_DIR", str(hooks))
    folder = hooks / "all.d"
    folder.mkdir(parents=True)
    hook = folder / "10-run"
    hook.write_text(f'#!/bin/sh\necho x >> "{tmp_path}/ran"\n')
    hook.chmod(0o755)
    folder.chmod(0o777)
    assert event_source.run_hooks(event_source.make_event("t", "s", {})) == []
    assert not (tmp_path / "ran").exists()
