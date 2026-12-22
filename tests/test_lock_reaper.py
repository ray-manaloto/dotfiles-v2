"""Decision logic of the lock reaper (lib/lock_reaper.py) and the fail-closed lock-step runner probe (#1117)."""

from __future__ import annotations

import fcntl
import importlib.util
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
LIB = REPO / "unix/home/.config/mise/lib"
sys.path.insert(0, str(LIB))
import lock_reaper as lr  # noqa: E402

OLD = time.time() - 2 * 3600


def _load_lockstep() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(
        "lockstep_sync_reaper", REPO / "tasks/py/lockstep_sync.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeView(lr.ProcessView):
    def __init__(self, cwds=(), holders=None, unknown: str = "", argv=None) -> None:
        super().__init__(linux=False)
        self.cwds = list(cwds)
        self.argv = dict(argv or {})
        self.open = holders or {}
        self.unknown = unknown

    def git_cwds(self):
        if self.unknown:
            raise lr.Unknown(self.unknown)
        return self.cwds

    def git_argv(self):
        if self.unknown:
            raise lr.Unknown(self.unknown)
        return dict(self.argv)

    def opaque(self):
        return []

    def holders(self, path):
        return set(self.open.get(str(path), set()))


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "r"
    subprocess.run(
        ["git", "init", "-q", str(repo)], check=True, env=dict(os.environ, HK="0")
    )
    return repo


def _lock(path: Path, mtime: float = OLD) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


def test_git_lock_removed_only_when_old_unopened_and_no_git_runs(
    tmp_path: Path, capsys
) -> None:
    repo = _repo(tmp_path)
    git = repo / ".git"
    stale = _lock(git / "index.lock")
    ref = _lock(git / "refs/heads/wt/x.lock")
    young = _lock(git / "HEAD.lock", time.time())
    assert lr.reap_git("t", repo, FakeView(), 3600, check=False)
    assert not stale.exists() and not ref.exists() and young.exists()
    assert "REMOVED" in capsys.readouterr().out


def test_git_lock_kept_while_git_runs_in_a_worktree_even_with_no_open_fd(
    tmp_path: Path, capsys
) -> None:
    # `git commit -a` holds index.lock with no open descriptor while its pre-commit hook runs.
    repo = _repo(tmp_path)
    lock = _lock(repo / ".git/index.lock")
    view = FakeView(cwds=[(4242, str(repo.resolve() / "sub"))])
    lr.reap_git("t", repo, view, 3600, check=False)
    assert lock.exists()
    assert "KEPT" in (text := capsys.readouterr().out) and "git pid 4242" in text


def test_git_lock_kept_when_open_or_process_view_unknown(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    lock = _lock(repo / ".git/index.lock")
    lr.reap_git(
        "t", repo, FakeView(holders={str(lock.resolve()): {7}}), 3600, check=False
    )
    assert lock.exists()
    lr.reap_git("t", repo, FakeView(unknown="lsof is not installed"), 3600, check=False)
    assert lock.exists()
    lr.reap_git("t", repo, FakeView(), 3600, check=True)
    assert lock.exists()


def test_lsof_exit_one_with_stderr_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lr.shutil, "which", lambda _n: "/usr/sbin/lsof")
    monkeypatch.setattr(
        lr.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(
            a, 1, stdout="", stderr="lsof: status error"
        ),
    )
    with pytest.raises(lr.Unknown):
        lr._lsof(["-t", "x"])
    monkeypatch.setattr(
        lr.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 1, stdout="", stderr=""),
    )
    assert lr._lsof(["-t", "x"]) == ""


def _scratch(root: Path, name: str, mtime: float = OLD) -> Path:
    d = root / name
    d.mkdir(parents=True)
    _lock(d / "proj-x.flock", mtime)
    (d / "proj-x").symlink_to("TOKEN")
    os.utime(d / "proj-x", (mtime, mtime), follow_symlinks=False)
    os.utime(d, (mtime, mtime))
    return d


def test_scratch_dir_removed_when_every_flock_is_free(tmp_path: Path) -> None:
    d = _scratch(tmp_path, "scratchdaemon-a")
    assert lr.reap_project_locks("t", tmp_path, check=False)
    assert not d.exists()


