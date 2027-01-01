"""Keep every test off the real home folder.

Tests drive real tasks (`worktree:rm` calls `mise -C ~ run host:trust`, mise postinstall hooks run
`bootstrap:skills`), so a test that inherits the real HOME can rewrite ~/.agents/skills, agy and
Codex trust, or other live state. On 2026-11-28 a full `hk check` deleted the real
~/.agents/skills/.mise-skills.json this way. Each test gets a throwaway HOME and an empty mise data dir:
any `mise install` that reads other config than the owner's removes the `global` link of every tool in the
real one (#1918). The real tools stay reachable through PATH (_REAL_TOOL_DIRS). mise keeps the real cache
dir, which no installed tool needs: losing an entry costs a download. mise trusts the repo checkout.
"""

from __future__ import annotations

import atexit
import contextlib
import fcntl
import inspect
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import types
from collections.abc import Callable, Mapping
from functools import cache
from pathlib import Path
from typing import TextIO

import pytest
from filelock import FileLock

REPO_ROOT = Path(__file__).resolve().parents[1]
_REAL_HOME = Path(os.environ.get("HOME", str(Path.home())))
_REAL_DATA = os.environ.get("MISE_DATA_DIR") or str(
    Path(os.environ.get("XDG_DATA_HOME") or _REAL_HOME / ".local" / "share") / "mise"
)
_REAL_CACHE = os.environ.get("MISE_CACHE_DIR") or str(
    Path(os.environ.get("XDG_CACHE_HOME") or _REAL_HOME / "Library" / "Caches") / "mise"
    if (_REAL_HOME / "Library" / "Caches").is_dir()
    else Path(os.environ.get("XDG_CACHE_HOME") or _REAL_HOME / ".cache") / "mise"
)


