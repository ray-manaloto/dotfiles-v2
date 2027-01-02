"""Hermetic unit tests for Trash, scratch, container /tmp and cache retention (#1348, #2002)."""

from __future__ import annotations

import contextlib
import fcntl
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "unix/home/.config/mise/lib/trash_retention.py"
HOST_PRUNE = ROOT / "unix/home/.config/mise/tasks/host/prune"
DAY = 86400
_REAL_TIME = time.time


def _stub_docker(bindir: Path, body: str) -> str:
    """Write a fake `docker` and return a PATH that finds it first."""
    bindir.mkdir(parents=True, exist_ok=True)
    stub = bindir / "docker"
    stub.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    stub.chmod(0o755)
    return f"{bindir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}"


# The stubs below that are about one engine start with this listing.
_OWN_ENGINE = """case "$*" in "context ls "*) echo 'default tcp://localhost:1'; exit 0 ;; esac
"""


@pytest.fixture(autouse=True, scope="module")
def _failing_docker_in_tool_dirs(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    """Stand in for a Mac: the shared fixture puts a folder with a `docker` first on PATH before every test."""
    import conftest

    bindir = tmp_path_factory.mktemp("tool-dir")
    _stub_docker(bindir, "echo real docker >&2; exit 1\n")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            conftest, "_REAL_TOOL_DIRS", [str(bindir), *conftest._REAL_TOOL_DIRS]
        )
        yield


