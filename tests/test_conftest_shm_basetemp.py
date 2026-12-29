"""Unit and subprocess tests for `/dev/shm` gated pytest basetemp selection in `tests/conftest.py`."""

from __future__ import annotations

import importlib.util
import io
import os
import signal
import subprocess
import sys
import tempfile
from functools import cache
from pathlib import Path
from types import SimpleNamespace

import pytest

CONFTEST_PATH = Path(__file__).with_name("conftest.py")
GIB = 1 << 30
MIB = 1 << 20


@cache
def _load_conftest():
    spec = importlib.util.spec_from_file_location(
        "dotfiles_conftest_shm_under_test", CONFTEST_PATH
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fake_statvfs(
    *,
    avail_bytes: int = 24 * GIB,
    total_bytes: int = 32 * GIB,
    block_size: int = 4096,
    files: int = 8_000_000,
    favail: int = 7_500_000,
    flag: int = 0,
):
    return SimpleNamespace(
        f_bsize=block_size,
        f_frsize=block_size,
        f_blocks=total_bytes // block_size,
        f_bfree=avail_bytes // block_size,
        f_bavail=avail_bytes // block_size,
        f_files=files,
        f_ffree=favail,
        f_favail=favail,
        f_flag=flag,
        f_namemax=255,
    )


def _write_mountinfo(
    path: Path,
    shm_dir: Path,
    *,
    fstype: str = "tmpfs",
    mount_opts: str = "rw,nosuid,nodev,relatime",
    super_opts: str = "rw,inode64",
    extra_lines: list[str] | None = None,
) -> Path:
    mp = os.path.realpath(shm_dir).replace(" ", r"\040")
    lines = [
        "10 1 0:10 / / rw,relatime - overlay overlay rw",
        f"20 10 0:30 / {mp} {mount_opts} - {fstype} shm {super_opts}",
        *(extra_lines or []),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_meminfo(
    path: Path, *, total_gib: float = 62.7, avail_gib: float = 22.0
) -> Path:
    total_kb = int(total_gib * GIB // 1024)
    avail_kb = int(avail_gib * GIB // 1024)
    path.write_text(
        f"MemTotal:       {total_kb} kB\n"
        f"MemFree:         8000000 kB\n"
        f"MemAvailable:   {avail_kb} kB\n",
        encoding="utf-8",
    )
    return path


def _make_linux_fixture(tmp_path: Path):
    shm = tmp_path / "shm"
    shm.mkdir()
    mountinfo = _write_mountinfo(tmp_path / "mountinfo", shm)
    meminfo = _write_meminfo(tmp_path / "meminfo")
    cgroup_root = tmp_path / "cgroup"
    cgroup_root.mkdir()
    self_cgroup = tmp_path / "self_cgroup"
    self_cgroup.write_text("0::/\n", encoding="utf-8")
    return {
        "platform": "linux",
        "env": {},
        "shm_dir": shm,
        "mountinfo_path": mountinfo,
        "meminfo_path": meminfo,
        "cgroup_root": cgroup_root,
        "self_cgroup_path": self_cgroup,
        "statvfs_fn": lambda _p: _fake_statvfs(),
        "access_fn": lambda _p, _m: True,
    }


def test_usable_linux_shm_is_selected_without_fallback_notice(
    tmp_path: Path,
) -> None:
    conftest = _load_conftest()
    opts = _make_linux_fixture(tmp_path)
    err = io.StringIO()
    root, cleanup = conftest._create_gate_scratch(stderr=err, **opts)
    try:
        assert root.parent == opts["shm_dir"]
        assert root.name.startswith("gate-")
        assert root.is_dir()
        assert err.getvalue() == ""
    finally:
        cleanup()
    assert not root.exists()


def test_symlinked_shm_uses_resolved_mount_type(tmp_path: Path) -> None:
    conftest = _load_conftest()
    real_tmpfs = tmp_path / "run-shm"
    real_tmpfs.mkdir()
    link = tmp_path / "shm-link"
    link.symlink_to(real_tmpfs)
    opts = _make_linux_fixture(tmp_path)
    opts["shm_dir"] = link
    opts["mountinfo_path"] = _write_mountinfo(
        tmp_path / "mountinfo", real_tmpfs, fstype="tmpfs"
    )
    parent, reason = conftest._select_gate_temp_parent(**opts)
    assert parent == link
    assert reason is None

    # A symlink to a non-tmpfs directory must be rejected.
    opts["mountinfo_path"] = _write_mountinfo(
        tmp_path / "mountinfo", real_tmpfs, fstype="overlay"
    )
    parent, reason = conftest._select_gate_temp_parent(**opts)
    assert parent is None
    assert reason is not None
    assert "not tmpfs" in reason


def test_not_writable_falls_back_with_one_line(tmp_path: Path) -> None:
    conftest = _load_conftest()
    opts = _make_linux_fixture(tmp_path)

    # 1. Permission denied by os.access.
    err = io.StringIO()
    root, cleanup = conftest._create_gate_scratch(
        stderr=err, **{**opts, "access_fn": lambda _p, _m: False}
    )
    try:
        assert root.parent != opts["shm_dir"]
        lines = err.getvalue().splitlines()
        assert len(lines) == 1
        assert "not writable" in lines[0]
    finally:
        cleanup()

    # 2. Read-only mount flag via statvfs ST_RDONLY.
    parent, reason = conftest._select_gate_temp_parent(
        **{**opts, "statvfs_fn": lambda _p: _fake_statvfs(flag=conftest._ST_RDONLY)}
    )
    assert parent is None
    assert reason is not None
    assert "read-only" in reason

    # 3. Read-only option in mountinfo.
    ro_mi = _write_mountinfo(
        tmp_path / "mi-ro", opts["shm_dir"], mount_opts="ro,nosuid,nodev"
    )
    parent, reason = conftest._select_gate_temp_parent(
        **{**opts, "mountinfo_path": ro_mi}
    )
    assert parent is None
    assert reason is not None
    assert "read-only" in reason


def test_mkdtemp_oserror_falls_back_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conftest = _load_conftest()
    opts = _make_linux_fixture(tmp_path)
    real_mkdtemp = tempfile.mkdtemp

    def _fail_in_shm(*, prefix: str = "tmp", dir=None):
        if dir == opts["shm_dir"]:
            raise PermissionError("simulated shm EACCES")
        return real_mkdtemp(prefix=prefix, dir=dir)

    monkeypatch.setattr(tempfile, "mkdtemp", _fail_in_shm)
    err = io.StringIO()
    root, cleanup = conftest._create_gate_scratch(stderr=err, **opts)
    try:
        assert root.parent != opts["shm_dir"]
        lines = err.getvalue().splitlines()
        assert len(lines) == 1
        assert "falling back" in lines[0]
        assert "simulated shm EACCES" in lines[0]
    finally:
        cleanup()


def test_noexec_falls_back_with_one_line(tmp_path: Path) -> None:
    conftest = _load_conftest()
    opts = _make_linux_fixture(tmp_path)

    # 1. noexec in statvfs f_flag (ST_NOEXEC).
    err = io.StringIO()
    root, cleanup = conftest._create_gate_scratch(
        stderr=err,
        **{**opts, "statvfs_fn": lambda _p: _fake_statvfs(flag=conftest._ST_NOEXEC)},
    )
    try:
        assert root.parent != opts["shm_dir"]
        lines = err.getvalue().splitlines()
        assert len(lines) == 1
        assert "noexec" in lines[0]
    finally:
        cleanup()

    # 2. noexec on a stacked overmount in /proc/self/mountinfo wins over earlier exec mount.
    mp = os.path.realpath(opts["shm_dir"]).replace(" ", r"\040")
    stacked_mi = _write_mountinfo(
        tmp_path / "mi-stacked",
        opts["shm_dir"],
        mount_opts="rw,nosuid,nodev",
        extra_lines=[f"21 20 0:30 / {mp} rw,nosuid,nodev,noexec - tmpfs shm rw"],
    )
    parent, reason = conftest._select_gate_temp_parent(
        **{**opts, "mountinfo_path": stacked_mi}
    )
    assert parent is None
    assert reason is not None
    assert "noexec" in reason


def test_memory_and_shm_space_limits_fall_back_with_one_line(tmp_path: Path) -> None:
    conftest = _load_conftest()
    opts = _make_linux_fixture(tmp_path)

    # 1. /dev/shm too small (e.g., Docker default 64 MiB).
    err = io.StringIO()
    root, cleanup = conftest._create_gate_scratch(
        stderr=err,
        **{
            **opts,
            "statvfs_fn": lambda _p: _fake_statvfs(
                avail_bytes=64 * MIB, total_bytes=64 * MIB
            ),
        },
    )
    try:
        assert root.parent != opts["shm_dir"]
        lines = err.getvalue().splitlines()
        assert len(lines) == 1
        assert "64 MiB free" in lines[0]
    finally:
        cleanup()

    # 2. /dev/shm too few free inodes (when finite); f_files == 0 (unlimited) passes.
    parent, reason = conftest._select_gate_temp_parent(
        **{
            **opts,
            "statvfs_fn": lambda _p: _fake_statvfs(files=500_000, favail=50_000),
        }
    )
    assert parent is None
    assert reason is not None
    assert "inodes" in reason

    parent, reason = conftest._select_gate_temp_parent(
        **{**opts, "statvfs_fn": lambda _p: _fake_statvfs(files=0, favail=0)}
    )
    assert parent == opts["shm_dir"]
    assert reason is None

    # 3. Host MemAvailable below 25% on a 62.7 GiB host (e.g., 14 GiB = 22.3%).
    low_pct = _write_meminfo(tmp_path / "mem-low-pct", total_gib=62.7, avail_gib=14.0)
    err = io.StringIO()
    root, cleanup = conftest._create_gate_scratch(
        stderr=err, **{**opts, "meminfo_path": low_pct}
    )
    try:
        assert root.parent != opts["shm_dir"]
        lines = err.getvalue().splitlines()
        assert len(lines) == 1
        assert "available memory" in lines[0]
    finally:
        cleanup()

    # 4. The fixed memory budget protects smaller hosts even above 25% available.
    low_abs = _write_meminfo(tmp_path / "mem-low-abs", total_gib=8.0, avail_gib=3.0)
    parent, reason = conftest._select_gate_temp_parent(
        **{**opts, "meminfo_path": low_abs}
    )
    assert parent is None
    assert reason is not None
    assert "available memory" in reason

    # 5. Finite cgroup v2 memory.max caps available memory; inactive_file counts as reclaimable.
    cg_dir = opts["cgroup_root"] / "system.slice" / "container.scope"
    cg_dir.mkdir(parents=True)
    opts["self_cgroup_path"].write_text(
        "0::/system.slice/container.scope\n", encoding="utf-8"
    )
    (cg_dir / "memory.max").write_text(str(16 * GIB), encoding="utf-8")
    (cg_dir / "memory.current").write_text(str(14 * GIB), encoding="utf-8")
    (cg_dir / "memory.stat").write_text("inactive_file 0\n", encoding="utf-8")
    parent, reason = conftest._select_gate_temp_parent(**opts)
    assert parent is None
    assert reason is not None
    assert "available memory" in reason

    # Reclaimable inactive files can restore enough headroom even under a finite limit.
    (cg_dir / "memory.stat").write_text(f"inactive_file {9 * GIB}\n", encoding="utf-8")
    parent, reason = conftest._select_gate_temp_parent(**opts)
    assert parent == opts["shm_dir"]
    assert reason is None


def test_concurrent_starts_need_space_for_the_whole_wave(tmp_path: Path) -> None:
    conftest = _load_conftest()
    opts = _make_linux_fixture(tmp_path)
    # Each suite sees the same snapshot before any of them allocates its files.
    for st, expected in (
        (_fake_statvfs(avail_bytes=5 * GIB), "MiB free"),
        (_fake_statvfs(favail=2_000_000), "inodes"),
    ):
        opts["statvfs_fn"] = lambda _p, st=st: st
        parent, reason = conftest._select_gate_temp_parent(**opts)
        assert parent is None and expected in reason

    opts["statvfs_fn"] = lambda _p: _fake_statvfs()
    # 50% free passes a percentage check but leaves less than 15% after a full wave.
    cg = opts["cgroup_root"]
    (cg / "memory.max").write_text(str(16 * GIB))
    (cg / "memory.current").write_text(str(8 * GIB))
    parent, reason = conftest._select_gate_temp_parent(**opts)
    assert parent is None and "available memory" in reason
    (cg / "memory.current").unlink()
    parent, reason = conftest._select_gate_temp_parent(**opts)
    assert parent is None and "memory" in reason


def test_missing_or_unreadable_proc_fails_closed(tmp_path: Path) -> None:
    conftest = _load_conftest()
    opts = _make_linux_fixture(tmp_path)

    parent, reason = conftest._select_gate_temp_parent(
        **{**opts, "shm_dir": tmp_path / "no-such-shm"}
    )
    assert parent is None and reason is not None

    parent, reason = conftest._select_gate_temp_parent(
        **{**opts, "mountinfo_path": tmp_path / "missing-mountinfo"}
    )
    assert parent is None and reason is not None

    parent, reason = conftest._select_gate_temp_parent(
        **{**opts, "meminfo_path": tmp_path / "missing-meminfo"}
    )
    assert parent is None and reason is not None


@pytest.mark.parametrize("default", ["/tmp", "/var/tmp"])
def test_inherited_default_still_checks_shm(tmp_path: Path, default: str) -> None:
    conftest = _load_conftest()
    opts = _make_linux_fixture(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(default, target_is_directory=True)
    for path in (default, str(alias)):
        opts["env"] = {"TMPDIR": path}
        assert conftest._select_gate_temp_parent(**opts) == (opts["shm_dir"], None)

        # An inherited default must not hide a failed safety check either.
        err = io.StringIO()
        root, cleanup = conftest._create_gate_scratch(
            stderr=err, **{**opts, "access_fn": lambda *_: False}
        )
        try:
            assert root.parent != opts["shm_dir"]
            assert len(err.getvalue().splitlines()) == 1
            assert "pytest gate temp: falling back" in err.getvalue()
        finally:
            cleanup()


def test_mac_ci_and_explicit_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conftest = _load_conftest()
    opts = _make_linux_fixture(tmp_path)

    # macOS: unchanged, no fallback notice.
    parent, reason = conftest._select_gate_temp_parent(**{**opts, "platform": "darwin"})
    assert parent is None
    assert reason is None

    # CI: unchanged, no fallback notice.
    parent, reason = conftest._select_gate_temp_parent(
        **{**opts, "env": {"CI": "true"}}
    )
    assert parent is None
    assert reason is None

    # An explicit TMPDIR still wins. Explain why without printing a custom path.
    custom_tmp = tmp_path / "custom-tmp"
    custom_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(custom_tmp))
    monkeypatch.setattr(tempfile, "tempdir", None)
    err = io.StringIO()
    root, cleanup = conftest._create_gate_scratch(
        stderr=err, **{**opts, "env": {"TMPDIR": str(custom_tmp)}}
    )
    try:
        assert root.parent == custom_tmp
        assert len(err.getvalue().splitlines()) == 1
        assert "TMPDIR" in err.getvalue() and str(custom_tmp) not in err.getvalue()
    finally:
        cleanup()
    assert not root.exists()

    # pytest_configure respects --basetemp, PYTEST_DEBUG_TEMPROOT, and xdist workerinput.
    called = []
    monkeypatch.setattr(
        conftest,
        "_create_gate_scratch",
        lambda: called.append(True) or (tmp_path, lambda: None),
    )
    monkeypatch.setenv("DOTFILES_GATE_HELD", "s1:100")

    for basetemp, debug_root, is_worker in (
        ("/explicit/base", None, False),
        (None, str(custom_tmp), False),
        (None, None, True),
    ):
        if debug_root is None:
            monkeypatch.delenv("PYTEST_DEBUG_TEMPROOT", raising=False)
        else:
            monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", debug_root)
        cleanups: list = []
        cfg = SimpleNamespace(
            option=SimpleNamespace(basetemp=basetemp),
            add_cleanup=cleanups.append,
            addinivalue_line=lambda *_a: None,
        )
        if is_worker:
            cfg.workerinput = {"workerid": "gw0"}
        conftest.pytest_configure(cfg)
        try:
            assert cfg.option.basetemp == basetemp
            assert called == []
        finally:
            for fn in reversed(cleanups):
                fn()


def test_cleanup_removes_only_own_folder_including_readonly_and_guards_forks(
    tmp_path: Path,
) -> None:
    conftest = _load_conftest()
    opts = _make_linux_fixture(tmp_path)
    sibling = opts["shm_dir"] / "gate-other-run"
    sibling.mkdir()
    sibling_marker = sibling / "keep.txt"
    sibling_marker.write_text("other run", encoding="utf-8")

    root, cleanup = conftest._create_gate_scratch(**opts)
    ro_dir = root / "pytest" / "locked-dir"
    nested_locked = ro_dir / "nested-000"
    nested_locked.mkdir(parents=True)
    ro_file = nested_locked / "secret.txt"
    ro_file.write_text("locked", encoding="utf-8")
    ro_file.chmod(0o400)
    outside = tmp_path / "outside"
    outside.hardlink_to(ro_file)
    (nested_locked / "sibling").symlink_to(sibling, target_is_directory=True)
    nested_locked.chmod(0o000)
    ro_dir.chmod(0o500)

    # A forked child PID must never remove the controller's directory.
    conftest._remove_gate_dir(root, os.getpid() + 1)
    assert root.exists()

    # The owning PID removes the read-only tree cleanly and leaves sibling intact.
    cleanup()
    assert not root.exists()
    assert sibling_marker.read_text(encoding="utf-8") == "other run"
    assert outside.stat().st_mode & 0o777 == 0o400


def test_next_run_reclaims_only_abandoned_gate_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conftest = _load_conftest()
    opts = _make_linux_fixture(tmp_path)
    shm = opts["shm_dir"]
    sibling = shm / "gate-unrelated"
    sibling.mkdir(mode=0o700)
    live, finish = conftest._create_gate_scratch(**opts)
    try:
        child = subprocess.run(
            [
                sys.executable,
                "-c",
                """import conftest, os, signal, sys
from pathlib import Path
conftest._select_gate_temp_parent = lambda **kw: (Path(sys.argv[1]), None)
root, cleanup = conftest._create_gate_scratch()
(root / "pytest").mkdir()
print(root, flush=True)
os.kill(os.getpid(), signal.SIGKILL)
""",
                str(shm),
            ],
            cwd=CONFTEST_PATH.parent,
            text=True,
            capture_output=True,
            timeout=30,
        )
        assert child.returncode == -signal.SIGKILL, child.stderr
        abandoned = Path(child.stdout.strip())
        assert abandoned.parent == shm and (abandoned / "pytest").is_dir()
        other_uid = os.getuid() + 1
        with monkeypatch.context() as patch:
            patch.setattr(os, "getuid", lambda: other_uid)
            conftest._reap_gate_dirs(shm)
        assert abandoned.is_dir()
        # A surviving xdist worker still uses the tree even after its controller died.
        cleanups = []
        for root in (live, abandoned):
            conftest.pytest_configure(
                SimpleNamespace(
                    workerinput={"workerid": "gw0"},
                    option=SimpleNamespace(basetemp=str(root / "pytest" / "popen-gw0")),
                    add_cleanup=cleanups.append,
                    addinivalue_line=lambda *_a: None,
                )
            )
        try:
            conftest._reap_gate_dirs(shm)
            assert abandoned.is_dir()
        finally:
            for callback in cleanups:
                callback()
        (shm / "gate-link").symlink_to(live, target_is_directory=True)
        current, cleanup = conftest._create_gate_scratch(**opts)
        try:
            assert not abandoned.exists()
            assert current.is_dir() and live.is_dir() and sibling.is_dir()
            assert (shm / "gate-link").is_symlink()
        finally:
            cleanup()
    finally:
        finish()


def test_subprocess_pytest_basetemp_overrides_and_cleanup_after_failure(
    tmp_path: Path,
) -> None:
    """Real pytest runs obey explicit overrides, pick /dev/shm when eligible on Linux, and clean up after failure."""
    repo_root = CONFTEST_PATH.parents[1]
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "conftest.py").write_text(
        f"""import importlib.util
from pathlib import Path
_spec = importlib.util.spec_from_file_location("_repo_conftest", Path({str(CONFTEST_PATH)!r}))
assert _spec and _spec.loader
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
pytest_configure = _mod.pytest_configure
""",
        encoding="utf-8",
    )
    probe = suite / "test_probe_tmp.py"
    record = tmp_path / "basetemp.txt"
    probe.write_text(
        f"""from pathlib import Path
import os

def test_probe(tmp_path: Path) -> None:
    Path({str(record)!r}).write_text(str(tmp_path), encoding="utf-8")
    if os.environ.get("PROBE_FAIL") == "1":
        locked = tmp_path / "locked"
        locked.mkdir()
        (locked / "f").write_text("x", encoding="utf-8")
        locked.chmod(0o500)
        assert False
""",
        encoding="utf-8",
    )

    base_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("TMPDIR", "PYTEST_DEBUG_TEMPROOT", "PYTEST_ADDOPTS")
    }
    base_env["DOTFILES_GATE_HELD"] = "s1:100"

    def _run(extra_args: list[str], extra_env: dict[str, str]):
        record.unlink(missing_ok=True)
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-n",
                "0",
                "-o",
                "addopts=",
                "--confcutdir",
                str(suite),
                "-p",
                "no:cacheprovider",
                str(probe),
                *extra_args,
            ],
            cwd=repo_root,
            env={**base_env, **extra_env},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    # 1. Default gated run with a failing test + read-only subdir: cleans up its own gate-* dir.
    res = _run([], {"PROBE_FAIL": "1", "TMPDIR": "/tmp"})
    assert res.returncode == 1, res.stdout + res.stderr
    used = Path(record.read_text(encoding="utf-8"))
    # Path layout: <parent>/gate-XXXXXX/pytest/<testname>
    gate_dir = used.parents[1]
    assert gate_dir.name.startswith("gate-")
    # Use this run's decision. Live memory may cross the threshold between two probes.
    if sys.platform != "linux" or base_env.get("CI"):
        assert gate_dir.parent != Path("/dev/shm").resolve()
        assert "falling back" not in res.stderr
    elif gate_dir.parent == Path("/dev/shm").resolve():
        assert "falling back" not in res.stderr
    else:
        assert res.stderr.count("pytest gate temp: falling back") == 1
    assert not gate_dir.exists()

    # 2. Explicit TMPDIR wins over /dev/shm.
    custom_tmp = tmp_path / "explicit-tmpdir"
    custom_tmp.mkdir()
    res = _run([], {"TMPDIR": str(custom_tmp)})
    assert res.returncode == 0, res.stdout + res.stderr
    used = Path(record.read_text(encoding="utf-8"))
    gate_dir = used.parents[1]
    assert gate_dir.parent == custom_tmp.resolve()
    assert not gate_dir.exists()
    notices = 1 if sys.platform == "linux" and not base_env.get("CI") else 0
    assert res.stderr.count("pytest gate temp:") == notices

    # 3. Explicit PYTEST_DEBUG_TEMPROOT wins.
    debug_root = tmp_path / "debug-root"
    debug_root.mkdir()
    res = _run([], {"PYTEST_DEBUG_TEMPROOT": str(debug_root)})
    assert res.returncode == 0, res.stdout + res.stderr
    used = Path(record.read_text(encoding="utf-8"))
    assert debug_root.resolve() in used.parents

    # 4. Explicit --basetemp wins.
    explicit_base = tmp_path / "explicit-base"
    res = _run(["--basetemp", str(explicit_base)], {})
    assert res.returncode == 0, res.stdout + res.stderr
    used = Path(record.read_text(encoding="utf-8"))
    assert used.parent == explicit_base.resolve()