def _real_tool_dirs(
    tools: tuple[str, ...] = (
        "shipkit",
        "python3",
        "node",
        "jq",
        "usage",
        "docker",
        "betterleaks",
    ),
) -> list[str]:
    """Real install bin dirs for mise-managed tools the tests run by name.

    Under `mise run` these dirs come first on PATH; under plain hk they do not, and the mise shim
    then re-reads the real global config from inside the throwaway HOME, where it is not trusted
    ("Config files in ~/.config/mise/config.macos.toml are not trusted"). Resolve them once with
    the real environment, before any test changes HOME.

    Always ask `mise which` (the pin), never trust the first match on PATH: a shell started in a
    worktree that still pins an older release exports that release's real bin dir first, and the
    stale binary would hide the pinned one (shipkit 0.1.1 vs 0.1.2 failed 12 test_gates cases).

    mise gets a throwaway state folder: in the real one each checkout would leave about 27 records of config files,
    which every later `mise doctor` and `mise prune` reads (#1563). That folder also holds the trust, hence the path.
    """
    dirs: list[str] = []
    state = tempfile.TemporaryDirectory(prefix="dotfiles-test-mise-state-")
    trusted = os.environ.get("MISE_TRUSTED_CONFIG_PATHS", "")
    env = os.environ | {
        "MISE_STATE_DIR": state.name,
        "MISE_TRUSTED_CONFIG_PATHS": os.pathsep.join(
            p for p in (str(REPO_ROOT), trusted) if p
        ),
    }
    for tool in tools:
        if not shutil.which("mise"):
            continue
        try:
            found = subprocess.run(
                ["mise", "which", tool],
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
                stdin=subprocess.DEVNULL,
                env=env,
                cwd=REPO_ROOT / "unix/home/.config/mise"
                if tool in ("shipkit", "betterleaks")
                else REPO_ROOT,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            continue
        if found and Path(found).is_file():
            parent = str(Path(found).parent)
            if parent not in dirs:
                dirs.append(parent)
    state.cleanup()
    return dirs


# Asking costs about 3 s of processor time, so an xdist worker takes the controller's answer (pytest_configure).
_TOOL_DIRS_ENV = "DOTFILES_TEST_TOOL_DIRS"
_REAL_TOOL_DIRS = (
    [d for d in os.environ[_TOOL_DIRS_ENV].split(os.pathsep) if d]
    if "PYTEST_XDIST_WORKER" in os.environ and _TOOL_DIRS_ENV in os.environ
    else _real_tool_dirs()
)


def _install_agent_free_ps(bin_dir: Path) -> None:
    """Give shipkit just the calling process chain up to this worker.

    The fake hc supplies the worktree occupants. Keep real parent links for
    self-land verification, without racing unrelated processes exiting between
    a machine-wide listing and shipkit's cwd lookup (shipkit#42).
    """
    real = shutil.which("ps")
    if not real:
        pytest.fail("no ps on PATH")
    if Path(real).parent == bin_dir:
        pytest.fail(f"{bin_dir} already holds a ps")
    real_ps = shlex.quote(real)
    ps = bin_dir / "ps"
    ps.write_text(
        f"""#!/bin/sh
set -eu
if [ "${{1-}}" != -A ]; then exec {real_ps} "$@"; fi
[ "$*" = "-A -o pid=,ppid=,stat=,comm=" ] || exit 2
pid=$PPID
while [ "$pid" -gt 1 ]; do
    if [ "$pid" -eq {os.getpid()} ]; then
        printf '%s 1 S pytest\\n' "$pid"
        exit 0
    fi
    parent=$({real_ps} -p "$pid" -o ppid=)
    printf '%s %s S fixture\\n' "$pid" "$parent"
    pid=${{parent##* }}
done
""",
        encoding="utf-8",
    )
    ps.chmod(0o755)


@pytest.fixture
def agent_free_ps(tmp_path) -> Path:
    """A directory to put first on a shipkit fixture's PATH; see `_install_agent_free_ps`."""
    bin_dir = tmp_path / "agent-free-ps"
    bin_dir.mkdir()
    _install_agent_free_ps(bin_dir)
    return bin_dir


@pytest.fixture
def empty_herdr_inventory(tmp_path, monkeypatch):
    """Isolate disposable worktree-removal fixtures from live Herdr sessions and other agents' processes."""
    bin_dir = tmp_path / "herdr-tools"
    bin_dir.mkdir()
    hc = bin_dir / "hc"
    hc.write_text("#!/bin/sh\n[ \"$1 $2\" = 'ls --json' ] || exit 1\necho '[]'\n")
    hc.chmod(0o755)
    _install_agent_free_ps(bin_dir)
    monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)


# tasks/pr/* resolve shipkit via `mise which`, which cannot work from the throwaway HOME or beside a fake `mise`;
# DOTFILES_SHIPKIT_BIN is their explicit override.
_REAL_SHIPKIT = next(
    (
        str(Path(d) / "shipkit")
        for d in _REAL_TOOL_DIRS
        if (Path(d) / "shipkit").is_file()
    ),
    shutil.which("shipkit"),
)


_SHM_DIR = Path("/dev/shm")
# Twelve Linux lanes can all see the same free space before allocating anything.
# Budget 640 MiB and 250K inodes per suite (observed 491 MiB and 192K, #1588).
_SHM_MIN_FREE_BYTES = 12 * 640 * (1 << 20)
_SHM_MIN_FREE_INODES = 12 * 250_000
_GATE_MARKER = ".dotfiles-pytest"
_ST_RDONLY = getattr(os, "ST_RDONLY", 1)
_ST_NOEXEC = getattr(os, "ST_NOEXEC", 8)