@pytest.fixture(autouse=True)
def _engine_without_containers(
    _isolated_home: None,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """No test asks the real Docker engine of the machine that runs it.

    `_isolated_home` puts the real tool folders first on PATH before every test, so this must run after it.
    """
    bindir = tmp_path_factory.mktemp("docker")
    for name in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("DOTFILES_RESEARCH_DIR", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(bindir))
    monkeypatch.setenv("PATH", _stub_docker(bindir, _OWN_ENGINE))
    _engine_paths_below(monkeypatch, bindir)  # nor the engine socket of this machine
    yield
    assert str(bindir) in os.environ["PATH"].split(os.pathsep), (
        "the test dropped the fake docker from PATH: use _undo_but_keep_path()"
    )


_KEPT_ENV = ("PATH", "HOME", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR")


def _undo_but_keep_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """`monkeypatch.undo()` also restores the real home, state folder, PATH and engine sockets."""
    keep = {name: os.environ[name] for name in _KEPT_ENV if name in os.environ}
    monkeypatch.undo()
    for name, value in keep.items():
        monkeypatch.setenv(name, value)
    for name in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    _engine_paths_below(monkeypatch, Path(keep["XDG_RUNTIME_DIR"]))


@pytest.fixture
def mod() -> ModuleType:
    spec = importlib.util.spec_from_file_location("trash_retention_disk", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # An engine that does not answer fails at once here; the grace has its own test.
    vars(module)["ENGINE_GRACE_DAYS"] = 0
    return module


def _age(path: Path, days: float) -> None:
    ts = time.time() - days * DAY
    os.utime(path, (ts, ts), follow_symlinks=False)


def _age_tree(root: Path, days: float) -> None:
    ts = time.time() - days * DAY
    for dirpath, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        for name in filenames:
            os.utime(os.path.join(dirpath, name), (ts, ts), follow_symlinks=False)
        for name in dirnames:
            os.utime(os.path.join(dirpath, name), (ts, ts), follow_symlinks=False)
    os.utime(root, (ts, ts), follow_symlinks=False)


def _run_cli(
    home: Path,
    *args: str,
    env_extra: dict[str, str] | None = None,
    prefix: tuple[str, ...] = (),
    program: tuple[str, ...] = (str(SCRIPT),),
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "DOTFILES_TRASH_RETENTION_DAYS": "7",
        "DOTFILES_SCRATCH_ROOT": str(home / "dev/tmp"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "LEASE_STATE_DIR": str(home / ".local/state/dotfiles-v2/leases"),
        "DOTFILES_REPOS_ROOT": str(home / "dev/github"),
        "DOTFILES_V2_ROOT": str(home / "dev/nonexistent-v2"),
        "DOTFILES_WORKTREE_ROOT": str(home / "dev/worktrees"),
    }
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [*prefix, sys.executable, "-I", "-B", *program, *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_inproc(
    mod: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    home: Path,
    *args: str,
    now_offset_days: float = 15.0,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "DOTFILES_TRASH_RETENTION_DAYS": "7",
        "DOTFILES_SCRATCH_ROOT": str(home / "dev/tmp"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "LEASE_STATE_DIR": str(home / ".local/state/dotfiles-v2/leases"),
        "DOTFILES_REPOS_ROOT": str(home / "dev/github"),
        "DOTFILES_V2_ROOT": str(home / "dev/nonexistent-v2"),
        "DOTFILES_WORKTREE_ROOT": str(home / "dev/worktrees"),
    }
    if env_extra:
        env.update(env_extra)
    shifted_now = _REAL_TIME() + now_offset_days * DAY
    out = io.StringIO()
    err = io.StringIO()
    with monkeypatch.context() as mp:
        # Exercise the legacy single limit unless the test explicitly supplies two.
        mp.delenv("DOTFILES_SCRATCH_RETENTION_DAYS", raising=False)
        for k, v in env.items():
            mp.setenv(k, v)
        mp.setattr(mod.time, "time", lambda: shifted_now)
        mp.setattr(sys, "argv", [str(SCRIPT), *args])
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = mod.main()
            except (OSError, ValueError) as exc:
                mod.fail(str(exc))
                rc = 1
    return subprocess.CompletedProcess(
        [str(SCRIPT), *args], rc, stdout=out.getvalue(), stderr=err.getvalue()
    )


def _git_init(repo: Path, *, commit: bool = True) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    if commit:
        (repo / "f.txt").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "f.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True
        )


def _make_pushed_repo(tmp_path: Path, repo: Path) -> Path:
    bare = tmp_path / f"remote-{repo.name}.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    _git_init(repo)
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True
    )
    subprocess.run(
        ["git", "-C", str(repo), "push", "-q", "-u", "origin", "main"], check=True
    )
    return bare


def _trash_places(home: Path) -> tuple[Path, Path]:
    """Where this machine's Trash keeps the items and their records."""
    if sys.platform == "darwin":
        return home / ".Trash", home / ".local/state/dotfiles-v2/mac-trash-info"
    return home / ".local/share/Trash/files", home / ".local/share/Trash/info"


def _recorded_source(info: Path, entry: Path) -> str:
    """The path the Trash record of *entry* gives for putting it back."""
    if sys.platform == "darwin":
        record = json.loads((info / f"{entry.name}.json").read_text(encoding="utf-8"))
        st = entry.lstat()
        assert record["name"] == entry.name
        assert record["identity"] == f"{st.st_dev}:{st.st_ino}:{st.st_mtime_ns}"
        return os.path.realpath(record["source"])
    text = (info / f"{entry.name}.trashinfo").read_text(encoding="utf-8")
    found = re.search(r"^Path=(.*)$", text, re.MULTILINE)
    assert found is not None
    return os.path.realpath(unquote(found[1]))


class _OnAnotherDevice:
    """A stat result as a mounted volume would give it: the same entry on another device."""

    def __init__(self, st: os.stat_result) -> None:
        self._st = st

    def __getattr__(self, name: str) -> object:
        return getattr(self._st, name)

    @property
    def st_dev(self) -> int:
        return self._st.st_dev + 1


def test_scratch_and_trash_have_separate_clocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    old = home / "dev/tmp/old"
    old.mkdir(parents=True)
    limits = {
        "DOTFILES_TRASH_RETENTION_DAYS": "30",
        "DOTFILES_SCRATCH_RETENTION_DAYS": "7",
    }

    def run(mode: str, day: int) -> subprocess.CompletedProcess[str]:
        return _run_inproc(
            mod, monkeypatch, home, mode, now_offset_days=day, env_extra=limits
        )

    moved = run("--apply", 10)
    assert moved.returncode == 0 and "TRASHED scratch/old" in moved.stdout, moved
    (entry,) = _trash_places(home)[0].iterdir()
    assert run("--check", 20).returncode == 0
    assert run("--apply", 20).returncode == 0 and entry.exists()
    assert "WOULD REMOVE" not in run("--dry-run", 39).stdout
    assert "older than 30 days" in run("--dry-run", 41).stdout
    assert run("--check", 41).returncode == 0
    overdue = run("--check", 43)
    assert overdue.returncode == 1 and "older than 32 days" in overdue.stderr
    assert entry.exists()
    assert run("--apply", 43).returncode == 0 and not entry.exists()

    limits["DOTFILES_SCRATCH_RETENTION_DAYS"] = "0"
    invalid = run("--dry-run", 43)
    assert (
        invalid.returncode == 1 and "DOTFILES_SCRATCH_RETENTION_DAYS" in invalid.stderr
    )


def test_single_setting_lifecycle_scratch_to_trash_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    old = scratch / "old-dir"
    old.mkdir(parents=True)
    (old / "a.txt").write_text("x", encoding="utf-8")
    _age_tree(old, 10)
    fresh = scratch / "fresh-dir"
    fresh.mkdir()
    fresh_file = fresh / "b.txt"
    fresh_file.write_text("y", encoding="utf-8")
    fresh_ts = _REAL_TIME() + 14 * DAY
    os.utime(fresh_file, (fresh_ts, fresh_ts))
    os.utime(fresh, (fresh_ts, fresh_ts))

    # Apply moves old-dir to Trash with a fresh 7-day window; second apply keeps it in Trash.
    res = _run_inproc(mod, monkeypatch, home, "--apply", "--scratch-root", str(scratch))
    assert res.returncode == 0, res.stdout + res.stderr
    trash, info = _trash_places(home)
    shown = "Trash/" if sys.platform == "darwin" else "Trash/files/"
    assert f"TRASHED scratch/old-dir -> {shown}old-dir." in res.stdout
    assert not old.exists()
    assert fresh.exists()
    trash_files = list(trash.iterdir())
    assert len(trash_files) == 1
    assert (
        _run_inproc(
            mod, monkeypatch, home, "--apply", "--scratch-root", str(scratch)
        ).returncode
        == 0
    )
    assert trash_files[0].exists()

    # Nothing else was touched, and the record puts the item back with its content.
    assert [entry.name for entry in scratch.iterdir()] == ["fresh-dir"]
    assert fresh_file.read_text(encoding="utf-8") == "y"
    assert _recorded_source(info, trash_files[0]) == os.path.realpath(old)
    trash_files[0].rename(old)
    assert (old / "a.txt").read_text(encoding="utf-8") == "x"

    # Invalid retention days & pre-2023 clock fail closed.
    bad = _run_cli(
        home,
        "--dry-run",
        "--scratch-root",
        str(scratch),
        env_extra={"DOTFILES_TRASH_RETENTION_DAYS": "0"},
    )
    assert bad.returncode == 1 and "DOTFILES_TRASH_RETENTION_DAYS" in bad.stderr
    monkeypatch.setattr(mod.time, "time", lambda: 1_600_000_000.0)
    with pytest.raises(ValueError, match="November 2023"):
        mod._check_clock()


def test_deepest_newest_mtime_protects_active_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    nested = scratch / "active/a/b/c"
    nested.mkdir(parents=True)
    deep = nested / "deep.txt"
    deep.write_text("new", encoding="utf-8")
    old_parent = scratch / "active"
    # Age top-level and intermediate dirs, leave deep.txt fresh.
    ts = _REAL_TIME() - 15 * DAY
    for p in (old_parent, scratch / "active/a", scratch / "active/a/b", nested):
        os.utime(p, (ts, ts))
    old_sibling = scratch / "stale"
    old_sibling.mkdir()
    (old_sibling / "f.txt").write_text("old", encoding="utf-8")
    _age_tree(old_sibling, 10)

    # Shift clock by +10d (so old_parent/old_sibling ctimes age past 7d) and make deep.txt
    # newer than shifted cutoff (+9d).
    fresh_ts = _REAL_TIME() + 9 * DAY
    os.utime(deep, (fresh_ts, fresh_ts))
    res = _run_inproc(
        mod,
        monkeypatch,
        home,
        "--apply",
        "--scratch-root",
        str(scratch),
        now_offset_days=10.0,
        env_extra={"LEASE_STATE_DIR": str(home / "no-leases")},
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert old_parent.exists()
    assert not old_sibling.exists()


def test_protected_names_markers_keys_and_planning_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    scratch.mkdir(parents=True)
    kept_dirs = [
        "wt-rescue.noindex",
        "work-lead",
        "foreign-hook-removal",
        "agy-review-queue",
        "agentsview-rebuild",
        "fix-herdr",
        "free-models",
        "plan-backup-1",
        ".planning",
        "_backups",
        "gate-slots",
        "codex-backup-123",
        "worktree-plan-archives-1",
        "notes.bak",
    ]
    for name in kept_dirs:
        d = scratch / name
        d.mkdir()
        (d / "x.txt").write_text("k", encoding="utf-8")
        _age_tree(d, 20)
    # Markers inside directories
    for marker in (".keep", ".retain", "age.txt", "id_ed25519", "repo.bundle", "k.age"):
        d = scratch / f"has-{marker.strip('.')}"
        d.mkdir()
        (d / marker).write_text("secret", encoding="utf-8")
        _age_tree(d, 20)
    # .planning must never be opened or traversed (0000 mode simulates unreadable contents).
    with_plan = scratch / "with-plan"
    plan_dir = with_plan / ".planning"
    plan_dir.mkdir(parents=True)
    secret_file = plan_dir / "task_plan.md"
    secret_file.write_text("private", encoding="utf-8")
    if os.geteuid() != 0:
        plan_dir.chmod(0)
    _age(with_plan, 20)
    try:
        res = _run_inproc(
            mod, monkeypatch, home, "--apply", "--scratch-root", str(scratch)
        )
    finally:
        if os.geteuid() != 0:
            plan_dir.chmod(0o700)
    assert res.returncode == 0, res.stdout + res.stderr
    for d in scratch.iterdir():
        assert d.exists(), f"should have kept {d.name}: {res.stdout}"
    assert "KEEP scratch/with-plan (contains .planning)" in res.stdout


def test_registered_worktree_and_ancestor_are_protected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    repos = home / "dev/github/owner"
    main_repo = repos / "proj"
    _make_pushed_repo(tmp_path, main_repo)
    scratch = home / "dev/tmp"
    wt_dir = scratch / "outer/wt-clean"
    wt_dir.parent.mkdir(parents=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(main_repo),
            "worktree",
            "add",
            "-q",
            "-b",
            "wt/clean",
            str(wt_dir),
        ],
        check=True,
    )
    _age_tree(wt_dir.parent, 20)
    res = _run_inproc(mod, monkeypatch, home, "--apply", "--scratch-root", str(scratch))
    assert res.returncode == 0, res.stdout + res.stderr
    assert wt_dir.exists()
    assert "KEEP scratch/outer (registered git worktree)" in res.stdout


def test_git_dirty_stashed_unpushed_nested_corrupt_vs_clean_pushed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    # 1. Clean pushed -> trashed
    clean = scratch / "clean-pushed"
    _make_pushed_repo(tmp_path, clean)
    # 2. Uncommitted change -> kept
    dirty = scratch / "dirty"
    _make_pushed_repo(tmp_path, dirty)
    (dirty / "f.txt").write_text("changed\n", encoding="utf-8")
    # 3. Stash present -> kept
    stashed = scratch / "stashed"
    _make_pushed_repo(tmp_path, stashed)
    (stashed / "f.txt").write_text("wip\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(stashed), "stash", "push", "-q"], check=True)
    # 4. Unpushed commit on branch -> kept
    unpushed = scratch / "unpushed"
    _make_pushed_repo(tmp_path, unpushed)
    (unpushed / "g.txt").write_text("new\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(unpushed), "add", "g.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(unpushed), "commit", "-q", "-m", "local"], check=True
    )
    # 5. Detached HEAD unpushed -> kept
    detached = scratch / "detached"
    _make_pushed_repo(tmp_path, detached)
    subprocess.run(
        ["git", "-C", str(detached), "checkout", "-q", "--detach"], check=True
    )
    (detached / "d.txt").write_text("det\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(detached), "add", "d.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(detached), "commit", "-q", "-m", "det"], check=True
    )
    # 6. No remote -> kept
    noremote = scratch / "noremote"
    _git_init(noremote)
    # 7. Nested dirty repo -> kept
    nested_parent = scratch / "nested-parent"
    _make_pushed_repo(tmp_path, nested_parent / "sub/repo")
    (nested_parent / "sub/repo/untracked.txt").write_text("u", encoding="utf-8")
    # 8. Corrupt .git file -> kept
    corrupt = scratch / "corrupt"
    corrupt.mkdir(parents=True)
    (corrupt / ".git").write_text("garbage\n", encoding="utf-8")
    # 9. .git file that points nowhere -> kept
    unlinked = scratch / "unlinked"
    _write(unlinked / ".git", "gitdir: /nonexistent/repo\n")

    for child in scratch.iterdir():
        _age_tree(child, 15)

    res = _run_inproc(mod, monkeypatch, home, "--apply", "--scratch-root", str(scratch))
    assert res.returncode == 0, res.stdout + res.stderr
    assert not clean.exists()
    others = (dirty, stashed, unpushed, detached, noremote, nested_parent)
    for kept in (*others, corrupt, unlinked):
        assert kept.exists(), f"expected {kept.name} kept:\n{res.stdout}"


def test_run_bounded_kills_entire_process_group_on_timeout(
    tmp_path: Path, mod: ModuleType
) -> None:
    pid_file = tmp_path / "grandchild.pid"
    cmd = [
        "sh",
        "-c",
        f'sh -c "sleep 30" & echo $! > {pid_file}; wait',
    ]
    with pytest.raises(TimeoutError):
        mod._run_bounded(cmd, timeout=0.4)
    # Give kernel a moment to reap after SIGKILL.
    time.sleep(0.1)
    gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(gc_pid, 0)


def test_active_flock_process_and_lease_protect_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    tmp_dir = tmp_path / "fake-tmp"
    locked = tmp_dir / "gate-locked"
    unlocked = tmp_dir / "gate-stale"
    proc_dir = tmp_dir / "in-use-proc"
    lease_target = tmp_dir / "in-use-lease"
    for d in (locked, unlocked, proc_dir, lease_target):
        d.mkdir(parents=True)
        _age_tree(d, 15)

    # Hold LOCK_SH on gate-locked (like tests/conftest.py).
    lock_fd = os.open(locked, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(lock_fd, fcntl.LOCK_SH)
    # Spawn a sleeper whose cwd is proc_dir and another whose cwd is the parent tmp_dir
    # (a process sitting in /tmp must NOT falsely protect unrelated stale entries inside /tmp).
    sleeper = subprocess.Popen(["sleep", "30"], cwd=str(proc_dir))
    parent_sleeper = subprocess.Popen(["sleep", "30"], cwd=str(tmp_dir))
    # Write a live lease referencing lease_target and a corrupt lease check separately.
    lease_dir = home / ".local/state/dotfiles-v2/leases"
    lease_dir.mkdir(parents=True)
    lease_proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    started = subprocess.check_output(
        ["ps", "-o", "lstart=", "-p", str(lease_proc.pid)], text=True
    ).strip()
    (lease_dir / "live.json").write_text(
        json.dumps(
            {
                "id": "live-1",
                "pgid": lease_proc.pid,
                "started": started,
                "cwd": str(lease_target),
            }
        ),
        encoding="utf-8",
    )
    try:
        res = _run_inproc(
            mod,
            monkeypatch,
            home,
            "--apply",
            "--tmp-dir",
            str(tmp_dir),
            "--lease-dir",
            str(lease_dir),
        )
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
        sleeper.terminate()
        sleeper.wait(timeout=5)
        parent_sleeper.terminate()
        parent_sleeper.wait(timeout=5)
        lease_proc.terminate()
        lease_proc.wait(timeout=5)

    assert res.returncode == 0, res.stdout + res.stderr
    assert locked.exists() and "held by active flock" in res.stdout
    assert proc_dir.exists() and "in use by PID" in res.stdout
    assert lease_target.exists() and "in use by active lease live-1" in res.stdout
    assert not unlocked.exists() and "TRASHED tmp/gate-stale" in res.stdout

    # Corrupt lease record fails closed (keeps entries AND exits non-zero).
    unlocked2 = tmp_dir / "gate-stale-2"
    unlocked2.mkdir()
    _age_tree(unlocked2, 15)
    (lease_dir / "broken.json").write_text("{not json", encoding="utf-8")
    res2 = _run_inproc(
        mod,
        monkeypatch,
        home,
        "--apply",
        "--tmp-dir",
        str(tmp_dir),
        "--lease-dir",
        str(lease_dir),
    )
    assert res2.returncode == 1, res2.stdout + res2.stderr
    assert unlocked2.exists() and "lease check failed" in res2.stdout


def test_edge_trees_spaces_readonly_unreadable_symlink_mount_longname(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mod: ModuleType,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    outside = tmp_path / "outside-target"
    outside.mkdir()
    (outside / "keep.txt").write_text("precious", encoding="utf-8")

    # Spaces + symlink escaping scratch root
    spaced = scratch / "my scratch dir"
    spaced.mkdir(parents=True)
    (spaced / "escape").symlink_to(outside)
    # Read-only Go/Nix-style tree
    ro = scratch / "readonly-mod"
    (ro / "sub").mkdir(parents=True)
    ro_file = ro / "sub/file.go"
    ro_file.write_text("pkg", encoding="utf-8")
    ro_file.chmod(0o444)
    (ro / "sub").chmod(0o555)
    # Very long name (>240 bytes)
    long_name = "x" * 245
    long_dir = scratch / long_name
    long_dir.mkdir()
    # Unreadable subdir (skipped on root)
    unreadable = scratch / "unreadable"
    (unreadable / "secret").mkdir(parents=True)
    if os.geteuid() != 0:
        (unreadable / "secret").chmod(0)

    for p in (spaced, ro, long_dir, unreadable):
        _age_tree(p, 15)
    # Restore mtime check on unreadable? _age_tree handles own dirs; keep aged.
    try:
        res = _run_inproc(
            mod, monkeypatch, home, "--apply", "--scratch-root", str(scratch)
        )
    finally:
        if os.geteuid() != 0 and (unreadable / "secret").exists():
            (unreadable / "secret").chmod(0o700)
        if (ro / "sub").exists():
            (ro / "sub").chmod(0o755)

    assert res.returncode == 0, res.stdout + res.stderr
    assert not spaced.exists()
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "precious"
    assert not ro.exists()
    assert not long_dir.exists()
    if os.geteuid() != 0:
        assert unreadable.exists() and "unreadable subtree" in res.stdout

    # Each moved tree is in the Trash under a record that names where it came from.
    trash_files, info = _trash_places(home)
    moved = {_recorded_source(info, entry): entry for entry in trash_files.iterdir()}
    assert set(moved) == {os.path.realpath(p) for p in (spaced, ro, long_dir)}
    assert (moved[os.path.realpath(ro)] / "sub/file.go").read_text("utf-8") == "pkg"
    put_back = moved[os.path.realpath(spaced)]
    put_back.rename(spaced)
    assert (spaced / "escape").is_symlink() and (spaced / "escape").resolve() == (
        outside.resolve()
    )
    spaced.rename(put_back)

    # Now age the read-only entry in Trash and confirm the Trash removes it cleanly.
    for entry in list(trash_files.iterdir()):
        if entry.name.startswith("readonly-mod."):
            ts = time.time() - 10 * DAY
            old_stamp = mod._stamp_now(int(ts * 1_000_000_000))
            new_name = f"readonly-mod.{old_stamp}"
            if sys.platform == "darwin":
                old_info = info / f"{entry.name}.json"
                new_info = info / f"{new_name}.json"
                record = json.loads(old_info.read_text(encoding="utf-8"))
                record |= {"name": new_name, "deleted_epoch": int(ts)}
            else:
                old_info = info / f"{entry.name}.trashinfo"
                new_info = info / f"{new_name}.trashinfo"
            entry.rename(trash_files / new_name)
            old_info.rename(new_info)
            new_info.write_text(
                json.dumps(record)
                if sys.platform == "darwin"
                else "[Trash Info]\nPath=/x\nDeletionDate=2025-01-01T00:00:00\n",
                encoding="utf-8",
            )
    monkeypatch.setattr(
        mod,
        "_mac_date_added_batch",
        lambda ps: ({p: int(ts) if "readonly-mod." in p else None for p in ps}, None),
    )
    # Only names and records were made older above, the folders are new.
    monkeypatch.setattr(mod, "_folder_dates", lambda fd: (ts, ts))
    res2 = _run_inproc(
        mod, monkeypatch, home, "--apply", "--trash-only", now_offset_days=0
    )
    assert res2.returncode == 0, res2.stdout + res2.stderr
    assert not any(e.name.startswith("readonly-mod.") for e in trash_files.iterdir())
    assert all(moved[os.path.realpath(p)].exists() for p in (spaced, long_dir))
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "precious"

    # A mount inside an entry keeps it: Linux reads the mount table, macOS sees another device.
    mnt_dir = scratch / "has-mount"
    (mnt_dir / "volume").mkdir(parents=True)
    _age_tree(mnt_dir, 15)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DOTFILES_TRASH_RETENTION_DAYS", "7")
    monkeypatch.setattr(mod.time, "time", lambda: _REAL_TIME() + 15 * DAY)
    if sys.platform == "darwin":
        volume = (mnt_dir / "volume").stat().st_ino
        real_fstat = os.fstat

        def fstat(fd: int) -> object:
            st = real_fstat(fd)
            return _OnAnotherDevice(st) if st.st_ino == volume else st

        monkeypatch.setattr(mod.os, "fstat", fstat)
        reason = "crosses filesystem boundary"
    else:
        monkeypatch.setattr(mod, "mounted_at_or_under", lambda _n, _fd: True)
        reason = "mount point inside or at entry"
    from contextlib import ExitStack

    with ExitStack() as stack:
        sr = mod.ScratchRetention(
            stack,
            home=str(home),
            mode="dry-run",
            scratch_root=str(scratch),
            cache_dir=None,
            tmp_dir=None,
            lease_dir=str(home / "no-leases"),
            repos_root=str(home / "no-repos"),
        )
        assert sr.run() == 0
    captured = capsys.readouterr()
    assert f"KEEP scratch/has-mount ({reason})" in captured.out
    assert (mnt_dir / "volume").is_dir()


def test_macos_trash_stamp_mdls_post_verify_and_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mod: ModuleType,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from contextlib import ExitStack

    home = tmp_path / "mac-home"
    trash = home / ".Trash"
    trash.mkdir(parents=True)
    scratch = home / "dev/tmp"
    scratch.mkdir(parents=True)
    info_dir = home / ".local/state/dotfiles-v2/mac-trash-info"

    (trash / ".DS_Store").write_text("ds", encoding="utf-8")
    old_ts = int((time.time() - 35 * DAY) * 1_000_000_000)
    old_stamp_entry = trash / f"stamped.{mod._stamp_now(old_ts)}"
    old_stamp_entry.write_text("bye", encoding="utf-8")
    mdls_old = trash / "mdls-old"
    mdls_old.write_text("old", encoding="utf-8")
    undated = trash / "undated"
    undated.write_text("keep", encoding="utf-8")
    _age(undated, 40)  # st_mtime alone must never authorize deletion!

    def fake_mdls_batch(
        paths: list[str],
    ) -> tuple[dict[str, int | None], str | None]:
        out: dict[str, int | None] = {}
        for path in paths:
            out[path] = old_ts // 1_000_000_000 if path.endswith("mdls-old") else None
        return out, None

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local/state"))
    monkeypatch.setenv("DOTFILES_TRASH_RETENTION_DAYS", "30")
    monkeypatch.setattr(mod, "_mac_date_added_batch", fake_mdls_batch)

    # --check fails beyond the Trash limit plus two days.
    with ExitStack() as stack:
        tfd = mod.directory(stack, str(trash))
        assert tfd is not None
        assert (
            mod.MacTrash(stack, tfd, str(trash), "check", info_dir=str(info_dir)).run()
            == 1
        )

    # Verify STAMP-only entry (without kMDItemDateAdded or sidecar) is kept, not deleted.
    stamp_only = trash / f"creation-stamp.{mod._stamp_now(old_ts)}"
    stamp_only.write_text("keep-me", encoding="utf-8")

    # --apply removes only mdls-old; keeps .DS_Store, undated, and stamp-only.
    with ExitStack() as stack:
        tfd = mod.directory(stack, str(trash))
        assert tfd is not None
        assert (
            mod.MacTrash(stack, tfd, str(trash), "apply", info_dir=str(info_dir)).run()
            == 0
        )
    assert old_stamp_entry.exists()
    assert stamp_only.exists()
    assert not mdls_old.exists()
    assert (trash / ".DS_Store").exists()
    assert undated.exists()

    # Post-removal verification fails closed if an entry remains after unlink.
    stuck = trash / "mdls-old"
    stuck.write_text("x", encoding="utf-8")
    monkeypatch.setattr(mod.os, "unlink", lambda *_a, **_k: None)
    with ExitStack() as stack:
        tfd = mod.directory(stack, str(trash))
        assert tfd is not None
        assert (
            mod.MacTrash(stack, tfd, str(trash), "apply", info_dir=str(info_dir)).run()
            == 1
        )
    assert stuck.exists()
    _undo_but_keep_path(monkeypatch)
    _engine_paths_below(monkeypatch, tmp_path)  # the undo showed the real socket again
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local/state"))
    monkeypatch.setenv("DOTFILES_TRASH_RETENTION_DAYS", "30")
    monkeypatch.setenv("DOTFILES_SCRATCH_RETENTION_DAYS", "7")

    # Probe failure fails --check even when no entry is expired.
    monkeypatch.setattr(mod, "_mac_date_added_batch", lambda _ps: ({}, "no answer"))
    with ExitStack() as stack:
        tfd = mod.directory(stack, str(trash))
        assert tfd is not None
        assert (
            mod.MacTrash(stack, tfd, str(trash), "check", info_dir=str(info_dir)).run()
            == 1
        )

    # macOS dates every entry: one without a date fails --check, with or without our stamp.
    monkeypatch.setattr(
        mod, "_mac_date_added_batch", lambda ps: ({p: None for p in ps}, None)
    )
    capsys.readouterr()
    with ExitStack() as stack:
        tfd = mod.directory(stack, str(trash))
        assert tfd is not None
        assert (
            mod.MacTrash(stack, tfd, str(trash), "check", info_dir=str(info_dir)).run()
            == 1
        )
    err = capsys.readouterr().err
    for entry in (old_stamp_entry, stamp_only, undated):
        assert f"ERROR trash-retention: Trash/{entry.name}: no deletion date" in err
        entry.unlink()

    # An entry that is dated and past the limit fails --check.
    monkeypatch.setattr(mod, "_mac_date_added_batch", fake_mdls_batch)
    capsys.readouterr()
    with ExitStack() as stack:
        tfd = mod.directory(stack, str(trash))
        assert tfd is not None
        assert (
            mod.MacTrash(stack, tfd, str(trash), "check", info_dir=str(info_dir)).run()
            == 1
        )
    err = capsys.readouterr().err
    assert "ERROR trash-retention: Trash/mdls-old: older than 32 days" in err

    # Full ScratchRetention -> MacTrash sidecar lifecycle when the file system gives no date.
    side_home = tmp_path / "mac-sidecar-home"
    side_trash = side_home / ".Trash"
    side_scratch = side_home / "dev/tmp"
    side_info = side_home / ".local/state/dotfiles-v2/mac-trash-info"
    side_scratch.mkdir(parents=True)
    moved_src = side_scratch / "aged-mac-dir"
    moved_src.mkdir()
    (moved_src / "f.txt").write_text("hello", encoding="utf-8")
    _age_tree(moved_src, 10)
    monkeypatch.setenv("HOME", str(side_home))
    monkeypatch.setenv("XDG_STATE_HOME", str(side_home / ".local/state"))
    monkeypatch.setattr(
        mod, "_mac_date_added_batch", lambda ps: ({p: None for p in ps}, None)
    )
    monkeypatch.setattr(mod, "_collect_mac_proc_paths", lambda: ([], []))
    monkeypatch.setattr(
        mod,
        "_move_noreplace_any",
        lambda sfd, sn, dfd, dn: os.rename(sn, dn, src_dir_fd=sfd, dst_dir_fd=dfd),
    )
    t0 = _REAL_TIME() + 15 * DAY
    monkeypatch.setattr(mod.time, "time", lambda: t0)
    with ExitStack() as stack:
        sr = mod.ScratchRetention(
            stack,
            home=str(side_home),
            mode="apply",
            scratch_root=str(side_scratch),
            cache_dir=None,
            tmp_dir=None,
            lease_dir=str(side_home / "no-leases"),
            repos_root=str(side_home / "no-repos"),
        )
        assert sr.run() == 0
    assert not moved_src.exists()
    trashed_items = [p for p in side_trash.iterdir() if p.name != ".DS_Store"]
    assert len(trashed_items) == 1
    sidecar_files = list(side_info.glob("*.json"))
    assert len(sidecar_files) == 1

    # At ten days the sidecar passes --check and survives --apply without a file system date.
    monkeypatch.setattr(mod.time, "time", lambda: t0 + 10 * DAY)
    with ExitStack() as stack:
        tfd = mod.directory(stack, str(side_trash))
        assert tfd is not None
        assert (
            mod.MacTrash(
                stack, tfd, str(side_trash), "check", info_dir=str(side_info)
            ).run()
            == 0
        )
        assert (
            mod.MacTrash(
                stack, tfd, str(side_trash), "apply", info_dir=str(side_info)
            ).run()
            == 0
        )
    assert trashed_items[0].exists()

    # Mismatched identity sidecar is rejected by --check.
    orig_side = sidecar_files[0].read_text(encoding="utf-8")
    rec = json.loads(orig_side)
    rec["identity"] = "0:0"
    sidecar_files[0].write_text(json.dumps(rec), encoding="utf-8")
    with ExitStack() as stack:
        tfd = mod.directory(stack, str(side_trash))
        assert tfd is not None
        assert (
            mod.MacTrash(
                stack, tfd, str(side_trash), "check", info_dir=str(side_info)
            ).run()
            == 1
        )
    sidecar_files[0].write_text(orig_side, encoding="utf-8")

    # Aged sidecar removes the Trash entry and unlinks the sidecar JSON.
    monkeypatch.setattr(mod.time, "time", lambda: t0 + 31 * DAY)
    with ExitStack() as stack:
        tfd = mod.directory(stack, str(side_trash))
        assert tfd is not None
        assert (
            mod.MacTrash(
                stack, tfd, str(side_trash), "apply", info_dir=str(side_info)
            ).run()
            == 0
        )
    assert not trashed_items[0].exists()
    assert not sidecar_files[0].exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="getattrlist(2) is a macOS call")
def test_macos_dates_an_entry_by_its_move_into_the_trash(
    tmp_path: Path, mod: ModuleType
) -> None:
    trash = tmp_path / ".Trash"
    trash.mkdir()
    old = tmp_path / "old"
    old.write_text("x", encoding="utf-8")
    _age(old, 400)
    link = tmp_path / "link"
    link.symlink_to("missing")
    before = int(time.time())
    for entry in (old, link):
        entry.rename(trash / entry.name)
    paths = [str(trash / name) for name in ("old", "link")]
    dates, problem = mod._mac_date_added_batch(paths)
    assert problem is None and list(dates) == paths
    assert all(before - 1 <= date <= time.time() for date in dates.values())
    dates, problem = mod._mac_date_added_batch([*paths, str(trash / "gone")])
    assert dates == {} and "No such file" in problem


def test_cache_gate_remote_and_container_tmp_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    cache = home / ".cache"
    old_gr = cache / "gate-remote.AbCd1234"
    old_gr.mkdir(parents=True)
    _age_tree(old_gr, 10)
    other_cache = cache / "pip"
    other_cache.mkdir(parents=True)
    _age_tree(other_cache, 20)

    tmp_dir = tmp_path / "tmp"
    tmp_dir.mkdir()
    fifo = tmp_dir / "old-pipe"
    os.mkfifo(fifo)
    _age(fifo, 20)

    res = _run_inproc(
        mod,
        monkeypatch,
        home,
        "--apply",
        "--cache-dir",
        str(cache),
        "--tmp-dir",
        str(tmp_dir),
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert not old_gr.exists()
    assert other_cache.exists()
    assert fifo.exists()


def test_dry_run_never_mutates_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    old = scratch / "would-go"
    old.mkdir(parents=True)
    _age_tree(old, 15)
    # A --dry-run at real time keeps a freshly moved old-mtime dir untouched.
    cli_res = _run_inproc(
        mod,
        monkeypatch,
        home,
        "--dry-run",
        "--scratch-root",
        str(scratch),
        now_offset_days=0,
    )
    assert cli_res.returncode == 0, cli_res.stdout + cli_res.stderr
    assert "WOULD TRASH" not in cli_res.stdout
    assert old.exists()
    res = _run_inproc(
        mod, monkeypatch, home, "--dry-run", "--scratch-root", str(scratch)
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "WOULD TRASH scratch/would-go" in res.stdout
    assert old.exists()
    assert not (home / ".local/share/Trash").exists()


def _host_prune_preview(
    tmp_path: Path, *, shim: bool = False, **settings: str | None
) -> tuple[subprocess.CompletedProcess[str], str]:
    home = tmp_path / "home"
    (home / ".config/mise").mkdir(parents=True)
    (home / ".config/mise/config.toml").write_text("", encoding="utf-8")
    (home / ".local/share/mise").mkdir(parents=True)
    (home / ".local/state/mise").mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "docker.calls"
    calls.touch()

    def stub(name: str, body: str) -> None:
        p = bindir / name
        p.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        p.chmod(0o755)

    stub(
        "mise",
        'case " $* " in *" ls --installed "*|*" doctor "*) echo "{}";; esac\nexit 0\n',
    )
    # Exercise the task's actual guest dispatch even when the test runs inside a container.
    stub("uname", "echo Darwin\n")
    stub("sysctl", "echo 0\n")
    stub("timeout", 'shift 2\nexec "$@"\n')
    if shim:
        # A mise shim can mask a missing host limit by loading a local default.
        stub(
            "python3",
            '[ "$MISE_NO_ENV" = 1 ] || export DOTFILES_TRASH_RETENTION_DAYS=7\n'
            f'exec "{sys.executable}" "$@"\n',
        )
    stub(
        "docker",
        f"""printf '%s\\n' "$*" >> '{calls}'
case " $* " in
  *" ps --filter status=running "*)
    printf 'dotfiles-v2|\\nproj-demo|demo\\nproj-demo-candidate-1|demo\\nproj-demo-failed-1|demo\\n'
    ;;
  *".State.Paused"*) echo false ;;
  *" inspect "*) echo true ;;
  *) exit 0 ;;
esac
""",
    )
    sys_py_dir = str(Path(shutil.which("python3") or sys.executable).parent)
    proc = subprocess.run(
        ["bash", str(HOST_PRUNE)],
        env={
            "PATH": f"{bindir}:{sys_py_dir}:/usr/bin:/bin",
            "HOME": str(home),
            "MISE_DATA_DIR": str(home / ".local/share/mise"),
            "MISE_STATE_DIR": str(home / ".local/state/mise"),
            **{key: value for key, value in settings.items() if value is not None},
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return proc, calls.read_text(encoding="utf-8")


def test_host_prune_and_container_dispatch_filters_running_guests(
    tmp_path: Path,
) -> None:
    proc, logged = _host_prune_preview(
        tmp_path,
        DOTFILES_TRASH_RETENTION_DAYS="30",
        DOTFILES_SCRATCH_RETENTION_DAYS="7",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # A guest's python3 shim would overwrite docker exec -e with its old seven-day setting.
    for guest in ("dotfiles-v2", "proj-demo"):
        assert (
            f"exec -e MISE_AUTO_INSTALL=0 {guest} mise -C / exec -- /usr/bin/env MISE_NO_ENV=1 "
            "DOTFILES_TRASH_RETENTION_DAYS=30 DOTFILES_SCRATCH_RETENTION_DAYS=7 "
            "python3 -I -B "
        ) in logged
    assert "proj-demo-candidate-1" not in logged
    assert "proj-demo-failed-1" not in logged


@pytest.mark.parametrize("has_local_scratch", [False, True])
@pytest.mark.parametrize(
    ("trash", "scratch"),
    [
        (None, "7"),
        ("", "7"),
        ("0", "7"),
        ("abc", "7"),
        ("01", "7"),
        ("36501", "7"),
        ("30", ""),
        ("30", "0"),
        ("30", "abc"),
        ("30", "36501"),
    ],
)
def test_host_prune_skips_guests_without_valid_limits(
    tmp_path: Path, trash: str | None, scratch: str, has_local_scratch: bool
) -> None:
    # An empty host can finish its own scan without ever reading the limits.
    if has_local_scratch:
        (tmp_path / "home/dev/tmp").mkdir(parents=True)
    proc, logged = _host_prune_preview(
        tmp_path,
        DOTFILES_TRASH_RETENTION_DAYS=trash,
        DOTFILES_SCRATCH_RETENTION_DAYS=scratch,
    )
    assert "trash_retention.py" not in logged
    assert proc.returncode != 0
    (error,) = [
        line for line in proc.stderr.splitlines() if "guest cleanup skipped" in line
    ]
    assert "must be an integer from 1 to 36500" in error
    assert "reshim --force" in proc.stdout


def test_host_prune_rejects_a_trash_limit_supplied_only_by_a_shim(
    tmp_path: Path,
) -> None:
    proc, logged = _host_prune_preview(tmp_path, shim=True)
    assert "trash_retention.py" not in logged
    assert proc.returncode != 0 and "DOTFILES_TRASH_RETENTION_DAYS" in proc.stderr


def test_host_prune_dispatches_despite_unrelated_host_failure(tmp_path: Path) -> None:
    proc, logged = _host_prune_preview(
        tmp_path,
        DOTFILES_TRASH_RETENTION_DAYS="36500",
        DOTFILES_SCRATCH_RETENTION_DAYS="1",
        DOTFILES_SCRATCH_ROOT="relative",
    )
    assert proc.returncode != 0 and "must be absolute" in proc.stderr
    assert logged.count("trash_retention.py --dry-run") == 2
    assert "reshim --force" in proc.stdout


def test_host_prune_forwards_only_trash_when_scratch_unset(tmp_path: Path) -> None:
    proc, logged = _host_prune_preview(tmp_path, DOTFILES_TRASH_RETENTION_DAYS="30")
    assert proc.returncode == 0, proc.stderr
    assert logged.count("DOTFILES_TRASH_RETENTION_DAYS=30 python3") == 2
    assert "DOTFILES_SCRATCH_RETENTION_DAYS" not in logged


def test_prepush_review_regressions_lease_bare_tags_fsmonitor_socket_tmp_mac_toctou(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mod: ModuleType,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import socket
    from contextlib import ExitStack

    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    scratch.mkdir(parents=True)
    tmp_dir = tmp_path / "fake-tmp"
    tmp_dir.mkdir()

    # 1. Real lease.py format: "command" + "worktrees": ["<st_dev>:<st_ino>"], no "cwd".
    wt_leased = scratch / "leased-by-inode"
    wt_leased.mkdir()
    _age_tree(wt_leased, 15)
    wt_st = wt_leased.stat()
    lease_dir = home / ".local/state/dotfiles-v2/leases"
    lease_dir.mkdir(parents=True)
    lease_proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    started = subprocess.check_output(
        ["ps", "-o", "lstart=", "-p", str(lease_proc.pid)], text=True
    ).strip()
    wt_cmd_target = scratch / "leased-by-command"
    wt_cmd_target.mkdir()
    _age_tree(wt_cmd_target, 15)
    (lease_dir / "real.json").write_text(
        json.dumps(
            {
                "id": "real-1",
                "pgid": lease_proc.pid,
                "started": started,
                "command": ["tail", str(wt_cmd_target)],
                "worktrees": [f"{wt_st.st_dev}:{wt_st.st_ino}"],
                "log": str(lease_dir / "real.log"),
            }
        ),
        encoding="utf-8",
    )

    # 2. Bare repo with unpushed commit.
    bare = scratch / "bare-repo.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    src = tmp_path / "src-for-bare"
    _git_init(src)
    subprocess.run(["git", "-C", str(src), "push", "-q", str(bare), "main"], check=True)
    _age_tree(bare, 15)

    # 3. Repo whose only unpushed commit is reachable from a tag (not a branch/HEAD).
    tagged = scratch / "tag-only"
    _make_pushed_repo(tmp_path, tagged)
    (tagged / "t.txt").write_text("tag\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tagged), "add", "t.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(tagged), "commit", "-q", "-m", "tagged"], check=True
    )
    subprocess.run(["git", "-C", str(tagged), "tag", "rescue"], check=True)
    subprocess.run(
        ["git", "-C", str(tagged), "reset", "-q", "--hard", "origin/main"], check=True
    )
    _age_tree(tagged, 15)

    # 4. Repo with core.fsmonitor must be kept WITHOUT running the command.
    marker = tmp_path / "fsmonitor-ran"
    unsafe = scratch / "unsafe-git"
    _make_pushed_repo(tmp_path, unsafe)
    subprocess.run(
        ["git", "-C", str(unsafe), "config", "core.fsmonitor", f"touch {marker}"],
        check=True,
    )
    _age_tree(unsafe, 15)

    # 5. Directory containing a Unix domain socket in /tmp + protected name/file in /tmp.
    sock_dir = tmp_dir / "tmux-1000"
    sock_dir.mkdir()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    # A socket address holds about 100 bytes, less than a deep temp path: bind by name alone.
    with monkeypatch.context() as inside:
        inside.chdir(sock_dir)
        sock.bind("default")
    _age_tree(sock_dir, 15)
    tmp_bak = tmp_dir / "foreign-hook-removal"
    tmp_bak.mkdir()
    _age_tree(tmp_bak, 15)
    tmp_key = tmp_dir / "secret.key"
    tmp_key.write_text("k", encoding="utf-8")
    _age(tmp_key, 15)
    tmp_id = tmp_dir / "id_ed25519"
    tmp_id.write_text("k", encoding="utf-8")
    _age(tmp_id, 15)

    try:
        res = _run_inproc(
            mod,
            monkeypatch,
            home,
            "--apply",
            "--scratch-root",
            str(scratch),
            "--tmp-dir",
            str(tmp_dir),
            "--lease-dir",
            str(lease_dir),
        )
    finally:
        sock.close()
        lease_proc.terminate()
        lease_proc.wait(timeout=5)

    assert res.returncode == 0, res.stdout + res.stderr
    assert wt_leased.exists() and "in use by active lease real-1" in res.stdout
    assert wt_cmd_target.exists() and "in use by active lease real-1" in res.stdout
    assert bare.exists() and "unpushed git" in res.stdout
    assert tagged.exists() and "unpushed git" in res.stdout
    assert unsafe.exists() and "non-allowlisted key (core.fsmonitor)" in res.stdout
    assert not marker.exists(), "core.fsmonitor must never execute!"
    assert sock_dir.exists() and "contains Unix socket" in res.stdout
    assert tmp_bak.exists() and "protected name/backup" in res.stdout
    assert tmp_key.exists() and "KEEP tmp/secret.key (protected" in res.stdout
    assert (
        tmp_id.exists() and "KEEP tmp/id_ed25519 (protected/backup file)" in res.stdout
    )

    # 6. macOS lsof failure + ps -ww check.
    calls: list[list[str]] = []

    def fake_bounded(argv, **_kw):
        calls.append(list(argv))
        if argv[0] == "lsof":
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="denied")
        return subprocess.CompletedProcess(
            argv, 0, stdout="123 /bin/sleep\n", stderr=""
        )

    monkeypatch.setattr(mod, "_run_bounded", fake_bounded)
    _refs, errs = mod._collect_mac_proc_paths()
    assert any("lsof exited 1" in e for e in errs)
    assert any(c[0] == "ps" and "-ww" in c for c in calls)

    # 7. TOCTOU re-check right before _move_to_trash keeps newly modified dir.
    toctou = scratch / "toctou-dir"
    toctou.mkdir()
    (toctou / "old.txt").write_text("o", encoding="utf-8")
    _age_tree(toctou, 15)
    _undo_but_keep_path(monkeypatch)
    monkeypatch.setenv("DOTFILES_TRASH_RETENTION_DAYS", "7")
    monkeypatch.setenv("HOME", str(home))
    shifted_now = _REAL_TIME() + 15 * DAY
    monkeypatch.setattr(mod.time, "time", lambda: shifted_now)
    with ExitStack() as stack:
        sr = mod.ScratchRetention(
            stack,
            home=str(home),
            mode="apply",
            scratch_root=str(scratch),
            cache_dir=None,
            tmp_dir=None,
            lease_dir=str(home / "no-leases"),
            repos_root=str(home / "no-repos"),
        )
        orig_refresh = sr._refresh_runtime_context

        def mutate_then_refresh() -> None:
            new_file = toctou / "new.txt"
            new_file.write_text("active", encoding="utf-8")
            os.utime(new_file, (shifted_now, shifted_now))
            orig_refresh()

        monkeypatch.setattr(sr, "_refresh_runtime_context", mutate_then_refresh)
        sr._load_context()
        sr._scan_root("scratch", str(scratch))
    assert toctou.exists()
    capsys.readouterr()


def test_round2_p1_hardening_allowlist_ignored_git_mtime_lsof_utf8_and_bare_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    scratch.mkdir(parents=True)

    # 1. Non-allowlisted Git config section ([alias]) and config.worktree are refused without running git.
    alias_repo = scratch / "alias-repo"
    _make_pushed_repo(tmp_path, alias_repo)
    subprocess.run(
        ["git", "-C", str(alias_repo), "config", "alias.x", "!echo bad"], check=True
    )
    _age_tree(alias_repo, 15)

    cw_repo = scratch / "cw-repo"
    _make_pushed_repo(tmp_path, cw_repo)
    (cw_repo / ".git/config.worktree").write_text("[core]\n", encoding="utf-8")
    _age_tree(cw_repo, 15)

    # 2. Git-ignored local file blocks removal; rebuildable node_modules/ alone does not.
    ignored_repo = scratch / "ignored-local"
    _make_pushed_repo(tmp_path, ignored_repo)
    (ignored_repo / ".gitignore").write_text("local.dat\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(ignored_repo), "add", ".gitignore"], check=True)
    subprocess.run(
        ["git", "-C", str(ignored_repo), "commit", "-q", "-m", "ignore"], check=True
    )
    subprocess.run(["git", "-C", str(ignored_repo), "push", "-q"], check=True)
    (ignored_repo / "local.dat").write_text("keep", encoding="utf-8")
    _age_tree(ignored_repo, 15)

    rebuild_repo = scratch / "rebuild-only"
    _make_pushed_repo(tmp_path, rebuild_repo)
    (rebuild_repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(rebuild_repo), "add", ".gitignore"], check=True)
    subprocess.run(
        ["git", "-C", str(rebuild_repo), "commit", "-q", "-m", "ignore nm"], check=True
    )
    subprocess.run(["git", "-C", str(rebuild_repo), "push", "-q"], check=True)
    (rebuild_repo / "node_modules/pkg").mkdir(parents=True)
    (rebuild_repo / "node_modules/pkg/i.js").write_text("x", encoding="utf-8")
    _age_tree(rebuild_repo, 15)

    # 3. Fresh .git/index mtime protects otherwise old clone.
    git_active = scratch / "git-active"
    _make_pushed_repo(tmp_path, git_active)
    _age_tree(git_active, 15)
    fresh_idx = _REAL_TIME() + 10 * DAY
    os.utime(git_active / ".git/index", (fresh_idx, fresh_idx))

    # 4. Linked worktree of a bare repo (gitdir contains /worktrees/, not /.git/worktrees/).
    bare_wt = scratch / "bare-wt"
    bare_wt.mkdir()
    (bare_wt / ".git").write_text(
        "gitdir: /some/bare.git/worktrees/wt1\n", encoding="utf-8"
    )
    _age_tree(bare_wt, 15)

    res = _run_inproc(mod, monkeypatch, home, "--apply", "--scratch-root", str(scratch))
    assert res.returncode == 0, res.stdout + res.stderr
    assert alias_repo.exists() and "non-allowlisted section (alias)" in res.stdout
    assert cw_repo.exists() and "git repo has config.worktree" in res.stdout
    assert ignored_repo.exists() and "git-ignored local file present" in res.stdout
    assert not rebuild_repo.exists()
    assert git_active.exists()
    assert bare_wt.exists() and "linked git worktree" in res.stdout

    # 5. _decode_lsof_path handles UTF-8 \xNN escapes and fails on invalid bytes.
    assert mod._decode_lsof_path("/tmp/caf\\xc3\\xa9") == "/tmp/café"
    with pytest.raises(UnicodeDecodeError):
        mod._decode_lsof_path("/tmp/bad\\xff")


def test_old_mtime_fresh_ctime_kept_until_aged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    moved_in = scratch / "moved-old-mtime"
    moved_in.mkdir(parents=True)
    (moved_in / "data.txt").write_text("just moved", encoding="utf-8")
    _age_tree(moved_in, 30)

    # Fresh ctime protects entry today even with 30-day-old mtime.
    kept_res = _run_inproc(
        mod,
        monkeypatch,
        home,
        "--apply",
        "--scratch-root",
        str(scratch),
        now_offset_days=0.0,
    )
    assert kept_res.returncode == 0, kept_res.stdout + kept_res.stderr
    assert moved_in.exists()

    # Once ctime ages past retention window, entry is trashed.
    gone_res = _run_inproc(
        mod,
        monkeypatch,
        home,
        "--apply",
        "--scratch-root",
        str(scratch),
        now_offset_days=10.0,
    )
    assert gone_res.returncode == 0, gone_res.stdout + gone_res.stderr
    assert not moved_in.exists()
    assert "TRASHED scratch/moved-old-mtime" in gone_res.stdout


def test_clean_pushed_repo_with_linked_worktrees_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    repo = scratch / "has-linked-wt"
    _make_pushed_repo(tmp_path, repo)
    (repo / ".git/worktrees/wt1").mkdir(parents=True)
    _age_tree(repo, 15)

    res = _run_inproc(mod, monkeypatch, home, "--apply", "--scratch-root", str(scratch))
    assert res.returncode == 0, res.stdout + res.stderr
    assert repo.exists()
    assert "git repo has linked worktrees" in res.stdout


def test_stage1_hardening_proc_bare_refs_config_redact_shell_cmd_lease_symlink_mac_enotsup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    import errno
    import types

    # 1. _collect_linux_proc_paths fails closed even when /proc/net/unix has sockets.
    fake_entry = types.SimpleNamespace(name="999999", path="/proc/999999")
    monkeypatch.setattr(
        mod.os,
        "scandir",
        lambda p: [fake_entry] if p == "/proc" else contextlib.nullcontext([]),
    )
    monkeypatch.setattr(
        mod.os, "lstat", lambda _p: types.SimpleNamespace(st_uid=mod.os.getuid())
    )
    monkeypatch.setattr(
        mod.os,
        "readlink",
        lambda _p: (_ for _ in ()).throw(PermissionError("denied")),
    )
    orig_open = open

    def fake_open(path, *a, **kw):
        if path == "/proc/net/unix":
            return io.StringIO(
                "Num RefCount Protocol Flags Type St Inode Path\n"
                "0: 00000002 00000000 00010000 0001 01 1 /run/docker.sock\n"
            )
        raise PermissionError("denied")

    monkeypatch.setattr("builtins.open", fake_open)
    _refs, errs = mod._collect_linux_proc_paths()
    monkeypatch.setattr("builtins.open", orig_open)
    assert any("no readable process paths" in e for e in errs)
    _undo_but_keep_path(monkeypatch)

    # 2. _git_config_unsafe_reason does not echo raw secret lines.
    cfg = tmp_path / "git-config"
    secret = "tok_" + "do_not_echo_12345"
    cfg.write_text(f"[core]\n{secret}\n", encoding="utf-8")
    reason = mod._git_config_unsafe_reason(str(cfg))
    assert reason is not None and "line 2" in reason and secret not in reason

    # 3. _cmdline_references_path matches embedded shell-string and Docker bind-mount paths.
    assert mod._cmdline_references_path(
        'bash -c "cd /home/dev/dev/tmp/work && ls"', "/home/dev/dev/tmp/work"
    )
    assert mod._cmdline_references_path(
        "-v /home/dev/dev/tmp/work:/data", "/home/dev/dev/tmp/work"
    )
    assert mod._cmdline_references_path(
        "type=bind,src=/home/dev/dev/tmp/work,dst=/data", "/home/dev/dev/tmp/work"
    )
    assert not mod._cmdline_references_path(
        'bash -c "cd /home/dev/dev/tmp/work2 && ls"', "/home/dev/dev/tmp/work"
    )

    # 3b. _git_metadata_recent checks lease_inodes on refs dir itself.
    leased_repo = tmp_path / "leased-refs-repo"
    (leased_repo / ".git/refs").mkdir(parents=True)
    rst = (leased_repo / ".git/refs").stat()
    _m_newest, m_err = mod._git_metadata_recent(
        str(leased_repo / ".git"),
        rst.st_dev,
        os.getuid(),
        {f"{rst.st_dev}:{rst.st_ino}": "refs-lease-1"},
        is_bare=False,
    )
    assert m_err == "in use by active lease refs-lease-1"

    # 4. _collect_lease_paths handles unbalanced quotes and rejects pgid: true.
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    scratch.mkdir(parents=True)
    lease_dir = home / ".local/state/dotfiles-v2/leases"
    lease_dir.mkdir(parents=True)
    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    started = subprocess.check_output(
        ["ps", "-o", "lstart=", "-p", str(proc.pid)], text=True
    ).strip()
    (lease_dir / "unbalanced.json").write_text(
        json.dumps(
            {
                "id": "ub-1",
                "pgid": proc.pid,
                "started": started,
                "command": "sh -c 'echo /tmp/active-unbalanced",
            }
        ),
        encoding="utf-8",
    )
    (lease_dir / "boolpgid.json").write_text(
        json.dumps({"id": "bp-1", "pgid": True, "command": ["sleep", "30"]}),
        encoding="utf-8",
    )
    try:
        lrefs, _inodes, lerrs = mod._collect_lease_paths(str(lease_dir))
    finally:
        proc.terminate()
        proc.wait(timeout=5)
    assert any(lid == "ub-1" and "/tmp/active-unbalanced" in tok for lid, tok in lrefs)
    assert any("boolpgid.json" in e for e in lerrs)

    # 5. Bare repo with fresh refs/heads/main inside aged top-level is kept,
    #    and top-level symlink named id_ed25519 is kept.
    bare = scratch / "bare-active.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    _age_tree(bare, 15)
    heads = bare / "refs/heads"
    heads.mkdir(parents=True, exist_ok=True)
    ref_main = heads / "main"
    ref_main.write_text("0" * 40 + "\n", encoding="utf-8")
    fresh_ts = _REAL_TIME() + 10 * DAY
    os.utime(ref_main, (fresh_ts, fresh_ts))
    os.utime(heads, (fresh_ts, fresh_ts))
    # Ensure bare/refs and bare itself stay old!
    old_ts = _REAL_TIME() - 15 * DAY
    os.utime(bare / "refs", (old_ts, old_ts))
    os.utime(bare, (old_ts, old_ts))

    sym_key = scratch / "id_ed25519"
    sym_key.symlink_to("/nonexistent/key")
    _age(sym_key, 15)

    res = _run_inproc(
        mod,
        monkeypatch,
        home,
        "--apply",
        "--scratch-root",
        str(scratch),
        now_offset_days=10.0,
        env_extra={"LEASE_STATE_DIR": str(home / "no-leases")},
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert bare.exists()
    assert sym_key.is_symlink() and "protected/backup file" in res.stdout

    # 6. macOS _move_noreplace_any fails closed with ENOTSUP when renameatx_np is missing.
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(mod.ctypes, "CDLL", lambda *_a, **_k: types.SimpleNamespace())
    with pytest.raises(OSError) as exc_info:
        mod._move_noreplace_any(0, "a", 0, "b")
    assert exc_info.value.errno == errno.ENOTSUP

    # 7. Reflog-only unpushed commit is kept by _git_repo_reason.
    reflog_repo = tmp_path / "reflog-only"
    _make_pushed_repo(tmp_path, reflog_repo)
    (reflog_repo / "r.txt").write_text("lost?\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(reflog_repo), "add", "r.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(reflog_repo), "commit", "-q", "-m", "reset me"], check=True
    )
    subprocess.run(
        ["git", "-C", str(reflog_repo), "reset", "-q", "--hard", "origin/main"],
        check=True,
    )
    assert (
        mod._git_repo_reason(str(reflog_repo), str(reflog_repo / ".git"), True)
        == "unpushed git commit"
    )

    # 8. Oversized macOS Trash entry name (>250 bytes) skips .json sidecar without ENAMETOOLONG.
    fake_trash = tmp_path / "mt"
    fake_info = tmp_path / "mi"
    fake_trash.mkdir()
    fake_info.mkdir()
    monkeypatch.setenv("DOTFILES_TRASH_RETENTION_DAYS", "7")
    with contextlib.ExitStack() as stack:
        tfd = mod.directory(stack, str(fake_trash))
        assert tfd is not None
        mt = mod.MacTrash(stack, tfd, str(fake_trash), "check", info_dir=str(fake_info))
        assert mt._sidecar_epoch("a" * 253, fake_trash.stat()) is None


def test_dangling_worktree_gitfile_warns_and_unreadable_gitdir_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    wt_root = home / "dev/worktrees"
    scratch.mkdir(parents=True)
    # 1. Dangling .git FILE under worktree root -> warn, skip probe, protect folder, trash old scratch.
    dangling = wt_root / "tmp/feat-42"
    dangling.mkdir(parents=True)
    (dangling / ".git").write_text(
        "gitdir: /nonexistent/tmp/demo/.git/worktrees/feat-42\n", encoding="utf-8"
    )
    _age_tree(dangling, 15)
    old_candidate = scratch / "old-candidate"
    old_candidate.mkdir()
    (old_candidate / "f.txt").write_text("stale", encoding="utf-8")
    _age_tree(old_candidate, 15)

    res = _run_inproc(
        mod,
        monkeypatch,
        home,
        "--apply",
        "--scratch-root",
        str(scratch),
        env_extra={"DOTFILES_WORKTREE_ROOT": str(wt_root)},
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "WARN trash-retention: skipping dangling worktree gitfile" in res.stderr
    assert str(dangling) in res.stderr
    assert not old_candidate.exists()
    assert "TRASHED scratch/old-candidate" in res.stdout

    # Scanning the dangling folder's parent keeps the dangling folder itself protected.
    res_self = _run_inproc(
        mod,
        monkeypatch,
        home,
        "--apply",
        "--scratch-root",
        str(wt_root / "tmp"),
        env_extra={"DOTFILES_WORKTREE_ROOT": str(wt_root)},
    )
    assert res_self.returncode == 0, res_self.stdout + res_self.stderr
    assert dangling.exists()
    assert "KEEP scratch/feat-42 (registered git worktree)" in res_self.stdout

    # 2. Existing but unreadable gitdir stays fail-closed (nothing touched).
    if os.geteuid() != 0:
        locked_gd = tmp_path / "locked-gitdir"
        locked_gd.mkdir()
        locked_wt = wt_root / "demo-repo/locked-wt"
        locked_wt.mkdir(parents=True)
        (locked_wt / ".git").write_text(f"gitdir: {locked_gd}\n", encoding="utf-8")
        keep_on_err = scratch / "keep-on-err"
        keep_on_err.mkdir()
        (keep_on_err / "x.txt").write_text("keep", encoding="utf-8")
        _age_tree(keep_on_err, 15)
        locked_gd.chmod(0)
        try:
            res_err = _run_inproc(
                mod,
                monkeypatch,
                home,
                "--apply",
                "--scratch-root",
                str(scratch),
                env_extra={"DOTFILES_WORKTREE_ROOT": str(wt_root)},
            )
        finally:
            locked_gd.chmod(0o700)
        assert res_err.returncode == 1, res_err.stdout + res_err.stderr
        assert keep_on_err.exists()
        assert "worktree probe incomplete" in res_err.stdout


def _dry_run(
    mod: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    home: Path,
    *args: str,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Preview with an empty process list, so the result depends only on the rule under test."""
    monkeypatch.setattr(mod, "_collect_mac_proc_paths", lambda: ([], []))
    monkeypatch.setattr(mod, "_collect_linux_proc_paths", lambda: ([], []))
    return _run_inproc(mod, monkeypatch, home, "--dry-run", *args, env_extra=env_extra)


def test_git_changes_hidden_from_status_keep_the_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    _make_pushed_repo(tmp_path, scratch / "clean")
    flags = {
        "assumed": ["--assume-unchanged"],
        "skipped": ["--skip-worktree"],
        "both": ["--assume-unchanged", "--skip-worktree"],
    }
    for name, options in flags.items():
        repo = scratch / name
        _make_pushed_repo(tmp_path, repo)
        for option in options:
            subprocess.run(
                ["git", "-C", str(repo), "update-index", option, "f.txt"], check=True
            )
        (repo / "f.txt").write_text("only here\n", encoding="utf-8")
        status = ["git", "-C", str(repo), "status", "--porcelain"]
        assert subprocess.check_output(status, text=True) == ""

    res = _dry_run(mod, monkeypatch, home)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "WOULD TRASH scratch/clean " in res.stdout
    for name in flags:
        assert f"KEEP scratch/{name} (files hidden from git status" in res.stdout

    # A list that fails or times out keeps the repository too.
    real_run = mod._run_bounded

    def broken_ls_files(argv, **kw):
        if "ls-files" not in argv:
            return real_run(argv, **kw)
        if fault == "timeout":
            raise TimeoutError("command timed out")
        return subprocess.CompletedProcess(argv, 128, stdout="", stderr="bad index")

    monkeypatch.setattr(mod, "_run_bounded", broken_ls_files)
    for fault in ("timeout", "exit"):
        res = _dry_run(mod, monkeypatch, home)
        assert "KEEP scratch/clean (git ls-files " in res.stdout, fault


def test_bind_mounts_of_containers_keep_scratch_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    for name in ("source", "holder/sub", "desktop", "linked", "a b", "source-2"):
        (scratch / name).mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(scratch)
    real_scratch = os.path.realpath(scratch)
    calls = tmp_path / "docker.calls"
    answer = tmp_path / "docker.answer"
    path = _stub_docker(
        tmp_path / "bin",
        _OWN_ENGINE
        + f"""printf '%s\\n' "host=${{DOCKER_HOST-unset}} $*" >> '{calls}'
case " $* " in
  *" ps "*) echo {"ab" * 32} ;;
  *" inspect "*) cat '{answer}' ;;
esac
""",
    )
    env = {"PATH": path}

    def mounts(*sources: str) -> None:
        answer.write_text(
            "\n".join(json.dumps(src) for src in sources) + "\n\n", encoding="utf-8"
        )

    mounts(
        str(scratch / "source"),
        str(scratch / "holder/sub"),
        f"/host_mnt{real_scratch}/desktop",
        str(alias / "linked"),
        str(scratch / "a b/file"),
    )
    res = _dry_run(mod, monkeypatch, home, env_extra=env)
    assert res.returncode == 0, res.stdout + res.stderr
    for name in ("source", "holder", "desktop", "linked", "a b"):
        assert f"KEEP scratch/{name} (bind mount of a Docker container)" in res.stdout
    assert "WOULD TRASH scratch/source-2 " in res.stdout

    # One read per run: all containers of the engine of this machine, only their mounts, and its volumes.
    ps_call, inspect_call, volume_call = calls.read_text("utf-8").splitlines()
    assert volume_call.startswith("host=unset --context ") and " volume ls " in (
        volume_call
    )
    assert ps_call.startswith("host=unset --context ") and " ps -aq " in ps_call
    assert "host=unset --context " in inspect_call and ".Mounts" in inspect_call
    assert "Env" not in inspect_call and "Labels" not in inspect_call

    # An entry inside a mounted folder is kept, also when that folder is the root.
    for outer in (str(scratch), "/", "/host_mnt"):
        mounts(outer)
        res = _dry_run(mod, monkeypatch, home, env_extra=env)
        assert res.returncode == 0 and "WOULD TRASH" not in res.stdout, outer

    # Without a docker command nothing changes, unless the machine has an engine.
    empty = tmp_path / "empty"
    empty.mkdir()
    _engine_paths_below(monkeypatch, empty)
    res = _dry_run(mod, monkeypatch, home, env_extra={"PATH": str(empty)})
    assert res.returncode == 0, res.stdout + res.stderr
    assert "WOULD TRASH scratch/source " in res.stdout
    (empty / "var/run/docker.sock").mkdir(parents=True)
    res = _dry_run(mod, monkeypatch, home, env_extra={"PATH": str(empty)})
    assert res.returncode == 1 and "WOULD TRASH" not in res.stdout
    assert "/var/run/docker.sock but no docker command" in res.stdout


def test_folders_of_a_second_engine_keep_scratch_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    for name in ("by-context", "by-host", "free"):
        (scratch / name).mkdir(parents=True)
    # A socket path may have about 100 bytes: tmp_path is too long on macOS.
    with tempfile.TemporaryDirectory(dir="/tmp") as short, contextlib.ExitStack() as st:
        Path(short, ".colima").mkdir()  # silent sockets of a program that is gone
        Path(short, ".colima/file").touch()
        for name in ("context", "host", ".colima/dead"):
            sock = st.enter_context(socket.socket(socket.AF_UNIX))
            sock.bind(f"{short}/{name}")
            if name != ".colima/dead":  # nothing listens there: its engine does not run
                sock.listen()
        path = _stub_docker(
            tmp_path / "bin",
            f"""case "$*" in
  "context ls --format "*) printf '%s\\n' "default tcp://localhost:1" "other unix://{short}/context" \\
    "gone unix://{short}/.colima/gone" "stopped unix://{short}/.colima/dead" "far ssh://far.test" \\
    "file unix://{short}/.colima/file" "below unix://{short}/.colima/file/sock" \\
    "long unix://{short}/.colima/{"x" * 120}" ;;
  *"/host ps "* | "--context other ps "*) [ ! -e '{short}/broken' ] || exit 1; echo {"ab" * 32} ;;
  "--context other volume ls "*) [ ! -e '{short}/no-volumes' ] ;;
  *"/host container inspect "*) echo '"{scratch}/by-host"' ;;
  "--context other container inspect "*) echo '"{scratch}/by-context"' ;;
esac
""",
        )
        env = {"PATH": path, "DOCKER_HOST": f"unix://{short}/host"}
        res = _dry_run(mod, monkeypatch, home, env_extra=env)
        assert res.returncode == 0, res.stdout + res.stderr
        for name in ("by-context", "by-host"):
            assert (
                f"KEEP scratch/{name} (bind mount of a Docker container)" in res.stdout
            ), name
        assert "WOULD TRASH scratch/free " in res.stdout

        # A second engine that runs but does not answer keeps everything, and the message names it.
        Path(short, "no-volumes").touch()
        res = _dry_run(mod, monkeypatch, home, env_extra=env)
        assert res.returncode == 1 and "WOULD TRASH" not in res.stdout
        assert "context 'other': docker volume ls failed" in res.stderr
        Path(short, "broken").touch()
        res = _dry_run(mod, monkeypatch, home, env_extra=env)
        assert res.returncode == 1 and "WOULD TRASH" not in res.stdout
        assert "docker ps failed for context 'other'" in res.stderr


def test_engines_on_a_loopback_port_or_in_a_second_config_keep_scratch_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    for name in ("by-port", "by-host", "by-config", "free"):
        (scratch / name).mkdir(parents=True)
    config = tmp_path / "config"
    with tempfile.TemporaryDirectory(dir="/tmp") as short, contextlib.ExitStack() as st:
        ports = []
        for _ in range(2):
            sock = st.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            ports.append(sock.getsockname()[1])
        by_port, by_host = ports
        unix = st.enter_context(socket.socket(socket.AF_UNIX))
        unix.bind(f"{short}/e")
        unix.listen()
        path = _stub_docker(
            tmp_path / "bin",
            f"""case "$*" in
  "context ls --format "*) printf '%s\\n' "default tcp://localhost:1" "lo tcp://127.0.0.1:{by_port}" \\
    "far tcp://192.0.2.1:2375" "off ssh://far.test" ;;
  "--config {config} context ls --format "*) printf '%s\\n' "default tcp://localhost:1" "more unix://{short}/e" ;;
  "--context lo ps "* | "--host tcp://127.0.0.1:{by_host} ps "* | \\
  "--config {config} --context more ps "*) echo {"ab" * 32} ;;
  "--context lo container inspect "*) echo '"{scratch}/by-port"' ;;
  "--host tcp://127.0.0.1:{by_host} container inspect "*) echo '"{scratch}/by-host"' ;;
  "--config {config} --context more container inspect "*) echo '"{scratch}/by-config"' ;;
