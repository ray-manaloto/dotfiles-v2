"""Focused regression tests for lockstep runner handoff context and cancellation-safe spawn tracking."""

from __future__ import annotations

import argparse
import fcntl
import importlib.util
import json
import os
import signal
import sys
import types
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
LOCKSTEP = REPO / "tasks/py/lockstep_sync.py"


def _load_lockstep() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("lockstep_sync_guard", LOCKSTEP)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _lead_host_by_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run as the lead host unless a test asks for a guest, even when the gate itself runs in a guest container."""
    monkeypatch.delenv("container", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def test_dirty_context_handoff_preserves_trigger_context_and_retries_on_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = _load_lockstep()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("DOTFILES_LOCKSTEP_REQUIRE_CI", "1")
    trig_root = tmp_path / "trig-root"
    trig_root.mkdir()
    fg_root = tmp_path / "fg-root"
    fg_root.mkdir()

    raw_payload = (
        json.dumps(
            {
                "ts": 123,
                "sha": "deadbeef",
                "root": str(trig_root),
                "ref": "main",
                "require_ci": "1",
            }
        )
        + "\n"
    )
    assert mod._dirty_context(raw_payload, fg_root, "staging") == (
        trig_root,
        "main",
        "1",
    )
    assert mod._dirty_context("123 deadbeef\n", fg_root, "staging") == (
        fg_root,
        "staging",
        None,
    )

    monkeypatch.setattr(mod, "warn_last", lambda *a, **kw: None)
    monkeypatch.setattr(mod, "_try_lock_ex", lambda _fd: False)
    assert (
        mod.cmd_trigger(argparse.Namespace(root=str(trig_root), ref="main", sha="abc"))
        == 0
    )
    dirty_raw = mod.read_dirty()
    assert dirty_raw is not None and json.loads(dirty_raw)["ref"] == "main"

    monkeypatch.setenv("DOTFILES_LOCKSTEP_REQUIRE_CI", "0")
    attempts: list[tuple[Path, str, str | None]] = []

    def fake_spawn(
        root: Path, ref: str, _fd: int, require_ci: str | None = None
    ) -> bool:
        attempts.append((root, ref, require_ci))
        return len(attempts) >= 2

    monkeypatch.setattr(mod, "_spawn_runner_with_fd", fake_spawn)
    lock = mod.state_dir() / "runner.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    mod._release_run_lock(fd, fg_root, "staging")
    assert attempts == [(trig_root, "main", "1"), (trig_root, "main", "1")]

    monkeypatch.setattr(mod, "_spawn_runner_with_fd", lambda *a, **kw: False)
    mod._handoff_runner(dirty_raw, fg_root, "staging", 99)
    err = capsys.readouterr().err
    assert "handoff failed" in err and mod.dirty_path().exists()


def test_spawn_defers_sigterm_until_child_is_tracked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod = _load_lockstep()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(mod, "git", lambda *_a: "abc123456789")
    monkeypatch.setattr(mod, "held_targets", lambda: ({}, "none"))
    monkeypatch.setattr(mod, "discover_proj", lambda: ([], ""))
    monkeypatch.setattr(mod, "pin_fingerprint", lambda *_a: "pin1")
    monkeypatch.setattr(mod, "read_json", lambda *_a: {})
    monkeypatch.setattr(mod, "repair_floor_before_targets", lambda *_a: "")
    monkeypatch.setattr(mod, "fetch_tip", lambda *_a: "")

    fake_proc = types.SimpleNamespace(
        pid=424242,
        returncode=None,
        poll=lambda: None,
        communicate=lambda: ("", ""),
    )
    masks_in_popen: list[set[int]] = []
    stopped: list[list[object]] = []

    def fake_popen(*_a: object, **_kw: object) -> object:
        masks_in_popen.append(signal.pthread_sigmask(signal.SIG_BLOCK, set()))
        signal.raise_signal(signal.SIGTERM)
        return fake_proc

    monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        mod, "_stop_leaf_groups", lambda procs: stopped.append(list(procs))
    )

    prev = signal.getsignal(signal.SIGTERM)
    args = argparse.Namespace(sha="", trigger="manual", gate="none", ci_gate="")
    try:
        with pytest.raises(SystemExit) as exc:
            mod._cmd_run_locked(args, repo, "main", True, ["pc"])
        assert exc.value.code == 143
    finally:
        signal.signal(signal.SIGTERM, prev)

    assert len(masks_in_popen) == 1
    assert signal.SIGTERM not in masks_in_popen[0]
    assert any(fake_proc in batch for batch in stopped)


def test_unverified_redirty_and_noncanonical_require_ci_preserve_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod = _load_lockstep()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("DOTFILES_LOCKSTEP_REQUIRE_CI", "true")
    repo = tmp_path / "repo"
    repo.mkdir()
    other_root = tmp_path / "other"
    other_root.mkdir()

    assert mod._dirty_context(
        mod._dirty_payload("abc", repo, "staging", "true"), other_root, "main"
    ) == (repo, "staging", "1")
    assert mod._dirty_context(
        mod._dirty_payload("abc", repo, "staging", ""), other_root, "main"
    ) == (repo, "staging", "1")
    assert mod._dirty_context(
        mod._dirty_payload("abc", repo, "staging", "0"), other_root, "main"
    ) == (repo, "staging", "0")

    calls = 0

    def fake_git(*_a: object) -> str:
        nonlocal calls
        calls += 1
        return "aaa111" if calls == 1 else "bbb222"

    monkeypatch.setattr(mod, "git", fake_git)
    monkeypatch.setattr(mod, "held_targets", lambda: ({"pc": "test"}, "file"))
    monkeypatch.setattr(mod, "discover_proj", lambda: ([], ""))
    monkeypatch.setattr(mod, "pin_fingerprint", lambda *_a: "pin1")
    monkeypatch.setattr(mod, "read_json", lambda *_a: {})
    monkeypatch.setattr(mod, "publish_receipt", lambda *_a: None)
    monkeypatch.setattr(mod, "print_summary", lambda *_a: None)

    prev = signal.getsignal(signal.SIGTERM)
    args = argparse.Namespace(
        sha="aaa111", trigger="land", gate="none", ci_gate="verified"
    )
    try:
        mod._cmd_run_locked(args, repo, "staging", True, ["pc"])
    finally:
        signal.signal(signal.SIGTERM, prev)

    assert mod._dirty_context(mod.read_dirty(), other_root, "main") == (
        repo,
        "staging",
        "1",
    )


def test_cmd_run_locked_calls_refresh_ready_receipts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod = _load_lockstep()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(mod, "git", lambda *_a: "abc123456789")
    monkeypatch.setattr(mod, "held_targets", lambda: ({"mac": "test"}, "file"))
    monkeypatch.setattr(mod, "discover_proj", lambda: ([], ""))
    monkeypatch.setattr(mod, "pin_fingerprint", lambda *_a: "pin1")
    monkeypatch.setattr(mod, "read_json", lambda *_a: {})
    events: list[str] = []
    monkeypatch.setattr(mod, "publish_receipt", lambda *_a: events.append("publish"))
    monkeypatch.setattr(mod, "print_summary", lambda *_a: events.append("summary"))

    seen: list[tuple[Path, dict[str, dict]]] = []
    monkeypatch.setattr(
        mod,
        "refresh_ready_receipts",
        lambda root, ordered: (
            events.append("refresh") or seen.append((root, ordered)) or {}
        ),
    )

    prev = signal.getsignal(signal.SIGTERM)
    args = argparse.Namespace(sha="", trigger="manual", gate="none", ci_gate="")
    try:
        rc = mod._cmd_run_locked(args, repo, "main", True, ["mac"])
    finally:
        signal.signal(signal.SIGTERM, prev)

    assert rc == 0
    assert events == ["publish", "summary", "refresh"]
    assert len(seen) == 1
    assert seen[0][0] == repo
    assert seen[0][1]["mac"]["status"] == "held"


def test_cmd_run_locked_publishes_receipt_before_sigterm_aborts_refresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod = _load_lockstep()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(mod, "git", lambda *_a: "abc123456789")
    monkeypatch.setattr(mod, "held_targets", lambda: ({"mac": "test"}, "file"))
    monkeypatch.setattr(mod, "discover_proj", lambda: ([], ""))
    monkeypatch.setattr(mod, "pin_fingerprint", lambda *_a: "pin1")
    monkeypatch.setattr(mod, "read_json", lambda *_a: {})
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(mod, "publish_receipt", published.append)
    monkeypatch.setattr(mod, "print_summary", lambda *_a: None)
    monkeypatch.setattr(
        mod,
        "refresh_ready_receipts",
        lambda *_a: (_ for _ in ()).throw(SystemExit(143)),
    )

    prev = signal.getsignal(signal.SIGTERM)
    args = argparse.Namespace(sha="", trigger="manual", gate="none", ci_gate="")
    try:
        with pytest.raises(SystemExit) as exc:
            mod._cmd_run_locked(args, repo, "main", True, ["mac"])
    finally:
        signal.signal(signal.SIGTERM, prev)

    assert exc.value.code == 143
    assert len(published) == 1
    assert published[0]["targets"]["mac"]["status"] == "held"


def test_refresh_ready_receipts_defers_sigterm_until_child_is_tracked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod = _load_lockstep()
    (tmp_path / ".venv/bin").mkdir(parents=True)
    (tmp_path / ".venv/bin/python").write_text("")
    (tmp_path / ".venv/bin/python").chmod(0o755)

    fake_proc = types.SimpleNamespace(
        pid=424242,
        returncode=None,
        poll=lambda: None,
        communicate=lambda timeout=None: ("", ""),
    )
    masks_in_launch: list[set[int]] = []
    stopped: list[list[object]] = []

    def fake_launch(*_a: object, **_kw: object) -> object:
        masks_in_launch.append(signal.pthread_sigmask(signal.SIG_BLOCK, set()))
        signal.raise_signal(signal.SIGTERM)
        return fake_proc

    monkeypatch.setattr(
        mod, "_stop_leaf_groups", lambda procs: stopped.append(list(procs))
    )

    prev = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        with pytest.raises(SystemExit) as exc:
            mod.refresh_ready_receipts(
                tmp_path, {"mac": {"status": "ok"}}, launch=fake_launch
            )
        assert exc.value.code == 143
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
    finally:
        signal.signal(signal.SIGTERM, prev)

    assert len(masks_in_launch) == 1
    assert signal.SIGTERM not in masks_in_launch[0]
    assert any(fake_proc in batch for batch in stopped)


def test_refresh_ready_receipts_keeps_exited_child_rc_past_shared_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod = _load_lockstep()
    (tmp_path / ".venv/bin").mkdir(parents=True)
    (tmp_path / ".venv/bin/python").write_text("")
    (tmp_path / ".venv/bin/python").chmod(0o755)

    class TimeoutProc:
        pid = 111111
        returncode = None

        def poll(self) -> int | None:
            return None

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            if self.returncode is None:
                self.returncode = -9
                raise mod.subprocess.TimeoutExpired(["fake"], timeout or 0.0)
            return "", ""

    class ExitedProc:
        pid = 222222
        returncode = 0

        def poll(self) -> int:
            return 0

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            if timeout is not None and timeout < 0.01:
                raise mod.subprocess.TimeoutExpired(["fake"], timeout)
            return "vm: smoke inputs unchanged; receipt kept\n", ""

    procs = {"mac": TimeoutProc(), "vm": ExitedProc(), "ctr-pc": ExitedProc()}
    # Check both a tiny positive remaining window (1e-5s) and an expired deadline (-100s).
    clock = iter([100.0, 100.0, 1899.99999, 2000.0])
    monkeypatch.setattr(mod.time, "monotonic", lambda: next(clock, 2000.0))
    monkeypatch.setattr(mod, "_stop_leaf_groups", lambda *_a: None)
    monkeypatch.setattr(mod, "_pgid_alive", lambda _pid: False)

    out = mod.refresh_ready_receipts(
        tmp_path,
        {
            "mac": {"status": "ok"},
            "vm": {"status": "ok"},
            "ctr-pc": {"status": "ok"},
        },
        launch=lambda argv, **_kw: procs[argv[-1]],
    )
    assert out == {"mac": "timed out", "vm": "rc 0", "ctr-pc": "rc 0"}


def test_refresh_ready_receipts_blocks_sigterm_while_cleaning_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod = _load_lockstep()
    (tmp_path / ".venv/bin").mkdir(parents=True)
    (tmp_path / ".venv/bin/python").write_text("")
    (tmp_path / ".venv/bin/python").chmod(0o755)

    fake_proc = types.SimpleNamespace(
        pid=424242,
        returncode=None,
        poll=lambda: None,
        communicate=lambda timeout=None: (_ for _ in ()).throw(SystemExit(143)),
    )
    cleanup_masks: list[set[int]] = []

    def fake_stop(procs: list[object]) -> None:
        cleanup_masks.append(signal.pthread_sigmask(signal.SIG_BLOCK, set()))
        assert fake_proc in procs

    monkeypatch.setattr(mod, "_stop_leaf_groups", fake_stop)
    prev = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        with pytest.raises(SystemExit) as exc:
            mod.refresh_ready_receipts(
                tmp_path, {"mac": {"status": "ok"}}, launch=lambda *_a, **_kw: fake_proc
            )
        assert exc.value.code == 143
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
        assert signal.SIGTERM not in signal.pthread_sigmask(signal.SIG_BLOCK, set())
    finally:
        signal.signal(signal.SIGTERM, prev)

    assert len(cleanup_masks) == 1
    assert signal.SIGTERM in cleanup_masks[0]


def test_refresh_ready_receipts_survives_non_utf8_child_output(
    tmp_path: Path,
) -> None:
    import subprocess

    mod = _load_lockstep()
    (tmp_path / ".venv/bin").mkdir(parents=True)
    (tmp_path / ".venv/bin/python").write_text("")
    (tmp_path / ".venv/bin/python").chmod(0o755)

    def launch_bytes(_argv: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
        return subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.buffer.write(b'\\xff\\xfeok\\n')",
            ],
            **kwargs,
        )

    out = mod.refresh_ready_receipts(
        tmp_path, {"mac": {"status": "ok"}}, launch=launch_bytes
    )
    assert out == {"mac": "rc 0"}


# --- one owner: a guest never marks the sync dirty or runs a runner (#940) ---------------------------------


def _vm_marker(home: Path) -> None:
    marker = home / ".config" / "dotfiles-v2" / "vm-env.sh"
    marker.parent.mkdir(parents=True)
    marker.write_text("", encoding="utf-8")


def test_guest_signal_uses_the_declared_guest_markers(tmp_path: Path) -> None:
    mod = _load_lockstep()
    home = tmp_path / "h"
    assert mod.guest_signal({}, home) == ""
    assert mod.guest_signal({"container": "docker"}, home) == "container=docker"
    assert mod.guest_signal({"container": "podman"}, home) == ""
    _vm_marker(home)
    assert mod.guest_signal({}, home) == "vm-env.sh"


@pytest.mark.parametrize("how", ["container", "vm"])
def test_trigger_in_a_guest_marks_nothing_starts_nothing_and_warns_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    how: str,
) -> None:
    mod = _load_lockstep()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    if how == "container":
        monkeypatch.setenv("container", "docker")
    else:
        _vm_marker(tmp_path / "home")
    spawned: list[object] = []
    monkeypatch.setattr(mod, "_spawn_runner_with_fd", lambda *a, **k: spawned.append(a))
    rc = mod.cmd_trigger(argparse.Namespace(root=str(tmp_path), ref="main", sha="abc"))
    out = capsys.readouterr()
    assert rc == 0 and not spawned
    assert not (tmp_path / "state").exists()
    assert out.out.strip() == f"sync:all: {mod.GUEST_OWNER_LINE}"
    assert out.err == ""


def test_trigger_on_the_lead_host_still_marks_dirty_and_starts_the_runner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod = _load_lockstep()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    spawned: list[object] = []
    monkeypatch.setattr(
        mod, "_spawn_runner_with_fd", lambda *a, **k: spawned.append(a) or True
    )
    rc = mod.cmd_trigger(argparse.Namespace(root=str(tmp_path), ref="main", sha="abc"))
    assert rc == 0 and len(spawned) == 1
    assert (tmp_path / "state/dotfiles-v2/lockstep/dirty").is_file()


@pytest.mark.parametrize("cmd", ["cmd_run", "cmd_runner"])
def test_run_and_runner_refuse_in_a_guest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    cmd: str,
) -> None:
    mod = _load_lockstep()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("container", "docker")
    args = argparse.Namespace(
        root=str(tmp_path), ref="main", targets="", lock_fd=3, wait=False
    )
    with pytest.raises(SystemExit) as exc:
        getattr(mod, cmd)(args)
    assert exc.value.code == 2
    assert "lead host owns the lock-step sync" in capsys.readouterr().err
    assert not (tmp_path / "state").exists()


def test_doctor_in_a_guest_ignores_a_leftover_marker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = _load_lockstep()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("container", "docker")
    leftover = tmp_path / "state/dotfiles-v2/lockstep"
    leftover.mkdir(parents=True)
    (leftover / "dirty.claimed").write_text("{}", encoding="utf-8")
    assert mod.cmd_doctor(argparse.Namespace(root=str(tmp_path))) == 0
    out = capsys.readouterr()
    assert "not applicable (guest" in out.out and out.err == ""


def test_fetch_tip_fails_closed_unless_origin_is_truly_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No origin remote (key absent) has nothing to fetch; a git config read error or a failed fetch is an error."""
    import subprocess

    mod = _load_lockstep()
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    assert mod.fetch_tip(repo, "main") == ""  # no origin remote
    with monkeypatch.context() as m:
        m.setattr(mod.sync_watch, "public_url", lambda _root: "")
        m.setattr(
            mod.main_checkout_ff,
            "_git",
            lambda *_a, **_k: subprocess.CompletedProcess(
                [], 1, "", "fatal: detected dubious ownership"
            ),
        )
        assert "cannot read the origin URL" in mod.fetch_tip(repo, "main")
    gone = tmp_path / "gone.git"
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", str(gone)], check=True
    )
    assert "failed" in mod.fetch_tip(repo, "main")  # unreachable origin