def _unescape_mountinfo(field: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def _mount_entry_for(target: str, mountinfo_path: Path) -> tuple[str, set[str]] | None:
    """Return (fstype, mount_and_super_opts) for the topmost mount covering `target`, or None."""
    try:
        lines = mountinfo_path.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines()
    except OSError:
        return None
    best: tuple[tuple[int, int], str, set[str]] | None = None
    for idx, line in enumerate(lines):
        parts = line.split()
        try:
            sep = parts.index("-")
        except ValueError:
            continue
        if sep < 6 or sep + 3 >= len(parts):
            continue
        mount_point = _unescape_mountinfo(parts[4])
        mp_norm = "/" if mount_point == "/" else mount_point.rstrip("/")
        if not (
            target == mp_norm
            or (mp_norm == "/" and target.startswith("/"))
            or target.startswith(mp_norm + "/")
        ):
            continue
        # Deepest mount point wins; later line wins for stacked mounts at the same path.
        rank = (len(mp_norm), idx)
        if best is None or rank > best[0]:
            fstype = _unescape_mountinfo(parts[sep + 1])
            opts = set(parts[5].split(",")) | set(parts[sep + 3].split(","))
            best = (rank, fstype, opts)
    return None if best is None else (best[1], best[2])


def _memory_shortage(total: int, available: int) -> str | None:
    # Keep gate:slot's 15% floor even if all twelve suites reach their budget.
    required = max(total // 4, total * 15 // 100 + _SHM_MIN_FREE_BYTES)
    if available < required:
        return (
            f"available memory {available >> 20} MiB "
            f"below {required >> 20} MiB required"
        )
    return None


def _cgroup_memory_shortage(level: Path) -> str | None:
    """Check one finite cgroup v2 memory limit, discounting inactive file cache."""
    try:
        limit_raw = (level / "memory.max").read_text().strip()
    except FileNotFoundError:
        return None
    if limit_raw == "max":
        return None
    current = int((level / "memory.current").read_text())
    limit = int(limit_raw)
    if limit <= 0 or current < 0:
        return "invalid cgroup memory accounting"
    try:
        stat_text = (level / "memory.stat").read_text(encoding="utf-8")
    except OSError:
        stat_text = ""
    match = re.search(r"^inactive_file (\d+)$", stat_text, re.M)
    used = max(0, current - (int(match.group(1)) if match else 0))
    return _memory_shortage(limit, max(0, limit - used))


def _linux_memory_shortage(
    *,
    meminfo_path: Path = Path("/proc/meminfo"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    self_cgroup_path: Path = Path("/proc/self/cgroup"),
) -> str | None:
    """Check the host and each finite cgroup v2 bound independently."""
    try:
        text = meminfo_path.read_text(encoding="utf-8", errors="replace")
        fields = dict(re.findall(r"^(MemTotal|MemAvailable):\s+(\d+) kB$", text, re.M))
        total = int(fields["MemTotal"]) * 1024
        available = int(fields["MemAvailable"]) * 1024
        if not 0 <= available <= total or total == 0:
            return "invalid host memory accounting"
        if reason := _memory_shortage(total, available):
            return reason
        own = self_cgroup_path.read_text(encoding="utf-8", errors="replace")
        match = re.search(r"^0::(/.*)$", own, re.M)
        level = (
            cgroup_root / os.path.normpath(match[1]).lstrip("/")
            if match
            else cgroup_root
        )
        while True:
            if reason := _cgroup_memory_shortage(level):
                return reason
            if level == cgroup_root:
                return None
            level = level.parent
    except (OSError, KeyError, ValueError):
        return "cannot read available memory"


def _lock_gate_dir(
    root: Path, locks: contextlib.ExitStack, mode: int
) -> os.stat_result:
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    locks.callback(os.close, fd)
    fcntl.flock(fd, mode | fcntl.LOCK_NB)
    return os.fstat(fd)


def _reap_gate_dirs(parent: Path) -> None:
    # Only our controllers publish this marker, after locking the private directory.
    # A controller, any surviving worker or another cleaner excludes the reaper.
    for marker in parent.glob(f"gate-*/{_GATE_MARKER}"):
        root = marker.parent
        with contextlib.suppress(OSError), contextlib.ExitStack() as locks:
            info = _lock_gate_dir(root, locks, fcntl.LOCK_EX)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                continue
            if marker.is_file(follow_symlinks=False) and os.path.samestat(
                info, root.lstat()
            ):
                _remove_gate_dir(root, os.getpid())


def _select_gate_temp_parent(
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    shm_dir: Path = _SHM_DIR,
    mountinfo_path: Path = Path("/proc/self/mountinfo"),
    meminfo_path: Path = Path("/proc/meminfo"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    self_cgroup_path: Path = Path("/proc/self/cgroup"),
    statvfs_fn: Callable[[Path], os.statvfs_result] = os.statvfs,
    access_fn: Callable[[Path, int], bool] = os.access,
) -> tuple[Path | None, str | None]:
    """Choose `/dev/shm` for gated Linux pytest runs when safe, else `(None, reason_or_None)`.

    Non-Linux and CI keep their normal temp directory silently. Local Linux gates
    explain any fallback, including a user-selected TMPDIR, without printing its path.
    """
    plat = sys.platform if platform is None else platform
    environ = os.environ if env is None else env
    if plat != "linux":
        return None, None
    if environ.get("CI"):
        return None, None
    # A login shell can supply the system default to every terminal (#1588).
    # Only a different directory is a request to bypass shared memory.
    tmpdir = environ.get("TMPDIR")
    if tmpdir and os.path.realpath(tmpdir) not in (
        os.path.realpath("/tmp"),
        os.path.realpath("/var/tmp"),
    ):
        return None, "explicit TMPDIR"
    try:
        is_dir = shm_dir.is_dir()
        target = os.path.realpath(shm_dir)
    except OSError as exc:
        return None, f"cannot inspect {shm_dir}: {exc}"
    if not is_dir:
        return None, f"{shm_dir} is not a directory"
    mount = _mount_entry_for(target, mountinfo_path)
    if mount is None:
        return None, f"cannot determine mount for {shm_dir}"
    fstype, mount_opts = mount
    if fstype != "tmpfs":
        return None, f"{shm_dir} is {fstype}, not tmpfs"
    try:
        flags = statvfs_fn(shm_dir).f_flag
        if "ro" in mount_opts or (flags & _ST_RDONLY):
            return None, f"{shm_dir} is mounted read-only"
        if not access_fn(shm_dir, os.R_OK | os.W_OK | os.X_OK):
            return None, f"{shm_dir} is not writable"
        if "noexec" in mount_opts or (flags & _ST_NOEXEC):
            return None, f"{shm_dir} is mounted noexec"
        _reap_gate_dirs(shm_dir)
        st = statvfs_fn(shm_dir)  # Count space freed by abandoned runs.
    except OSError as exc:
        return None, f"cannot inspect {shm_dir}: {exc}"
    shm_free = st.f_bavail * (st.f_frsize or st.f_bsize)
    if shm_free < _SHM_MIN_FREE_BYTES:
        return (
            None,
            f"{shm_dir} has {shm_free // (1 << 20)} MiB free "
            f"(< {_SHM_MIN_FREE_BYTES // (1 << 20)} MiB required)",
        )
    if st.f_files > 0 and st.f_favail < _SHM_MIN_FREE_INODES:
        return (
            None,
            f"{shm_dir} has {st.f_favail} free inodes "
            f"(< {_SHM_MIN_FREE_INODES} required)",
        )
    reason = _linux_memory_shortage(
        meminfo_path=meminfo_path,
        cgroup_root=cgroup_root,
        self_cgroup_path=self_cgroup_path,
    )
    return (None, reason) if reason else (shm_dir, None)


def _chmod_tree_writable(root: Path) -> None:
    """Unlinking needs writable directories. Files may have hard links outside the run."""
    with contextlib.suppress(OSError):
        root.chmod(0o700, follow_symlinks=False)
    for directory, dirnames, _ in root.walk():
        for name in dirnames:
            with contextlib.suppress(OSError):
                (directory / name).chmod(0o700, follow_symlinks=False)


def _remove_gate_dir(root: Path, owner_pid: int) -> None:
    """Remove only this run's own `gate-*` folder, tolerating read-only fixture dirs and forks."""
    if os.getpid() != owner_pid or root.is_symlink() or not root.exists():
        return
    try:
        # Keep the marker until the bulk of the tree is gone even if cleanup is killed.
        if (root / "pytest").is_dir(follow_symlinks=False):
            shutil.rmtree(root / "pytest")
        shutil.rmtree(root)
        return
    except FileNotFoundError:
        return
    except OSError:
        pass
    _chmod_tree_writable(root)
    try:
        shutil.rmtree(root)
    except FileNotFoundError:
        return
    except OSError as exc:
        sys.stderr.write(f"pytest gate temp: failed to remove {root}: {exc}\n")


def _create_gate_scratch(
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    shm_dir: Path = _SHM_DIR,
    stderr: TextIO | None = None,
    mountinfo_path: Path = Path("/proc/self/mountinfo"),
    meminfo_path: Path = Path("/proc/meminfo"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    self_cgroup_path: Path = Path("/proc/self/cgroup"),
    statvfs_fn: Callable[[Path], os.statvfs_result] = os.statvfs,
    access_fn: Callable[[Path, int], bool] = os.access,
) -> tuple[Path, Callable[[], None]]:
    err = sys.stderr if stderr is None else stderr
    parent, reason = _select_gate_temp_parent(
        platform=platform,
        env=env,
        shm_dir=shm_dir,
        mountinfo_path=mountinfo_path,
        meminfo_path=meminfo_path,
        cgroup_root=cgroup_root,
        self_cgroup_path=self_cgroup_path,
        statvfs_fn=statvfs_fn,
        access_fn=access_fn,
    )
    root: Path | None = None
    locks = contextlib.ExitStack()
    if parent is not None:
        try:
            root = Path(tempfile.mkdtemp(prefix="gate-", dir=parent))
            _lock_gate_dir(root, locks, fcntl.LOCK_SH)
            (root / _GATE_MARKER).touch(exist_ok=False)
        except OSError as exc:
            reason = f"cannot create temp dir in {parent}: {exc}"
            if root is not None:
                with locks:
                    _remove_gate_dir(root, os.getpid())
                root = None
    if root is None:
        if reason is not None:
            clean_reason = " ".join(reason.splitlines())
            err.write(
                f"pytest gate temp: falling back to default temp dir ({clean_reason})\n"
            )
        root = Path(tempfile.mkdtemp(prefix="gate-"))
    owner_pid = os.getpid()

    def _cleanup() -> None:
        atexit.unregister(_cleanup)
        with locks:
            _remove_gate_dir(root, owner_pid)

    atexit.register(_cleanup)
    return root, _cleanup


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    # Concurrent gates can both clean the same pytest-of-*/garbage-* tree
    # (pytest#15435). Set the controller's base before pytest creates its
    # temp factory. Respect explicit roots and xdist's per-worker bases.
    if (
        os.environ.get("DOTFILES_GATE_HELD")
        and config.option.basetemp is None
        and not hasattr(config, "workerinput")
        and not os.environ.get("PYTEST_DEBUG_TEMPROOT")
    ):
        scratch_root, cleanup = _create_gate_scratch()
        config.add_cleanup(cleanup)
        config.option.basetemp = str(scratch_root / "pytest")
    elif hasattr(config, "workerinput") and config.option.basetemp:
        # xdist gives a local worker <root>/pytest/popen-gwN. It can outlive its controller.
        root = Path(config.option.basetemp).parent.parent
        if (root / _GATE_MARKER).is_file(follow_symlinks=False):
            locks = contextlib.ExitStack()
            config.add_cleanup(locks.close)
            _lock_gate_dir(root, locks, fcntl.LOCK_SH)
    # Every test gets a new HOME, so hk would fetch hk.pkl's hk-config pin again for each one (#1379).
    # xdist workers inherit the controller's directory.
    if not hasattr(config, "workerinput"):
        hk_cache = tempfile.TemporaryDirectory(prefix="hk-cache-")
        config.add_cleanup(hk_cache.cleanup)
        os.environ["HK_CACHE_DIR"] = hk_cache.name
        os.environ[_TOOL_DIRS_ENV] = os.pathsep.join(_REAL_TOOL_DIRS)
    config.addinivalue_line(
        "markers",
        "real_home: keep the real HOME (read-only use only; the test must not write under it)",
    )


@pytest.fixture(scope="session")
def hk_config_fetched() -> None:
    """Fetch the committed hk.pkl's imports once per run, with retries; a failure fails, never skips."""
    if shutil.which("hk") is None:
        return
    # Session fixtures run once per worker. Share only a successful fetch in this run's cache.
    directory = Path(os.environ["HK_CACHE_DIR"])
    fetched = directory / "baseline-ok"
    with FileLock(directory / "fetch.lock"):
        if fetched.is_file():
            return
        for wait in (2, 5, 10, 0):
            try:
                subprocess.run(
                    ["hk", "validate"],
                    capture_output=True,
                    text=True,
                    check=True,
                    cwd=REPO_ROOT,
                    timeout=30,
                )
                fetched.touch()
                return
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                error = f"{exc}\n{exc.stderr or ''}"
            time.sleep(wait)
    pytest.fail(
        f"hk cannot load hk.pkl (it fetches hk-config from github.com): {error}"
    )


LAUNCHER = REPO_ROOT / "unix/home/.local/bin/dotfiles-sanctioned"
# Launcher-pinned names a test keeps: the isolation below pins the first five to its own values, and
# PYTHONDONTWRITEBYTECODE names no path and changes no verdict. Every other launcher-pinned name is removed,
# so a name added to `build_env` later is scrubbed by default.
_KEPT_LAUNCHER_ENV = frozenset(
    {
        "HOME",
        "PATH",
        "MISE_DATA_DIR",
        "MISE_CACHE_DIR",
        "MISE_TRUSTED_CONFIG_PATHS",
        "PYTHONDONTWRITEBYTECODE",
    }
)


def launcher_pinned_env(launcher: Path = LAUNCHER) -> frozenset[str]:
    """Every variable dotfiles-sanctioned's `build_env` sets itself, read from the launcher, not copied.

    The launcher's allowlisted caller values (ENV_EXACT, ENV_PREFIX) are excluded: they are the caller's own.
    The paths passed in are never read beyond `is_dir`/`is_relative_to`, so the call has no side effects.
    """
    module = types.ModuleType("dotfiles_sanctioned_env")
    module.__file__ = str(launcher)
    exec(
        compile(launcher.read_text(encoding="utf-8"), str(launcher), "exec"),
        module.__dict__,
    )
    fake = Path("/nonexistent-dotfiles-sanctioned")
    env = module.build_env(
        fake / "export", str(fake / "mise"), fake / "caller", fake / "home"
    )
    return frozenset(
        k
        for k in env
        if k not in module.ENV_EXACT and not k.startswith(module.ENV_PREFIX)
    )


# Under `dotfiles-sanctioned pr:ship` the whole suite inherits the launcher's pins. DOTFILES_TRUSTED_ROOT then
# points push_would_pass at the real export's guard instead of a fixture's, which failed 8 receipt tests (#567).
_SCRUBBED_ENV = (launcher_pinned_env() - _KEPT_LAUNCHER_ENV) | {
    # DOTFILES_DOCTOR_SCOPE=repo belongs on the `mise doctor project` command line only. Inherited from a shell
    # that exported it, it flips host-scope assertions and failed 14 tests (#332).
    "DOTFILES_DOCTOR_SCOPE",
    # build_env sets it only in a guest whose wrapper exists, so the call above never lists it. Inherited, it names
    # the real home's wrapper, and pr:ship and gh:reply refuse it under a test's own HOME (#990).
    "DOTFILES_GUEST_GH",
    # Synthetic receipts must opt into the Codex review route themselves.
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
}


@pytest.fixture(autouse=True)
def _no_inherited_launcher_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # Tests that need one of these set it with monkeypatch.
    for name in sorted(_SCRUBBED_ENV):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _no_lock_reaping(monkeypatch: pytest.MonkeyPatch) -> None:
    # Every test, `real_home` ones included: lockstep_sync.reap_locks would otherwise reap git locks in the real
    # checkout the suite runs from (#1117). A reaper test that drives the entry point removes it on a scratch repo.
    monkeypatch.setenv("DOTFILES_LOCK_REAPER", "0")


@pytest.fixture(autouse=True)
def _isolated_home(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `real_home` tests too: nothing under test may write to the real installs (#1918).
    monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path_factory.mktemp("mise-data")))
    if request.node.get_closest_marker("real_home"):
        # The real global config names every tool, and `mise run` would install them all into the empty folder.
        # MISE_CEILING_PATHS can't stop that: mise finds this config through HOME.
        monkeypatch.setenv("MISE_AUTO_INSTALL", "0")
        return
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    # These would point a test back at the real config, state, or harness homes.
    for var in (
        "XDG_DATA_HOME",
        "MISE_STATE_DIR",
        "MISE_CONFIG_DIR",
        "MISE_GLOBAL_CONFIG_FILE",
        "MISE_CONFIG_FILE",
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MISE_CACHE_DIR", _REAL_CACHE)
    # A checkout under the real home finds ~/.config/mise in a parent folder, and mise would install every tool it names
    # into the empty data dir.
    monkeypatch.setenv("MISE_CEILING_PATHS", str(REPO_ROOT.parent))
    if _REAL_TOOL_DIRS:
        monkeypatch.setenv(
            "PATH", os.pathsep.join([*_REAL_TOOL_DIRS, os.environ.get("PATH", "")])
        )
    if _REAL_SHIPKIT:
        monkeypatch.setenv("DOTFILES_SHIPKIT_BIN", _REAL_SHIPKIT)
    trusted = os.environ.get("MISE_TRUSTED_CONFIG_PATHS", "")
    monkeypatch.setenv(
        "MISE_TRUSTED_CONFIG_PATHS",
        os.pathsep.join(p for p in (str(REPO_ROOT), trusted) if p),
    )


# --- macos_host selection -------------------------------------------------------------------------------------
# The ship gate runs everything on a Linux guest, so a test that takes a platform branch (it passes on Linux by
# taking the other branch, or skips there) would never run on macOS. Any test whose own source, whose fixtures, or
# whose same-package helpers it calls mention the platform gets `macos_host`; the shipping Mac runs that subset
# (tasks/py/local_gate_receipt.py). Hand markers cover what this cannot see.
_PLATFORM_REF = re.compile(
    r"sys\.platform|platform\.system|platform\.uname|os\.uname|\bdarwin\b|Darwin|IN_GUEST|\bIS_MAC\b"
)
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _source_of(func: object) -> str:
    try:
        return inspect.getsource(func)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    except (OSError, TypeError):
        return ""


# Fixtures and parametrized tests share functions, but traversal depends on the namespace and cycles.
_function_source = cache(_source_of)


def _refs_platform(func: object, namespace: dict, seen: set[int]) -> bool:
    """True when `func`, or a function it names in `namespace` (transitively, same file only), mentions the platform."""
    if id(func) in seen:
        return False
    seen.add(id(func))
    source = _function_source(func) if inspect.isfunction(func) else _source_of(func)
    if _PLATFORM_REF.search(source):
        return True
    home = getattr(func, "__code__", None)
    home_file = home.co_filename if home else None
    for name in set(_NAME.findall(source)):
        target = namespace.get(name)
        if (
            callable(target)
            and getattr(getattr(target, "__code__", None), "co_filename", None)
            == home_file
            and _refs_platform(target, namespace, seen)
        ):
            return True
    return False


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        func = getattr(item, "function", None)
        module = getattr(item, "module", None)
        if func is None or module is None:
            continue
        namespace = vars(module)
        found = _refs_platform(func, namespace, set())
        if not found:
            info = getattr(item, "_fixtureinfo", None)
            for defs in (getattr(info, "name2fixturedefs", None) or {}).values():
                for definition in defs:
                    fixture = getattr(definition, "func", None)
                    if fixture is not None and _refs_platform(
                        fixture, vars(inspect.getmodule(fixture) or module), set()
                    ):
                        found = True
                        break
                if found:
                    break
        if found:
            item.add_marker(pytest.mark.macos_host)
    _function_source.cache_clear()