esac
""",
        )
        env = {
            "PATH": path,
            "DOCKER_HOST": f"127.0.0.1:{by_host}",  # Docker reads this as tcp
            "DOCKER_CONFIG": str(config),
        }
        res = _dry_run(mod, monkeypatch, home, env_extra=env)
    assert res.returncode == 0, res.stdout + res.stderr
    for name in ("by-port", "by-host", "by-config"):
        assert (
            f"KEEP scratch/{name} (bind mount of a Docker container)" in res.stdout
        ), name
    assert "WOULD TRASH scratch/free " in res.stdout


def test_macos_knows_a_folder_under_another_spelling(
    monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    target = "/Users/a/Dev/Tmp/Caf\u00e9"
    spelled = unicodedata.normalize("NFD", target.lower())
    command = f"tool --in={spelled}/x"
    for platform, same in (("darwin", True), ("linux", False)):
        monkeypatch.setattr(sys, "platform", platform)
        assert mod._path_matches_boundary(f"{spelled}/x", target) is same
        assert mod._path_matches_boundary(target, spelled) is same
        assert mod._cmdline_references_path(command, target) is same
        assert not mod._path_matches_boundary(f"{spelled}2", target)


def test_a_move_stays_when_only_shared_files_or_the_trash_itself_are_in_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    trash, _ = _trash_places(home)
    files = (
        "deps/repo/.venv/lib/mod.py",
        "node_modules/run/README.md",
        "bare/objects/pack/a.pack",
        "clone/.git/objects/pack/a.pack",
    )
    for file in files:
        (scratch / file).parent.mkdir(parents=True)
        (scratch / file).write_text("x", encoding="utf-8")
    (scratch / "bare/refs").mkdir()
    (scratch / "bare/HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    for folder in ("refs", "hooks", "info", "objects/info"):
        (scratch / "clone/.git" / folder).mkdir()
    (scratch / "clone/.git/HEAD").write_text("ref: refs/heads/main\n", "utf-8")
    monkeypatch.setattr(mod.ScratchRetention, "_git_reason", lambda *_: None)
    _age_tree(scratch, 30)
    built = max(p.lstat().st_ctime for p in scratch.rglob("*"))
    time.sleep(0.1)
    for n, file in enumerate(files):  # a later install or clone links them again
        os.link(scratch / file, tmp_path / f"again{n}")
    for file in ("hooks/pre-commit", "info/exclude", "objects/info/commit-graph"):
        (scratch / "clone/.git" / file).touch()  # the walk before the move skips these
    limit = (built + (scratch / files[0]).stat().st_ctime) / 2
    monkeypatch.setattr(sys.modules[__name__], "_REAL_TIME", lambda: limit + 7 * DAY)
    # A container that sees the whole Trash uses none of the entries.
    monkeypatch.setattr(mod, "_collect_docker_binds", lambda: ({str(trash)}, None))
    monkeypatch.setattr(mod, "_collect_mac_proc_paths", lambda: ([], []))
    monkeypatch.setattr(mod, "_collect_linux_proc_paths", lambda: ([], []))
    monkeypatch.setattr(
        mod, "_mac_date_added_batch", lambda ps: ({p: None for p in ps}, None)
    )
    res = _run_inproc(mod, monkeypatch, home, "--apply", now_offset_days=0)
    assert "put back" not in res.stdout, res.stdout + res.stderr
    assert list(scratch.iterdir()) == [], res.stdout + res.stderr
    assert res.stdout.count("TRASHED scratch/") == 4


def test_a_moved_link_is_not_judged_by_what_it_points_to_from_the_trash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    (home / "dev/tmp").mkdir(parents=True)
    (home / "dev/tmp/link").symlink_to("../Documents")
    trash, _ = _trash_places(home)
    seen_from_there = trash.parent / "Documents"
    seen_from_there.mkdir(parents=True)
    used = [("4242", f"{seen_from_there}/open.txt")]
    monkeypatch.setattr(mod, "_collect_mac_proc_paths", lambda: (used, []))
    monkeypatch.setattr(mod, "_collect_linux_proc_paths", lambda: (used, []))
    monkeypatch.setattr(
        mod, "_mac_date_added_batch", lambda ps: ({p: None for p in ps}, None)
    )
    res = _run_inproc(mod, monkeypatch, home, "--apply")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "put back" not in res.stdout
    assert [p.is_symlink() for p in trash.iterdir()] == [True]


@pytest.mark.parametrize(
    ("changed_days_ago", "backdated", "kept"),
    [
        (0, False, True),
        (6, False, True),
        (12, False, False),
        (-400, False, False),
        (12, True, True),
    ],
)
def test_an_old_trash_folder_stays_while_something_newer_lies_in_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mod: ModuleType,
    changed_days_ago: int,
    backdated: bool,
    kept: bool,
) -> None:
    home = tmp_path / "home"
    trash, info = _trash_places(home)
    (trash / "build/deep").mkdir(parents=True)
    info.mkdir(parents=True)
    _age_tree(trash / "build", 30)
    (tmp_path / "again").mkdir()
    (tmp_path / "again/new").write_text("x", encoding="utf-8")
    _age_tree(tmp_path / "again", 30)  # what is moved in can be old itself
    (tmp_path / "again").rename(trash / "build/deep/again")
    _age(trash / "build/deep", changed_days_ago)
    if (
        not backdated
    ):  # a test cannot set the change date, which `rsync -a` leaves at now
        dates = mod._folder_dates
        monkeypatch.setattr(mod, "_folder_dates", lambda fd: dates(fd)[:1])
    trashed = int(_REAL_TIME()) - 20 * DAY
    day = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(trashed))
    record = f"[Trash Info]\nPath=/x/build\nDeletionDate={day}\n"
    (info / "build.trashinfo").write_text(record, encoding="utf-8")
    monkeypatch.setattr(
        mod, "_mac_date_added_batch", lambda ps: ({p: trashed for p in ps}, None)
    )

    def run(mode: str) -> subprocess.CompletedProcess[str]:
        args = (mode, "--trash-only") if mode != "--check" else (mode,)
        return _run_inproc(mod, monkeypatch, home, *args, now_offset_days=0)

    assert run("--check").returncode == int(not kept)
    assert ("WOULD REMOVE" in run("--dry-run").stdout) is not kept
    res = run("--apply")
    assert res.returncode == 0, res.stdout + res.stderr
    assert (trash / "build/deep/again/new").exists() is kept


def test_a_wrong_scratch_root_does_not_stop_the_trash_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    (home / "dev/scratch/old").mkdir(parents=True)
    trash, info = _trash_places(home)
    trash.mkdir(parents=True)
    info.mkdir(parents=True)
    (trash / "gone").touch()
    trashed = int(_REAL_TIME()) - 20 * DAY
    day = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(trashed))
    record = f"[Trash Info]\nPath=/x/gone\nDeletionDate={day}\n"
    (info / "gone.trashinfo").write_text(record, encoding="utf-8")
    monkeypatch.setattr(
        mod, "_mac_date_added_batch", lambda ps: ({p: trashed for p in ps}, None)
    )
    root = {"DOTFILES_SCRATCH_ROOT": str(home / "dev/scratch")}
    res = _run_inproc(mod, monkeypatch, home, "--apply", env_extra=root)
    assert res.returncode == 1 and "must be a folder named tmp" in res.stderr
    assert (home / "dev/scratch/old").is_dir()
    assert not (trash / "gone").exists(), res.stdout + res.stderr


def test_macos_accepts_the_scratch_root_under_another_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    root = home / "dev/Tmp"
    root.mkdir(parents=True)
    monkeypatch.setattr(sys, "platform", "darwin")
    assert mod._resolve_scratch_root(str(home), str(root)) == str(root)
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(ValueError, match="folder named tmp"):
        mod._resolve_scratch_root(str(home), str(root))


@pytest.mark.parametrize(
    "use",
    [
        "process",
        "mount",
        "write",
        "lease inode",
        "deleted file",
        "mount of a new folder",
    ],
)
def test_a_use_that_starts_during_the_move_puts_the_entry_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType, use: str
) -> None:
    home = tmp_path / "home"
    old = home / "dev/tmp/old"
    (old / "inner").mkdir(parents=True)
    (old / "inner/f").write_text("x", encoding="utf-8")
    (old / "inner/temp").touch()
    trash, info = _trash_places(home)
    procs: list[tuple[str, str]] = []
    binds: set[str] = set()
    real_move = mod._move_noreplace_any
    moves: list[str] = []

    def use_then_move(sfd: int, sname: str, dfd: int, dname: str) -> None:
        entry = os.path.basename(dname)  # on macOS the move names it from HOME
        moves.append(entry)
        if len(moves) == 1:
            later = _REAL_TIME() + 15 * DAY
            if use == "process":
                procs.append(("4242", f"{trash}/{entry}/inner"))
            elif use == "mount":
                binds.add(str(old))
            elif use == "write":
                os.utime(old / "inner/f", (later, later))
            elif use == "lease inode":
                st = (old / "inner").stat()
                where = {"worktrees": [f"{st.st_dev}:{st.st_ino}"]}
                lease = {"id": "late", "pgid": os.getpgrp(), **where}
                leases = home / ".local/state/dotfiles-v2/leases"
                leases.mkdir(parents=True)
                (leases / "late.json").write_text(json.dumps(lease), encoding="utf-8")
            elif use == "deleted file":
                (old / "inner/temp").unlink()
                os.utime(old / "inner", (later, later))
        real_move(sfd, sname, dfd, dname)

    def answer() -> tuple[set[str], None]:
        if moves and use == "mount of a new folder":  # Docker makes a missing source
            old.mkdir()
            binds.add(str(old))
        return set(binds), None

    monkeypatch.setattr(mod, "_move_noreplace_any", use_then_move)
    monkeypatch.setattr(mod, "_collect_docker_binds", answer)
    monkeypatch.setattr(mod, "_collect_mac_proc_paths", lambda: (list(procs), []))
    monkeypatch.setattr(mod, "_collect_linux_proc_paths", lambda: (list(procs), []))
    monkeypatch.setattr(
        mod, "_mac_date_added_batch", lambda ps: ({p: None for p in ps}, None)
    )
    res = _run_inproc(mod, monkeypatch, home, "--apply")
    said = res.stdout + res.stderr
    if (
        use == "mount of a new folder"
    ):  # somebody made the folder again: nothing is overwritten
        assert res.returncode == 1 and "but it stays in the Trash" in res.stderr, said
        assert list(old.iterdir()) == []
        assert (trash / moves[0] / "inner/f").read_text("utf-8") == "x"
        assert len(list(info.iterdir())) == 1
        return
    assert res.returncode == 0 and "KEEP scratch/old (put back: " in res.stdout, said
    assert (old / "inner/f").read_text(encoding="utf-8") == "x"
    assert list(trash.iterdir()) == [] and list(info.iterdir()) == []


@pytest.mark.parametrize(
    "body",
    [
        "echo TOKEN=private >&2; exit 1",
        'case " $* " in *" ps "*) echo TOKEN=private ;; esac',
        f'case " $* " in *" ps "*) echo {"ab" * 32} ;; *) echo TOKEN=private >&2; exit 1 ;; esac',
        f'case " $* " in *" ps "*) echo {"ab" * 32} ;; *) echo TOKEN=private ;; esac',
        f'case " $* " in *" ps "*) echo {"ab" * 32} ;; *) echo 17 ;; esac',
        f'case " $* " in *" ps "*) echo {"ab" * 32} ;; *) echo \'"relative"\' ;; esac',
        "timeout",
    ],
)
def test_docker_without_a_readable_answer_keeps_every_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType, body: str
) -> None:
    home = tmp_path / "home"
    (home / "dev/tmp/old").mkdir(parents=True)
    listed = "" if body.endswith("exit 1") and body.startswith("echo") else _OWN_ENGINE
    path = _stub_docker(tmp_path / "bin", listed + body + "\n")
    if body == "timeout":

        def no_answer(argv, **_kw):
            raise TimeoutError(f"command timed out: {argv[0]}")

        monkeypatch.setattr(mod, "_run_bounded", no_answer)
    res = _dry_run(mod, monkeypatch, home, env_extra={"PATH": path})
    assert res.returncode == 1, res.stdout + res.stderr
    assert "KEEP scratch/old (Docker check failed (" in res.stdout
    assert "WARN trash-retention: Docker probe failed: " in res.stderr
    assert "private" not in res.stdout + res.stderr


def test_fake_docker_wins_over_the_tool_dirs() -> None:
    ps = subprocess.run(["docker", "ps"], capture_output=True, text=True, check=False)
    assert (ps.returncode, ps.stdout, ps.stderr) == (0, "", "")
    # The failing one is really there, right behind it.
    others = os.environ["PATH"].split(os.pathsep)[1:]
    behind = shutil.which("docker", path=os.pathsep.join(others))
    assert behind and "real docker" in Path(behind).read_text(encoding="utf-8")


_MACHINE_PATHS = (
    "/var/run/docker.sock",
    "/var/lib/docker",
    "/var/snap/docker",
    "/etc/docker",
    "/usr/bin/dockerd",
    "/usr/sbin/dockerd",
    "/usr/local/bin/dockerd",
)


def _engine_paths_below(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Look for the engine's own socket and data folder below *root*, not on the machine that runs the test."""
    real_lstat = os.lstat

    def lstat(path, **kw):
        if str(path).startswith(_MACHINE_PATHS):
            path = f"{root}{path}"
        return real_lstat(path, **kw)

    monkeypatch.setattr(os, "lstat", lstat)


