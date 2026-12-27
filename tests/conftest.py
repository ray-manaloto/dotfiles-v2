"""Keep every test off the real home folder.

Tests drive real tasks (`worktree:rm` calls `mise -C ~ run host:trust`, mise postinstall hooks run
`bootstrap:skills`), so a test that inherits the real HOME can rewrite ~/.agents/skills, agy and
Codex trust, or other live state. On 2026-11-28 a full `hk check` deleted the real
~/.agents/skills/.mise-skills.json this way. Each test gets a throwaway HOME; mise keeps the real
data and cache dirs (read-mostly installs, no re-download) and trusts the repo checkout.
"""

from __future__ import annotations

import atexit
import contextlib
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
    """
    dirs: list[str] = []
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
    return dirs


_REAL_TOOL_DIRS = _real_tool_dirs()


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
# Measured on pc (issue #1588): one full ~8,000-test run peaks at ~491 MiB and ~192K inodes in /dev/shm.
# With up to 12 concurrent Linux gate lanes, worst-case simultaneous /dev/shm use is ~6 GiB (~9.5% of pc's
# 62.7 GiB RAM, where 8 GiB swap is full). gate:slot holds new lanes below 15% MemAvailable (9.4 GiB on pc).
# Requiring >= 25% MemAvailable (~15.7 GiB on pc) leaves ~6.3 GiB of RAM headroom above gate:slot's 15% floor
# to absorb a full 12-lane wave without hitting reclaim/OOM, while the 4 GiB absolute floor protects small
# hosts and cgroups. Requiring >= 4 GiB (~8x one run's peak) and >= 250K free inodes in /dev/shm rejects
# stock 64 MiB container /dev/shm mounts and leaves headroom for already-running suites to finish.
_SHM_MIN_FREE_BYTES = 4 * (1 << 30)
_SHM_MIN_FREE_INODES = 250_000
_SHM_MIN_MEM_AVAILABLE_BYTES = 4 * (1 << 30)
_SHM_MIN_MEM_AVAILABLE_PERCENT = 25.0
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


def _cgroup_available_memory(level: Path) -> tuple[int, float] | None:
    """Return (available_bytes, available_percent) for one cgroup v2 level with finite memory.max."""
    try:
        limit_raw = (level / "memory.max").read_text(encoding="utf-8").strip()
        current_raw = (level / "memory.current").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not (limit_raw.isdigit() and current_raw.isdigit()):
        return None
    limit = int(limit_raw)
    if limit <= 0:
        return None
    try:
        stat_text = (level / "memory.stat").read_text(encoding="utf-8")
    except OSError:
        stat_text = ""
    match = re.search(r"^inactive_file (\d+)$", stat_text, re.M)
    used = max(0, int(current_raw) - (int(match.group(1)) if match else 0))
    avail = max(0, limit - used)
    return avail, 100.0 * avail / limit


def _linux_available_memory(
    *,
    meminfo_path: Path = Path("/proc/meminfo"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    self_cgroup_path: Path = Path("/proc/self/cgroup"),
) -> tuple[int, float] | None:
    """Return (available_bytes, available_percent) as the minimum of host and finite cgroup v2 bounds."""
    try:
        text = meminfo_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    fields = dict(re.findall(r"^(MemTotal|MemAvailable):\s+(\d+) kB$", text, re.M))
    if "MemTotal" not in fields or "MemAvailable" not in fields:
        return None
    total_bytes = int(fields["MemTotal"]) * 1024
    avail_bytes = int(fields["MemAvailable"]) * 1024
    if total_bytes <= 0:
        return None
    min_bytes = avail_bytes
    min_pct = min(100.0, 100.0 * avail_bytes / total_bytes)
    try:
        own = self_cgroup_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        own = ""
    match = re.search(r"^0::(/\S*)$", own, re.M)
    if match:
        rel = os.path.normpath(match.group(1)).lstrip("/")
        level = cgroup_root / rel if rel not in ("", ".") else cgroup_root
    else:
        level = cgroup_root
    while True:
        cg = _cgroup_available_memory(level)
        if cg is not None:
            min_bytes = min(min_bytes, cg[0])
            min_pct = min(min_pct, cg[1])
        if level == cgroup_root or cgroup_root not in level.parents:
            break
        level = level.parent
    return min_bytes, min_pct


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
    min_shm_free_bytes: int = _SHM_MIN_FREE_BYTES,
    min_shm_free_inodes: int = _SHM_MIN_FREE_INODES,
    min_mem_bytes: int = _SHM_MIN_MEM_AVAILABLE_BYTES,
    min_mem_percent: float = _SHM_MIN_MEM_AVAILABLE_PERCENT,
) -> tuple[Path | None, str | None]:
    """Choose `/dev/shm` for gated Linux pytest runs when safe, else `(None, reason_or_None)`.

    Returns `(None, None)` silently when `/dev/shm` is intentionally not considered (non-Linux, CI,
    or an explicit `TMPDIR`), and `(None, "<reason>")` when Linux fallback should emit one notice.
    """
    plat = sys.platform if platform is None else platform
    environ = os.environ if env is None else env
    if plat != "linux":
        return None, None
    if environ.get("CI"):
        return None, None
    if environ.get("TMPDIR"):
        return None, None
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
        st = statvfs_fn(shm_dir)
    except OSError as exc:
        return None, f"cannot stat {shm_dir}: {exc}"
    if "ro" in mount_opts or (st.f_flag & _ST_RDONLY):
        return None, f"{shm_dir} is mounted read-only"
    if not access_fn(shm_dir, os.R_OK | os.W_OK | os.X_OK):
        return None, f"{shm_dir} is not writable"
    if "noexec" in mount_opts or (st.f_flag & _ST_NOEXEC):
        return None, f"{shm_dir} is mounted noexec"
    shm_free = st.f_bavail * (st.f_frsize or st.f_bsize)
    if shm_free < min_shm_free_bytes:
        return (
            None,
            f"{shm_dir} has {shm_free // (1 << 20)} MiB free "
            f"(< {min_shm_free_bytes // (1 << 20)} MiB required)",
        )
    if st.f_files > 0 and st.f_favail < min_shm_free_inodes:
        return (
            None,
            f"{shm_dir} has {st.f_favail} free inodes "
            f"(< {min_shm_free_inodes} required)",
        )
    mem = _linux_available_memory(
        meminfo_path=meminfo_path,
        cgroup_root=cgroup_root,
        self_cgroup_path=self_cgroup_path,
    )
    if mem is None:
        return None, "cannot read available memory"
    avail_bytes, avail_pct = mem
    if avail_bytes < min_mem_bytes or avail_pct < min_mem_percent:
        return (
            None,
            f"available memory {avail_bytes // (1 << 20)} MiB ({avail_pct:.1f}%) "
            f"below limit ({min_mem_bytes // (1 << 20)} MiB and {min_mem_percent:.0f}%)",
        )
    return shm_dir, None


def _chmod_tree_writable(root: Path) -> None:
    """Restore owner rwx strictly inside `root` without following symlinks so rmtree succeeds."""
    if root.is_symlink():
        return
    with contextlib.suppress(OSError):
        os.chmod(root, 0o700)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        for name in dirnames:
            p = dp / name
            if not p.is_symlink():
                with contextlib.suppress(OSError):
                    os.chmod(p, 0o700)
        for name in filenames:
            p = dp / name
            if not p.is_symlink():
                with contextlib.suppress(OSError):
                    os.chmod(p, 0o700)


def _remove_gate_dir(root: Path, owner_pid: int) -> None:
    """Remove only this run's own `gate-*` folder, tolerating read-only fixture dirs and forks."""
    if os.getpid() != owner_pid or root.is_symlink() or not root.exists():
        return
    try:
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
    min_shm_free_bytes: int = _SHM_MIN_FREE_BYTES,
    min_shm_free_inodes: int = _SHM_MIN_FREE_INODES,
    min_mem_bytes: int = _SHM_MIN_MEM_AVAILABLE_BYTES,
    min_mem_percent: float = _SHM_MIN_MEM_AVAILABLE_PERCENT,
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
        min_shm_free_bytes=min_shm_free_bytes,
        min_shm_free_inodes=min_shm_free_inodes,
        min_mem_bytes=min_mem_bytes,
        min_mem_percent=min_mem_percent,
    )
    root: Path | None = None
    if parent is not None:
        try:
            root = Path(tempfile.mkdtemp(prefix="gate-", dir=parent))
        except OSError as exc:
            reason = f"cannot create temp dir in {parent}: {exc}"
            parent = None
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
    # Every test gets a new HOME, so hk would fetch hk.pkl's hk-config pin again for each one (#1379).
    # xdist workers inherit the controller's directory.
    if not hasattr(config, "workerinput"):
        hk_cache = tempfile.TemporaryDirectory(prefix="hk-cache-")
        config.add_cleanup(hk_cache.cleanup)
        os.environ["HK_CACHE_DIR"] = hk_cache.name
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
    if request.node.get_closest_marker("real_home"):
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
    monkeypatch.setenv("MISE_DATA_DIR", _REAL_DATA)
    monkeypatch.setenv("MISE_CACHE_DIR", _REAL_CACHE)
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