def test_scratch_dir_kept_while_a_live_process_holds_its_flock(tmp_path: Path) -> None:
    d = _scratch(tmp_path, "scratchdaemon-b")
    fd = os.open(d / "proj-x.flock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        lr.reap_project_locks("t", tmp_path, check=False)
        assert (d / "proj-x.flock").exists() and (d / "proj-x").is_symlink()
    finally:
        os.close(fd)


def test_scratch_dir_kept_when_recent_or_holding_unknown_entries(
    tmp_path: Path,
) -> None:
    recent = _scratch(tmp_path, "scratchdaemon-c", time.time())
    odd = _scratch(tmp_path, "scratchdaemon-d")
    (odd / "notes.txt").write_text("x", encoding="utf-8")
    os.utime(odd / "notes.txt", (OLD, OLD))
    os.utime(odd, (OLD, OLD))
    lr.reap_project_locks("t", tmp_path, check=False)
    assert recent.exists() and (odd / "proj-x").is_symlink()


def test_real_daemon_marker_is_reported_never_removed(tmp_path: Path, capsys) -> None:
    d = _scratch(tmp_path, "18b70c9c-real")
    lr.reap_project_locks("t", tmp_path, check=False)
    assert (d / "proj-x").is_symlink() and (d / "proj-x.flock").exists()
    assert "KEPT RETAINED" in capsys.readouterr().out


def test_runner_active_fails_closed_on_unreadable_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod = _load_lockstep()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert mod.runner_active() is False  # never ran: no lock file
    state = mod.state_dir()
    (state / "runner.lock").write_text("", encoding="utf-8")
    assert mod.runner_active() is False
    fd = os.open(state / "runner.lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert mod.runner_active() is True
    finally:
        os.close(fd)

    def denied(*_a, **_k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(mod.os, "open", denied)
    with pytest.raises(mod.RunnerStateUnknown):
        mod.runner_active()
    lines = mod.warn_lines(tmp_path)
    assert any(
        "cannot tell whether a lock-step runner is alive" in line for line in lines
    )
    assert not any("no runner is alive" in line for line in lines)


def test_runner_log_rotates_past_the_cap(tmp_path: Path) -> None:
    mod = _load_lockstep()
    log = tmp_path / "runner.log"
    log.write_bytes(b"x" * 11)
    mod.rotate_runner_log(log, limit=10)
    assert not log.exists() and (tmp_path / "runner.log.1").stat().st_size == 11
    log.write_bytes(b"y")
    mod.rotate_runner_log(log, limit=10)
    assert log.exists()


def test_macos_view_is_unknown_when_ps_lists_a_git_pid_lsof_cannot_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Another user's git: ps lists it, this user's lsof cannot read its cwd, so nothing may be removed.
    me = os.getpid()
    monkeypatch.setattr(lr, "_ps_git_pids", lambda: {me})
    monkeypatch.setattr(lr, "_lsof", lambda _a: "")
    with pytest.raises(lr.Unknown):
        lr.ProcessView(linux=False).git_cwds()
    # A non-git command that lsof -c git also matches (github-mcp-server) is not a git process.
    monkeypatch.setattr(lr, "_lsof", lambda _a: f"p{me}\nn/somewhere\np1\nn/repo\n")
    assert lr.ProcessView(linux=False).git_cwds() == [(me, "/somewhere")]


def test_proc_scan_is_unknown_without_pid_one(tmp_path: Path) -> None:
    (tmp_path / "42").mkdir()
    with pytest.raises(lr.Unknown):
        lr._proc_scan(str(tmp_path))


def test_lease_check_exit_one_counts_only_with_an_expired_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lease_py = tmp_path / "lease.py"
    lease_py.write_text("", encoding="utf-8")

    def fake(stdout: str, rc: int):
        return lambda *a, **k: subprocess.CompletedProcess(
            a, rc, stdout=stdout, stderr=""
        )

    monkeypatch.setattr(lr.subprocess, "run", fake("EXPIRED abc name pid=1\n", 1))
    assert lr.reap_leases("t", lease_py, check=True)
    monkeypatch.setattr(lr.subprocess, "run", fake("Traceback\n", 1))
    assert not lr.reap_leases("t", lease_py, check=True)


def test_git_lock_kept_while_a_writing_git_runs_elsewhere(tmp_path: Path) -> None:
    # `git -C <repo> commit` started from another directory: its cwd is outside, its target is not provable.
    repo = _repo(tmp_path)
    lock = _lock(repo / ".git" / "index.lock")
    view = FakeView(
        cwds=[(51, "/elsewhere")], argv={51: ["git", "-C", str(repo), "commit"]}
    )
    assert lr.reap_git("t", repo, view, 3600, check=False)
    assert lock.exists()
    lr.reap_git("t", repo, FakeView(argv={52: None}), 3600, check=False)
    assert lock.exists()  # argv unreadable: not provably read-only
    view = FakeView(
        argv={53: ["git", "cat-file", "--batch"], 54: ["git-upload-pack", "/x"]}
    )
    lr.reap_git("t", repo, view, 3600, check=False)
    assert not lock.exists()


def test_git_subcommand_skips_global_options() -> None:
    argv = ["/usr/bin/git", "-C", "/r", "-c", "a=b", "--no-pager", "commit"]
    assert lr.git_subcommand(argv) == "commit"
    assert lr.git_subcommand(["git-remote-https", "origin"]) == "remote-https"
    assert lr.git_subcommand(["(git)"]) is None
    assert not lr.git_is_readonly(None)


@pytest.mark.skipif(sys.platform != "darwin", reason="KERN_PROCARGS2 is macOS only")
def test_kern_procargs_reads_exact_argv() -> None:
    argv = [sys.executable, "-c", "import time; time.sleep(30)", "a b"]
    proc = subprocess.Popen(argv)
    try:
        time.sleep(0.2)
        got = lr._kern_procargs(proc.pid)
        assert got is not None and got[1:] == argv[1:]
    finally:
        proc.kill()
        proc.wait()


def test_reaper_git_calls_ignore_an_inherited_git_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = _repo(tmp_path)
    other = _repo(tmp_path / "o")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    common = lr._git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    assert Path(common.strip()).resolve() == (repo / ".git").resolve()


def test_unreadable_scratch_dir_is_a_failed_leaf(tmp_path: Path) -> None:
    root = tmp_path / "locks"
    bad = root / "scratchdaemon-x"
    bad.mkdir(parents=True)
    bad.chmod(0)
    try:
        if os.access(bad, os.R_OK):
            pytest.skip("this user ignores permissions")
        assert not lr.reap_project_locks("t", root, check=True)
    finally:
        bad.chmod(0o700)


def test_lease_check_crash_with_expired_line_is_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lease_py = tmp_path / "lease.py"
    lease_py.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        lr.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(
            a[0], 1, "EXPIRED x y pid=1\n", "Traceback: boom\n"
        ),
    )
    assert not lr.reap_leases("t", lease_py, check=True)


def test_default_lease_py_is_the_reapers_own_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DOTFILES_V2_ROOT", raising=False)
    found = lr.default_lease_py()
    assert found is not None and found.is_file()
    assert found.parent.parent.parent == Path(lr.__file__).resolve().parents[5]


def test_git_subcommand_skips_value_options_attr_source() -> None:
    assert lr.git_subcommand(["git", "--attr-source", "log", "commit"]) == "commit"


# --- entry point: lock_reaper.main() on a scratch repo under /tmp (group bits are honoured there) ------------------


def _scratch_repo(monkeypatch: pytest.MonkeyPatch, lock_mode: int) -> tuple[Path, Path]:
    import tempfile

    monkeypatch.delenv("DOTFILES_LOCK_REAPER", raising=False)
    base = Path(tempfile.mkdtemp(prefix="lockreap-", dir="/tmp"))
    repo = base / "r"
    subprocess.run(
        ["git", "init", "-q", str(repo)], check=True, env=dict(os.environ, HK="0")
    )
    lock = _lock(repo / ".git" / "index.lock")
    gid = os.getgid()
    for d in (base, repo, repo / ".git"):
        os.chown(d, -1, gid)
        d.chmod(0o770)
    os.chown(lock, -1, gid)
    lock.chmod(lock_mode)
    os.utime(lock, (OLD, OLD))
    return base, lock


def _run_main(
    monkeypatch: pytest.MonkeyPatch, base: Path, view: lr.ProcessView
) -> tuple[int, bool]:
    monkeypatch.setattr(lr, "make_view", lambda: view)
    try:
        rc = lr.main(
            [
                "--repo",
                str(base / "r"),
                "--lease-py",
                str(base / "none.py"),
                "--project-lock-root",
                str(base / "nolocks"),
                "--git-lock-age",
                "60",
            ]
        )
        return rc, (base / "r" / ".git" / "index.lock").exists()
    finally:
        import shutil

        shutil.rmtree(base, ignore_errors=True)


def _linux_view(opaque) -> lr.ProcessView:
    view = lr.ProcessView(linux=True)
    view._scan = ({}, [], {}, list(opaque))
    return view


def test_entry_point_opaque_non_git_process_does_not_keep_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # sshd-session of this user, another user's daemon, root cron: their fds are unreadable, none is git.
    base, _ = _scratch_repo(monkeypatch, 0o660)
    view = _linux_view(
        [
            (9001, os.getuid(), "sshd-session", None),
            (9002, 4242, "editor", ["editor", "x"]),
            (9003, 0, "cron", ["/usr/sbin/cron"]),
        ]
    )
    assert _run_main(monkeypatch, base, view) == (0, False)


def test_entry_point_opaque_git_process_keeps_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for opaque in (
        (9004, 0, "git", ["git", "gc"]),
        (9005, 4242, "gitstatusd", None),
        (9006, os.getuid(), "sudo", ["/usr/bin/git", "commit"]),
    ):
        base, _ = _scratch_repo(monkeypatch, 0o600)
        assert _run_main(monkeypatch, base, _linux_view([opaque])) == (0, True), opaque


def test_entry_point_macos_unreadable_argv_keeps_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `git -C "/x/my log" commit` of a pid sysctl cannot read: a `ps` split would read `log` (read-only); it must
    # be unknown, so the lock is kept.
    base, _ = _scratch_repo(monkeypatch, 0o600)
    monkeypatch.setattr(lr, "_ps_git_pids", lambda: {4321})
    monkeypatch.setattr(lr, "_ps_git_pids_gone", lambda _p: [])
    monkeypatch.setattr(lr, "_kern_procargs", lambda _pid: None)
    monkeypatch.setattr(lr, "_ps_others", lambda: [])
    monkeypatch.setattr(
        lr, "_lsof", lambda args: "p4321\nn/elsewhere\n" if "-c" in args else ""
    )
    assert _run_main(monkeypatch, base, lr.ProcessView(linux=False)) == (0, True)
    base, _ = _scratch_repo(monkeypatch, 0o600)
    monkeypatch.setattr(
        lr, "_kern_procargs", lambda _pid: ["git", "-C", "/x/my log", "commit"]
    )
    assert _run_main(monkeypatch, base, lr.ProcessView(linux=False)) == (0, True)
    base, _ = _scratch_repo(monkeypatch, 0o600)
    monkeypatch.setattr(lr, "_kern_procargs", lambda _pid: ["git", "log"])
    assert _run_main(monkeypatch, base, lr.ProcessView(linux=False)) == (0, False)


def test_proc_scan_records_unreadable_fd_dirs_as_opaque(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    for pid in ("1", "77"):
        (proc / pid).mkdir(parents=True)
        (proc / pid / "comm").write_text("daemon\n", encoding="utf-8")
        (proc / pid / "status").write_text(
            "Uid:\t4242\t4242\t4242\t4242\nGid:\t4242\t4242\t4242\t4242\nGroups:\t7\n",
            encoding="utf-8",
        )
        (proc / pid / "cmdline").write_bytes(b"daemon\0")
        (proc / pid / "fd").mkdir()
    (proc / "self").mkdir()
    (proc / "77" / "fd").chmod(0)
    try:
        if os.access(proc / "77" / "fd", os.R_OK):
            pytest.skip("this user ignores permissions")
        opaque = lr._proc_scan(str(proc))[3]
    finally:
        (proc / "77" / "fd").chmod(0o700)
    assert opaque == [(77, 4242, "daemon", ["daemon"])]


@pytest.mark.real_home
def test_real_home_tests_never_reap(monkeypatch: pytest.MonkeyPatch) -> None:
    # real_home skips the isolated HOME; the reaper must still be off, so reap_locks never spawns it.
    assert os.environ.get("DOTFILES_LOCK_REAPER") == "0"
    mod = _load_lockstep()

    def boom(*_a, **_k):
        raise AssertionError("reap_locks ran the reaper in a real_home test")

    monkeypatch.setattr(mod.subprocess, "run", boom)
    mod.reap_locks(REPO)