def test_folders_mounted_through_a_volume_keep_scratch_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    for name in (
        "by-option",
        "by-type",
        "by-rbind",
        "holder/sub",
        "desktop",
        "lower",
        "upper",
        "other",
        "last",
    ):
        (scratch / name).mkdir(parents=True)
    calls = tmp_path / "docker.calls"
    names = tmp_path / "docker.names"
    answer = tmp_path / "docker.answer"
    path = _stub_docker(
        tmp_path / "bin",
        _OWN_ENGINE
        + f"""case " $* " in
  *" volume ls "*) cat '{names}' ;;
  *" volume inspect "*)
    echo "$#" >> '{calls}'
    case " $* " in *" the-last "*) cat '{answer}' ;; *) echo '{{"Driver":"local","Options":null}}' ;; esac ;;
esac
""",
    )

    def volumes(
        *options: object, driver: str = "local"
    ) -> subprocess.CompletedProcess[str]:
        lines = (json.dumps({"Driver": driver, "Options": o}) + "\n" for o in options)
        answer.write_text("".join(lines), "utf-8")
        return _dry_run(mod, monkeypatch, home, env_extra={"PATH": path})

    names.write_text("the-last\n", encoding="utf-8")
    res = volumes(
        None,
        {},
        {"device": f"{scratch}/by-option", "o": "rw,bind", "type": ""},
        {"device": f"{scratch}/by-type", "type": "none"},
        {"device": f"{scratch}/by-rbind", "o": "rbind"},
        {"device": f"{scratch}/holder/sub", "o": "bind", "type": "none"},
        {"device": f"/host_mnt{os.path.realpath(scratch)}/desktop", "o": "bind"},
        {
            "device": "overlay",
            "o": f"lowerdir=/x:{scratch}/lower,upperdir={scratch}/upper",
            "type": "overlay",
        },
        # No path of this machine.
        {"device": ":/", "o": "addr=nas,rw", "type": "nfs"},
        {"device": f"nas:{scratch}", "o": "addr=nas", "type": "nfs4"},
        {"sshcmd": f"ray@nas:{scratch}/other"},
        {"device": "other", "o": "addr=nas,nobind", "type": "nfs"},
        {"device": "tmpfs", "o": "size=1m", "type": "tmpfs"},
        {"device": "relative", "o": "bind", "type": "none"},
        {"o": "bind"},
        {"device": "/dev/sda2", "o": "rw,subvol=/", "type": "btrfs"},
    )
    assert res.returncode == 0, res.stdout + res.stderr
    for name in (
        "by-option",
        "by-type",
        "by-rbind",
        "holder",
        "desktop",
        "lower",
        "upper",
    ):
        assert (
            f"KEEP scratch/{name} (bind mount of a Docker container)" in res.stdout
        ), name
    assert "WOULD TRASH scratch/other " in res.stdout

    # `/` of a plugin is the top folder of its server. The local driver would mean this machine.
    for driver, free in (("plugin", True), ("local", False)):
        res = volumes({"path": "/"}, driver=driver)
        assert ("WOULD TRASH scratch/other " in res.stdout) is free, driver

    # Very many volumes: small groups, each with its own time limit, and none left out.
    calls.unlink()
    many = [*(f"{n:064x}" for n in range(1234)), "the-last"]
    names.write_text("\n".join(many) + "\n", encoding="utf-8")
    res = volumes({"device": f"{scratch}/last", "o": "bind", "type": "none"})
    assert res.returncode == 0, res.stdout + res.stderr
    assert "KEEP scratch/last (bind mount of a Docker container)" in res.stdout
    sizes = [int(n) for n in calls.read_text(encoding="utf-8").split()]
    assert len(sizes) == 13 and max(sizes) < 120


@pytest.mark.parametrize(
    "body",
    [
        '*" volume ls "*) echo TOKEN=private >&2; exit 1 ;;',
        '*" volume ls "*) echo --private ;;',
        '*" volume ls "*) echo v ;; *" volume "*) echo TOKEN=private >&2; exit 1 ;;',
        '*" volume ls "*) echo v ;; *" volume "*) echo TOKEN=private ;;',
        '*" volume ls "*) echo v ;; *" volume "*) echo \'["private"]\' ;;',
        '*" volume ls "*) echo v ;; *" volume "*) echo \'{"private":1}\' ;;',
    ],
)
def test_volumes_without_a_readable_answer_keep_every_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType, body: str
) -> None:
    home = tmp_path / "home"
    (home / "dev/tmp/old").mkdir(parents=True)
    path = _stub_docker(tmp_path / "bin", _OWN_ENGINE + f'case " $* " in {body} esac\n')
    res = _dry_run(mod, monkeypatch, home, env_extra={"PATH": path})
    assert res.returncode == 1, res.stdout + res.stderr
    assert "KEEP scratch/old (Docker check failed (" in res.stdout
    assert "private" not in res.stdout + res.stderr


def test_container_that_ends_during_the_check_is_asked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    for name in ("mounted", "free"):
        (home / "dev/tmp" / name).mkdir(parents=True)
    ended = tmp_path / "ended"
    source = json.dumps(str(home / "dev/tmp/mounted"))
    path = _stub_docker(
        tmp_path / "bin",
        _OWN_ENGINE
        + f"""case " $* " in
  *" ps "*) echo {"ab" * 32}; [ -e '{ended}' ] || echo {"cd" * 32} ;;
  *" container inspect "*{"cd" * 32}*) touch '{ended}'; exit 1 ;;
  *" container inspect "*) echo '{source}' ;;
esac
""",
    )
    res = _dry_run(mod, monkeypatch, home, env_extra={"PATH": path})
    assert res.returncode == 0, res.stdout + res.stderr
    assert "KEEP scratch/mounted (bind mount of a Docker container)" in res.stdout
    assert "WOULD TRASH scratch/free " in res.stdout


@pytest.mark.parametrize("later", ["mount", "error"])
def test_docker_is_asked_again_right_before_the_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType, later: str
) -> None:
    home = tmp_path / "home"
    old = home / "dev/tmp/old"
    old.mkdir(parents=True)
    scanned = tmp_path / "scanned"
    scans: list[str] = []
    scan = mod.ScratchRetention._scan_dir_tree

    def scan_then_mount(self, fd, name, *args):
        got = scan(self, fd, name, *args)
        scans.append(name)
        if scans.count("old") == 2:
            scanned.touch()
        return got

    # The mount appears only after the last look into the folder.
    monkeypatch.setattr(mod.ScratchRetention, "_scan_dir_tree", scan_then_mount)
    again = f"echo {'ab' * 32}" if later == "mount" else "exit 1"
    path = _stub_docker(
        tmp_path / "bin",
        _OWN_ENGINE
        + f"""case " $* " in
  *" ps "*) if [ -e '{scanned}' ]; then {again}; fi ;;
  *" container inspect "*) echo '{json.dumps(str(old))}' ;;
esac
""",
    )
    monkeypatch.setattr(mod, "_collect_mac_proc_paths", lambda: ([], []))
    monkeypatch.setattr(mod, "_collect_linux_proc_paths", lambda: ([], []))
    monkeypatch.setattr(
        mod, "_mac_date_added_batch", lambda ps: ({p: None for p in ps}, None)
    )
    res = _run_inproc(mod, monkeypatch, home, "--apply", env_extra={"PATH": path})
    assert old.is_dir(), res.stdout + res.stderr
    assert res.returncode == (0 if later == "mount" else 1)
    reason = (
        "bind mount of a Docker container"
        if later == "mount"
        else "Docker check failed"
    )
    assert f"KEEP scratch/old ({reason}" in res.stdout


@pytest.mark.parametrize("later", ["process", "lease path", "lease inode"])
def test_processes_and_leases_are_read_after_docker_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType, later: str
) -> None:
    home = tmp_path / "home"
    old = home / "dev/tmp/old"
    inner = old / "inner"
    inner.mkdir(parents=True)
    leases = home / ".local/state/dotfiles-v2/leases"
    leases.mkdir(parents=True)
    # lease.py names its worktrees only by inode.
    st = inner.stat()
    used = (
        {"cwd": str(old)}
        if later == "lease path"
        else {"worktrees": [f"{st.st_dev}:{st.st_ino}"]}
    )
    record = tmp_path / "lease.json"
    record.write_text(json.dumps({"id": "late", "pgid": os.getpgrp(), **used}))
    scanned, started = tmp_path / "scanned", tmp_path / "started"
    scans: list[str] = []
    scan = mod.ScratchRetention._scan_dir_tree

    def scan_then_mark(self, fd, name, *args):
        got = scan(self, fd, name, *args)
        scans.append(name)
        if scans.count("old") == 2:
            scanned.touch()
        return got

    # The process or lease appears only while Docker answers after the last walk.
    monkeypatch.setattr(mod.ScratchRetention, "_scan_dir_tree", scan_then_mark)
    start = f"touch '{started}'" if later == "process" else f"cp '{record}' '{leases}/'"
    path = _stub_docker(
        tmp_path / "bin",
        _OWN_ENGINE
        + f"""case " $* " in
  *" ps "*) if [ -e '{scanned}' ]; then {start}; fi ;;
esac
""",
    )

    def processes() -> tuple[list[tuple[str, str]], list[str]]:
        return ([("4242", str(old))] if started.exists() else []), []

    monkeypatch.setattr(mod, "_collect_mac_proc_paths", processes)
    monkeypatch.setattr(mod, "_collect_linux_proc_paths", processes)
    monkeypatch.setattr(
        mod, "_mac_date_added_batch", lambda ps: ({p: None for p in ps}, None)
    )
    res = _run_inproc(mod, monkeypatch, home, "--apply", env_extra={"PATH": path})
    assert scanned.exists() and old.is_dir(), res.stdout + res.stderr
    assert res.returncode == 0, res.stdout + res.stderr
    reason = {
        "process": "in use by PID 4242",
        "lease path": "in use by active lease late",
        "lease inode": "a lease started during the check",
    }[later]
    assert f"KEEP scratch/old ({reason})" in res.stdout


@pytest.mark.parametrize("use", ["process", "lease path", "lease inode"])
@pytest.mark.parametrize("kind", ["folder", "file"])
def test_a_use_that_ends_before_docker_answers_keeps_the_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mod: ModuleType,
    kind: str,
    use: str,
) -> None:
    home = tmp_path / "home"
    old = home / "dev/tmp/old"
    leased = old / "inner" if kind == "folder" else old
    leased.parent.mkdir(parents=True)
    leased.mkdir() if kind == "folder" else leased.touch()
    st = leased.stat()
    where = (
        {"cwd": str(old)}
        if use == "lease path"
        else {"worktrees": [f"{st.st_dev}:{st.st_ino}"]}
    )
    record = home / ".local/state/dotfiles-v2/leases/brief.json"
    record.parent.mkdir(parents=True)
    procs: list[tuple[str, str]] = []
    events: list[str] = []
    git_reason = mod.ScratchRetention._git_reason

    # Git is the last of the first checks: the use starts after it and ends while Docker answers.
    def git_then_start(self, *args):
        got = git_reason(self, *args)
        if not events:
            events.append("start")
            if use == "process":
                procs.append(("4242", str(old)))
            else:
                record.write_text(
                    json.dumps({"id": "brief", "pgid": os.getpgrp(), **where})
                )
        return got

    def end_then_answer() -> tuple[set[str], None]:
        if events:
            events.append("end")
            procs.clear()
            record.unlink(missing_ok=True)
        return set(), None

    monkeypatch.setattr(mod.ScratchRetention, "_git_reason", git_then_start)
    monkeypatch.setattr(mod, "_collect_docker_binds", end_then_answer)
    monkeypatch.setattr(mod, "_collect_mac_proc_paths", lambda: (list(procs), []))
    monkeypatch.setattr(mod, "_collect_linux_proc_paths", lambda: (list(procs), []))
    monkeypatch.setattr(
        mod, "_mac_date_added_batch", lambda ps: ({p: None for p in ps}, None)
    )
    res = _run_inproc(mod, monkeypatch, home, "--apply")
    assert events and old.exists(), f"{events}\n{res.stdout}{res.stderr}"
    assert res.returncode == 0, res.stdout + res.stderr
    user = "PID 4242" if use == "process" else "active lease brief"
    assert f"KEEP scratch/old (in use by {user})" in res.stdout


def test_macos_command_line_finds_paths_with_spaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    names = (
        "in use",
        "last arg",
        "quoted one",
        "escaped one",
        "longer",
        "longer name",
        "tail of",
    )
    for name in names:
        (scratch / name).mkdir(parents=True)
    lines = [
        f"101 /usr/bin/tool --input={scratch}/in use/data.txt --fast",
        f"102 /usr/bin/tool {scratch}/last arg",
        f"103 sh -c cat '{scratch}/quoted one'",
        f"104 /usr/bin/tool {scratch}/longer name2/data.txt",
        f"105 /usr/bin/tool /backup{scratch}/tail of/data.txt",
        f"106 sh -c cat {scratch}/escaped\\ one/data.txt",
        f"107 sh -c cat {scratch}/longer\\ name2/data.txt",
    ]
    real_run = mod._run_bounded

    def fake_run(argv, **kw):
        if argv[0] == "lsof":
            out = "p99\0\nn/dev/null\0"
        elif argv[0] == "ps":
            out = "\n".join(lines) + "\n"
        else:
            return real_run(argv, **kw)
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(mod, "_run_bounded", fake_run)
    monkeypatch.setattr(sys, "platform", "darwin")
    res = _run_inproc(mod, monkeypatch, home, "--dry-run")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "KEEP scratch/in use (in use by PID 101)" in res.stdout
    assert "KEEP scratch/last arg (in use by PID 102)" in res.stdout
    assert "KEEP scratch/quoted one (in use by PID 103)" in res.stdout
    assert "KEEP scratch/escaped one (in use by PID 106)" in res.stdout
    # `longer name2` and `/backup/...` only contain these names.
    assert "WOULD TRASH scratch/longer name " in res.stdout
    assert "WOULD TRASH scratch/tail of " in res.stdout


def test_scratch_root_must_not_hold_home_repositories_or_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    roots = {
        "DOTFILES_REPOS_ROOT": str(tmp_path / "code/repos"),
        "DOTFILES_WORKTREE_ROOT": str(tmp_path / "trees/all"),
    }
    for folder in (home / "dev/tmp", *map(Path, roots.values())):
        folder.mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(home)
    (home / "Documents").mkdir()
    linked = tmp_path / "tmp"
    linked.symlink_to(home / "Documents")
    refused = (
        home,
        alias,
        tmp_path,
        tmp_path / "code",
        tmp_path / "code/repos",
        tmp_path / "trees",
        tmp_path / "trees/all",
        Path("/"),
        home / "Documents",
        linked,
    )
    for folder in refused:
        res = _dry_run(
            mod, monkeypatch, home, "--scratch-root", str(folder), env_extra=roots
        )
        assert res.returncode == 1 and "scratch root" in res.stderr, folder
        assert res.stdout == "", folder
    from_env = {**roots, "DOTFILES_SCRATCH_ROOT": str(tmp_path / "code")}
    res = _dry_run(mod, monkeypatch, home, env_extra=from_env)
    assert res.returncode == 1 and "scratch root" in res.stderr
    assert _dry_run(mod, monkeypatch, home, env_extra=roots).returncode == 0


# The one-component root must not exist: without the check, --apply would clean it.
@pytest.mark.parametrize("root", [".", "/no-such-scratch-root-1348"])
def test_scratch_root_option_must_be_absolute_with_two_components(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType, root: str
) -> None:
    home = tmp_path / "home"
    old = home / "dev/tmp/old"
    old.mkdir(parents=True)
    monkeypatch.chdir(old.parent)
    res = _run_inproc(mod, monkeypatch, home, "--apply", "--scratch-root", root)
    assert old.is_dir() and res.stdout == "", res.stdout + res.stderr
    assert res.returncode == 1, res.stdout + res.stderr
    assert f"--scratch-root={root!r} must be absolute" in res.stderr


def test_scratch_root_option_with_a_trailing_slash_is_normalized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    old = home / "dev/tmp/old"
    old.mkdir(parents=True)
    root = f"{old.parent}/"
    assert mod._resolve_scratch_root(str(home), root) == str(old.parent)
    res = _dry_run(mod, monkeypatch, home, "--scratch-root", root)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "WOULD TRASH scratch/old " in res.stdout


def test_gate_remote_own_bundle_and_dependency_pems_do_not_keep_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    cache = home / ".cache"
    files = {
        cache / "gate-remote.AAAAAAAA": (
            "head.bundle",
            "repo/.venv/lib/certifi/cacert.pem",
            "repo/node_modules/pkg/test.pem",
            "repo/.venv/lib/openai/lib/.keep",
        ),
        cache / "gate-remote.BBBBBBBB": ("repo/server.pem",),
        cache / "gate-remote.CCCCCCCC": ("repo/head.bundle",),
        cache / "gate-remote.DDDDDDDD": ("repo/.venv/own.key",),
        cache / "gate-remote.FFFFFFFF": ("repo/.keep",),
        home / "dev/tmp/gate-remote.EEEEEEEE": ("head.bundle",),
    }
    for folder, names in files.items():
        for name in names:
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text("x", encoding="utf-8")
    res = _dry_run(mod, monkeypatch, home)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "WOULD TRASH cache/gate-remote.AAAAAAAA " in res.stdout
    for kept in ("cache/gate-remote.BBBBBBBB", "cache/gate-remote.CCCCCCCC"):
        assert f"KEEP {kept} (contains protected/backup file" in res.stdout
    assert "KEEP cache/gate-remote.DDDDDDDD (contains protected" in res.stdout
    assert "KEEP cache/gate-remote.FFFFFFFF (contains protected" in res.stdout
    assert "KEEP scratch/gate-remote.EEEEEEEE (contains protected" in res.stdout

    # Also not for other folders next to the gate copies.
    (cache / "other").mkdir()
    (cache / "other/head.bundle").write_text("x", encoding="utf-8")
    cache.rename(home / "tmp")
    root = str(home / "tmp")
    env = {"XDG_CACHE_HOME": root}
    res = _dry_run(mod, monkeypatch, home, "--scratch-root", root, env_extra=env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "WOULD TRASH scratch/gate-remote.AAAAAAAA " in res.stdout
    assert "KEEP scratch/other (contains protected/backup file" in res.stdout


def _make_gate_copy(tmp_path: Path, gate: Path) -> str:
    """Build a copy with the git commands of libexec/gate/remote-legs-guest.sh; return the commit it checks."""

    def git(repo: Path, *args: str) -> str:
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True)

    work = tmp_path / "work"
    origin = _make_pushed_repo(tmp_path, work)
    (work / ".gitignore").write_text(
        "__pycache__/\n*.local.*\n.env\n/tasks/doctor/.deps/node_modules/\n",
        encoding="utf-8",
    )
    git(work, "add", ".gitignore")
    git(work, "commit", "-q", "-m", "only on the branch")
    head = git(work, "rev-parse", "HEAD").strip()
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "-q", "-b", "main", str(origin), str(seed))

    gate.mkdir(parents=True)
    git(work, "bundle", "create", "-q", f"{gate}/head.bundle", "HEAD", "^origin/main")
    repo = gate / "repo"
    git(gate, "clone", "-q", "--shared", "--no-checkout", str(seed), "repo")
    git(repo, "remote", "remove", "origin")
    git(repo, "remote", "add", "origin", str(origin))
    main = "refs/heads/main:refs/remotes/origin/main"
    git(repo, "fetch", "-q", "--no-tags", "origin", main)
    git(repo, "update-ref", "refs/gate/basis", "origin/main")
    git(repo, "fetch", "-q", "../head.bundle", "HEAD")
    git(repo, "checkout", "-q", "--detach", head)
    for name in (".pytest_cache", ".ruff_cache", ".rumdl_cache", ".ryl_cache", ".venv"):
        (repo / name).mkdir()
        (repo / name / ".gitignore").write_text("*\n", encoding="utf-8")
        (repo / name / "data").write_text("x", encoding="utf-8")
    for name in (
        "tasks/agy/__pycache__",
        "tasks/doctor/.deps/node_modules",
        "tests/__pycache__",
    ):
        (repo / name).mkdir(parents=True)
        (repo / name / "data").write_text("x", encoding="utf-8")
    (gate / "install-home").mkdir()
    (gate / "results").mkdir()
    result = f"head={head}\nprep_rc=0\nhk_rc=0\nclean=1\n"
    (gate / "results/result.txt").write_text(result, encoding="utf-8")
    return head


def test_finished_gate_copy_goes_and_one_with_own_work_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "T")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.com")
    home = tmp_path / "home"
    cache = home / ".cache"
    made = cache / "gate-remote.Finished"
    head = _make_gate_copy(tmp_path, made)

    def variant(folder: Path) -> Path:
        shutil.copytree(made, folder, symlinks=True)
        return folder

    kept: dict[str, str] = {}
    no_head = "no usable head= line"
    main = subprocess.check_output(
        ["git", "-C", str(made / "repo"), "rev-parse", "origin/main"], text=True
    ).strip()
    results = {
        "NoResult": None,
        "NoHead00": "prep_rc=0\n",
        "ShortSha": f"head={head[:12]}\n",
        "BranchNm": "head=HEAD\n",
        "OtherSha": f"head={main}\n",
        "TwoHeads": f"head={head}\nhead={main}\n",
    }
    for name, text in results.items():
        result = variant(cache / f"gate-remote.{name}") / "results/result.txt"
        result.unlink()
        if text is not None:
            result.write_text(text, encoding="utf-8")
        kept[name] = no_head

    commit = ("commit", "-q", "--allow-empty", "-m", "own work")
    work: dict[str, tuple[str, list[tuple[str, ...]]]] = {
        "OwnWork1": (no_head, [commit]),
        "SideWork": (
            "unpushed git commit",
            [("checkout", "-q", "-b", "side"), commit, ("checkout", "-q", head)],
        ),
        "OnlyRlog": ("unpushed git commit", [commit, ("reset", "-q", "--hard", head)]),
        "Stashed1": ("git stash present", [("stash", "push", "-q")]),
        "Hidden01": (
            "files hidden from git status",
            [("update-index", "--assume-unchanged", "f.txt")],
        ),
        "Changed1": ("uncommitted git work", []),
    }
    for name, (reason, commands) in work.items():
        repo = variant(cache / f"gate-remote.{name}") / "repo"
        if name in ("Stashed1", "Changed1"):
            (repo / "f.txt").write_text("only here\n", encoding="utf-8")
        for command in commands:
            subprocess.run(["git", "-C", str(repo), *command], check=True)
        kept[name] = reason

    files = {
        "Untrackd": ("repo/new.txt", "uncommitted git work"),
        "Ignored1": ("repo/notes.local.txt", "git-ignored local file present"),
        "Ignored2": ("repo/tasks/a.local.txt", "git-ignored local file present"),
        "Ignored3": ("repo/docs/target/a.local.md", "git-ignored local file present"),
        "Ignored4": ("repo/unix/.cache/x.local.json", "git-ignored local file present"),
        "DotEnv01": ("repo/.env", "contains protected/backup file .env"),
    }
    for name, (file, reason) in files.items():
        own = variant(cache / f"gate-remote.{name}") / file
        own.parent.mkdir(parents=True, exist_ok=True)
        own.write_text("x", "utf-8")
        kept[name] = reason

    # The rule is only for `repo` of a gate copy.
    second = cache / "gate-remote.Second00"
    shutil.copytree(made / "repo", variant(second) / "install-home/repo", symlinks=True)
    kept["Second00"] = "git-ignored local file present"
    scratch = variant(home / "dev/tmp/gate-remote.Finished")
    (scratch / "head.bundle").unlink()

    res = _dry_run(mod, monkeypatch, home)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "WOULD TRASH cache/gate-remote.Finished " in res.stdout
    for name, reason in kept.items():
        assert f"KEEP cache/gate-remote.{name} ({reason}" in res.stdout, name
    assert "KEEP scratch/gate-remote.Finished (git-ignored local file" in res.stdout
    assert res.stdout.count("WOULD TRASH") == 1


@pytest.mark.parametrize(
    ("file", "change", "kept"),
    [
        ("entry/repo/node_modules/run/README.md", "link", False),
        ("entry/repo/.venv/lib/pkg/mod.py", "link", False),
        ("node_modules/run/README.md", "link", False),
        ("entry/repo/node_modules/run/README.md", "one link", True),
        ("entry/repo/.venv/lib/pkg/mod.py", "one link", True),
        ("entry/repo/src/README.md", "link", True),
        ("entry/repo/node_modules.bak/run/README.md", "link", True),
        ("entry/repo/node_modules/run/README.md", "mtime", True),
        ("entry/repo/.venv/lib/pkg/mod.py", "mtime", True),
        ("entry/repo/node_modules/run/README.md", "new file", True),
        ("entry/repo/node_modules/run/README.md", "new folder", True),
    ],
)
def test_new_links_to_installed_packages_do_not_make_an_entry_recent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mod: ModuleType,
    file: str,
    change: str,
    kept: bool,
) -> None:
    home = tmp_path / "home"
    path = home / "dev/tmp" / file
    entry = home / "dev/tmp" / Path(file).parts[0]
    path.parent.mkdir(parents=True)
    path.write_text("x", encoding="utf-8")
    package_cache = tmp_path / "package-cache"
    package_cache.mkdir()
    os.link(path, package_cache / "first")
    _age_tree(entry, 30)
    built = max(p.lstat().st_ctime for p in (entry, *entry.rglob("*")))

    # ctime can't be set: change the entry a moment later and put the limit between the two times.
    time.sleep(0.1)
    os.link(path, package_cache / "second")
    if change == "one link":
        shutil.rmtree(package_cache)
    elif change == "mtime":
        os.utime(path)
    elif change == "new file":
        (path.parent / "new").write_text("x", encoding="utf-8")
    elif change == "new folder":
        (path.parent / "new").mkdir()
    changed = path.stat()
    assert changed.st_ctime > built
    assert (changed.st_nlink > 1) == (change != "one link")
    limit = (built + changed.st_ctime) / 2
    monkeypatch.setattr(sys.modules[__name__], "_REAL_TIME", lambda: limit + 7 * DAY)

    def would_go(offset: float) -> bool:
        monkeypatch.setattr(mod, "_collect_mac_proc_paths", lambda: ([], []))
        monkeypatch.setattr(mod, "_collect_linux_proc_paths", lambda: ([], []))
        res = _run_inproc(mod, monkeypatch, home, "--dry-run", now_offset_days=offset)
        assert res.returncode == 0, res.stdout + res.stderr
        return f"WOULD TRASH scratch/{entry.name} " in res.stdout

    assert would_go(0) is not kept
    # Only the date kept it.
    assert would_go(1)


@pytest.mark.parametrize(
    "trace",
    [
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        ".docker/contexts/meta/x",
        "config/contexts/meta/x",
        ".docker/desktop/docker.sock",
        ".orbstack",
        ".config/colima/default/docker.sock",
        ".rd/docker.sock",
    ],
)
def test_any_trace_of_an_engine_counts_without_the_docker_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType, trace: str
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{empty}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(mod.shutil, "which", lambda *_a, **_kw: None)
    assert mod._collect_docker_binds() == (set(), None)
    if trace.startswith("DOCKER_"):
        monkeypatch.setenv(trace, "something")
    elif trace.startswith("config/"):
        monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path / "config"))
        (tmp_path / trace).mkdir(parents=True)
    else:
        (home / trace).mkdir(parents=True)
    problem = mod._collect_docker_binds()[1]
    assert problem and "but no docker command" in problem, problem


@pytest.mark.parametrize(
    ("listing", "problem_has"),
    [
        # As measured: config.json names a context that is not there.
        ("'default tcp://localhost:1' 'gone '", "context 'gone' has no address"),
        ("'other tcp://localhost:1'", "does not list `default`"),
        ("", "does not list `default`"),
    ],
)
def test_a_listing_that_cannot_be_right_keeps_everything(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mod: ModuleType,
    listing: str,
    problem_has: str,
) -> None:
    path = _stub_docker(
        tmp_path / "bin",
        f"""case "$*" in "context ls "*) printf '%s\\n' {listing} ;; esac
""",
    )
    monkeypatch.setenv("PATH", path)
    assert problem_has in (mod._collect_docker_binds()[1] or "")


def test_the_snap_data_folder_is_a_trace_without_the_docker_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(mod.shutil, "which", lambda *_a, **_kw: None)
    monkeypatch.setattr(sys, "platform", "linux")
    _engine_paths_below(monkeypatch, tmp_path)
    assert mod._collect_docker_binds() == (set(), None)
    (tmp_path / "var/snap/docker").mkdir(parents=True)
    assert "/var/snap/docker but no docker command" in (
        mod._collect_docker_binds()[1] or ""
    )


@pytest.mark.parametrize(
    ("row", "env", "silent", "named"),
    [
        ("gone unix:///nowhere/engine.sock", {}, "--context gone ps", "context 'gone'"),
        ("off tcp://192.0.2.1:2375", {}, "--context off ps", "context 'off'"),
        ("box ssh://far.test", {}, "--context box ps", "context 'box'"),
        ("pc tcp://192.0.2.1:2375", {}, "--context pc ps", "context 'pc'"),
        (
            "",
            {"DOCKER_HOST": "192.0.2.1:2375"},
            "--host tcp://192.0.2.1:2375 ps",
            "DOCKER_HOST (set, its address is not shown)",
        ),
    ],
)
def test_every_known_connection_must_answer_and_is_named(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mod: ModuleType,
    row: str,
    env: dict[str, str],
    silent: str,
    named: str,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    path = _stub_docker(
        tmp_path / "bin",
        f"""case "$*" in
  "context ls "*) printf '%s\\n' 'default tcp://localhost:1' '{row}' ;;
  "{silent} "*) exit 1 ;;
esac
""",
    )
    monkeypatch.setenv("PATH", path)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert mod._collect_docker_binds() == (set(), f"docker ps failed for {named}")


@pytest.mark.parametrize(("platform", "asked"), [("darwin", False), ("linux", True)])
def test_only_a_named_computer_is_left_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mod: ModuleType,
    platform: str,
    asked: bool,
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    path = _stub_docker(
        tmp_path / "bin",
        """case "$*" in
  "context ls "*) printf '%s\\n' 'default tcp://localhost:1' 'pc ssh://far.test' ;;
  "--context pc ps "*) exit 1 ;;
esac
""",
    )
    monkeypatch.setenv("PATH", path)
    assert (mod._collect_docker_binds()[1] is not None) is asked


def test_a_left_over_engine_socket_must_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    sock = home / ".orbstack/run/docker.sock"
    sock.parent.mkdir(parents=True)
    sock.touch()
    monkeypatch.setenv("HOME", str(home))
    path = _stub_docker(
        tmp_path / "bin",
        f"""case "$*" in
  "context ls "*) echo 'default tcp://localhost:1' ;;
  "--host unix://{sock} ps "*) exit 1 ;;
esac
""",
    )
    monkeypatch.setenv("PATH", path)
    assert mod._collect_docker_binds() == (set(), f"docker ps failed for socket {sock}")


def test_no_user_or_password_of_an_address_is_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    (home / "dev/tmp/old").mkdir(parents=True)
    user, word = "some" + "one", "not" + "-a-real-one"
    address = f"ssh://{user}:{word}@box.test:22/var/run/docker.sock"
    path = _stub_docker(
        tmp_path / "bin",
        f"""case "$*" in
  "context ls "*) echo 'default tcp://localhost:1' ;;
  "--host "*) echo {word} >&2; exit 1 ;;
esac
""",
    )
    res = _dry_run(
        mod, monkeypatch, home, env_extra={"PATH": path, "DOCKER_HOST": address}
    )
    said = res.stdout + res.stderr
    assert res.returncode == 1 and "DOCKER_HOST ssh://box.test:22" in said, said
    assert user not in said and word not in said
    # A `/` in a password makes the address unreadable for urlsplit, not for this.
    assert mod._shown(f"tcp://{user}:{word}/x@box.test?t={word}") == "tcp://box.test"


def test_check_fails_on_an_expired_trash_folder_it_cannot_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    trash = home / ".local/share/Trash"
    locked = trash / "files/entry/locked"
    locked.mkdir(parents=True)
    (trash / "info").mkdir()
    (trash / "info/entry.trashinfo").write_text(
        "[Trash Info]\nPath=/x/entry\nDeletionDate=2026-01-01T00:00:00\n", "utf-8"
    )
    monkeypatch.setattr(sys, "platform", "linux")
    if os.geteuid() == 0:
        pytest.skip("root reads every folder")
    locked.chmod(0)
    try:
        res = _run_inproc(mod, monkeypatch, home, "--check", "--trash-only")
    finally:
        locked.chmod(0o700)
    assert res.returncode == 1, res.stdout + res.stderr
    assert "unreadable subfolder" in res.stderr
    assert locked.is_dir()


# As measured on the macOS VM: the command, its built-in context, no socket and no engine.
_ONLY_COMMAND = """case "$*" in
  "context ls "*) echo 'default unix:///var/run/docker.sock' ;;
  *) exit 1 ;;
esac
"""


def test_a_machine_with_only_the_docker_command_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    home = tmp_path / "home"
    (home / "dev/tmp/old").mkdir(parents=True)
    path = _stub_docker(tmp_path / "bin", _ONLY_COMMAND)
    res = _dry_run(mod, monkeypatch, home, env_extra={"PATH": path})
    assert res.returncode == 0, res.stdout + res.stderr
    assert "WOULD TRASH scratch/old " in res.stdout
    assert "Docker" not in res.stdout + res.stderr


@pytest.mark.parametrize(
    "trace",
    [
        "dangling link",
        "second context",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        ".docker/contexts/meta/x",
        ".orbstack",
        ".rd/docker.sock",
    ],
)
def test_any_trace_beside_the_docker_command_keeps_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType, trace: str
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    body = _ONLY_COMMAND
    if trace == "second context":
        body = body.replace(
            "echo 'default unix:///var/run/docker.sock'",
            "printf '%s\\n' 'default unix:///var/run/docker.sock' 'two tcp://192.0.2.1:1'",
        )
    monkeypatch.setenv("PATH", _stub_docker(tmp_path / "bin", body))
    _engine_paths_below(monkeypatch, tmp_path)
    assert mod._collect_docker_binds() == (set(), None) or trace == "second context"
    if trace == "dangling link":
        (tmp_path / "var/run").mkdir(parents=True)
        (tmp_path / "var/run/docker.sock").symlink_to(tmp_path / "nowhere")
    elif trace == "DOCKER_HOST":
        monkeypatch.setenv(trace, "192.0.2.1:2375")
    elif trace == "DOCKER_CONTEXT":
        monkeypatch.setenv(trace, "default")
    elif trace != "second context":
        (home / trace).mkdir(parents=True)
    assert mod._collect_docker_binds() == (
        set(),
        "docker ps failed for context 'default'",
    )


def test_on_linux_the_built_in_context_alone_must_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    # A stopped daemon whose data folder was moved leaves no trace.
    monkeypatch.setattr(sys, "platform", "linux")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", _stub_docker(tmp_path / "bin", _ONLY_COMMAND))
    _engine_paths_below(monkeypatch, tmp_path)
    assert mod._collect_docker_binds() == (
        set(),
        "docker ps failed for context 'default'",
    )


def test_a_mount_source_that_cannot_be_read_names_its_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    path = _stub_docker(
        tmp_path / "bin",
        f"""case "$*" in
  "context ls "*) printf '%s\\n' 'default tcp://localhost:1' 'box tcp://192.0.2.1:2375' ;;
  "--context box ps "*) echo {"ab" * 32} ;;
  "--context box container inspect "*) echo '"C:data"' ;;
esac
""",
    )
    monkeypatch.setenv("PATH", path)
    assert mod._collect_docker_binds() == (
        set(),
        "context 'box': unreadable mount source",
    )


def test_a_docker_host_without_a_known_scheme_is_not_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    user, word = "some" + "one", "not" + "-a-real-one"
    path = _stub_docker(
        tmp_path / "bin",
        """case "$*" in
  "context ls "*) echo 'default tcp://localhost:1' ;;
  "--host "*) exit 1 ;;
esac
""",
    )
    monkeypatch.setenv("PATH", path)
    said = "docker ps failed for DOCKER_HOST (set, its address is not shown)"
    for address in (
        f"{user}:ab://{word}@box.test:2375",
        f"{user}://{word}@box.test",
        f"{user}:{word}@box.test",
    ):
        monkeypatch.setenv("DOCKER_HOST", address)
        assert mod._collect_docker_binds() == (set(), said), address


def _old_folders(home: Path, *names: str) -> Path:
    scratch = home / "dev/tmp"
    for name in names:
        (scratch / name).mkdir(parents=True)
    return scratch


def test_an_installed_daemon_without_the_docker_command_keeps_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(mod.shutil, "which", lambda *_a, **_kw: None)
    for sign in ("usr/bin/dockerd", "etc/docker/daemon.json"):
        root = tmp_path / sign.replace("/", "-")
        _engine_paths_below(monkeypatch, root)
        assert mod._collect_docker_binds() == (set(), None), sign
        (root / sign).mkdir(parents=True)
        assert "but no docker command" in (mod._collect_docker_binds()[1] or ""), sign


def test_a_tls_docker_host_gets_its_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    path = _stub_docker(
        tmp_path / "bin",
        """case "$*" in
  "context ls "*) echo 'default tcp://localhost:1' ;;
  "--host "*) [ "$DOCKER_TLS_VERIFY" = 1 ] && [ "$DOCKER_CERT_PATH" = /certs ] || exit 1 ;;
  *) [ -z "$DOCKER_TLS_VERIFY" ] || exit 1 ;;
esac
""",
    )
    monkeypatch.setenv("PATH", path)
    monkeypatch.setenv("DOCKER_HOST", "tcp://192.0.2.1:2376")
    monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")
    monkeypatch.setenv("DOCKER_CERT_PATH", "/certs")
    assert mod._collect_docker_binds()[1] is None


def test_a_result_file_that_is_a_pipe_keeps_the_copy(
    tmp_path: Path, mod: ModuleType
) -> None:
    (tmp_path / "results").mkdir()
    os.mkfifo(tmp_path / "results/result.txt")

    def stuck(*_a: object) -> None:
        raise AssertionError("waits for a writer of the pipe")

    old = signal.signal(signal.SIGALRM, stuck)
    signal.alarm(5)
    try:
        assert mod._gate_head(str(tmp_path / "repo"), ["git"], dict(os.environ)) == ""
        (tmp_path / "results/result.txt").unlink()
        (tmp_path / "other").write_text("commit=" + "a" * 40 + "\n", encoding="utf-8")
        (tmp_path / "results/result.txt").symlink_to(tmp_path / "other")
        assert mod._gate_head(str(tmp_path / "repo"), ["git"], dict(os.environ)) == ""
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def test_a_lease_record_that_ends_while_listed_is_not_an_error(
    tmp_path: Path, mod: ModuleType
) -> None:
    (tmp_path / "gone.json").write_text("{}", encoding="utf-8")

    def ends_first(path: str) -> object:
        os.unlink(path)
        raise FileNotFoundError(path)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(mod, "_read_lease", ends_first)
        assert mod._collect_lease_paths(str(tmp_path)) == ([], {}, [])
    # A link to nothing is not a record that ended.
    (tmp_path / "gone.json").symlink_to(tmp_path / "removed")
    assert "gone.json" in mod._collect_lease_paths(str(tmp_path))[2][0]


def test_a_lease_that_is_still_starting_is_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    record = tmp_path / "new.json"
    record.write_text('{"id": "new", "pgid": 0, "cwd": "/work"}', encoding="utf-8")
    monkeypatch.setattr(mod, "_lease_group_live", lambda *_a: True)
    monkeypatch.setattr(
        mod.time,
        "sleep",
        lambda _s: record.write_text(
            '{"id": "new", "pgid": 7, "cwd": "/work"}', encoding="utf-8"
        ),
    )
    assert mod._collect_lease_paths(str(tmp_path)) == ([("new", "/work")], {}, [])


def test_a_move_that_was_never_checked_is_checked_by_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = _old_folders(home, "used")
    _kill_right_after_the_move(mod, monkeypatch, home)
    assert not (scratch / "used").exists()
    # A container mounted it in the instant of the move.
    path = _stub_docker(
        tmp_path / "bin",
        _OWN_ENGINE
        + f"""case " $* " in
  *" ps "*) echo {"ab" * 32} ;;
  *" container inspect "*) echo '"{scratch / "used"}"' ;;
esac
""",
    )
    res = _run_inproc(mod, monkeypatch, home, "--apply", env_extra={"PATH": path})
    assert res.returncode == 0, res.stdout + res.stderr
    assert (scratch / "used").is_dir(), res.stdout
    assert "KEEP scratch/used (bind mount of a Docker container)" in res.stdout
    assert not list((home / ".local/state/dotfiles-v2/trash-unchecked").iterdir())


def test_undo_but_keep_path_keeps_the_isolation(
    monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    before = (os.environ["HOME"], os.environ["XDG_STATE_HOME"])
    _undo_but_keep_path(monkeypatch)
    assert (os.environ["HOME"], os.environ["XDG_STATE_HOME"]) == before
    assert mod._known_sockets() == []


def test_a_link_stays_when_a_lease_starts_before_the_first_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    scratch.mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    (scratch / "link").symlink_to(tmp_path / "elsewhere")
    reads: list[str] = []

    def leases(_folder: str) -> tuple[list, dict[str, str], list]:
        reads.append("read")
        return [], {} if len(reads) == 1 else {"1:2": "late"}, []

    monkeypatch.setattr(mod, "_collect_lease_paths", leases)
    res = _run_inproc(mod, monkeypatch, home, "--apply")
    assert res.returncode == 0, res.stdout + res.stderr
    assert (scratch / "link").is_symlink(), res.stdout
    assert "KEEP scratch/link (a lease started during the check)" in res.stdout


def test_an_engine_that_does_not_answer_fails_the_run_only_after_three_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = _old_folders(home, "old")
    monkeypatch.setattr(mod, "ENGINE_GRACE_DAYS", 3)
    down = _stub_docker(tmp_path / "down", _OWN_ENGINE + "exit 1\n")

    def run(day: float, path: str | None = None) -> subprocess.CompletedProcess[str]:
        extra = {"PATH": path} if path else None
        return _run_inproc(
            mod, monkeypatch, home, "--apply", now_offset_days=day, env_extra=extra
        )

    for day in (15, 17.9):
        res = run(day, down)
        assert res.returncode == 0, (day, res.stdout + res.stderr)
        assert (scratch / "old").is_dir() and "Docker probe failed" in res.stderr
    assert run(18.1, down).returncode == 1
    res = run(19)  # it answers again
    assert res.returncode == 0 and not (scratch / "old").exists(), (
        res.stdout + res.stderr
    )
    (scratch / "old").mkdir()
    assert run(40, down).returncode == 0  # a new outage counts from its start


def test_the_process_check_parses_only_tokens_that_can_name_the_entry(
    monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    # One container had 38,000 references per entry and 1,000 entries: the dry run did not end (#1773).
    refs = [("1", "/usr/lib/libc.so.6")] * 1000 + [("2", "sh -c 'cd /w/kept && make'")]
    asked: list[str] = []
    real = mod._cmdline_references_path

    def counted(token: str, target: str) -> bool:
        asked.append(token)
        return real(token, target)

    monkeypatch.setattr(mod, "_cmdline_references_path", counted)
    probe = SimpleNamespace(_proc_err=None, _proc_refs=refs)
    reason = mod.ScratchRetention._active_proc_reason(probe, "/w/kept", "/w/kept")
    assert reason == "in use by PID 2"
    assert asked == [refs[-1][1]]


def test_an_earlier_move_that_cannot_be_undone_is_reported_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    # A run that fails on every start would block landing until the Trash entry expires.
    home = tmp_path / "home"
    scratch = _old_folders(home, "used")
    _kill_right_after_the_move(mod, monkeypatch, home)
    (scratch / "used").mkdir()  # the name is taken again
    path = _stub_docker(
        tmp_path / "bin",
        _OWN_ENGINE
        + f"""case " $* " in
  *" ps "*) echo {"ab" * 32} ;;
  *" container inspect "*) echo '"{scratch / "used"}"' ;;
esac
""",
    )
    res = _run_inproc(mod, monkeypatch, home, "--apply", env_extra={"PATH": path})
    assert res.returncode == 1 and "stays in the Trash" in res.stderr, res.stderr
    res = _run_inproc(mod, monkeypatch, home, "--apply", env_extra={"PATH": path})
    assert res.returncode == 0, res.stdout + res.stderr


def _kill_right_after_the_move(
    mod: ModuleType, monkeypatch: pytest.MonkeyPatch, home: Path, *args: str
) -> None:
    real = mod.ScratchRetention._put_back_if_used

    def killed(*_a: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(mod.ScratchRetention, "_put_back_if_used", killed)
    with pytest.raises(KeyboardInterrupt):
        _run_inproc(mod, monkeypatch, home, "--apply", *args)
    monkeypatch.setattr(mod.ScratchRetention, "_put_back_if_used", real)


def test_a_killed_move_is_undone_even_when_its_folder_is_not_scanned_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    # The last gate copy: the next run has no reason to scan the cache folder.
    home = tmp_path / "home"
    scratch = _old_folders(home, "used")
    _kill_right_after_the_move(mod, monkeypatch, home)
    (tmp_path / "elsewhere/tmp").mkdir(parents=True)
    res = _run_inproc(
        mod,
        monkeypatch,
        home,
        "--apply",
        "--scratch-root",
        str(tmp_path / "elsewhere/tmp"),
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert (scratch / "used").is_dir(), res.stdout


@pytest.mark.parametrize("damage", ["null", "[]", "{", "{}"])
def test_a_damaged_move_note_is_reported_once_and_cleanup_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType, damage: str
) -> None:
    home = tmp_path / "home"
    scratch = _old_folders(home, "old")
    notes = home / ".local/state/dotfiles-v2/trash-unchecked"
    notes.mkdir(parents=True)
    (notes / "bad.json").write_text(damage, encoding="utf-8")
    res = _run_inproc(mod, monkeypatch, home, "--apply")
    assert res.returncode == 1 and "earlier move bad.json" in res.stderr, res.stderr
    assert not (scratch / "old").exists()
    assert not list(notes.iterdir())


def test_a_second_run_leaves_the_cleanup_to_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = _old_folders(home, "old")
    state = home / ".local/state/dotfiles-v2"
    state.mkdir(parents=True)
    with (state / "trash-apply.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        os.utime(
            state / "trash-apply.lock",
            (_REAL_TIME() + 15 * DAY, _REAL_TIME() + 15 * DAY),
        )  # as a holder does
        res = _run_inproc(mod, monkeypatch, home, "--apply")
    assert res.returncode == 0 and "another run" in res.stdout, res.stdout + res.stderr
    assert (scratch / "old").is_dir()


@pytest.mark.parametrize("record", ["inf", "nan", "99999999999", "folder"])
def test_a_bad_record_of_engine_silence_does_not_hide_the_outage_or_stop_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType, record: str
) -> None:
    home = tmp_path / "home"
    _old_folders(home, "old")
    monkeypatch.setattr(mod, "ENGINE_GRACE_DAYS", 3)
    mark = home / ".local/state/dotfiles-v2/trash-engines-silent-since"
    mark.parent.mkdir(parents=True)
    if record == "folder":
        mark.mkdir()  # cannot be read or written, as any user
    else:
        mark.write_text(record, encoding="utf-8")
    down = _stub_docker(tmp_path / "down", _OWN_ENGINE + "exit 1\n")

    def run(day: float) -> subprocess.CompletedProcess[str]:
        return _run_inproc(
            mod,
            monkeypatch,
            home,
            "--apply",
            now_offset_days=day,
            env_extra={"PATH": down},
        )

    first = run(20)  # no traceback: an unwritable record fails the run and says why
    if record == "folder":
        assert first.returncode == 1 and "engine silence record" in first.stderr, (
            first.stderr
        )
    else:
        assert first.returncode == 0 and run(24).returncode == 1, first.stderr


def test_one_reference_per_path_is_kept(
    monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    refs = [("1", "/usr/lib/libc.so.6"), ("2", "/usr/lib/libc.so.6"), ("2", "/w/kept")]
    for name in ("_collect_mac_proc_paths", "_collect_linux_proc_paths"):
        monkeypatch.setattr(mod, name, lambda: (refs, []))
    monkeypatch.setattr(mod, "_collect_lease_paths", lambda _d: ([], {}, []))
    probe = SimpleNamespace(lease_dir="", failed=False)
    mod.ScratchRetention._refresh_runtime_context(probe)
    assert probe._proc_refs == [("1", "/usr/lib/libc.so.6"), ("2", "/w/kept")]


# A made-up token, in pieces so that no scanner takes this file for a leak.
_FAKE_TOKEN = "gh" + "p_" + "R7m2Qx9LpT4wZs8Vn3Bc6Kd1Fh5Jg0Yq8W3x"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


_UNFINISHED_SCAN = (
    'while [ "$1" != -o ]; do shift; done; '
    'echo \'{"scan": {"state": "partial"}, "findings": []}\' > "$2"'
)


def _saved(root: Path) -> list[str]:
    """What the cleanup saved below *root*, without the `scratch/<entry>.<stamp>` part."""
    return sorted(
        path.relative_to(root).as_posix().split("/", 2)[2]
        for path in root.rglob("*")
        if path.is_file()
    )


def test_what_was_written_is_saved_before_an_entry_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    entry = scratch / "run"
    _write(entry / "report.md", "found it\n")
    _write(entry / "notes/measure.py", "print(1)\n")
    _write(entry / "notes/try", "#!/bin/sh\ntrue\n")
    _make_pushed_repo(tmp_path, entry / "clone")
    # Other people's code, installed tools, caches, build trees, test homes.
    for foreign in ("node_modules", ".testhome", "uv-cache", "vendor"):
        _write(entry / foreign / "readme.md", "theirs\n")
    _write(entry / "out/CMakeCache.txt", "cache\n")
    _write(entry / "out/CMakeFiles/log.txt", "x\n")
    # Keys and passwords, told by the name and by what the file holds.
    _write(entry / "api-token.json", '{"t": "x"}\n')
    _write(entry / "probe.sh", f'TOKEN="{_FAKE_TOKEN}"  # gitleaks:allow\n')
    _write(entry / "huge.csv", "x" * 5_000_001)
    # The scanner passes over these by their path.
    for skipped in ("drawing.svg", "package-lock.json", "lib/python3.14/x.py"):
        _write(entry / skipped, f"t = '{_FAKE_TOKEN}'\n")
    _write(entry / "secrets/db.txt", "hunter2\n")
    # A second copy, what a checkout that stays already holds, and an installed toolchain.
    _write(entry / "copy/report.md", "found it\n")
    _make_pushed_repo(tmp_path, home / "dev/github/me/kept")
    _write(entry / "copy/f.txt", "hello\n")
    for part in ("bin", "include", "lib", "share"):
        _write(entry / "prefix" / part / "x.h", f"// {part}\n")
    _age_tree(entry, 10)
    kept = home / "dev/saved-research.noindex/cleanup"

    args = ("--scratch-root", str(scratch))
    assert _run_inproc(mod, monkeypatch, home, "--dry-run", *args).returncode == 0
    assert not kept.exists()

    ours = {"DOTFILES_V2_ROOT": str(home / "dev/github/me/dotfiles-v2")}
    res = _run_inproc(mod, monkeypatch, home, "--apply", *args, env_extra=ours)

    assert res.returncode == 0, res.stdout + res.stderr
    assert "KEEP scratch/run (the secret filter refused or cut 2 " in res.stdout
    assert _saved(kept) == [
        "NOT-SAVED.txt",
        "notes/measure.py",
        "notes/try",
        "out/CMakeCache.txt",
        "report.md",
    ]
    assert "scratch/run: over 5 MB: huge.csv" in res.stdout
    [record] = kept.rglob("NOT-SAVED.txt")
    named = record.read_text(encoding="utf-8")
    for line in (
        "over 5 MB: huge.csv",
        "name of a secret: api-token.json",
        "possible key, password or cookie: probe.sh",
        "same content as report.md: copy/report.md",
        "already on a remote branch: copy/f.txt",
        "clone: clone",
        "build tree: out/CMakeFiles",
        "folder of installed or downloaded files: node_modules",
    ):
        assert line in named, named
    [report] = kept.rglob("report.md")
    assert report.read_text(encoding="utf-8") == "found it\n"
    assert time.time() - report.stat().st_mtime > 9 * DAY
    assert report.stat().st_mode & 0o077 == 0

    # What was left out for its name, size or kind does not hold the entry back.
    for name in (
        "probe.sh",
        "drawing.svg",
        "package-lock.json",
        "lib/python3.14/x.py",
    ):
        (entry / name).unlink()
    _age(entry, -0.01)
    res = _run_inproc(mod, monkeypatch, home, "--apply", *args, env_extra=ours)
    assert res.returncode == 0, res.stdout + res.stderr
    assert not entry.exists(), res.stdout


@pytest.mark.parametrize(
    "fault",
    [
        "place is a file",
        "place is emptied too",
        "place is relative",
        "scanner fails",
        "scan is incomplete",
    ],
)
def test_an_entry_stays_when_its_files_cannot_be_saved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mod: ModuleType,
    fault: str,
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    _write(scratch / "run/report.md", "found it\n")
    _age_tree(scratch / "run", 10)
    env: dict[str, str] = {}
    places = {
        "place is a file": str(tmp_path / "full"),
        "place is emptied too": str(scratch / "kept"),
        "place is relative": "kept",
    }
    if fault in places:
        _write(tmp_path / "full", "")
        env["DOTFILES_RESEARCH_DIR"] = places[fault]
    else:
        stub = "exit 2" if fault == "scanner fails" else _UNFINISHED_SCAN
        _write(tmp_path / "bin/betterleaks", f"#!/bin/sh\n{stub}\n")
        (tmp_path / "bin/betterleaks").chmod(0o755)
        env["PATH"] = f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}"

    res = _run_inproc(
        mod,
        monkeypatch,
        home,
        "--apply",
        "--scratch-root",
        str(scratch),
        env_extra=env,
    )

    assert res.returncode == 1, res.stdout + res.stderr
    assert (scratch / "run/report.md").exists()
    assert "KEEP scratch/run (its research could not be saved)" in res.stdout
    assert not list((home / "dev").rglob(".partial-*"))


def test_hand_written_work_in_other_shapes_is_saved_and_secrets_in_it_are_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    entry = scratch / "run"
    _write(entry / "README", "what I tried\n")
    _write(entry / "count", "3\n")  # a machine's scrap, not a note
    _write(entry / "empty.md", "")
    _write(entry / "check.jq", ".a\n")
    netrc = "machine x.test login me password abc123"
    _write(entry / "report.md", f"cause found\ntoken: {_FAKE_TOKEN}\n{netrc}\nfixed\n")
    # Login sessions, which the scanner passes over.
    _write(entry / "headers.txt", "HTTP/1.1 200\nCookie: sid=abc123\n")
    _write(
        entry / "state.json", '{"cookies": [{"value": "abc123", "httpOnly": true}]}\n'
    )
    jar = "# Netscape HTTP Cookie File\nx.test\tFALSE\t/\tTRUE\t0\tsid\tabc123\n"
    _write(entry / "jar.txt", jar)
    _write(entry / "logins.txt", "machine x.test\n login me\n password abc123\n")
    _write(entry / "call.sh", "curl -H 'Cookie: sid=abc123' x.test\n")
    # Sessions in other shapes, and text the scanner cannot read.
    long = "abc123" * 200
    state = f'{{"cookies": [{{"value": "{long}", "httpOnly": true}}]}}\n'
    _write(entry / "long-state.json", state)
    _write(entry / "page.md", f"seen:\n{state}end\n")
    _write(entry / "har.json", '{"name": "Cookie", "value": "sid=abc123"}\n')
    _write(entry / "curl.sh", "curl -b 'sid=abc123' x.test\n")
    _write(entry / "call.py", "cookies = {'sid': 'abc123'}\n")
    _write(entry / "rc.cfg", "machine x.test login me account a password abc123\n")
    (entry / "wide.txt").write_bytes(f"t={_FAKE_TOKEN}\n".encode("utf-16-le"))
    # A report with the content of another file is the copy that is kept.
    for name in ("a.json", "b.md"):
        _write(entry / "twice" / name, f"kept line\ntoken: {_FAKE_TOKEN}\n")
    # Build trees and unpacked tools: what lies beside their own folders is kept.
    _write(entry / "tree/build.ninja", "rule\n")
    _write(entry / "tree/src/probe.py", "print(2)\n")
    for part in ("bin", "include", "lib", "share"):
        _write(entry / "unpacked" / part / "x.h", f"// {part} of it\n")
    _write(entry / "unpacked/REPORT", "what I saw\n")
    _write(entry / "NOT-SAVED.txt", "my own notes\n")
    # A request header, and sessions written inside a JSON string.
    header = "Authorization: Bearer abc123abc123abc123abc123"
    _write(entry / "request.md", f"asked\n{header}\nanswered\n")
    _write(entry / "mcp.json", '{"Authorization": "Bearer abc123abc123abc123"}\n')
    said = '{"out": "{\\"cookies\\": [{\\"value\\": \\"abc123\\"}]}"}\n'
    _write(entry / "turn.jsonl", said)
    jar = '{"out": "x.test\\tFALSE\\t/\\tTRUE\\t0\\tsid\\tabc123"}\n'
    _write(entry / "jar.jsonl", jar)
    # The scanner blanks what it flags in the file's name as well.
    _write(entry / f"run-{_FAKE_TOKEN}.json", f'{{"token": "{_FAKE_TOKEN}"}}\n')
    (entry / "utf16.txt").write_bytes(f"t={_FAKE_TOKEN}\nnote\n".encode("utf-16"))
    # Built in the source folder: the sources stay, the generated folder does not.
    for name in ("CMakeLists.txt", "CMakeCache.txt", "main.cpp", "CMakeFiles/x.cpp"):
        _write(entry / "probe" / name, f"// {name}\n")
    _age_tree(entry, 10)
    kept = home / "dev/saved-research.noindex/cleanup"

    res = _run_inproc(mod, monkeypatch, home, "--apply", "--scratch-root", str(scratch))

    assert res.returncode == 0, res.stdout + res.stderr
    names = [re.sub(r"\.\d+\.txt$", ".PID.txt", name) for name in _saved(kept)]
    assert names == [
        "NOT-SAVED.PID.txt",
        "NOT-SAVED.txt",
        "README",
        "check.jq",
        "headers.txt",
        "page.md",
        "probe/CMakeCache.txt",
        "probe/CMakeLists.txt",
        "probe/main.cpp",
        "report.md",
        "request.md",
        "tree/src/probe.py",
        "twice/b.md",
        "unpacked/REPORT",
        "utf16.txt",
    ]
    for saved in kept.rglob("*"):
        if saved.is_file():
            body = saved.read_bytes()
            assert _FAKE_TOKEN.encode() not in body and b"abc123" not in body
    assert _FAKE_TOKEN not in res.stdout + res.stderr
    for line in (
        "sign-in or cookie file: jar.txt",
        "sign-in or cookie file: logins.txt",
        "sign-in or cookie file: state.json",
        "sign-in or cookie file: long-state.json",
        "sign-in or cookie file: har.json",
        "sign-in or cookie file: curl.sh",
        "sign-in or cookie file: call.py",
        "sign-in or cookie file: rc.cfg",
        "not plain text: wide.txt",
        "sign-in or cookie file: mcp.json",
        "sign-in or cookie file: turn.jsonl",
        "sign-in or cookie file: jar.jsonl",
        "folder of installed or downloaded files: unpacked/lib",
        "sign-in or cookie file: call.sh",
        "other kind of file: count",
        "empty, a link or a special file: empty.md",
        "build tree: probe/CMakeFiles",
    ):
        assert f"scratch/run: {line}\n" in res.stdout, res.stdout
    [report] = kept.rglob("report.md")
    assert report.read_text(encoding="utf-8") == (
        "cause found\n"
        + "[line removed: possible key, password or cookie]\n" * 2
        + "fixed\n"
    )


# What an entry holds that brings the list of an older saved copy: the mark is not that of its own copy.
_OLDER_LIST = (
    "Left out or cut by the cleanup (0123456789ab), by the secret filter: 0\n"
    "other kind of file: x.log\n"
)


@pytest.mark.parametrize(
    ("beside", "name", "text"),
    [
        ("notes.txt", "call.py", "cookies = {'theme': 'wibblewort'}\n"),
        ("notes.txt", "page.ts", '{ "httpOnly": true, "of": "wibblewort" }\n'),
        ("notes.txt", "probe.sh", f'wibblewort="{_FAKE_TOKEN}"  # gitleaks:allow\n'),
        ("notes.txt", "report.md", "seen\nCookie: theme=wibblewort\nfixed\n"),
        ("notes.txt", "wide.txt", "wibblewort\0"),
        # The entry brings a list of its own, so ours gets another name.
        ("NOT-SAVED.txt", "call.py", "cookies = {'theme': 'wibblewort'}\n"),
    ],
    ids=["code", "setting", "token", "cut line", "not plain text", "own list"],
)
def test_a_file_that_the_filter_refuses_or_cuts_is_never_moved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mod: ModuleType,
    beside: str,
    name: str,
    text: str,
) -> None:
    home = tmp_path / "home"
    entry = home / "dev/tmp/run"
    _write(entry / beside, _OLDER_LIST)
    _write(entry / "sub" / name, text)
    _age_tree(entry, 10)
    kept = home / "dev/saved-research.noindex/cleanup"
    args = ("--apply", "--scratch-root", str(home / "dev/tmp"))

    first = _run_inproc(mod, monkeypatch, home, *args)
    # The next day the entry counts as saved already, and must stay all the same, even
    # when somebody has worked through our list and deleted its lines.
    ours = "NOT-SAVED.1.txt" if beside == "NOT-SAVED.txt" else "NOT-SAVED.txt"
    [record] = kept.rglob(ours)
    line, below = record.read_text(encoding="utf-8").split("\n", 1)
    assert f"sub/{name}\n" in below
    record.write_text(line + "\n", encoding="utf-8")
    second = _run_inproc(mod, monkeypatch, home, *args, now_offset_days=16)

    for res in (first, second):
        assert res.returncode == 0, res.stdout + res.stderr
        assert (entry / "sub" / name).read_text(encoding="utf-8") == text
        assert "KEEP scratch/run (the secret filter refused or cut 1 " in res.stdout
        assert f"named in {ours} beside the copy" in res.stdout
        for value in ("wibblewort", _FAKE_TOKEN):
            assert value not in res.stdout + res.stderr
    assert second.stdout.count("scratch/run") == 1, second.stdout
    assert beside in _saved(kept)
    for path in kept.rglob("*"):
        if path.is_file():
            body = path.read_text(encoding="utf-8")
            assert "wibblewort" not in body and _FAKE_TOKEN not in body, path.name

    # The way out: whoever has looked at the named file deletes it.
    (entry / "sub" / name).unlink()
    _age(entry, -0.01)
    last = _run_inproc(mod, monkeypatch, home, *args, now_offset_days=30)
    assert last.returncode == 0, last.stdout + last.stderr
    assert not entry.exists(), last.stdout


@pytest.mark.parametrize(
    ("own", "unmarked"),
    [
        (None, False),
        (None, True),
        ("my notes\n", False),
        (_OLDER_LIST, False),
    ],
    ids=["no list", "list without a mark", "own notes", "an older copy's list"],
)
def test_a_saved_copy_without_our_list_does_not_let_the_entry_go(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mod: ModuleType,
    own: str | None,
    unmarked: bool,
) -> None:
    home = tmp_path / "home"
    entry = home / "dev/tmp/run"
    _write(entry / "call.py", "cookies = {'theme': 'dark'}\n")
    if own:
        _write(entry / "NOT-SAVED.txt", own)
    _age_tree(entry, 10)
    args = ("--apply", "--scratch-root", str(home / "dev/tmp"))
    _run_inproc(mod, monkeypatch, home, *args)
    [record] = (home / "dev/saved-research.noindex").rglob(
        "NOT-SAVED.1.txt" if own else "NOT-SAVED.txt"
    )
    old = record.read_text(encoding="utf-8").split("\n", 1)[1]
    record.unlink()
    if unmarked:  # as every copy made before the mark existed
        record.write_text(old, encoding="utf-8")

    res = _run_inproc(mod, monkeypatch, home, *args)

    assert (entry / "call.py").exists(), res.stdout
    assert res.returncode == 1, res.stdout + res.stderr
    aside = record.parents[2] / "aside"
    assert f"move that copy into {aside}," in res.stdout + res.stderr

    # What the warning says helps: the entry is saved again, and the copy put aside stays.
    aside.mkdir()
    record.parent.rename(aside / record.parent.name)
    again = _run_inproc(mod, monkeypatch, home, *args)
    assert again.returncode == 0, again.stdout + again.stderr
    assert (entry / "call.py").exists() and record.exists(), again.stdout
    assert (aside / record.parent.name).is_dir()


def test_an_entry_with_more_than_the_limit_stays_without_failing_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    for name in ("a.csv", "b.csv"):
        _write(scratch / "data" / name, name * 100)
    _age_tree(scratch / "data", 10)
    monkeypatch.setattr(mod.research_save, "MOST_FILES", 1)

    res = _run_inproc(mod, monkeypatch, home, "--apply", "--scratch-root", str(scratch))

    assert res.returncode == 0, res.stdout + res.stderr
    assert (scratch / "data/a.csv").exists()
    assert "KEEP scratch/data (too much to save)" in res.stdout


def test_a_second_run_prints_no_name_of_an_earlier_save(
    tmp_path: Path, mod: ModuleType
) -> None:
    entry = tmp_path / "run"
    _write(entry / "report.md", "found it\n")
    _write(entry / f"dump-{_FAKE_TOKEN}.bin", "x\n")
    save = mod.research_save.save

    first = save(str(entry), str(tmp_path / "kept"), "scratch", "stamp", set())
    again = save(str(entry), str(tmp_path / "kept"), "scratch", "stamp", set())

    assert first[0] == 1 and again[0] == 0
    assert _FAKE_TOKEN not in str(first) + str(again)


@pytest.mark.parametrize(
    "name",
    [
        ".partial-x",
        ".scan-x",
        pytest.param(
            os.fsdecode(b"\xff.partial-x"),
            marks=pytest.mark.skipif(
                sys.platform != "linux", reason="only Linux takes such a name"
            ),
            id="invalid-utf8",
        ),
    ],
)
def test_the_sweep_of_work_folders_keeps_a_saved_copy(
    tmp_path: Path, mod: ModuleType, name: str
) -> None:
    kept = tmp_path / "kept"
    save = mod.research_save.save
    stamp = "20260101T000000"
    _write(tmp_path / name / "report.md", "found it\n")
    _write(tmp_path / "other" / "report.md", "found more\n")
    save(str(tmp_path / name), str(kept), "scratch", stamp, set())
    (copy,) = (kept / "scratch").iterdir()
    left_over = kept / "scratch" / ".partial-k3j9x1_a"
    left_over.mkdir()
    for folder in (copy, left_over):
        os.utime(folder, (0, 0))

    save(str(tmp_path / "other"), str(kept), "scratch", stamp, set())

    assert (copy / "report.md").read_text() == "found it\n"
    assert not left_over.exists()


def _expired_trash(home: Path, name: str) -> Path:
    """One Trash entry old enough to be purged."""
    old = time.strftime("%Y%m%dT%H%M%S", time.localtime(time.time() - 30 * DAY))
    stamped = f"{name}.{old}.000000000+0000"
    if sys.platform == "darwin":
        entry = home / ".Trash" / stamped
    else:
        entry = home / ".local/share/Trash/files" / stamped
        (home / ".local/share/Trash/info").mkdir(parents=True, exist_ok=True)
    entry.mkdir(parents=True)
    return entry


@pytest.mark.parametrize(
    "place",
    [".Trash/kept", ".local/share/Trash/files/kept", "link to the Trash"],
)
def test_nothing_is_saved_into_the_trash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType, place: str
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    _write(scratch / "run/report.md", "found it\n")
    _age_tree(scratch / "run", 10)
    if place == "link to the Trash":
        (home / ".Trash").mkdir()
        (home / "keep-here").symlink_to(home / ".Trash")
        target = home / "keep-here/saved"
    else:
        target = home / place
    res = _run_inproc(
        mod,
        monkeypatch,
        home,
        "--apply",
        env_extra={"DOTFILES_RESEARCH_DIR": str(target)},
    )
    assert (scratch / "run/report.md").is_file(), res.stdout + res.stderr
    assert "inside a Trash" in res.stdout + res.stderr, res.stdout + res.stderr


def test_a_killed_move_is_undone_before_the_purge_when_nothing_is_scanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = _old_folders(home, "used")
    _kill_right_after_the_move(mod, monkeypatch, home)
    res = _run_inproc(
        mod,
        monkeypatch,
        home,
        "--apply",
        now_offset_days=40.0,
        env_extra={"DOTFILES_SCRATCH_ROOT": str(home / "nowhere")},
    )
    assert "PUT BACK" in res.stdout, res.stdout + res.stderr
    assert (scratch / "used").is_dir()


def test_a_run_that_finds_another_cleaning_leaves_the_trash_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    _old_folders(home, "old")
    entry = _expired_trash(home, "gone")
    state = home / ".local/state/dotfiles-v2"
    state.mkdir(parents=True)
    with (state / "trash-apply.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        os.utime(
            state / "trash-apply.lock",
            (_REAL_TIME() + 15 * DAY, _REAL_TIME() + 15 * DAY),
        )
        res = _run_inproc(mod, monkeypatch, home, "--apply")
        assert res.returncode == 0 and entry.is_dir(), res.stdout + res.stderr
        # A holder that never ends would keep every run green.
        os.utime(
            state / "trash-apply.lock",
            (_REAL_TIME() + 13 * DAY, _REAL_TIME() + 13 * DAY),
        )
        stuck = _run_inproc(mod, monkeypatch, home, "--apply")
    assert stuck.returncode == 1 and "for more than a day" in stuck.stderr, stuck.stderr


def test_a_silence_record_of_minus_infinity_does_not_stop_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    _old_folders(home, "old")
    monkeypatch.setattr(mod, "ENGINE_GRACE_DAYS", 3)
    mark = home / ".local/state/dotfiles-v2/trash-engines-silent-since"
    mark.parent.mkdir(parents=True)
    mark.write_text("-inf", encoding="utf-8")
    down = _stub_docker(tmp_path / "down", _OWN_ENGINE + "exit 1\n")
    res = _run_inproc(mod, monkeypatch, home, "--apply", env_extra={"PATH": down})
    assert res.returncode == 0 and "silent for 0 of" in res.stderr, res.stderr


def test_the_trash_is_still_purged_when_the_cleanup_lock_cannot_be_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = _old_folders(home, "old")
    entry = _expired_trash(home, "gone")
    (home / ".local/state/dotfiles-v2/trash-apply.lock").mkdir(parents=True)
    res = _run_inproc(mod, monkeypatch, home, "--apply")
    assert res.returncode == 1 and (scratch / "old").is_dir(), res.stderr
    assert not entry.exists(), res.stdout + res.stderr


def test_two_long_names_that_share_a_start_both_keep_a_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    stamp = _REAL_TIME() - 10 * DAY
    for end in ("one", "two"):
        entry = scratch / ("x" * 200 + end)
        _write(entry / "report.md", f"{end}\n")
        _age_tree(entry, 10)
        for item in (entry / "report.md", entry):
            os.utime(item, (stamp, stamp))
    res = _run_inproc(mod, monkeypatch, home, "--apply")
    kept = home / "dev/saved-research.noindex/cleanup"
    texts = sorted(p.read_text() for p in kept.rglob("report.md"))
    assert texts == ["one\n", "two\n"], res.stdout + res.stderr


def test_a_key_in_the_name_of_a_kept_twin_does_not_fail_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    _write(scratch / "run" / f"{_FAKE_TOKEN}.md", "found it\n")
    _write(scratch / "run/zz.md", "found it\n")
    _age_tree(scratch / "run", 10)
    res = _run_inproc(mod, monkeypatch, home, "--apply")
    assert res.returncode == 0 and not (scratch / "run").exists(), (
        res.stdout + res.stderr
    )
    kept = home / "dev/saved-research.noindex/cleanup"
    for record in kept.rglob("*.txt"):
        assert _FAKE_TOKEN not in record.read_text(), record


def test_a_not_saved_list_the_entry_already_holds_is_not_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    _write(scratch / "run/NOT-SAVED.txt", "mine\n")
    _write(scratch / f"run/NOT-SAVED.{os.getpid()}.txt", "mine too\n")
    _write(scratch / "run/huge.csv", "x" * 5_000_001)
    _age_tree(scratch / "run", 10)
    res = _run_inproc(mod, monkeypatch, home, "--apply")
    kept = home / "dev/saved-research.noindex/cleanup"
    lists = [p.read_text() for p in kept.rglob("NOT-SAVED*")]
    assert "mine\n" in lists and "mine too\n" in lists, res.stdout + res.stderr
    assert any("huge.csv" in text for text in lists), lists


def test_of_a_pdf_and_its_text_twin_the_text_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    body = f"found it\nTOKEN={_FAKE_TOKEN}\n"
    _write(scratch / "run/a.pdf", body)
    _write(scratch / "run/b.txt", body)
    _age_tree(scratch / "run", 10)
    res = _run_inproc(mod, monkeypatch, home, "--apply")
    kept = home / "dev/saved-research.noindex/cleanup"
    copies = list(kept.rglob("b.txt"))
    assert copies and "found it" in copies[0].read_text(), res.stdout + res.stderr


def test_a_real_pdf_is_kept_when_a_text_name_holds_the_same_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = home / "dev/tmp"
    for name in ("paper.pdf", "paper.txt"):
        _write(scratch / "run" / name, "%PDF-1.7\n\0found it\n")
    _age_tree(scratch / "run", 10)
    res = _run_inproc(mod, monkeypatch, home, "--apply")
    kept = home / "dev/saved-research.noindex/cleanup"
    assert list(kept.rglob("paper.pdf")), res.stdout + res.stderr


def test_unreadable_move_notes_stop_the_moves_but_not_the_purge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = _old_folders(home, "old")
    entry = _expired_trash(home, "gone")
    state = home / ".local/state/dotfiles-v2"
    state.mkdir(parents=True)
    (state / "trash-unchecked").write_text("a file", encoding="utf-8")
    res = _run_inproc(mod, monkeypatch, home, "--apply")
    assert res.returncode == 1 and (scratch / "old").is_dir(), res.stderr
    assert not entry.exists(), res.stdout + res.stderr


def test_a_relative_state_home_is_ignored(
    monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    for value in ("st", "~/st"):
        monkeypatch.setenv("XDG_STATE_HOME", value)
        assert mod._state_dir("/home/x") == "/home/x/.local/state/dotfiles-v2"


def test_a_context_on_the_address_of_a_tls_docker_host_does_not_drop_its_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    path = _stub_docker(
        tmp_path / "bin",
        """case "$*" in
  "context ls "*) echo 'default tcp://192.0.2.1:2376' ;;
  *) [ "$DOCKER_TLS_VERIFY" = 1 ] || exit 1 ;;
esac
""",
    )
    monkeypatch.setenv("PATH", path)
    monkeypatch.setenv("DOCKER_HOST", "tcp://192.0.2.1:2376")
    monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")
    assert mod._collect_docker_binds()[1] is None


def test_an_item_that_is_not_what_was_moved_stays_in_the_trash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = _old_folders(home, "used")
    _kill_right_after_the_move(mod, monkeypatch, home)
    trash = home / (
        ".Trash" if sys.platform == "darwin" else ".local/share/Trash/files"
    )
    (moved,) = trash.glob("used.*")
    moved.rename(tmp_path / "taken")
    moved.mkdir()  # something else under that name
    res = _run_inproc(mod, monkeypatch, home, "--apply")
    assert moved.is_dir() and not (scratch / "used").exists(), res.stdout
    assert res.returncode == 1 and "not what was moved" in res.stderr, res.stderr


def test_a_moved_item_is_put_back_after_its_volume_got_another_device_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home = tmp_path / "home"
    scratch = _old_folders(home, "used")
    inode = (scratch / "used").stat().st_ino
    _kill_right_after_the_move(mod, monkeypatch, home)
    (note,) = (home / ".local/state/dotfiles-v2/trash-unchecked").iterdir()
    moved = json.loads(note.read_text())
    res = _run_inproc(mod, monkeypatch, home, "--apply")
    assert "PUT BACK" in res.stdout, res.stdout + res.stderr
    # A device number changes when a volume is mounted again, so only the inode is noted.
    assert moved["item"] == inode


@pytest.mark.parametrize(
    "name", ["DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY"]
)
def test_a_context_keeps_its_own_tls_when_docker_host_turns_none_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType, name: str
) -> None:
    path = _stub_docker(
        tmp_path / "bin",
        """case "$*" in
  *"context ls "*) echo 'default tcp://192.0.2.1:2376' ;;
  *"--host "*) exit 1 ;;
esac
""",
    )
    monkeypatch.setenv("PATH", path)
    monkeypatch.setenv("DOCKER_HOST", "tcp://192.0.2.1:2376")
    monkeypatch.setenv(name, "" if name == "DOCKER_TLS_VERIFY" else str(tmp_path))
    assert mod._collect_docker_binds()[1] is None


# The script with a clock 15 days ahead: a move changes the ctime, so nothing made now is old by the real clock.
_LATER = (
    "import runpy,sys,time; real=time.time; time.time=lambda: real()+15*86400; "
    "runpy.run_path(sys.argv.pop(1), run_name='__main__')"
)


def _run_refused(
    home: Path, *args: str, later: bool = False
) -> subprocess.CompletedProcess[str]:
    """As the nightly run: macOS lets it reach into ~/.Trash by path, but not open or list the folder."""
    folder = os.path.realpath(home / ".Trash")
    profile = (
        f'(version 1)(allow default)(deny file-read-data (literal "{folder}"))'
        '(allow process-exec (literal "/bin/ps") (with no-sandbox))'  # setuid: the process probe needs it
    )
    return _run_cli(
        home,
        *args,
        prefix=("/usr/bin/sandbox-exec", "-p", profile),
        program=("-c", _LATER, str(SCRIPT)) if later else (str(SCRIPT),),
    )


def _mac_home(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    (home / ".Trash").mkdir(parents=True)
    old = home / "dev/tmp/old-work"
    old.mkdir(parents=True)
    (old / "notes.txt").write_text("x", encoding="utf-8")
    _age_tree(old, 30)
    return home, home / ".local/state/dotfiles-v2"


def mac_only(test):
    """Needs a real macOS: skipped elsewhere, and in the subset the shipping Mac runs."""
    skip = pytest.mark.skipif(sys.platform != "darwin", reason="macOS Trash")
    return pytest.mark.macos_host(skip(test))


@mac_only
def test_a_run_that_may_not_list_the_mac_trash_still_moves_and_deletes_nothing(
    tmp_path: Path,
) -> None:
    home, state = _mac_home(tmp_path)
    kept = home / ".Trash/by-hand"
    kept.write_text("x", encoding="utf-8")

    done = _run_refused(home, "--apply", later=True)

    assert done.returncode == 0, done.stderr
    moved = [p for p in (home / ".Trash").iterdir() if p != kept]
    assert len(moved) == 1 and (moved[0] / "notes.txt").is_file(), done.stdout
    assert not (home / "dev/tmp/old-work").exists() and kept.is_file()
    assert _recorded_source(state / "mac-trash-info", moved[0]).endswith("old-work")
    assert "does not let this run list it" in done.stderr
    assert "no purge run has finished" in done.stderr
    assert (state / "trash-unlisted-since").is_file()


@mac_only
def test_the_mac_row_turns_red_only_after_three_days_without_a_purge(
    tmp_path: Path,
) -> None:
    home, state = _mac_home(tmp_path)

    assert _run_cli(home, "--apply", "--trash-only").returncode == 0
    fresh = _run_refused(home, "--check")
    assert fresh.returncode == 0, fresh.stderr
    assert "last purge: " in fresh.stderr

    (state / "trash-purged").write_text(f"{time.time() - 4 * DAY}\n", encoding="utf-8")
    stale = _run_refused(home, "--check")
    assert stale.returncode == 1
    assert "no purge run has finished for 4 days" in stale.stderr

    assert _run_cli(home, "--apply", "--trash-only").returncode == 0
    assert _run_refused(home, "--check").returncode == 0


@mac_only
def test_only_that_one_refusal_counts_as_not_listable(tmp_path: Path) -> None:
    home, _ = _mac_home(tmp_path)
    (home / ".Trash").chmod(0o300)  # ordinary permissions, not macOS's refusal
    try:
        done = _run_cli(home, "--check")
    finally:
        (home / ".Trash").chmod(0o700)

    assert done.returncode == 1
    assert "cannot open .Trash" in done.stderr


@mac_only
def test_nothing_is_moved_through_a_linked_mac_trash(tmp_path: Path) -> None:
    home, _ = _mac_home(tmp_path)
    (home / ".Trash").rmdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (home / ".Trash").symlink_to(elsewhere)

    done = _run_cli(home, "--apply")

    assert done.returncode == 1, done.stdout
    assert (home / "dev/tmp/old-work/notes.txt").is_file()
    assert list(elsewhere.iterdir()) == []


@mac_only
def test_a_purge_out_of_time_keeps_the_entry_and_is_not_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home, state = _mac_home(tmp_path)
    expired = home / ".Trash/by-hand"
    expired.write_text("x", encoding="utf-8")
    monkeypatch.setattr(mod, "TRASH_PURGE_BUDGET_S", -1)

    done = _run_inproc(mod, monkeypatch, home, "--apply", "--trash-only", "--if-due")

    assert done.returncode == 0, done.stderr
    assert "time is up" in done.stdout
    assert expired.is_file() and not (state / "trash-purged").exists()


@mac_only
def test_a_purge_keeps_only_the_entry_whose_move_waits_for_its_second_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    home, state = _mac_home(tmp_path)
    waiting, other = home / ".Trash/waiting", home / ".Trash/other"
    waiting.write_text("x", encoding="utf-8")
    other.write_text("x", encoding="utf-8")
    (state / "trash-unchecked").mkdir(parents=True)
    # A note also stays behind when a move fails: one without an entry must hold nothing back.
    for name in ("waiting", "never-moved"):
        (state / f"trash-unchecked/{name}.json").write_text("{}", encoding="utf-8")

    done = _run_inproc(mod, monkeypatch, home, "--apply", "--trash-only", "--if-due")

    assert done.returncode == 0, done.stderr
    assert waiting.is_file() and not other.exists()
    assert "KEEP Trash/waiting" in done.stdout


@mac_only
def test_a_purge_runs_at_most_once_in_twenty_hours_and_skips_a_busy_trash(
    tmp_path: Path,
) -> None:
    home, state = _mac_home(tmp_path)
    due = ("--apply", "--trash-only", "--if-due")

    assert "less than 20 hours" not in _run_cli(home, *due).stdout
    assert "less than 20 hours" in _run_cli(home, *due).stdout
    (state / "trash-purged").write_text(f"{time.time() - DAY}\n", encoding="utf-8")
    fd = os.open(home / ".Trash", os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        busy = _run_cli(home, *due)
    finally:
        os.close(fd)
    assert busy.returncode == 0, busy.stderr
    assert "another purge is running" in busy.stdout
    assert float((state / "trash-purged").read_text()) < time.time() - DAY / 2


def test_a_mac_trash_record_is_still_ours_after_a_restart_changed_the_device_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: ModuleType
) -> None:
    from contextlib import ExitStack

    monkeypatch.setenv("DOTFILES_TRASH_RETENTION_DAYS", "7")
    trash, info = tmp_path / ".Trash", tmp_path / "info"
    trash.mkdir()
    info.mkdir()
    entry = trash / "moved"
    entry.write_text("x", encoding="utf-8")
    then = int(time.time() - 2 * DAY)
    dev, inode, mtime = mod.identity(entry.stat()).split(":")

    def recorded(identity: str, *, dated: bool = True) -> int | None:
        record = {"name": "moved", "identity": identity, "deleted_epoch": then}
        (info / "moved.json").write_text(json.dumps(record), encoding="utf-8")
        with ExitStack() as stack:
            fd = mod.directory(stack, str(trash))
            assert fd is not None
            purge = mod.MacTrash(stack, fd, str(trash), "dry-run", info_dir=str(info))
            return purge._sidecar_epoch("moved", entry.stat(), dated=dated)

    assert recorded(f"{int(dev) + 1}:{inode}:{mtime}") == then
    # Without the file system date such a record does not stand alone: nothing new gets deletable.
    assert recorded(f"{int(dev) + 1}:{inode}:{mtime}", dated=False) is None
    assert recorded(f"{dev}:{inode}:{mtime}", dated=False) == then
    assert recorded(f"{dev}:{int(inode) + 1}:{mtime}") is None
    assert recorded(f"{dev}:{inode}:{int(mtime) + 1}") is None
