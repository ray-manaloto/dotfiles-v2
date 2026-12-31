"""Linux Trash retention for host:prune and the read-only trash-retention doctor check.

pc:trash reserves a name with its .trashinfo before placing the payload.
Keep that reservation live while claiming the payload. A private record pins the
selected object, metadata identity and deletion time before the first rename.
"""

import argparse
import ctypes
import errno
import fcntl
import fnmatch
import glob
import json
import os
import pwd
import re
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import time
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, suppress
from datetime import datetime
from functools import lru_cache
from io import TextIOWrapper
from urllib.parse import quote

# `python3 -I` leaves this folder off the path.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import research_save

DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
STAGE = ".prune-staging"
MIN_EPOCH = 946684800
MIN_CLOCK = 1_700_000_000
DAY = 86400
STAMP = re.compile(r"\.([0-9]{8}T[0-9]{6})\.[0-9]{9}([+-][0-9]{4})(?:\.[0-9]+)?\Z")
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}")
IDENTITY = r"[0-9]+:[0-9]+:-?[0-9]+"
CLAIM = re.compile(rf"v1 ({IDENTITY}) ({IDENTITY}|-) ([0-9]+)\n")
GATE_REMOTE_RE = re.compile(r"^gate-remote\.[A-Za-z0-9]{8}\Z")
DEPS_DIR = re.compile(r"/(?:\.venv|node_modules)(?:/|\Z)")
MAX_NAME_BYTES = 255
PROTECTED_SCRATCH_PATTERNS = (
    "wt-rescue.noindex",
    "wt-rescue*",
    "work-lead",
    "foreign-hook-removal",
    "agy-review-queue",
    "agentsview-rebuild",
    "research",
    "fix-herdr",
    "free-models",
    "lead-*",
    "plan-backup*",
    "_backups",
    "backups",
    "gate-slots",
    "codex-backup-*",
    "worktree-plan-archives-*",
    "*-backup",
    "*-backup-*",
    "backup-*",
    "*.bak",
    "*.bak.*",
    "*.bundle",
    "*.age",
    "*.key",
    "*.pem",
)
PROTECTED_DIR_NAMES = frozenset({".planning", "_backups"})
PROTECTED_FILE_NAMES = frozenset(
    {
        ".keep",
        ".retain",
        "age.txt",
        "id_ed25519",
        "id_rsa",
        "id_ecdsa",
        ".env",
        "mise.local.toml",
        "credentials.json",
        "auth.json",
    }
)
PROTECTED_FILE_SUFFIXES = (".bundle", ".age", ".pem", ".key", ".p12", ".pfx")
# Allowlist of safe Git config keys by section prefix (lower-case).
SAFE_GIT_CONFIG_KEYS: dict[str, frozenset[str]] = {
    "core": frozenset(
        {
            "repositoryformatversion",
            "filemode",
            "bare",
            "logallrefupdates",
            "ignorecase",
            "precomposeunicode",
            "symlinks",
            "eol",
            "autocrlf",
            "safecrlf",
            "commentchar",
        }
    ),
    "remote": frozenset({"url", "fetch", "push", "mirror", "tagopt", "pushurl"}),
    "branch": frozenset({"remote", "merge", "vscode-merge-base", "rebase"}),
    "init": frozenset({"defaultbranch"}),
    "fetch": frozenset({"prune", "prunetags"}),
    "push": frozenset({"default", "autosetupremote"}),
    "pull": frozenset({"rebase", "ff"}),
    "pack": frozenset({"threads", "window", "depth", "compression"}),
    "gc": frozenset({"auto"}),
    "user": frozenset({"name", "email"}),
}
REBUILDABLE_IGNORED_DIRS = (
    "node_modules/",
    ".venv/",
    "target/",
    "__pycache__/",
    ".pytest_cache/",
    ".ruff_cache/",
    ".mypy_cache/",
    ".cache/",
)
# A gate copy has these at any depth. `target` and `.cache` can also be ordinary folders there.
GATE_IGNORED_DIRS = (
    *(d for d in REBUILDABLE_IGNORED_DIRS if d not in ("target/", ".cache/")),
    ".rumdl_cache/",
    ".ryl_cache/",
)
SAFE_GIT_ARGS = (
    "--no-optional-locks",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.pager=cat",
    "-c",
    "diff.external=",
    "-c",
    "core.attributesFile=/dev/null",
)
CLEAN_GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")


def fail(message: str) -> None:
    sys.stderr.write(f"ERROR trash-retention: {message}\n")


def lookup(dfd: int | None, name: str) -> os.stat_result | None:
    """Only a vanished entry counts as missing. Report all other inspection errors."""
    if dfd is not None:
        try:
            return os.stat(name, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            return None
    return None


def identity(st: os.stat_result | None) -> str:
    return "-" if st is None else f"{st.st_dev}:{st.st_ino}:{st.st_mtime_ns}"


def _check_clock() -> float:
    now = time.time()
    if now < MIN_CLOCK:
        raise ValueError(
            "system clock before November 2023, refusing to calculate ages"
        )
    return now


def _retention_days(mode: str) -> int:
    days = os.environ.get("DOTFILES_TRASH_RETENTION_DAYS", "")
    if not re.fullmatch(r"[1-9][0-9]{0,4}", days) or int(days) > 36500:
        raise ValueError(
            "DOTFILES_TRASH_RETENTION_DAYS must be an integer from 1 to 36500"
        )
    return int(days) + (2 if mode == "check" else 0)


def _stop_cleanly_on_sigterm() -> None:
    """A caller's time limit ends us with SIGTERM: raise instead, so `_run_bounded` stops its child."""
    signal.signal(signal.SIGTERM, lambda signum, _frame: sys.exit(128 + signum))


def _run_bounded(
    argv: Sequence[str],
    *,
    timeout: float,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run *argv* in its own session and kill the entire process group on timeout."""
    proc = subprocess.Popen(
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=cwd,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGTERM)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            proc.poll()
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                break
            except PermissionError:
                break
            time.sleep(0.05)
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        with suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5.0)
        raise TimeoutError(f"command timed out after {timeout}s: {argv[0]}") from exc
    except (
        BaseException
    ):  # we are being stopped: the child's own session would outlive us
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        raise
    return subprocess.CompletedProcess(list(argv), proc.returncode, stdout, stderr)


def _move_noreplace_any(src_fd: int, src_name: str, dst_fd: int, dst_name: str) -> None:
    """Atomically rename *src_name* in *src_fd* to *dst_name* in *dst_fd* without overwriting."""
    src_raw = os.fsencode(src_name)
    dst_raw = os.fsencode(dst_name)
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        renameatx = getattr(libc, "renameatx_np", None)
        if renameatx is None:
            raise OSError(errno.ENOTSUP, "atomic no-replace rename unavailable")
        # RENAME_EXCL = 4 on macOS
        if renameatx(src_fd, src_raw, dst_fd, dst_raw, 4) == 0:
            return
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            raise FileExistsError(code, os.strerror(code), dst_name)
        if code in (errno.ENOSYS, errno.ENOTSUP):
            raise OSError(errno.ENOTSUP, "atomic no-replace rename unavailable")
        raise OSError(code, os.strerror(code), src_name)
    try:
        move = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise OSError(errno.ENOTSUP, "atomic no-replace rename unavailable") from exc
    if move(src_fd, src_raw, dst_fd, dst_raw, 1) != 0:  # RENAME_NOREPLACE
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            raise FileExistsError(code, os.strerror(code), dst_name)
        raise OSError(code, os.strerror(code), src_name)


def _stamp_now(now_ns: int | None = None) -> str:
    ns = time.time_ns() if now_ns is None else now_ns
    moment = datetime.fromtimestamp(ns // 1_000_000_000).astimezone()
    return f"{moment:%Y%m%dT%H%M%S}.{ns % 1_000_000_000:09d}{moment:%z}"


def _trash_dest_base(name: str, stamp: str, suffix_reserve: int = 16) -> str:
    """Truncate *name* by UTF-8 bytes so `<base>.<stamp>` plus collision and `.trashinfo` <= 255 bytes."""
    budget = MAX_NAME_BYTES - len(os.fsencode(f".{stamp}")) - suffix_reserve
    if budget < 1:
        budget = 1
    raw = os.fsencode(name)
    if len(raw) <= budget:
        return name
    trimmed = raw[:budget].decode("utf-8", errors="ignore")
    return trimmed or "entry"


def _free_bytes(fd: int) -> int | None:
    try:
        st = os.fstatvfs(fd)
        return st.f_bavail * (st.f_frsize or st.f_bsize)
    except OSError:
        return None


def _ensure_dir(stack: ExitStack, parent_fd: int, name: str, mode: int = 0o700) -> int:
    with suppress(FileExistsError):
        os.mkdir(name, mode, dir_fd=parent_fd)
    fd = directory(stack, name, parent_fd)
    if fd is None:
        raise OSError(errno.ENOENT, f"cannot create or open {name}")
    return fd


def _mac_date_added_batch(paths: list[str]) -> tuple[dict[str, int | None], str | None]:
    """When each path came into its folder, from getattrlist(2). Spotlight has no dates for ~/.Trash."""
    returned, added_time, nofollow = 0x80000000, 0x10000000, 1
    # struct attrlist: count, reserved, then the common, volume, folder, file and fork attributes.
    wanted = struct.pack("=HHIIIII", 5, 0, returned | added_time, 0, 0, 0, 0)
    libc = ctypes.CDLL(None, use_errno=True)
    results: dict[str, int | None] = {}
    for path in paths:
        # The answer: its length, five sets of returned attributes, then a struct timespec.
        buf = ctypes.create_string_buffer(40)
        size = ctypes.c_size_t(len(buf))
        if libc.getattrlist(os.fsencode(path), wanted, buf, size, nofollow):
            return {}, f"getattrlist failed: {os.strerror(ctypes.get_errno())}"
        common, epoch = struct.unpack_from("=I", buf, 4)[0], None
        if common & added_time:
            epoch = struct.unpack_from("=q", buf, 24)[0]
        results[path] = epoch if epoch is not None and epoch >= MIN_EPOCH else None
    return results, None


def _mac_deletion_epoch(
    name: str, added: int | None, sidecar_epoch: int | None
) -> int | None:
    """Later trustworthy epoch from the file system, verified sidecar, and STAMP suffix.

    Requires the file system's date or a verified identity-matched ScratchRetention sidecar so a
    creation-time suffix alone can never authorize deleting a newly trashed item.
    """
    times = [t for t in (added, sidecar_epoch) if t is not None and t >= MIN_EPOCH]
    if not times:
        return None
    suffix = STAMP.search(name)
    if suffix:
        with suppress(ValueError, OverflowError, OSError):
            val = int(
                datetime.strptime(suffix[1] + suffix[2], "%Y%m%dT%H%M%S%z").timestamp()
            )
            if val >= MIN_EPOCH:
                times.append(val)
    return max(times)


def _default_mac_trash_info_dir(home: str) -> str:
    xdg = os.environ.get("XDG_STATE_HOME", "")
    base = xdg if os.path.isabs(xdg) else os.path.join(home, ".local", "state")
    return os.path.join(base, "dotfiles-v2", "mac-trash-info")


def _entry_recent(st: os.stat_result) -> float:
    return max(st.st_mtime, st.st_ctime)


def _file_recent(st: os.stat_result, folder: str) -> float:
    """Each install links package cache files again, which renews ctime in every old copy."""
    shared = stat.S_ISREG(st.st_mode) and st.st_nlink > 1
    if shared and DEPS_DIR.search(f"/{folder}"):
        return st.st_mtime
    return _entry_recent(st)


def _folder_dates(fd: int) -> tuple[float, float]:
    st = os.fstat(fd)
    return st.st_mtime, st.st_ctime


def _trashed_later(
    name: str, item: os.stat_result, dir_fd: int, epoch: int, cutoff: float
) -> int:
    """The deletion date, or a later one if something was moved into this Trash folder since.

    `mv build ~/.Trash/build` puts the new folder inside the old one. Only the folder that takes it
    gets a new date. `rsync -a` sets the modification date back, but not the change date.
    """
    if epoch >= cutoff or not stat.S_ISDIR(item.st_mode):
        return epoch
    latest = time.time() + DAY  # a date in the far future says nothing
    errors: list[OSError] = []
    for _root, _dirs, _files, fd in os.fwalk(
        name, dir_fd=dir_fd, onerror=errors.append
    ):
        for changed in _folder_dates(fd):
            if cutoff <= changed <= latest:
                return int(changed)
    if errors:
        raise ValueError(f"unreadable subfolder ({errors[0].strerror})")
    return epoch


def _clean_git_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in list(env):
        if (
            key in CLEAN_GIT_ENV_DROP
            or key in ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS")
            or key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
        ):
            env.pop(key, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    return env


def _is_container() -> bool:
    return (
        os.path.exists("/.dockerenv")
        or os.path.exists("/run/.containerenv")
        or os.environ.get("container") == "docker"  # noqa: SIM112
    )


def _is_real_home(home: str) -> bool:
    try:
        pw_dir = pwd.getpwuid(os.getuid()).pw_dir
    except (KeyError, OSError):
        return False
    if not pw_dir:
        return False
    return os.path.realpath(home) == os.path.realpath(pw_dir)


def _open_shared_dir(stack: ExitStack, path: str) -> int | None:
    """Open a shared directory such as sticky /tmp (may be root-owned) without following symlinks."""
    try:
        fd = os.open(path, DIR)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise OSError(f"cannot open {path}: {exc.strerror}") from exc
    stack.callback(os.close, fd)
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode) or not os.access(".", os.R_OK | os.X_OK, dir_fd=fd):
        raise PermissionError(f"{path} must be a readable, searchable directory")
    return fd


@lru_cache(maxsize=65536)
def _same_case(path: str) -> str:
    """macOS opens one folder under names that differ in case or in how accents are stored."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())


def _path_matches_boundary(text: str, prefix: str) -> bool:
    """True when *prefix* equals *text* or is a path-boundary prefix of *text*."""
    if sys.platform == "darwin":
        text, prefix = _same_case(text), _same_case(prefix)
    norm_p = prefix.rstrip("/") or "/"
    if norm_p == "/":
        return text == "/"
    return text == norm_p or text.startswith(norm_p + "/")


def _cmdline_references_path(token: str, target: str) -> bool:
    """True when a command-line token or embedded shell string references *target* at a boundary."""
    if not token or "/" not in token:
        return False
    for sub in re.split(r"""[\s'"`;&|()<>:,]+""", token):
        if not sub:
            continue
        candidates = (sub, sub.split("=", 1)[1]) if "=" in sub else (sub,)
        for part in candidates:
            if part.startswith("/") and _path_matches_boundary(part, target):
                return True
    # The split loses a path that itself holds a space or another separator: search the whole text.
    if sys.platform == "darwin":
        token, target = _same_case(token), _same_case(target)
    path = re.escape(target.rstrip("/") or "/")
    edge = r"""\s'"`;&|()<>:,"""
    whole = re.compile(rf"(?<![^{edge}=]){path}(?![^{edge}/])")
    # A shell command may write a space as `\ `.
    return any(whole.search(t) for t in (token, re.sub(r"\\(.)", r"\1", token)))


def _is_protected_scratch_name(name: str) -> bool:
    low = name.lower()
    return any(fnmatch.fnmatchcase(low, pat) for pat in PROTECTED_SCRATCH_PATTERNS)


def _dangling_worktree_gitdir(slug_path: str) -> str | None:
    """Missing gitdir path when *slug_path*/.git is a regular gitfile pointing nowhere."""
    git_path = os.path.join(slug_path, ".git")
    with suppress(OSError, ValueError):
        if not stat.S_ISREG(os.lstat(git_path).st_mode):
            return None
        with open(git_path, encoding="utf-8", errors="replace") as fh:
            first = fh.read(4096).splitlines()
        if first and first[0].startswith("gitdir:"):
            raw = first[0].removeprefix("gitdir:").strip()
            target = os.path.normpath(os.path.join(slug_path, raw)) if raw else ""
            if target:
                try:
                    os.lstat(target)
                except FileNotFoundError:
                    return target
    return None


def _collect_worktrees(
    home: str, repos_root: str | None = None
) -> tuple[set[str], list[str]]:
    """Collect realpaths of all registered git worktrees; return (paths, probe_errors)."""
    roots: list[str] = []
    if repos_root is not None:
        rr = repos_root
    else:
        rr = os.environ.get("DOTFILES_REPOS_ROOT") or os.path.join(
            home, "dev", "github"
        )
    if rr and os.path.isdir(rr):
        try:
            for owner in os.scandir(rr):
                if not owner.is_dir(follow_symlinks=False):
                    continue
                for repo in os.scandir(owner.path):
                    if repo.is_dir(follow_symlinks=False) and os.path.lexists(
                        os.path.join(repo.path, ".git")
                    ):
                        roots.append(repo.path)
        except OSError as exc:
            return set(), [f"cannot scan repos root {rr}: {exc}"]
    v2 = os.environ.get("DOTFILES_V2_ROOT", "")
    if v2 and os.path.lexists(os.path.join(v2, ".git")):
        roots.append(v2)
    worktrees: set[str] = set()
    errors: list[str] = []
    if repos_root is None:
        wt_roots: list[str] = [
            os.environ.get("DOTFILES_WORKTREE_ROOT")
            or os.path.join(home, "dev", "worktrees.noindex")
        ]
        if _is_container() and _is_real_home(home):
            wt_roots.append("/build/worktrees")
            if os.path.lexists(os.path.join("/workspace", ".git")):
                roots.append("/workspace")
        seen_wt_roots: set[str] = set()
        for wt_root in wt_roots:
            if not wt_root or not os.path.isdir(wt_root):
                continue
            wt_real = os.path.realpath(wt_root)
            if wt_real in seen_wt_roots:
                continue
            seen_wt_roots.add(wt_real)
            try:
                for owner in os.scandir(wt_root):
                    if not owner.is_dir(follow_symlinks=False):
                        continue
                    for slug in os.scandir(owner.path):
                        if slug.is_dir(follow_symlinks=False) and os.path.lexists(
                            os.path.join(slug.path, ".git")
                        ):
                            missing_gd = _dangling_worktree_gitdir(slug.path)
                            if missing_gd is not None:
                                sys.stderr.write(
                                    f"WARN trash-retention: skipping dangling worktree gitfile {slug.path} (missing gitdir {missing_gd})\n"
                                )
                                worktrees.add(os.path.normpath(slug.path))
                                worktrees.add(os.path.realpath(slug.path))
                                continue
                            roots.append(slug.path)
            except OSError as exc:
                errors.append(f"cannot scan worktree root {wt_root}: {exc}")
    # Deduplicate by resolved path.
    seen: set[str] = set()
    unique_roots: list[str] = []
    for r in roots:
        rp = os.path.realpath(r)
        if rp not in seen:
            seen.add(rp)
            unique_roots.append(r)

    env = _clean_git_env()
    for repo in unique_roots:
        try:
            proc = _run_bounded(
                [
                    "git",
                    *SAFE_GIT_ARGS,
                    "-C",
                    repo,
                    "worktree",
                    "list",
                    "--porcelain",
                    "-z",
                ],
                timeout=15.0,
                env=env,
            )
        except (OSError, TimeoutError) as exc:
            errors.append(f"git worktree list failed for {repo}: {exc}")
            continue
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip().splitlines()
            errors.append(
                f"git worktree list exited {proc.returncode} for {repo}: "
                f"{detail[-1] if detail else 'error'}"
            )
            continue
        for record in proc.stdout.split("\0\0"):
            if not record:
                continue
            first = record.split("\0", 1)[0]
            if first.startswith("worktree "):
                wt_path = first.removeprefix("worktree ")
                if os.path.isabs(wt_path):
                    worktrees.add(os.path.normpath(wt_path))
                    worktrees.add(os.path.realpath(wt_path))
    return worktrees, errors


def _collect_linux_proc_paths() -> tuple[list[tuple[str, str]], list[str]]:
    """Return ([(pid, abs_path_or_token), ...], errors) for own-UID processes and Unix sockets."""
    uid = os.getuid()
    uid_str = str(uid)
    self_pid = str(os.getpid())
    try:
        entries = list(os.scandir("/proc"))
    except OSError as exc:
        return [], [f"cannot read /proc: {exc}"]
    refs: list[tuple[str, str]] = []
    errors: list[str] = []
    saw_readable_proc = False
    saw_other_own_proc = False
    for entry in entries:
        if not entry.name.isdecimal() or entry.name == self_pid:
            continue
        pid_dir = entry.path
        try:
            pid_uid = os.lstat(pid_dir).st_uid
        except OSError:
            continue
        if pid_uid != uid:
            matched_uid = False
            with (
                suppress(FileNotFoundError, PermissionError, OSError),
                open(f"{pid_dir}/status", encoding="utf-8", errors="replace") as sfh,
            ):
                for sline in sfh:
                    if sline.startswith("Uid:"):
                        matched_uid = uid_str in sline.split()[1:]
                        break
            if not matched_uid:
                continue
        saw_other_own_proc = True
        for field in ("cwd", "exe"):
            with suppress(FileNotFoundError, PermissionError, OSError):
                target = os.readlink(f"{pid_dir}/{field}")
                target = target.removesuffix(" (deleted)")
                if target.startswith("/"):
                    refs.append((entry.name, target))
                    saw_readable_proc = True
        with (
            suppress(FileNotFoundError, PermissionError, OSError),
            os.scandir(f"{pid_dir}/fd") as fd_it,
        ):
            for fd_entry in fd_it:
                with suppress(FileNotFoundError, PermissionError, OSError):
                    target = os.readlink(fd_entry.path).removesuffix(" (deleted)")
                    if target.startswith("/"):
                        refs.append((entry.name, target))
                        saw_readable_proc = True
        with (
            suppress(FileNotFoundError, PermissionError, OSError),
            open(f"{pid_dir}/maps", encoding="utf-8", errors="replace") as fh,
        ):
            for line in fh:
                parts = line.split(None, 5)
                if len(parts) == 6:
                    mapped = parts[5].strip().removesuffix(" (deleted)")
                    if mapped.startswith("/"):
                        refs.append((entry.name, mapped))
        with suppress(FileNotFoundError, PermissionError, OSError):
            with open(f"{pid_dir}/cmdline", "rb") as fh:
                raw_cmd = fh.read(65536)
            for chunk in raw_cmd.split(b"\0"):
                if not chunk:
                    continue
                token = os.fsdecode(chunk)
                if "/" in token:
                    refs.append((entry.name, token))
    # Bound Unix domain sockets appear in /proc/<pid>/fd as socket:[inode], not paths.
    try:
        with open("/proc/net/unix", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split(None, 7)
                if len(parts) >= 8 and parts[7].startswith("/"):
                    refs.append(("unix-socket", parts[7].strip()))
    except OSError as exc:
        errors.append(f"cannot read /proc/net/unix: {exc}")
    if saw_other_own_proc and not saw_readable_proc:
        errors.append("Linux /proc returned no readable process paths")
    elif not saw_other_own_proc:
        try:
            os.readlink("/proc/self/cwd")
        except OSError as exc:
            errors.append(f"cannot read /proc/self/cwd: {exc}")
    return refs, errors


def _decode_lsof_path(raw: str) -> str:
    """Decode \\xNN escapes emitted by lsof for non-ASCII paths (fail on invalid UTF-8)."""
    if "\\x" not in raw:
        return raw
    out = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        if raw[i] == "\\" and i + 3 < n and raw[i + 1] == "x":
            hex_part = raw[i + 2 : i + 4]
            try:
                out.append(int(hex_part, 16))
                i += 4
                continue
            except ValueError as exc:
                raise ValueError(f"invalid lsof escape \\x{hex_part}") from exc
        out.extend(raw[i].encode("utf-8"))
        i += 1
    return out.decode("utf-8")


def _collect_mac_proc_paths() -> tuple[list[tuple[str, str]], list[str]]:
    """Return ([(pid, abs_path_or_token), ...], errors) via lsof (UTF-8) and ps -ww on macOS."""
    uid = str(os.getuid())
    self_pid = str(os.getpid())
    refs: list[tuple[str, str]] = []
    errors: list[str] = []
    lsof_env = {**os.environ, "LC_ALL": os.environ.get("LC_ALL") or "en_US.UTF-8"}
    try:
        # Field selector for NUL-delimited pid and path names (split to keep typos quiet).
        lsof_fields = "-F0" + "p" + "n"
        lsof_proc = _run_bounded(
            ["lsof", "-nP", "-a", "-u", uid, lsof_fields],
            timeout=30.0,
            env=lsof_env,
        )
    except (OSError, TimeoutError) as exc:
        errors.append(f"lsof failed: {exc}")
    else:
        lsof_err = lsof_proc.stderr.strip()
        if lsof_proc.returncode != 0 or lsof_err:
            errors.append(
                f"lsof exited {lsof_proc.returncode}: {lsof_err or 'incomplete listing'}"
            )
        else:
            pid = ""
            saw_lsof_path = False
            for field in lsof_proc.stdout.split("\0"):
                field = field.lstrip("\n")
                if field.startswith("p"):
                    pid = field[1:]
                elif field.startswith("n/") and pid and pid != self_pid:
                    try:
                        decoded = _decode_lsof_path(field[1:])
                    except (UnicodeDecodeError, ValueError) as exc:
                        errors.append(f"undecodable lsof path: {exc}")
                        break
                    refs.append((pid, decoded))
                    saw_lsof_path = True
            if not saw_lsof_path and not errors:
                errors.append("lsof returned no open process paths")
    try:
        ps_proc = _run_bounded(
            ["ps", "-ww", "-U", uid, "-o", "pid=,args="], timeout=10.0
        )
    except (OSError, TimeoutError) as exc:
        errors.append(f"ps failed: {exc}")
    else:
        if ps_proc.returncode != 0 or not ps_proc.stdout.strip():
            errors.append(f"ps exited {ps_proc.returncode}: {ps_proc.stderr.strip()}")
        else:
            for line in ps_proc.stdout.splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) != 2 or parts[0] == self_pid:
                    continue
                pid, args = parts
                if "/" in args:
                    refs.append((pid, args))  # unsplit: a path may hold spaces
    return refs, errors


def _lease_group_live(pgid: int, started: str | None) -> bool:
    """True while *pgid* has a non-zombie member (fail closed when ps fails)."""
    selector = "-g" if sys.platform == "darwin" else "-s"
    observer = str(os.getpid())
    try:
        out = _run_bounded(
            [
                "ps",
                selector,
                str(pgid),
                "-p",
                observer,
                "-o",
                "pid=,pgid=,stat=,lstart=",
            ],
            timeout=10.0,
        )
    except (OSError, TimeoutError):
        return True
    if out.returncode != 0 or out.stderr or not out.stdout.strip():
        return True
    saw_observer = False
    live = False
    for line in out.stdout.splitlines():
        fields = line.split(None, 3)
        if len(fields) < 4 or not fields[0].isdecimal() or not fields[1].isdecimal():
            return True
        if fields[0] == observer:
            saw_observer = True
        if fields[1] != str(pgid):
            continue
        if (
            started is not None
            and fields[0] == str(pgid)
            and " ".join(fields[3].split()) != " ".join(started.split())
        ):
            return False
        if not fields[2].startswith("Z"):
            live = True
    return True if not saw_observer else live


def _read_lease(path: str) -> object:
    """One lease record; one without a process group yet is starting and gets a second read."""
    for attempt in range(2):
        with open(path, encoding="utf-8") as fh:
            rec = json.load(fh)
        if attempt or not isinstance(rec, dict) or rec.get("pgid") != 0:
            break
        time.sleep(0.5)
    return rec


def _collect_lease_paths(
    lease_dir: str,
) -> tuple[list[tuple[str, str]], dict[str, str], list[str]]:
    """Return (path_refs, worktree_inodes_to_lease_id, errors) for live leases."""
    try:
        entries = sorted(os.scandir(lease_dir), key=lambda e: e.name)
    except FileNotFoundError:
        return [], {}, []
    except OSError as exc:
        return [], {}, [f"cannot scan lease dir {lease_dir}: {exc}"]
    refs: list[tuple[str, str]] = []
    inodes: dict[str, str] = {}
    errors: list[str] = []
    for entry in entries:
        if not entry.name.endswith(".json"):
            continue
        try:
            rec = _read_lease(entry.path)
        except (OSError, ValueError) as exc:
            if isinstance(exc, FileNotFoundError) and not os.path.lexists(entry.path):
                continue  # it ended after the folder was listed
            errors.append(f"unreadable lease record {entry.name}: {exc}")
            continue
        if not isinstance(rec, dict):
            errors.append(f"invalid lease record {entry.name}: expected JSON object")
            continue
        lease_id = str(rec.get("id") or entry.name.removesuffix(".json"))
        pgid = rec.get("pgid")
        started = rec.get("started")
        if type(pgid) is not int or pgid <= 0:
            errors.append(f"invalid lease record {entry.name}: missing pgid")
            continue
        if not _lease_group_live(pgid, started if isinstance(started, str) else None):
            continue
        for key in ("cwd", "log"):
            val = rec.get(key)
            if isinstance(val, str) and os.path.isabs(val):
                refs.append((lease_id, val))
        # tasks/py/lease.py writes "command"; older/synthetic records may write "cmd".
        for key in ("command", "cmd"):
            cmd = rec.get(key)
            if isinstance(cmd, str):
                try:
                    tokens = shlex.split(cmd)
                except ValueError:
                    tokens = cmd.split()
                for tok in tokens:
                    if "/" in tok:
                        refs.append((lease_id, tok))
            elif isinstance(cmd, list):
                for tok in cmd:
                    if isinstance(tok, str) and "/" in tok:
                        refs.append((lease_id, tok))
        worktrees = rec.get("worktrees")
        if isinstance(worktrees, list):
            for wt in worktrees:
                if isinstance(wt, str):
                    if re.fullmatch(r"[0-9]+:[0-9]+", wt):
                        inodes.setdefault(wt, lease_id)
                    elif os.path.isabs(wt):
                        refs.append((lease_id, wt))
                elif isinstance(wt, dict):
                    p = wt.get("path")
                    if isinstance(p, str) and os.path.isabs(p):
                        refs.append((lease_id, p))
    return refs, inodes, errors


def _is_missing(path: str) -> bool:
    """False for a dangling link; a permission error is raised, os.path.exists would hide it."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    return False


# An engine that does not answer keeps every entry at once, but fails the run only after this long (owner, #1773).
ENGINE_GRACE_DAYS = 3
# Contexts that name an engine on another computer. From a Mac they are not asked: its folders are not ours.
OTHER_COMPUTERS = ("pc",)
# Only an address that starts with one of these is printed, and then without its user part.
ADDRESS_SCHEMES = ("tcp", "ssh", "unix", "npipe", "fd", "http", "https")
# Where a Linux daemon keeps its data, from a package or from the snap.
DAEMON_DATA = ("/var/lib/docker", "/var/snap/docker")
# A daemon whose data folder was moved leaves only these.
DAEMON_SIGNS = (
    "/usr/bin/dockerd",
    "/usr/sbin/dockerd",
    "/usr/local/bin/dockerd",
    "/etc/docker/daemon.json",
)


def _known_sockets() -> list[str]:
    """Where engines put their socket. One that is there names an engine, as a context does."""
    home = os.path.expanduser("~")
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    spots = [
        "/var/run/docker.sock",
        f"{home}/.docker/run/docker.sock",
        f"{home}/.docker/desktop/docker.sock",
        f"{home}/.orbstack/run/docker.sock",
        f"{home}/.rd/docker.sock",
        f"{runtime}/docker.sock",
    ]
    for base in (f"{home}/.colima", f"{home}/.config/colima"):
        spots += [
            f"{base}/docker.sock",
            *glob.glob(f"{glob.escape(base)}/*/docker.sock"),
        ]
    return [spot for spot in spots if not _is_missing(spot)]


def _engine_traces() -> list[str]:
    """Anything that points at an engine, for a machine without the `docker` command."""
    traces = [
        f"{v} is set" for v in ("DOCKER_HOST", "DOCKER_CONTEXT") if os.environ.get(v)
    ]
    usual = os.path.expanduser("~/.docker")
    for folder in sorted({usual, os.environ.get("DOCKER_CONFIG") or usual}):
        meta = os.path.join(folder, "contexts", "meta")
        if not _is_missing(meta) and os.listdir(meta):
            traces.append(meta)
    data = ["~/.orbstack", "~/.colima", "~/.config/colima", "~/.rd"]
    if sys.platform == "linux":
        data += [*DAEMON_DATA, *DAEMON_SIGNS, "~/.local/share/docker"]
    spots = map(os.path.expanduser, data)
    return traces + _known_sockets() + [s for s in spots if not _is_missing(s)]


def _context_configs() -> list[list[str]]:
    """docker's first arguments for each folder that can hold contexts."""
    other = os.environ.get("DOCKER_CONFIG", "")
    usual = os.path.expanduser("~/.docker")
    if other and os.path.realpath(other) != os.path.realpath(usual):
        return [[], ["--config", other]]
    return [[]]


def _shown(end: str) -> str:
    """An engine's address as it may be printed: never with a user or a password."""
    scheme, _, rest = end.partition("://")
    if scheme == "unix":
        return end
    host = re.split(r"[/?#]", rest.rpartition("@")[2])[0]
    return f"{scheme}://{host}"


def _endpoint_key(end: str) -> str:
    """One name per engine: two contexts can reach a socket by different paths."""
    if end.startswith("unix:///"):
        return os.path.realpath(end.removeprefix("unix://"))
    return end


TLS_SETTINGS = ("DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "DOCKER_CONFIG")


def _docker_engines(env: dict[str, str]) -> list[tuple[str, list[str], dict[str, str]]]:
    """Every engine this machine names, each of which must answer: what to call it, how docker asks it, its settings.

    A context is asked by its name, so that its TLS settings are used.
    """
    show = "{{.Name}} {{.DockerEndpoint}}"
    named: list[tuple[str, str, list[str], dict[str, str]]] = []
    listed_contexts = set()
    for config in _context_configs():
        argv = ["docker", *config, "context", "ls", "--format", show]
        listed = _run_bounded(argv, timeout=10.0, env=env)
        if listed.returncode != 0:
            raise ValueError("docker context ls failed")
        rows = [line.partition(" ") for line in listed.stdout.split("\n") if line]
        if "default" not in (name for name, _, _ in rows):
            raise ValueError("docker context ls does not list `default`")
        for name, _, end in rows:
            if not end:
                raise ValueError(f"context {name!r} has no address")
            listed_contexts.add((name, end))
            other = name in OTHER_COMPUTERS and end.startswith("ssh://")
            if not (other and sys.platform == "darwin"):
                args = [*config, "--context", name]
                named.append((end, f"context {name!r}", args, {}))
    # The macOS VM has only the command: docker lists its built-in `default` whether or not an engine exists. That alone,
    # with no trace of an engine (no socket file or link either, no DOCKER_HOST or DOCKER_CONTEXT), is no connection.
    # macOS only: on Linux a stopped daemon with a moved data folder leaves no trace either.
    built_in = {("default", "unix:///var/run/docker.sock")}
    if (
        sys.platform == "darwin"
        and listed_contexts == built_in
        and not _engine_traces()
    ):
        return []
    context = os.environ.get("DOCKER_CONTEXT")
    if context and context not in (name for name, _ in listed_contexts):
        raise ValueError(f"DOCKER_CONTEXT names {context!r}, which is not listed")
    if host := os.environ.get("DOCKER_HOST", ""):
        end = host if "://" in host else f"tcp://{host}"
        scheme, separator, _ = host.partition("://")
        readable = bool(separator) and scheme in ADDRESS_SCHEMES
        label = (
            f"DOCKER_HOST {_shown(end)}"
            if readable
            else "DOCKER_HOST (set, its address is not shown)"
        )
        tls = {k: os.environ[k] for k in TLS_SETTINGS if k in os.environ}
        named.append((end, label, ["--host", end], tls if "tcp://" in end else {}))
    for sock in _known_sockets():
        end = f"unix://{sock}"
        named.append((end, f"socket {sock}", ["--host", end], {}))
    engines: dict[str, tuple[str, list[str], dict[str, str]]] = {}
    for end, label, args, settings in named:
        key = _endpoint_key(end)
        # DOCKER_HOST replaces a context on its address only when its settings turn TLS on.
        tls_on = settings.get("DOCKER_TLS") or settings.get("DOCKER_TLS_VERIFY")
        if tls_on or key not in engines:
            engines[key] = (label, args, settings)
    return list(engines.values())


def _docker_inspect(
    docker: list[str],
    kind: str,
    ls: list[str],
    name: str,
    show: str,
    env: dict[str, str],
) -> list[str] | None:
    """Return the output lines of `inspect` for everything that *ls* lists, None if the list fails."""
    for _attempt in range(2):  # one that ends after the list makes `inspect` fail
        listed = _run_bounded([*docker, *ls], timeout=10.0, env=env)
        if listed.returncode != 0:
            return None
        ids = listed.stdout.split()
        if not all(re.fullmatch(name, i) for i in ids):
            raise ValueError(f"unusable {kind} list")
        lines: list[str] = []
        for n in range(0, len(ids), 100):
            argv = [*docker, kind, "inspect", "--format", show, *ids[n : n + 100]]
            answer = _run_bounded(argv, timeout=10.0, env=env)
            if answer.returncode != 0:
                break
            lines += filter(None, answer.stdout.split("\n"))
        else:
            return lines
    raise ValueError(f"docker {kind} inspect failed twice")


def _docker_sources(docker: list[str], env: dict[str, str]) -> list[str] | None:
    """Every folder that containers and volumes of one engine name, None if it does not answer."""
    show = '{{range .Mounts}}{{if eq .Type "bind"}}{{json .Source | println}}{{end}}{{end}}'
    ls = ["ps", "-aq", "--no-trunc"]
    mounts = _docker_inspect(docker, "container", ls, "[0-9a-f]{64}", show, env)
    if mounts is None:
        return None
    sources = [json.loads(line) for line in mounts]
    ls = ["volume", "ls", "-q"]
    show = '{"Driver":{{json .Driver}},"Options":{{json .Options}}}'
    volumes = _docker_inspect(docker, "volume", ls, "[^-].*", show, env)
    if volumes is None:
        raise ValueError("docker volume ls failed")
    for volume in map(json.loads, volumes):
        if not isinstance(volume, dict) or not {"Driver", "Options"} <= volume.keys():
            raise ValueError("unreadable volume")
        options = volume["Options"]
        if not isinstance(options, dict | None):
            raise ValueError("unreadable volume options")
        # A bind has its folder in `device`, an overlay has several in `o` (`lowerdir=/a:/b`).
        # A path after a host (`nas:/x`, NFS also `:/`) lies on another machine.
        for value in map(str, (options or {}).values()):
            value = re.sub(r"(^|,)subvol=[^,]*", "", value)  # a path inside the volume
            fields = [f for f in re.split("[,=]", value) if f.startswith("/")]
            whole = [value] if value.startswith("/") else []
            found = whole + [p for f in fields for p in f.split(":") if p[:1] == "/"]
            # A plugin's bare `/` is the top folder of its server, not of this machine.
            sources += [p for p in found if p != "/" or volume["Driver"] == "local"]
    return sources


def _collect_docker_binds() -> tuple[set[str], str | None]:
    """Return (folders that containers or volumes of this machine's engines mount, probe error)."""
    if shutil.which("docker") is None:
        try:
            left = _engine_traces()
        except OSError as exc:
            return set(), str(exc)
        found = f"{', '.join(left)} but no docker command"
        return set(), found if left else None
    # As in maintenance-containers.sh: DOCKER_HOST or DOCKER_CONTEXT may name another machine.
    env = {k: v for k, v in os.environ.items() if not k.startswith("DOCKER_")}
    binds: set[str] = set()
    try:
        sources: list = []
        for label, args, settings in _docker_engines(env):
            try:
                more = _docker_sources(["docker", *args], {**env, **settings})
                if not all(
                    isinstance(s, str) and s.startswith("/") for s in more or []
                ):
                    raise ValueError("unreadable mount source")
            except (OSError, ValueError) as exc:
                raise ValueError(f"{label}: {exc}") from exc
            if more is None:
                raise ValueError(f"docker ps failed for {label}")
            sources += more
        for source in sources:
            # Docker Desktop may name a folder of the Mac below /host_mnt.
            for path in (source, re.sub(r"^/host_mnt(?=/|$)", "", source) or "/"):
                binds.update((os.path.normpath(path), os.path.realpath(path)))
    except (OSError, ValueError) as exc:
        return set(), str(exc)
    return binds, None


def _git_config_unsafe_reason(config_path: str) -> str | None:
    """Allowlist-validate a repo's local Git config; keep anything unreadable or outside allowlist."""
    try:
        with open(config_path, encoding="utf-8", errors="replace") as fh:
            content = fh.read(131072)
    except OSError as exc:
        return f"unreadable git config ({exc})"
    if len(content) >= 131072:
        return "oversized git config"
    section = ""
    for lineno, line in enumerate(content.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if stripped.startswith("["):
            match = re.fullmatch(r'\[\s*([A-Za-z0-9-]+)(?:\s+"[^"]*")?\s*\]', stripped)
            if not match:
                return f"unrecognized git config section at line {lineno}"
            section = match.group(1).lower()
            if section not in SAFE_GIT_CONFIG_KEYS:
                return f"git config defines non-allowlisted section ({section})"
            continue
        if "=" not in stripped:
            return (
                f"git config defines valueless or unrecognized entry at line {lineno}"
            )
        key = stripped.split("=", 1)[0].strip().lower()
        allowed = SAFE_GIT_CONFIG_KEYS.get(section)
        if not allowed or key not in allowed:
            return f"git config defines non-allowlisted key ({section}.{key})"
    return None


def _is_rebuildable_ignored_line(line: str, is_gate: bool = False) -> bool:
    if not line.startswith("!! "):
        return False
    rel = line[3:].strip().strip('"')
    return any(
        rel == prefix.rstrip("/") or rel.startswith(prefix)
        for prefix in REBUILDABLE_IGNORED_DIRS
    ) or (is_gate and any(f"/{name}" in f"/{rel}" for name in GATE_IGNORED_DIRS))


def _gate_head(repo_path: str, git_prefix: list[str], env: dict[str, str]) -> str:
    """Commit that the gate checked in *repo_path*, "" unless its result names exactly HEAD."""
    result = os.path.join(os.path.dirname(repo_path), "results", "result.txt")
    try:
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        with os.fdopen(
            os.open(result, flags), encoding="utf-8", errors="replace"
        ) as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return ""
            heads = re.findall(r"^head=(.*)$", fh.read(131072), re.MULTILINE)
        head = _run_bounded([*git_prefix, "rev-parse", "HEAD"], timeout=15.0, env=env)
    except OSError:
        return ""
    usable = head.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}\n", head.stdout)
    return heads[0] if usable and heads == [head.stdout.strip()] else ""


def _git_repo_reason(
    repo_path: str,
    git_entry: str,
    git_is_dir: bool,
    *,
    is_bare: bool = False,
    is_gate: bool = False,
) -> str | None:
    """Return a keep reason when *repo_path* is linked, unsafe, dirty, ignored, stashed, unpushed, or unreadable.

    With *is_gate* it is the checkout of a finished gate copy: the commit it checked counts as pushed.
    """
    git_dir = git_entry
    if not git_is_dir:
        try:
            with open(git_entry, encoding="utf-8", errors="replace") as fh:
                content = fh.read(4096).strip()
        except OSError as exc:
            return f"unreadable .git file ({exc})"
        if not content.startswith("gitdir:"):
            return "unrecognized .git file"
        gitdir = content.removeprefix("gitdir:").strip()
        if "/worktrees/" in gitdir or "\\worktrees\\" in gitdir:
            return "linked git worktree"
        git_dir = gitdir if os.path.isabs(gitdir) else os.path.join(repo_path, gitdir)
    for extra in ("config.worktree", "commondir"):
        if os.path.lexists(os.path.join(git_dir, extra)):
            return f"git repo has {extra}"
    wt_dir = os.path.join(git_dir, "worktrees")
    if os.path.lexists(wt_dir):
        try:
            with os.scandir(wt_dir) as wt_it:
                if any(wt_it):
                    return "git repo has linked worktrees"
        except OSError as exc:
            return f"git repo worktrees unreadable ({exc.strerror})"
    modules_dir = os.path.join(git_dir, "modules")
    if os.path.lexists(modules_dir):
        return "git repo has submodules"
    if not is_bare and os.path.lexists(os.path.join(repo_path, ".gitmodules")):
        return "git repo has .gitmodules"
    cfg_path = os.path.join(git_dir, "config")
    if os.path.lexists(cfg_path):
        unsafe = _git_config_unsafe_reason(cfg_path)
        if unsafe:
            return unsafe
    env = _clean_git_env()
    git_prefix = (
        ["git", *SAFE_GIT_ARGS, "--git-dir", repo_path]
        if is_bare
        else ["git", *SAFE_GIT_ARGS, "-C", repo_path]
    )
    gate_head = [_gate_head(repo_path, git_prefix, env)] if is_gate else []
    if gate_head == [""]:
        return "no usable head= line in the gate result"
    if not is_bare:
        try:
            st_proc = _run_bounded(
                [
                    *git_prefix,
                    "status",
                    "--porcelain=v1",
                    "--untracked-files=normal",
                    "--ignored=matching",
                    "--ignore-submodules=all",
                ],
                timeout=15.0,
                env=env,
            )
        except (OSError, TimeoutError) as exc:
            return f"git status failed ({exc})"
        if st_proc.returncode != 0:
            return f"git status exited {st_proc.returncode}"
        for sline in st_proc.stdout.splitlines():
            if not sline.strip():
                continue
            if sline.startswith("!! "):
                if not _is_rebuildable_ignored_line(sline, is_gate):
                    return "git-ignored local file present"
            else:
                return "uncommitted git work"
        try:
            ls_proc = _run_bounded(
                [*git_prefix, "ls-files", "-v", "-z"], timeout=15.0, env=env
            )
        except (OSError, TimeoutError) as exc:
            return f"git ls-files failed ({exc})"
        if ls_proc.returncode != 0:
            return f"git ls-files exited {ls_proc.returncode}"
        # Lowercase is assume-unchanged, S is skip-worktree: `git status` shows no change in either.
        if any(e[:1] == "S" or e[:1].islower() for e in ls_proc.stdout.split("\0")):
            return "files hidden from git status (assume-unchanged or skip-worktree)"
        try:
            stash_proc = _run_bounded(
                [*git_prefix, "stash", "list"], timeout=15.0, env=env
            )
        except (OSError, TimeoutError) as exc:
            return f"git stash check failed ({exc})"
        if stash_proc.returncode != 0:
            return f"git stash check exited {stash_proc.returncode}"
        if stash_proc.stdout.strip():
            return "git stash present"
    checks = (
        (
            [
                *git_prefix,
                "log",
                "--all",
                "--reflog",
                "--not",
                "--remotes",
                *gate_head,
                "--oneline",
                "-n",
                "1",
            ],
            "unpushed git commit",
        ),
    )
    for argv, reason in checks:
        try:
            proc = _run_bounded(argv, timeout=15.0, env=env)
        except (OSError, TimeoutError) as exc:
            return f"git check failed ({exc})"
        if proc.returncode != 0:
            return f"git check exited {proc.returncode}"
        if proc.stdout.strip():
            return reason
    try:
        head_proc = _run_bounded(
            [*git_prefix, "rev-parse", "--verify", "--quiet", "HEAD"],
            timeout=15.0,
            env=env,
        )
    except (OSError, TimeoutError) as exc:
        return f"git HEAD check failed ({exc})"
    if head_proc.returncode == 0:
        try:
            log_head = _run_bounded(
                [
                    *git_prefix,
                    "log",
                    "HEAD",
                    "--not",
                    "--remotes",
                    *gate_head,
                    "--oneline",
                    "-n",
                    "1",
                ],
                timeout=15.0,
                env=env,
            )
        except (OSError, TimeoutError) as exc:
            return f"git HEAD log failed ({exc})"
        if log_head.returncode != 0:
            return f"git HEAD log exited {log_head.returncode}"
        if log_head.stdout.strip():
            return "unpushed git HEAD commit"
    elif head_proc.returncode != 1:
        return f"git HEAD check exited {head_proc.returncode}"
    return None


def _default_lease_dir(home: str) -> str:
    override = os.environ.get("LEASE_STATE_DIR", "").strip()
    if override:
        return override
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = os.path.expanduser(xdg) if xdg else os.path.join(home, ".local", "state")
    return os.path.join(base, "dotfiles-v2", "leases")


def _default_cache_dir(home: str) -> str:
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    return os.path.expanduser(xdg) if xdg else os.path.join(home, ".cache")


def _research_root(home: str) -> str:
    """Where saved files go: outside every folder that the cleanup empties."""
    raw = os.environ.get("DOTFILES_RESEARCH_DIR", "").strip()
    if not raw:
        if _is_container() and _is_real_home(home):
            # A container can be recreated; its /build volume survives that.
            with open("/proc/self/mountinfo", encoding="utf-8") as mounts:
                if not any(line.split()[4] == "/build" for line in mounts):
                    raise research_save.SaveError("no /build volume to save to")
            raw = "/build/research/saved"
        else:
            raw = os.path.join(home, "dev", "saved-research.noindex", "cleanup")
    if not os.path.isabs(raw):
        raise research_save.SaveError("DOTFILES_RESEARCH_DIR is not absolute")
    return raw


def _in_a_trash(path: str) -> bool:
    flags = re.IGNORECASE if sys.platform == "darwin" else 0
    trash = re.compile(r"\.Trash(es|-[0-9]+)?|Trash", flags)
    return any(trash.fullmatch(part) for part in os.path.realpath(path).split(os.sep))


def _state_dir(home: str) -> str:
    state = os.environ.get("XDG_STATE_HOME", "").strip()
    if not os.path.isabs(state):  # the XDG rule: a relative value is ignored
        state = os.path.join(home, ".local", "state")
    return os.path.join(state, "dotfiles-v2")


def _has_unchecked(home: str) -> bool:
    """True when a move may still wait for its second look."""
    try:
        notes = os.listdir(os.path.join(_state_dir(home), "trash-unchecked"))
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return any(note.endswith(".json") for note in notes)


def _own_repositories(home: str) -> list[str]:
    """Our checkouts, beside dotfiles-v2: what their remote branches hold need not be saved again."""
    found = []
    v2 = os.environ.get("DOTFILES_V2_ROOT", "")
    if v2:
        pattern = f"{glob.escape(os.path.dirname(os.path.abspath(v2)))}/*/.git"
        found += [os.path.dirname(git) for git in glob.glob(pattern)]
    if _is_container() and _is_real_home(home):
        found += [p for p in ("/project", "/workspace") if os.path.exists(f"{p}/.git")]
    return sorted(found)


def _resolve_scratch_root(home: str, override: str | None) -> str | None:
    name, raw = "--scratch-root", override
    if raw is None:
        name = "DOTFILES_SCRATCH_ROOT"
        raw = os.environ.get(name, "").strip() or os.path.join(home, "dev", "tmp")
    used = os.path.normpath(raw)
    if not os.path.isabs(raw) or len([p for p in used.split("/") if p]) < 2:
        raise ValueError(
            f"scratch root {name}={raw!r} must be absolute with at least two components"
        )
    real = os.path.realpath(used)
    repos = os.environ.get("DOTFILES_REPOS_ROOT") or f"{home}/dev/github"
    trees = os.environ.get("DOTFILES_WORKTREE_ROOT") or f"{home}/dev/worktrees.noindex"
    # docs/dev-roots.md: scratch is `<dev_root>/tmp`. No other folder is ever emptied.
    names = {os.path.basename(used), os.path.basename(real)}
    if sys.platform == "darwin":
        names = set(map(_same_case, names))
    if names != {"tmp"}:
        raise ValueError(f"scratch root {used!r} must be a folder named tmp")
    for kept in (home, repos, trees):
        if real == "/" or _path_matches_boundary(os.path.realpath(kept), real):
            raise ValueError(f"scratch root {used!r} must not be or contain {kept}")
    return used if os.path.isdir(used) else None


def move_noreplace(src: int, dst: int, name: str) -> None:
    """Use the same Linux guarantee as pc_trash.move_noreplace, including on rollback."""
    _move_noreplace_any(src, name, dst, name)


class Unusable(Exception):
    """Present but unsafe metadata is never a reason to delete by suffix alone."""


def read_owned(dfd: int, name: str, before: os.stat_result) -> str:
    if not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid():
        raise Unusable("not a regular file owned by you")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    with os.fdopen(fd, "rb") as stream:
        if identity(os.fstat(fd)) != identity(before):
            raise Unusable("changed while opening")
        data = stream.read(65537)
        if len(data) > 65536:
            raise Unusable("metadata larger than 64 KiB")
        if identity(os.fstat(fd)) != identity(before):
            raise Unusable("changed during read")
    return data.decode("utf-8", errors="replace")


def deletion_epoch(name: str, info: str) -> int | None:
    """Use the later trustworthy time. A move preserves mtime, so never age a payload by it."""
    times = []
    date = re.search(r"^DeletionDate=(.*)$", info, re.MULTILINE)
    if date and DATE.fullmatch(date[1]):
        with suppress(ValueError, OverflowError, OSError):
            times.append(datetime.fromisoformat(date[1]).timestamp())
    suffix = STAMP.search(name)
    if suffix:
        with suppress(ValueError, OverflowError, OSError):
            times.append(
                datetime.strptime(suffix[1] + suffix[2], "%Y%m%dT%H%M%S%z").timestamp()
            )
    return max((int(t) for t in times if t >= MIN_EPOCH), default=None)


def mounted_at_or_under(name: str, dfd: int) -> bool:
    """True when a mount point is the entry or lies inside it (a volume or a same-filesystem bind mount: st_dev cannot see
    those). A missing or unreadable mount table counts as mounted: refuse rather than guess."""
    try:
        base = (
            os.fsencode(os.readlink(f"/proc/self/fd/{dfd}")) + b"/" + os.fsencode(name)
        )
        with open(
            "/proc/self/mountinfo", "rb"
        ) as fh:  # bytes: a non-UTF-8 mount path must still compare exactly
            for line in fh:
                point = re.sub(
                    rb"\\([0-7]{3})",
                    lambda m: bytes([int(m.group(1), 8)]),
                    line.split()[4],
                )
                if point == base or point.startswith(base + b"/"):
                    return True
    except (OSError, IndexError):
        return True  # no /proc or an unreadable table: refuse rather than guess
    return False


def prepare_tree(name: str, top: os.stat_result, dfd: int) -> bool:
    """False when the tree crosses onto another filesystem (a bind mount or volume: rmtree has no mount boundary) or a
    subtree cannot be inspected (rmtree would then stop half way). Directories of ours without owner rwx (read-only
    build trees) get it so rmtree does not stop half way either."""
    unreadable = []
    for _root, _dirs, _files, child in os.fwalk(
        name, dir_fd=dfd, follow_symlinks=False, onerror=unreadable.append
    ):
        here = os.fstat(child)
        if here.st_dev != top.st_dev:
            return False
        if here.st_uid == os.getuid() and here.st_mode & 0o700 != 0o700:
            os.fchmod(child, stat.S_IMODE(here.st_mode) | 0o700)
    return not unreadable


def directory(stack: ExitStack, name: str, parent: int | None = None) -> int | None:
    """Only the user's data directory may itself be a symlink."""
    label = "data directory" if parent is None else name
    try:
        fd = os.open(
            name, DIR if parent is not None else DIR & ~os.O_NOFOLLOW, dir_fd=parent
        )
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise OSError(f"cannot open {label}: {exc.strerror}") from exc
    stack.callback(os.close, fd)
    if os.fstat(fd).st_uid != os.getuid() or not os.access(".", os.X_OK, dir_fd=fd):
        raise PermissionError(f"{label} must be an accessible directory owned by you")
    return fd


class Trash:
    def __init__(
        self, stack: ExitStack, root: int, files: int, info: int | None, mode: str
    ):
        self.stack = stack
        self.root = root
        self.files = files
        self.info = info
        self.mode = mode
        self.failed = False
        self.stage: tuple[int, int] | None = None
        self.now = _check_clock()
        self.days = _retention_days(mode)
        self.cutoff = self.now - self.days * DAY

    def staging(self, *, create: bool) -> tuple[int, int] | None:
        if self.stage is not None:
            return self.stage
        if create:
            with suppress(FileExistsError):
                os.mkdir(STAGE, 0o700, dir_fd=self.root)
        folder = directory(self.stack, STAGE, self.root)
        if folder is None:
            return None
        if set(os.listdir(folder)) - {"payload", "meta"}:
            raise ValueError(
                f"unexpected content in Trash/{STAGE}, inspect it manually"
            )
        for sub in ("payload", "meta"):
            if create:
                with suppress(FileExistsError):
                    os.mkdir(sub, 0o700, dir_fd=folder)
        payload = directory(self.stack, "payload", folder)
        meta = directory(self.stack, "meta", folder)
        if payload is None or meta is None:
            if any(fd is not None and os.listdir(fd) for fd in (payload, meta)):
                raise ValueError(
                    f"incomplete Trash/{STAGE} with leftover entries, inspect it manually"
                )
            return None
        if any(
            os.fstat(fd).st_dev != os.fstat(self.files).st_dev
            for fd in (folder, payload, meta)
        ):
            raise ValueError(
                f"Trash/{STAGE} must be on the same filesystem as Trash/files"
            )
        self.stage = payload, meta
        return self.stage

    def scan(
        self, dfd: int, label: str, visit: Callable[[str, os.stat_result], None]
    ) -> None:
        for name in sorted(os.listdir(dfd)):
            try:
                item = lookup(dfd, name)
                if item is None:
                    continue
                if item.st_uid != os.getuid():
                    raise Unusable("not owned by you")
                visit(name, item)
            except Unusable as exc:
                sys.stderr.write(
                    f"WARN trash-retention: {label}/{name}: {exc}, left in place\n"
                )
            except (OSError, ValueError) as exc:
                fail(f"{label}/{name}: {exc}")
                self.failed = True

    def expired(self, where: str, epoch: int) -> bool:
        if epoch >= self.cutoff:
            return False
        if self.mode == "check":
            raise ValueError(f"older than {self.days} days")
        if self.mode == "dry-run":
            sys.stdout.write(f"WOULD REMOVE {where} (older than {self.days} days)\n")
            return False
        return True

    @staticmethod
    def read_claim(meta: int, name: str) -> tuple[str, str, int]:
        st = lookup(meta, name)
        if st is None:
            raise ValueError("no recovery record, inspect staging manually")
        match = CLAIM.fullmatch(read_owned(meta, name, st))
        if not match or int(match[3]) < MIN_EPOCH:
            raise ValueError("invalid recovery record, inspect staging manually")
        return match[1], match[2], int(match[3])

    def live(self, name: str, item: os.stat_result) -> None:
        record = name + ".trashinfo"
        before = lookup(self.info, record)
        data = (
            read_owned(self.info, record, before)
            if self.info is not None and before is not None
            else ""
        )
        epoch = deletion_epoch(name, data)
        if epoch is None:
            raise Unusable("no deletion date")
        epoch = _trashed_later(name, item, self.files, epoch, self.cutoff)
        if not self.expired(f"Trash/files/{name}", epoch):
            return
        stage = self.staging(create=True)
        if stage is None:
            raise ValueError("cannot open staging")
        payload, meta = stage
        if lookup(payload, name) is not None:
            raise ValueError("another entry with this name is already staged")
        # Keep the original .trashinfo reservation in place. Never copy paths
        # from it. A crash before the move leaves only an unused claim.
        claim = name + ".claim"
        fd = os.open(claim, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=meta)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                stream.write(f"v1 {identity(item)} {identity(before)} {epoch}\n")
                stream.flush()
                os.fsync(fd)
            os.fsync(meta)
            if identity(lookup(self.files, name)) != identity(item) or identity(
                lookup(self.info, record)
            ) != identity(before):
                raise Unusable("changed before staging")
            move_noreplace(self.files, payload, name)
        except (OSError, Unusable):
            os.unlink(claim, dir_fd=meta)
            raise
        current = lookup(payload, name)
        if current is None:
            raise ValueError("payload vanished during staging")
        if identity(current) != identity(item) or identity(
            lookup(self.info, record)
        ) != identity(before):
            # Invalidate the stale authorization before attempting rollback.
            # A competing trash operation may win the live name at any moment.
            os.unlink(claim, dir_fd=meta)
            try:
                move_noreplace(payload, self.files, name)
            except OSError as exc:
                raise ValueError(
                    f"rollback failed ({exc}), left in Trash/{STAGE}/payload/{name}"
                ) from exc
            raise ValueError(
                "entry or deletion record changed, put back in Trash/files"
            )
        self.remove(name, current, identity(before))

    def remove(self, name: str, item: os.stat_result, info_id: str) -> None:
        assert self.stage is not None
        payload, meta = self.stage
        if identity(lookup(payload, name)) != identity(item):
            raise ValueError("changed in staging, left in place")
        if stat.S_ISDIR(item.st_mode):
            if mounted_at_or_under(name, payload) or not prepare_tree(
                name, item, payload
            ):
                raise ValueError(
                    f"mount or unreadable tree, left in Trash/{STAGE}/payload/{name}"
                )
            shutil.rmtree(name, dir_fd=payload)
        else:
            os.unlink(name, dir_fd=payload)
        # A later same-name entry owns its own record. Never unlink it.
        record = name + ".trashinfo"
        if (
            self.info is not None
            and info_id != "-"
            and lookup(self.files, name) is None
            and identity(lookup(self.info, record)) == info_id
        ):
            self.retire_info(record, info_id)
        os.unlink(name + ".claim", dir_fd=meta)
        sys.stdout.write(f"REMOVED Trash entry: {name}\n")

    def retire_info(self, record: str, expected: str) -> None:
        """Never unlink a live name, even when cleaning up an orphan."""
        assert self.info is not None
        stage = self.staging(create=True)
        if stage is None:
            raise ValueError("cannot open staging")
        meta = stage[1]
        move_noreplace(self.info, meta, record)
        if identity(lookup(meta, record)) != expected:
            try:
                move_noreplace(meta, self.info, record)
            except OSError as exc:
                raise ValueError(
                    f"record rollback failed ({exc}), left in Trash/{STAGE}/meta/{record}"
                ) from exc
            raise ValueError("record changed during cleanup, put back in Trash/info")
        os.unlink(record, dir_fd=meta)

    def recover(self, name: str, item: os.stat_result) -> None:
        assert self.stage is not None
        selected, info_id, epoch = self.read_claim(self.stage[1], name + ".claim")
        if identity(item) != selected:
            raise ValueError(
                "staged identity differs from recovery record, left in place"
            )
        # Do not borrow a later entry's date. If there is no later payload,
        # a changed record could instead mean this one was freshly re-trashed.
        if (
            lookup(self.files, name) is None
            and identity(lookup(self.info, name + ".trashinfo")) != info_id
        ):
            raise ValueError("deletion record changed during staging, inspect manually")
        if self.expired(f"Trash/{STAGE}/payload/{name}", epoch):
            self.remove(name, item, info_id)

    def unused_claim(self, name: str, item: os.stat_result) -> None:
        assert self.stage is not None
        payload, meta = self.stage
        if not name.endswith(".claim") or name == ".claim":
            raise ValueError("unrecognized staging record, inspect manually")
        if lookup(payload, name.removesuffix(".claim")) is not None:
            return
        self.read_claim(meta, name)
        if self.mode == "apply" and identity(lookup(meta, name)) == identity(item):
            os.unlink(name, dir_fd=meta)

    def orphan(self, name: str, item: os.stat_result) -> None:
        assert self.info is not None
        stem = name.removesuffix(".trashinfo")
        if stem in ("", ".", "..", name) or lookup(self.files, stem) is not None:
            return
        if self.stage is not None and lookup(self.stage[0], stem) is not None:
            return
        data = read_owned(self.info, name, item)
        epoch = max(deletion_epoch(stem, data) or 0, int(item.st_mtime))
        if not self.expired(f"Trash/info/{name}", epoch):
            return
        if (
            identity(lookup(self.info, name)) == identity(item)
            and lookup(self.files, stem) is None
        ):
            self.retire_info(name, identity(item))
            sys.stdout.write(f"REMOVED orphan Trash info: {name}\n")

    def run(self) -> int:
        if self.mode == "apply":
            if not shutil.rmtree.avoids_symlink_attacks:
                raise ValueError("symlink-safe rmtree required")
            fcntl.flock(self.root, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stage = self.staging(create=False)
        if stage:
            payload, meta = stage
            if self.mode == "check":
                if os.listdir(payload) or os.listdir(meta):
                    raise ValueError(
                        f"Trash/{STAGE} contains unfinished work, inspect before retrying"
                    )
            else:
                self.scan(payload, f"Trash/{STAGE}/payload", self.recover)
                self.scan(meta, f"Trash/{STAGE}/meta", self.unused_claim)
        self.scan(self.files, "Trash/files", self.live)
        if self.info is not None and self.mode != "check":
            self.scan(self.info, "Trash/info", self.orphan)
        return int(self.failed)


GIT_STATE = ("HEAD", "index", "config", "packed-refs", "FETCH_HEAD", "ORIG_HEAD")


def _git_metadata_recent(
    base_dir: str,
    top_dev: int,
    uid: int,
    lease_inodes: dict[str, str],
    *,
    is_bare: bool,
) -> tuple[float, str | None]:
    """Screen Git metadata dirs/files for safety and return newest max(mtime, ctime)."""
    newest = 0.0
    for rel in ("", *GIT_STATE):
        target = base_dir if not rel else os.path.join(base_dir, rel)
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            continue
        except OSError as exc:
            return newest, f"cannot inspect git metadata ({exc.strerror})"
        if stat.S_ISLNK(st.st_mode):
            return newest, "contains symlinked git metadata"
        if st.st_uid != uid:
            return newest, "contains foreign-owned git metadata"
        if st.st_dev != top_dev:
            return newest, "crosses filesystem boundary"
        key = f"{st.st_dev}:{st.st_ino}"
        if key in lease_inodes:
            return newest, f"in use by active lease {lease_inodes[key]}"
        newest = max(newest, _entry_recent(st))
    walk_subs = ("refs",) if is_bare else ("refs", "logs")
    for sub in walk_subs:
        sub_path = os.path.join(base_dir, sub)
        if not os.path.lexists(sub_path):
            continue
        try:
            sst = os.lstat(sub_path)
        except OSError as exc:
            return newest, f"cannot inspect git metadata ({exc.strerror})"
        if stat.S_ISLNK(sst.st_mode):
            return newest, "contains symlinked git metadata"
        if sst.st_uid != uid:
            return newest, "contains foreign-owned git metadata"
        if sst.st_dev != top_dev:
            return newest, "crosses filesystem boundary"
        skey = f"{sst.st_dev}:{sst.st_ino}"
        if skey in lease_inodes:
            return newest, f"in use by active lease {lease_inodes[skey]}"
        newest = max(newest, _entry_recent(sst))
        unreadable: list[OSError] = []
        for wroot, wdirs, wfiles in os.walk(
            sub_path, followlinks=False, onerror=unreadable.append
        ):
            for entry_name in (*wdirs, *wfiles):
                epath = os.path.join(wroot, entry_name)
                try:
                    est = os.lstat(epath)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    return newest, f"cannot inspect git metadata ({exc.strerror})"
                if stat.S_ISLNK(est.st_mode):
                    return newest, "contains symlinked git metadata"
                if est.st_uid != uid:
                    return newest, "contains foreign-owned git metadata"
                if est.st_dev != top_dev:
                    return newest, "crosses filesystem boundary"
                ekey = f"{est.st_dev}:{est.st_ino}"
                if ekey in lease_inodes:
                    return newest, f"in use by active lease {lease_inodes[ekey]}"
                newest = max(newest, _entry_recent(est))
        if unreadable:
            return newest, f"unreadable git metadata ({unreadable[0].strerror})"
    obj_path = os.path.join(base_dir, "objects")
    if os.path.lexists(obj_path):
        try:
            ost = os.lstat(obj_path)
        except OSError as exc:
            return newest, f"cannot inspect git metadata ({exc.strerror})"
        if stat.S_ISLNK(ost.st_mode):
            return newest, "contains symlinked git metadata"
        if ost.st_uid != uid:
            return newest, "contains foreign-owned git metadata"
        if ost.st_dev != top_dev:
            return newest, "crosses filesystem boundary"
        okey = f"{ost.st_dev}:{ost.st_ino}"
        if okey in lease_inodes:
            return newest, f"in use by active lease {lease_inodes[okey]}"
        newest = max(newest, _entry_recent(ost))
        try:
            with os.scandir(obj_path) as it:
                for oent in it:
                    if not (
                        oent.name == "pack"
                        or (
                            len(oent.name) == 2
                            and all(c in "0123456789abcdef" for c in oent.name)
                        )
                    ):
                        continue
                    try:
                        est = oent.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        return newest, f"cannot inspect git metadata ({exc.strerror})"
                    if stat.S_ISLNK(est.st_mode):
                        return newest, "contains symlinked git metadata"
                    if est.st_uid != uid:
                        return newest, "contains foreign-owned git metadata"
                    if est.st_dev != top_dev:
                        return newest, "crosses filesystem boundary"
                    ekey = f"{est.st_dev}:{est.st_ino}"
                    if ekey in lease_inodes:
                        return newest, f"in use by active lease {lease_inodes[ekey]}"
                    newest = max(newest, _entry_recent(est))
        except OSError as exc:
            return newest, f"unreadable git objects ({exc.strerror})"
    return newest, None


class MacTrash:
    """macOS ~/.Trash retention using the file system's added time or verified sidecar (never bare stamps or st_mtime)."""

    def __init__(
        self,
        stack: ExitStack,
        trash_fd: int,
        trash_path: str,
        mode: str,
        *,
        info_dir: str | None = None,
    ):
        self.stack = stack
        self.trash_fd = trash_fd
        self.trash_path = trash_path
        self.mode = mode
        self.info_dir = info_dir
        self.info_fd = directory(stack, info_dir) if info_dir else None
        self.failed = False
        self.now = _check_clock()
        self.days = _retention_days(mode)
        self.cutoff = self.now - self.days * DAY

    def _sidecar_epoch(self, name: str, item: os.stat_result) -> int | None:
        if self.info_fd is None:
            return None
        rec_name = f"{name}.json"
        if len(os.fsencode(rec_name)) > MAX_NAME_BYTES:
            return None
        rec_item = lookup(self.info_fd, rec_name)
        if rec_item is None:
            return None
        try:
            raw = read_owned(self.info_fd, rec_name, rec_item)
            rec = json.loads(raw)
        except (OSError, ValueError, Unusable):
            return None
        if not isinstance(rec, dict):
            return None
        if rec.get("name") != name or rec.get("identity") != identity(item):
            return None
        deleted = rec.get("deleted_epoch")
        if type(deleted) is not int or deleted < MIN_EPOCH:
            return None
        return deleted

    def _remove(self, name: str, item: os.stat_result) -> None:
        if identity(lookup(self.trash_fd, name)) != identity(item):
            raise ValueError("changed before removal, left in place")
        before_free = _free_bytes(self.trash_fd)
        if stat.S_ISDIR(item.st_mode):
            if not prepare_tree(name, item, self.trash_fd):
                raise ValueError("cross-device mount or unreadable tree, left in place")
            shutil.rmtree(name, dir_fd=self.trash_fd)
        else:
            os.unlink(name, dir_fd=self.trash_fd)
        if lookup(self.trash_fd, name) is not None:
            raise ValueError("entry still present in Trash after removal")
        if self.info_fd is not None:
            rec_name = f"{name}.json"
            if len(os.fsencode(rec_name)) <= MAX_NAME_BYTES:
                with suppress(FileNotFoundError):
                    os.unlink(rec_name, dir_fd=self.info_fd)
        after_free = _free_bytes(self.trash_fd)
        freed_note = ""
        if before_free is not None and after_free is not None:
            delta = after_free - before_free
            freed_note = f" (freed_bytes={delta})"
        sys.stdout.write(f"REMOVED Trash entry: {name}{freed_note}\n")

    def _cleanup_orphan_sidecars(self) -> None:
        if self.info_fd is None or self.mode != "apply":
            return
        for rec_name in sorted(os.listdir(self.info_fd)):
            if not rec_name.endswith(".json"):
                continue
            stem = rec_name.removesuffix(".json")
            if not stem or lookup(self.trash_fd, stem) is not None:
                continue
            rec_item = lookup(self.info_fd, rec_name)
            if rec_item is None:
                continue
            try:
                raw = read_owned(self.info_fd, rec_name, rec_item)
                rec = json.loads(raw)
            except (OSError, ValueError, Unusable):
                continue
            deleted = rec.get("deleted_epoch") if isinstance(rec, dict) else None
            if (
                type(deleted) is int
                and deleted >= MIN_EPOCH
                and deleted < self.cutoff
                and identity(lookup(self.info_fd, rec_name)) == identity(rec_item)
                and lookup(self.trash_fd, stem) is None
            ):
                with suppress(FileNotFoundError):
                    os.unlink(rec_name, dir_fd=self.info_fd)

    def run(self) -> int:
        if self.mode == "apply":
            if not shutil.rmtree.avoids_symlink_attacks:
                raise ValueError("symlink-safe rmtree required")
            fcntl.flock(self.trash_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        owned: list[tuple[str, str, os.stat_result]] = []
        for name in sorted(os.listdir(self.trash_fd)):
            if name == ".DS_Store":
                continue
            item = lookup(self.trash_fd, name)
            if item is None:
                continue
            if item.st_uid != os.getuid():
                sys.stderr.write(
                    f"WARN trash-retention: Trash/{name}: not owned by you, left in place\n"
                )
                continue
            owned.append((name, os.path.join(self.trash_path, name), item))
        added: dict[str, int | None] = {}
        if owned:
            added, batch_err = _mac_date_added_batch([p for _, p, _ in owned])
            if batch_err is not None:
                fail(f"Trash: {batch_err}")
                self.failed = True
                return 1
        for name, full_path, item in owned:
            try:
                epoch = _mac_deletion_epoch(
                    name, added.get(full_path), self._sidecar_epoch(name, item)
                )
                if epoch is None:
                    # macOS dates every entry. Without a date the Trash would never be emptied.
                    if self.mode == "check":
                        raise ValueError("no deletion date and no usable record")
                    raise Unusable("no deletion date")
                epoch = _trashed_later(name, item, self.trash_fd, epoch, self.cutoff)
                if epoch >= self.cutoff:
                    continue
                if self.mode == "check":
                    raise ValueError(f"older than {self.days} days")
                if self.mode == "dry-run":
                    sys.stdout.write(
                        f"WOULD REMOVE Trash/{name} (older than {self.days} days)\n"
                    )
                    continue
                self._remove(name, item)
            except Unusable as exc:
                sys.stderr.write(
                    f"WARN trash-retention: Trash/{name}: {exc}, left in place\n"
                )
            except (OSError, ValueError) as exc:
                fail(f"Trash/{name}: {exc}")
                self.failed = True
        self._cleanup_orphan_sidecars()
        return int(self.failed)


# Build folders in worktrees (#1348, D526, D597). Only what Ninja itself lists as a compile, scan or link result
# goes, with `ninja -t clean`; every question that cannot be answered keeps the folder.
BUILD_UNUSED_SECONDS = 48 * 3600
# CMake's rule names for those, such as CXX_COMPILER__app_Debug or ASM_NASM_COMPILER__x.
RESULT_RULE = re.compile(r"[A-Za-z0-9]+(?:_[A-Z]+)*_(?:COMPILER|LINKER|SCAN|DYNDEP)__")


def _answer(cwd: str, *argv: str, timeout: float = 60.0) -> str | None:
    """What the command printed, or None when it failed."""
    env = _clean_git_env() if argv[0] == "git" else None
    try:
        proc = _run_bounded(argv, timeout=timeout, env=env, cwd=cwd)
    except (OSError, TimeoutError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _merged_by_pr(wt: str) -> bool | None:
    """A merged pull request of this branch holds HEAD (None: GitHub did not answer).

    Being an ancestor of main is not enough: a new branch is one too.
    """
    git = ("git", *SAFE_GIT_ARGS)
    branch = _answer(wt, *git, "symbolic-ref", "--quiet", "--short", "HEAD")
    if not branch:
        return False
    listing = ("--state", "merged", "--json", "headRefOid", "--jq", ".[].headRefOid")
    heads = _answer(wt, "gh", "pr", "list", "--head", branch.strip(), *listing)
    if heads is None:
        return None
    return any(
        _answer(wt, *git, "merge-base", "--is-ancestor", "HEAD", head) is not None
        for head in heads.split()
    )


def _build_folders(wt: str) -> Iterator[str]:
    """CMake build trees below *wt*; other checkouts and plan folders are not searched."""
    for top, dirs, files in os.walk(wt):
        if top != wt and ".git" in (*dirs, *files):
            dirs.clear()
        elif top != wt and "CMakeCache.txt" in files and "CMakeFiles" in dirs:
            dirs.clear()
            yield top
        else:
            dirs[:] = [d for d in dirs if d not in (".git", ".planning")]


def _locked(path: str) -> bool:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    finally:
        os.close(fd)
    return False


def _raise(error: OSError) -> None:
    raise error


def _inspect_build(wt: str, folder: str) -> tuple[str | None, float]:
    """(why it stays, newest change) of a build tree."""
    if os.path.lexists(os.path.join(folder, ".keep")):
        return "holds a .keep file", 0.0
    # Any letter case counts: on a Mac, Build/x in the index is build/x on disk.
    listing = ("git", *SAFE_GIT_ARGS, "--icase-pathspecs", "ls-files", "-z", "--")
    if _answer(wt, *listing, os.path.relpath(folder, wt)) != "":
        return "holds tracked files, or Git cannot say", 0.0
    held = _answer(wt, "git", *SAFE_GIT_ARGS, "rev-parse", "--git-dir")
    if not held or os.path.exists(os.path.join(wt, held.strip(), "locked")):
        return "its Git worktree is locked, or Git cannot say", 0.0
    above = folder
    while above != os.path.dirname(wt):
        if _locked(os.path.join(above, ".lock")) or _locked(above):
            return "locked", 0.0
        above = os.path.dirname(above)
    try:
        newest = os.lstat(folder).st_mtime
        for top, dirs, files in os.walk(folder, onerror=_raise):
            for name in (*dirs, *files):
                newest = max(newest, os.lstat(os.path.join(top, name)).st_mtime)
    except OSError as exc:
        return f"cannot be read: {exc}", 0.0
    return None, newest


def _ninjas(folder: str, home: str) -> list[str]:
    """The Ninja on PATH, then the one the build recorded: a container's plain shell may not find it."""
    programs = ["ninja"]
    # A file in a build folder must not choose what runs here: only an installed program.
    installed = ("/usr/", "/opt/", os.path.realpath(f"{home}/.local/share/mise") + "/")
    with suppress(OSError):
        cache = os.path.join(folder, "CMakeCache.txt")
        with open(cache, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                key, _, value = line.rstrip("\n").partition("=")
                if key == "CMAKE_MAKE_PROGRAM:FILEPATH" and os.path.isabs(value):
                    program = os.path.realpath(value)
                    if os.path.basename(program) == "ninja" and program.startswith(
                        installed
                    ):
                        programs.append(program)
    return programs


def _build_results(folder: str, home: str) -> tuple[list[str], list[str]] | str:
    """(the command that removes them, the paths it removes), or why the folder stays."""
    for program in _ninjas(folder, home):
        told = _answer("/", program, "-C", folder, "-t", "targets", "all", timeout=120)
        if told is not None:
            break
    else:
        return "Ninja cannot read it"
    declared = {
        path: rule
        for path, _, rule in (line.rpartition(": ") for line in told.splitlines())
        if path and RESULT_RULE.match(rule)
    }
    if not declared:
        return [], []
    clean = [
        program,
        "-C",
        folder,
        "-t",
        "clean",
        "-r",
        *sorted(set(declared.values())),
    ]
    dry = [*clean[:3], "-n", "-v", *clean[3:]]
    listed = _answer("/", *dry, timeout=300)
    if listed is None:
        return "Ninja cannot list what it would remove"
    found = [ln[len("Remove ") :] for ln in listed.splitlines() if ln[:7] == "Remove "]
    inside = os.path.realpath(folder) + os.sep
    # Declared ones too: the dry run does not list a broken link, but the clean removes it.
    for name in (*declared, *found):
        path = os.path.join(folder, name)
        parent = os.path.realpath(os.path.dirname(path))
        if not os.path.join(parent, os.path.basename(path)).startswith(inside):
            return f"a result of it lies outside it ({path})"
    # Ninja cannot remove a folder with something in it (a POST_BUILD byproduct): that stays.
    paths = [os.path.join(folder, name) for name in found]
    paths = [p for p in paths if os.path.islink(p) or not os.path.isdir(p)]
    return clean, paths


def _disk_bytes(paths: list[str]) -> int:
    total = 0
    for path in paths:
        with suppress(OSError):
            total += os.lstat(path).st_blocks * 512
    return total


class ScratchRetention:
    """Move unused scratch, ~/.cache/gate-remote.* and container /tmp entries into Trash."""

    def __init__(
        self,
        stack: ExitStack,
        *,
        home: str,
        mode: str,
        scratch_root: str | None,
        cache_dir: str | None,
        tmp_dir: str | None,
        lease_dir: str,
        repos_root: str | None,
        days: int | None = None,
    ):
        self.stack = stack
        self.home = home
        self.mode = mode
        self.scratch_root = scratch_root
        self.cache_dir = cache_dir
        self.tmp_dir = tmp_dir
        self.lease_dir = lease_dir
        self.repos_root = repos_root
        self.failed = False
        self.now = _check_clock()
        self.days = _retention_days(mode) if days is None else days
        self.cutoff = self.now - self.days * DAY
        self._trash_target: tuple[int, int | None] | None = None
        self._worktrees: set[str] = set()
        self._worktree_err: str | None = None
        self._proc_refs: list[tuple[str, str]] = []
        self._proc_err: str | None = None
        self._lease_refs: list[tuple[str, str]] = []
        self._lease_inodes: dict[str, str] = {}
        self._lease_err: str | None = None
        self._docker_binds: set[str] = set()
        self._docker_err: str | None = None
        self._engine_failed = False
        self.busy = False
        self._held: set[str] | None = None

    def _keep(self, label: str, name: str, reason: str) -> None:
        sys.stdout.write(f"KEEP {label}/{name} ({reason})\n")

    def _refresh_docker(self) -> None:
        self._docker_binds, self._docker_err = _collect_docker_binds()
        if self._docker_err:
            self._engine_failed = True
            sys.stderr.write(
                f"WARN trash-retention: Docker probe failed: {self._docker_err}\n"
            )

    def _judge_engines(self) -> None:
        """Fail once no applying run could ask the engines for ENGINE_GRACE_DAYS; an answer starts over."""
        mark = os.path.join(self._state_dir(), "trash-engines-silent-since")
        try:
            self._count_silence(mark)
        except OSError as exc:
            fail(f"engine silence record {mark}: {exc}")
            self.failed = True

    def _count_silence(self, mark: str) -> None:
        if not self._engine_failed:
            if self.mode == "apply":
                with suppress(FileNotFoundError):
                    os.unlink(mark)
            return
        try:
            with open(mark, encoding="utf-8") as fh:
                since = float(fh.read(64))
            # nan, -inf, or written while the clock was ahead
            if not MIN_CLOCK <= since <= self.now:
                raise ValueError(since)
        except (OSError, ValueError):
            since = self.now
            if self.mode == "apply":
                os.makedirs(os.path.dirname(mark), mode=0o700, exist_ok=True)
                with open(mark, "w", encoding="utf-8") as fh:
                    fh.write(f"{since}\n")
        silent = (self.now - since) / DAY
        if silent >= ENGINE_GRACE_DAYS:
            self.failed = True
        sys.stderr.write(
            f"WARN trash-retention: engines did not answer, those entries stay; silent for {int(silent)} of {ENGINE_GRACE_DAYS} days\n"
        )

    def _refresh_runtime_context(self) -> None:
        if sys.platform == "darwin":
            prefs, perrs = _collect_mac_proc_paths()
        else:
            prefs, perrs = _collect_linux_proc_paths()
        # A process maps and opens the same files many times: one reference is enough.
        first: dict[str, str] = {}
        for pid, ref in prefs:
            first.setdefault(ref, pid)
        self._proc_refs = [(pid, ref) for ref, pid in first.items()]
        self._proc_err = "; ".join(perrs) if perrs else None
        if perrs:
            self.failed = True
            sys.stderr.write(
                f"WARN trash-retention: process probe failed: {self._proc_err}\n"
            )
        lrefs, linodes, lerrs = _collect_lease_paths(self.lease_dir)
        self._lease_refs = lrefs
        self._lease_inodes = linodes
        self._lease_err = "; ".join(lerrs) if lerrs else None
        if lerrs:
            self.failed = True
            sys.stderr.write(
                f"WARN trash-retention: lease probe failed: {self._lease_err}\n"
            )

    def _load_context(self) -> None:
        wts, wt_errs = _collect_worktrees(self.home, self.repos_root)
        self._worktrees = wts
        if wt_errs:
            self._worktree_err = "; ".join(wt_errs)
            self.failed = True
            sys.stderr.write(
                f"WARN trash-retention: worktree probe incomplete: {self._worktree_err}\n"
            )
        self._refresh_docker()
        self._refresh_runtime_context()

    def _open_trash_for_move(self) -> tuple[int, int | None]:
        if self._trash_target is not None:
            return self._trash_target
        home_fd = directory(self.stack, self.home)
        if home_fd is None:
            raise ValueError("HOME directory missing")
        if sys.platform == "darwin":
            trash_fd = _ensure_dir(self.stack, home_fd, ".Trash", 0o700)
            info_dir = _default_mac_trash_info_dir(self.home)
            home_norm = os.path.normpath(self.home)
            info_norm = os.path.normpath(info_dir)
            if info_norm.startswith(home_norm + os.sep):
                cur_fd = home_fd
                for part in info_norm[len(home_norm) + 1 :].split(os.sep):
                    if part:
                        cur_fd = _ensure_dir(self.stack, cur_fd, part, 0o700)
                mac_info_fd = cur_fd
            else:
                os.makedirs(info_norm, mode=0o700, exist_ok=True)
                opened_info = directory(self.stack, info_norm)
                if opened_info is None:
                    raise OSError(errno.ENOENT, f"cannot open {info_norm}")
                mac_info_fd = opened_info
            self._trash_target = (trash_fd, mac_info_fd)
            return self._trash_target
        local_fd = _ensure_dir(self.stack, home_fd, ".local", 0o755)
        share_fd = _ensure_dir(self.stack, local_fd, "share", 0o755)
        trash_root = _ensure_dir(self.stack, share_fd, "Trash", 0o700)
        files_fd = _ensure_dir(self.stack, trash_root, "files", 0o700)
        info_fd = _ensure_dir(self.stack, trash_root, "info", 0o700)
        self._trash_target = (files_fd, info_fd)
        return self._trash_target

    def _is_registered_worktree(self, path: str) -> bool:
        norm = os.path.normpath(path)
        real = os.path.realpath(path)
        for wt in self._worktrees:
            if (
                _path_matches_boundary(norm, wt)
                or _path_matches_boundary(wt, norm)
                or _path_matches_boundary(real, wt)
                or _path_matches_boundary(wt, real)
            ):
                return True
        return False

    def _docker_reason(self, raw: str, real: str) -> str | None:
        if self._docker_err:
            return f"Docker check failed ({self._docker_err})"
        for bind in self._docker_binds:
            for a, b in ((bind, raw), (bind, real), (raw, bind), (real, bind)):
                if bind == "/" or _path_matches_boundary(a, b):
                    return "bind mount of a Docker container"
        return None

    def _active_proc_reason(self, raw_path: str, real_path: str) -> str | None:
        if self._proc_err:
            return f"process check failed ({self._proc_err})"
        targets = (raw_path, real_path) if real_path != raw_path else (raw_path,)
        fold = _same_case if sys.platform == "darwin" else str
        named = [fold(tgt.rstrip("/") or "/") for tgt in targets]
        for pid, ref in self._proc_refs:
            # Both tests below need the path in the text; only an escaped `\ ` can hide it.
            if "\\" not in ref and not any(part in fold(ref) for part in named):
                continue
            for tgt in targets:
                if ref.startswith("/") and _path_matches_boundary(ref, tgt):
                    return f"in use by PID {pid}"
                if _cmdline_references_path(ref, tgt):
                    return f"in use by PID {pid}"
        return None

    def _active_lease_reason(self, raw_path: str, real_path: str) -> str | None:
        if self._lease_err:
            return f"lease check failed ({self._lease_err})"
        targets = (raw_path, real_path) if real_path != raw_path else (raw_path,)
        for lease_id, ref in self._lease_refs:
            for tgt in targets:
                if ref.startswith("/") and _path_matches_boundary(ref, tgt):
                    return f"in use by active lease {lease_id}"
                if _cmdline_references_path(ref, tgt):
                    return f"in use by active lease {lease_id}"
        return None

    def _user_of(self, wt: str) -> str | None:
        """Who uses the worktree now, asked again: a container, a program anywhere in it, or a lease."""
        self._refresh_docker()
        self._refresh_runtime_context()
        # A lease may know its worktree only as the identity of that worktree's `.git` file.
        with suppress(OSError):
            git = os.lstat(os.path.join(wt, ".git"))
            if lease := self._lease_inodes.get(f"{git.st_dev}:{git.st_ino}"):
                return f"in use by active lease {lease}"
        real = os.path.realpath(wt)
        return (
            self._docker_reason(wt, real)
            or self._active_proc_reason(wt, real)
            or self._active_lease_reason(wt, real)
        )

    def run_builds(self, which: str) -> int:
        """Clean the build folders of merged worktrees; "unused" adds those unchanged for 48 hours."""
        self._load_context()
        linked = {
            os.path.realpath(w)
            for w in self._worktrees
            if os.path.isfile(os.path.join(w, ".git"))
        }
        count = freed = 0
        uncleaned = False  # a question that fails keeps the folder
        for wt in sorted(linked):
            folders = list(_build_folders(wt))
            if not folders:
                continue
            merged = _merged_by_pr(wt)
            for folder in folders:
                reason, newest = _inspect_build(wt, folder)
                old = newest < self.now - BUILD_UNUSED_SECONDS
                if reason is None and not (merged or (which == "unused" and old)):
                    reason = (
                        "cannot ask whether its pull request merged"
                        if merged is None
                        else "no merged pull request holds HEAD"
                    )
                    if which == "unused":
                        reason += ", and changed in the last 48 hours"
                results = reason or _build_results(folder, self.home)
                if isinstance(results, str):
                    self._keep("build", folder, results)
                    continue
                clean, paths = results
                if not paths:
                    continue
                if user := self._user_of(wt):  # right before: listing took a while
                    self._keep("build", folder, user)
                    continue
                size = _disk_bytes(paths)
                # Said before it happens: an interrupted clean is still on record.
                would = "" if self.mode == "apply" else "WOULD "
                sys.stdout.write(
                    f"{would}CLEAN build/{folder} ({len(paths)} results, {size} bytes)\n"
                )
                sys.stdout.flush()
                if self.mode == "apply" and _answer("/", *clean, timeout=600) is None:
                    left = _build_results(folder, self.home)  # exit 1 for a kept folder
                    if isinstance(left, str) or left[1]:
                        fail(f"build folder {folder}: ninja could not clean it")
                        uncleaned = True
                        continue
                count, freed = count + 1, freed + size
        verb = "cleaned" if self.mode == "apply" else "would clean"
        sys.stdout.write(f"build folders: {verb} {count}, {freed / 1e9:.1f} GB\n")
        # A question that failed kept its folder and warned; the daily scratch cleanup asks the same
        # ones and fails on them. Red here is only a failed clean, or Docker silent for too long.
        self.failed = False
        self._judge_engines()  # a silent engine fails the run only after ENGINE_GRACE_DAYS
        return int(uncleaned or self.failed)

    def _scan_dir_tree(
        self,
        parent_fd: int,
        name: str,
        top: os.stat_result,
        top_path: str,
    ) -> tuple[float, list[tuple[str, str, bool, bool]], str | None]:
        """Single os.fwalk pass: return (newest_mtime_or_ctime, git_entries, keep_reason)."""
        top_recent = _entry_recent(top)
        if sys.platform.startswith("linux") and mounted_at_or_under(name, parent_fd):
            return top_recent, [], "mount point inside or at entry"
        newest = top_recent
        uid = os.getuid()
        unreadable: list[OSError] = []
        git_entries: list[tuple[str, str, bool, bool]] = []
        top_key = f"{top.st_dev}:{top.st_ino}"
        if top_key in self._lease_inodes:
            return (
                newest,
                git_entries,
                f"in use by active lease {self._lease_inodes[top_key]}",
            )
        gate_copy = self._is_gate_copy(top_path)
        for root, dirs, files, dirfd in os.fwalk(
            name, dir_fd=parent_fd, follow_symlinks=False, onerror=unreadable.append
        ):
            try:
                here = os.fstat(dirfd)
            except OSError as exc:
                return newest, git_entries, f"cannot stat directory ({exc.strerror})"
            if here.st_dev != top.st_dev:
                return newest, git_entries, "crosses filesystem boundary"
            if here.st_uid != uid:
                return newest, git_entries, "contains foreign-owned directory"
            here_key = f"{here.st_dev}:{here.st_ino}"
            if here_key in self._lease_inodes:
                return (
                    newest,
                    git_entries,
                    f"in use by active lease {self._lease_inodes[here_key]}",
                )
            newest = max(newest, _entry_recent(here))
            # Detect bare/mirror Git repositories (HEAD file + objects/ + refs/).
            if "HEAD" in files and "objects" in dirs and "refs" in dirs:
                repo_dir = os.path.join(os.path.dirname(top_path), root)
                meta_newest, meta_err = _git_metadata_recent(
                    repo_dir, top.st_dev, uid, self._lease_inodes, is_bare=True
                )
                if meta_err:
                    return newest, git_entries, meta_err
                newest = max(newest, meta_newest)
                git_entries.append((repo_dir, repo_dir, True, True))
                dirs.remove("objects")
                dirs.remove("refs")
            for d in list(dirs):
                if d in PROTECTED_DIR_NAMES:
                    # Never open or read inside .planning or _backups.
                    dirs[:] = []
                    return newest, git_entries, f"contains {d}"
                if d == ".git":
                    repo_dir = os.path.join(os.path.dirname(top_path), root)
                    git_path = os.path.join(repo_dir, d)
                    meta_newest, meta_err = _git_metadata_recent(
                        git_path, top.st_dev, uid, self._lease_inodes, is_bare=False
                    )
                    if meta_err:
                        return newest, git_entries, meta_err
                    newest = max(newest, meta_newest)
                    git_entries.append((repo_dir, git_path, True, False))
                    dirs.remove(d)
                    continue
                try:
                    dst = os.stat(d, dir_fd=dirfd, follow_symlinks=False)
                except FileNotFoundError:
                    dirs.remove(d)
                    continue
                except OSError as exc:
                    return newest, git_entries, f"cannot inspect {d} ({exc.strerror})"
                if stat.S_ISLNK(dst.st_mode):
                    if dst.st_uid != uid:
                        return newest, git_entries, "contains foreign-owned symlink"
                    newest = max(newest, _entry_recent(dst))
                    dirs.remove(d)
                    continue
                if dst.st_dev != top.st_dev:
                    return newest, git_entries, "crosses filesystem boundary"
                if dst.st_uid != uid:
                    return newest, git_entries, "contains foreign-owned directory"
                newest = max(newest, _entry_recent(dst))
            for f in files:
                low = f.lower()
                rebuilt = gate_copy and (
                    (root == name and f == "head.bundle")
                    or (
                        (f == ".keep" or low.endswith(".pem")) and DEPS_DIR.search(root)
                    )
                )
                if not rebuilt and (
                    f in PROTECTED_FILE_NAMES
                    or low.startswith(".env.")
                    or low.endswith(PROTECTED_FILE_SUFFIXES)
                ):
                    return newest, git_entries, f"contains protected/backup file {f}"
                if f == ".git":
                    repo_dir = os.path.join(os.path.dirname(top_path), root)
                    git_entries.append(
                        (repo_dir, os.path.join(repo_dir, f), False, False)
                    )
                try:
                    fst = os.stat(f, dir_fd=dirfd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    return newest, git_entries, f"cannot inspect {f} ({exc.strerror})"
                if fst.st_uid != uid:
                    return newest, git_entries, "contains foreign-owned entry"
                if stat.S_ISSOCK(fst.st_mode):
                    return newest, git_entries, f"contains Unix socket {f}"
                if not stat.S_ISLNK(fst.st_mode) and fst.st_dev != top.st_dev:
                    return newest, git_entries, "crosses filesystem boundary"
                f_key = f"{fst.st_dev}:{fst.st_ino}"
                if f_key in self._lease_inodes:
                    return (
                        newest,
                        git_entries,
                        f"in use by active lease {self._lease_inodes[f_key]}",
                    )
                newest = max(newest, _file_recent(fst, root))
        if unreadable:
            return newest, git_entries, f"unreadable subtree ({unreadable[0].strerror})"
        return newest, git_entries, None

    def _is_gate_copy(self, path: str) -> bool:
        name = os.path.basename(path)
        return (
            path == os.path.join(self.cache_dir or "", name)
            and GATE_REMOTE_RE.fullmatch(name) is not None
        )

    def _git_reason(
        self, raw_path: str, git_entries: list[tuple[str, str, bool, bool]]
    ) -> str | None:
        gate_repo = (
            os.path.join(raw_path, "repo") if self._is_gate_copy(raw_path) else None
        )
        for repo_dir, git_entry, git_is_dir, is_bare in git_entries:
            is_gate = repo_dir == gate_repo and git_is_dir and not is_bare
            reason = _git_repo_reason(
                repo_dir, git_entry, git_is_dir, is_bare=is_bare, is_gate=is_gate
            )
            if reason:
                return reason
        return None

    def _flock_held(self, parent_fd: int, name: str) -> bool:
        try:
            fd = os.open(name, DIR, dir_fd=parent_fd)
        except OSError:
            return True
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            except OSError:
                return True
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
                return False
        finally:
            os.close(fd)

    def _move_to_trash(
        self,
        parent_fd: int,
        name: str,
        item: os.stat_result,
        raw_path: str,
        label: str,
    ) -> tuple[str, str]:
        files_fd, info_fd = self._open_trash_for_move()
        now_ns = int(self.now * 1_000_000_000)
        stamp = _stamp_now(now_ns)
        base = _trash_dest_base(name, stamp)
        if sys.platform == "darwin":
            # macOS ~/.Trash: reserve identity-matched sidecar exclusively before atomic move.
            assert info_fd is not None
            deleted_epoch = now_ns // 1_000_000_000
            for n in range(100):
                dest_name = f"{base}.{stamp}" if n == 0 else f"{base}.{stamp}.{n}"
                if lookup(files_fd, dest_name) is not None:
                    continue
                info_name = f"{dest_name}.json"
                try:
                    fd = os.open(
                        info_name,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                        0o600,
                        dir_fd=info_fd,
                    )
                except FileExistsError:
                    continue
                try:
                    payload = json.dumps(
                        {
                            "name": dest_name,
                            "identity": identity(item),
                            "deleted_epoch": deleted_epoch,
                            "source": raw_path,
                        }
                    )
                    with os.fdopen(fd, "w", encoding="utf-8") as stream:
                        stream.write(payload)
                        stream.flush()
                        os.fsync(fd)
                    os.fsync(info_fd)
                    if identity(lookup(parent_fd, name)) != identity(item):
                        raise Unusable("changed before moving to Trash")
                    self._note_move(raw_path, dest_name, info_name, item)
                    _move_noreplace_any(parent_fd, name, files_fd, dest_name)
                except FileExistsError:
                    with suppress(OSError):
                        os.unlink(info_name, dir_fd=info_fd)
                    self._moved_and_checked(dest_name)  # nothing was moved
                    continue
                except Exception:
                    with suppress(OSError):
                        os.unlink(info_name, dir_fd=info_fd)
                    raise
                if lookup(parent_fd, name) is not None:
                    raise ValueError("source still present after move to Trash")
                sys.stdout.write(f"TRASHED {label}/{name} -> Trash/{dest_name}\n")
                return dest_name, info_name
            raise ValueError(f"no free Trash name for {name}")
        assert info_fd is not None
        # Linux freedesktop Trash: reserve .trashinfo exclusively first.
        deletion_date = (
            datetime.fromtimestamp(now_ns // 1_000_000_000)
            .astimezone()
            .strftime("%Y-%m-%dT%H:%M:%S")
        )
        encoded_path = quote(raw_path, safe="/")
        for n in range(100):
            dest_name = f"{base}.{stamp}" if n == 0 else f"{base}.{stamp}.{n}"
            if lookup(files_fd, dest_name) is not None:
                continue
            info_name = f"{dest_name}.trashinfo"
            try:
                fd = os.open(
                    info_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                    dir_fd=info_fd,
                )
            except FileExistsError:
                continue
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(
                        f"[Trash Info]\nPath={encoded_path}\nDeletionDate={deletion_date}\n"
                    )
                    stream.flush()
                    os.fsync(fd)
                os.fsync(info_fd)
                if identity(lookup(parent_fd, name)) != identity(item):
                    raise Unusable("changed before moving to Trash")
                self._note_move(raw_path, dest_name, info_name, item)
                _move_noreplace_any(parent_fd, name, files_fd, dest_name)
            except FileExistsError:
                with suppress(OSError):
                    os.unlink(info_name, dir_fd=info_fd)
                self._moved_and_checked(dest_name)  # nothing was moved
                continue
            except Exception:
                with suppress(OSError):
                    os.unlink(info_name, dir_fd=info_fd)
                raise
            if lookup(parent_fd, name) is not None:
                raise ValueError("source still present after move to Trash")
            sys.stdout.write(f"TRASHED {label}/{name} -> Trash/files/{dest_name}\n")
            return dest_name, info_name
        raise ValueError(f"no free Trash name for {name}")

    def _state_dir(self) -> str:
        return _state_dir(self.home)

    def _unchecked(self) -> str:
        return os.path.join(self._state_dir(), "trash-unchecked")

    def _note_move(
        self, raw_path: str, dest_name: str, info_name: str, item: os.stat_result
    ) -> None:
        os.makedirs(self._unchecked(), mode=0o700, exist_ok=True)
        note = os.path.join(self._unchecked(), f"{dest_name}.json")
        with open(f"{note}.new", "w", encoding="utf-8") as fh:
            # The inode only: a device number is handed out when a volume is mounted.
            note_of = {"path": raw_path, "dest": dest_name, "info": info_name}
            json.dump(note_of | {"item": item.st_ino}, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(f"{note}.new", note)

    def _moved_and_checked(self, dest_name: str) -> None:
        with suppress(FileNotFoundError):
            os.unlink(os.path.join(self._unchecked(), f"{dest_name}.json"))

    def _undo_unchecked_moves(self) -> None:
        """A run that was killed right after a move never looked again: put it back, then this run judges it."""
        try:
            notes = sorted(
                n for n in os.listdir(self._unchecked()) if n.endswith(".json")
            )
        except FileNotFoundError:
            return
        for note in notes:
            try:
                with open(
                    os.path.join(self._unchecked(), note), encoding="utf-8"
                ) as fh:
                    moved = json.load(fh)
                raw_path, dest, info = (str(moved[k]) for k in ("path", "dest", "info"))
                files_fd, info_fd = self._open_trash_for_move()
                assert info_fd is not None
                folder, name = os.path.split(raw_path)
                shared = self.tmp_dir and os.path.realpath(folder) == os.path.realpath(
                    self.tmp_dir
                )
                parent_fd = (_open_shared_dir if shared else directory)(
                    self.stack, folder
                )
                if (found := lookup(files_fd, dest)) is not None:
                    if found.st_ino != moved["item"]:
                        raise ValueError(f"Trash/{dest} is not what was moved")
                    if parent_fd is None:
                        raise ValueError(f"{folder} is gone, {name} stays in the Trash")
                    try:
                        _move_noreplace_any(files_fd, dest, parent_fd, name)
                    except OSError as exc:
                        raise ValueError(f"{name} stays in the Trash: {exc}") from exc
                    os.unlink(info, dir_fd=info_fd)
                    sys.stdout.write(
                        f"PUT BACK {raw_path}: its move was never checked\n"
                    )
            except (OSError, ValueError, KeyError, TypeError) as exc:
                fail(f"earlier move {note}: {exc}")
                self.failed = True
            # Once: a note that stayed would fail every run until the Trash entry expires.
            try:
                self._moved_and_checked(note.removesuffix(".json"))
            except OSError as exc:
                fail(f"earlier move {note}: {exc}")
                self.failed = True

    def _written(self, name: str, dir_fd: int, old_name: str) -> bool:
        """True when something in *name* changed since the walk that found it unused.

        It must count dates as that walk did, or it undoes every move of an entry with shared files.
        """
        top = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        if top.st_mtime >= self.cutoff:  # the move itself renews its ctime
            return True
        if not stat.S_ISDIR(top.st_mode):
            return False
        errors: list[OSError] = []
        stores: list[str] = []
        try:
            for root, dirs, files, fd in os.fwalk(
                name, dir_fd=dir_fd, onerror=errors.append
            ):
                if "HEAD" in files and {"objects", "refs"} <= set(dirs):
                    stores.append(f"{root}/objects")
                if root != name and os.path.basename(root) == ".git":
                    files[:] = [f for f in files if f in GIT_STATE]
                    dirs[:] = [d for d in dirs if d in ("objects", "refs", "logs")]
                if root in stores:
                    dirs[:] = [d for d in dirs if re.fullmatch("pack|[0-9a-f]{2}", d)]
                if any(f"{root}/".startswith(f"{store}/") for store in stores):
                    files.clear()  # a local clone shares them; a new one renews its folder
                folder = old_name + root[len(name) :]
                for entry in (*dirs, *files):
                    st = os.stat(entry, dir_fd=fd, follow_symlinks=False)
                    if _file_recent(st, folder) >= self.cutoff:
                        return True
        except OSError:  # something vanished during the walk
            return True
        return bool(errors)

    def _put_back_if_used(
        self,
        parent_fd: int,
        name: str,
        raw_path: str,
        real_path: str,
        moved: tuple[str, str],
        fresh_use: Callable[[str, str], str | None],
    ) -> str | None:
        """Undo the move if a use began between the last look and the move."""
        files_fd, info_fd = self._open_trash_for_move()
        assert info_fd is not None
        dest_name, info_name = moved
        trash = ".Trash" if sys.platform == "darwin" else ".local/share/Trash/files"
        now_at = os.path.join(self.home, trash, dest_name)
        now_real = os.path.join(os.path.realpath(os.path.dirname(now_at)), dest_name)
        known_inodes = self._lease_inodes
        self._refresh_docker()
        reason = self._docker_reason(raw_path, real_path)
        # A container that mounts a parent of the Trash does not use this entry.
        if not reason and any(
            _path_matches_boundary(bind, at)
            for bind in self._docker_binds
            for at in (now_at, now_real)
        ):
            reason = "bind mount of a Docker container"
        reason = (
            reason
            or fresh_use(raw_path, now_at)
            or self._active_proc_reason(real_path, now_real)
            or self._active_lease_reason(real_path, now_real)
        )
        if not reason and self._lease_inodes.keys() - known_inodes.keys():
            reason = "a lease started during the move"
        if not reason and self._written(dest_name, files_fd, name):
            reason = "written during the move"
        if reason:
            try:
                _move_noreplace_any(files_fd, dest_name, parent_fd, name)
            except OSError as exc:
                raise ValueError(f"{reason}, but it stays in the Trash: {exc}") from exc
            os.unlink(info_name, dir_fd=info_fd)
        return reason

    def _git_holds(self) -> set[str]:
        if self._held is None:
            self._held = research_save.held_by_git(_own_repositories(self.home))
        return self._held

    def _save_research(
        self, label: str, name: str, path: str, newest: float
    ) -> str | None:
        """Save what was written in *path*; return why it must stay."""
        try:
            root = _research_root(self.home)
            if _in_a_trash(root):
                raise research_save.SaveError(f"{root} is inside a Trash")
            for emptied in (self.scratch_root, self.cache_dir, self.tmp_dir):
                if emptied and _path_matches_boundary(
                    os.path.realpath(root), os.path.realpath(emptied)
                ):
                    # The container's /tmp holds test homes; saving there would not last.
                    raise research_save.SaveError(f"{root} is itself cleaned up")
            stamp = datetime.fromtimestamp(newest).strftime("%Y%m%dT%H%M%S")
            saved, left = research_save.save(
                path, root, label, stamp, self._git_holds()
            )
        except research_save.TooMuch as exc:
            sys.stdout.write(f"WARN trash-retention: {label}/{name}: {exc}; it stays\n")
            return "too much to save"
        except research_save.SaveError as exc:
            self.failed = True
            sys.stdout.write(
                f"WARN trash-retention: {label}/{name}: research not saved: {exc}\n"
            )
            return "its research could not be saved"
        for reason, below in left:
            sys.stdout.write(f"{label}/{name}: {reason}: {below}\n")
        if saved or left:
            sys.stdout.write(
                f"SAVED {label}/{name}: {saved} files to {root}; {len(left)} left out or cut\n"
            )
        return None

    def _scan_root(self, label: str, root_path: str) -> None:
        if label == "tmp":
            parent_fd = _open_shared_dir(self.stack, root_path)
        else:
            parent_fd = directory(self.stack, root_path)
        if parent_fd is None:
            return
        uid = os.getuid()

        def fresh_use(raw: str, real: str) -> str | None:
            self._refresh_runtime_context()
            return self._active_proc_reason(raw, real) or self._active_lease_reason(
                raw, real
            )

        for name in sorted(os.listdir(parent_fd)):
            if label == "cache" and not GATE_REMOTE_RE.fullmatch(name):
                continue
            try:
                item = lookup(parent_fd, name)
                if item is None:
                    continue
                if item.st_uid != uid:
                    if label == "tmp":
                        continue
                    self._keep(label, name, "not owned by you")
                    continue
                is_dir = stat.S_ISDIR(item.st_mode)
                is_reg = stat.S_ISREG(item.st_mode)
                is_lnk = stat.S_ISLNK(item.st_mode)
                if not (is_dir or is_reg or is_lnk):
                    if label == "tmp":
                        continue
                    self._keep(label, name, "special file")
                    continue
                raw_path = os.path.join(root_path, name)
                real_path = os.path.realpath(raw_path)
                if name in PROTECTED_DIR_NAMES:
                    self._keep(label, name, f"contains {name}")
                    continue
                if label in ("scratch", "tmp") and _is_protected_scratch_name(name):
                    self._keep(label, name, "protected name/backup")
                    continue
                if self._worktree_err:
                    self._keep(
                        label, name, f"worktree probe incomplete ({self._worktree_err})"
                    )
                    continue
                if self._is_registered_worktree(raw_path):
                    self._keep(label, name, "registered git worktree")
                    continue
                docker_reason = self._docker_reason(raw_path, real_path)
                if docker_reason:
                    self._keep(label, name, docker_reason)
                    continue
                item_key = f"{item.st_dev}:{item.st_ino}"
                if item_key in self._lease_inodes:
                    self._keep(
                        label,
                        name,
                        f"in use by active lease {self._lease_inodes[item_key]}",
                    )
                    continue
                top_recent = max(item.st_mtime, item.st_ctime)
                if is_dir:
                    if top_recent >= self.cutoff:
                        # Moved/created recently; skip walking fresh trees.
                        continue
                    newest, git_entries, tree_reason = self._scan_dir_tree(
                        parent_fd, name, item, raw_path
                    )
                    if tree_reason:
                        self._keep(label, name, tree_reason)
                        continue
                else:
                    newest = top_recent
                    git_entries = []
                    if (is_reg or is_lnk) and label in ("scratch", "tmp"):
                        low = name.lower()
                        if (
                            name in PROTECTED_FILE_NAMES
                            or low.startswith(".env.")
                            or low.endswith(PROTECTED_FILE_SUFFIXES)
                        ):
                            self._keep(label, name, "protected/backup file")
                            continue
                if newest >= self.cutoff:
                    continue
                if is_dir and self._flock_held(parent_fd, name):
                    self._keep(label, name, "held by active flock")
                    continue
                proc_reason = self._active_proc_reason(raw_path, real_path)
                if proc_reason:
                    self._keep(label, name, proc_reason)
                    continue
                lease_reason = self._active_lease_reason(raw_path, real_path)
                if lease_reason:
                    self._keep(label, name, lease_reason)
                    continue
                git_keep = self._git_reason(raw_path, git_entries)
                if git_keep:
                    self._keep(label, name, git_keep)
                    continue
                age_days = int((self.now - newest) // DAY)
                if self.mode == "dry-run":
                    sys.stdout.write(
                        f"WOULD TRASH {label}/{name} (unused for {age_days}d, limit {self.days}d)\n"
                    )
                    continue
                if label != "cache":  # gate copies hold build output only
                    save_reason = self._save_research(label, name, raw_path, newest)
                    if save_reason:
                        self._keep(label, name, save_reason)
                        continue
                # Look again right before moving: processes and leases, tree, flock, Git, Docker, and
                # processes and leases once more. The first read sees a user that writes behind the walk
                # and ends before the last read; the last read sees one that started since the first.
                walked_inodes = self._lease_inodes
                use_reason = fresh_use(raw_path, real_path)
                if use_reason:
                    self._keep(label, name, use_reason)
                    continue
                if is_dir:
                    fresh_newest, fresh_git, fresh_reason = self._scan_dir_tree(
                        parent_fd, name, item, raw_path
                    )
                    if fresh_reason:
                        self._keep(label, name, fresh_reason)
                        continue
                    if fresh_newest >= self.cutoff:
                        continue
                    if self._flock_held(parent_fd, name):
                        self._keep(label, name, "held by active flock")
                        continue
                    git_keep = self._git_reason(raw_path, fresh_git)
                    if git_keep:
                        self._keep(label, name, git_keep)
                        continue
                elif item_key in self._lease_inodes:  # no walk looks for a file's inode
                    self._keep(
                        label,
                        name,
                        f"in use by active lease {self._lease_inodes[item_key]}",
                    )
                    continue
                self._refresh_docker()
                docker_reason = self._docker_reason(raw_path, real_path)
                if docker_reason:
                    self._keep(label, name, docker_reason)
                    continue
                use_reason = fresh_use(raw_path, real_path)
                if use_reason:
                    self._keep(label, name, use_reason)
                    continue
                # The walk knew only the older leases; a newer inode may lie anywhere in this tree.
                if self._lease_inodes.keys() - walked_inodes.keys():
                    self._keep(label, name, "a lease started during the check")
                    continue
                moved = self._move_to_trash(parent_fd, name, item, raw_path, label)
                use_reason = self._put_back_if_used(
                    parent_fd, name, raw_path, real_path, moved, fresh_use
                )
                self._moved_and_checked(moved[0])
                if use_reason:
                    self._keep(label, name, f"put back: {use_reason}")
            except Unusable as exc:
                self._keep(label, name, str(exc))
            except (OSError, ValueError) as exc:
                fail(f"{label}/{name}: {exc}")
                self.failed = True

    def _lock(self) -> bool:
        """Two runs at once would undo each other's moves; False when another one holds the lock."""
        state = self._state_dir()
        os.makedirs(state, mode=0o700, exist_ok=True)
        lock = open(os.path.join(state, "trash-apply.lock"), "a")  # noqa: SIM115
        self.stack.callback(lock.close)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.busy = True
            sys.stdout.write(
                "SKIP trash-retention: another run is cleaning these folders\n"
            )
            if self.now - os.fstat(lock.fileno()).st_mtime > DAY:
                fail("trash-apply.lock: another run has held it for more than a day")
                self.failed = True
            return False
        os.utime(lock.fileno(), (self.now, self.now))  # when this run took it
        return True

    def run(self) -> int:
        targets: list[tuple[str, str]] = []
        if self.scratch_root:
            targets.append(("scratch", self.scratch_root))
        if self.cache_dir:
            targets.append(("cache", self.cache_dir))
        if self.tmp_dir:
            targets.append(("tmp", self.tmp_dir))
        if self.mode == "apply":
            try:
                if not self._lock():
                    return int(self.failed)
                self._undo_unchecked_moves()
            except OSError as exc:  # no move can be noted or put back, so none is made
                fail(f"cleanup state in {self._state_dir()}: {exc}")
                self.failed = True
                return 1
        if not targets:
            return int(self.failed)
        self._load_context()
        for label, path in targets:
            try:
                self._scan_root(label, path)
            except (OSError, ValueError) as exc:
                fail(f"{label} ({path}): {exc}")
                self.failed = True
        self._judge_engines()
        return int(self.failed)


def _has_cache_gate_remote(cache_dir: str | None) -> bool:
    if not cache_dir or not os.path.isdir(cache_dir):
        return False
    try:
        return any(GATE_REMOTE_RE.fullmatch(n) for n in os.listdir(cache_dir))
    except OSError:
        return True


def main() -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    group = parser.add_mutually_exclusive_group(required=True)
    for action in ("apply", "check", "dry-run"):
        group.add_argument(
            "--" + action, action="store_const", dest="mode", const=action
        )
    parser.add_argument("--trash-only", action="store_true")
    parser.add_argument("--builds", choices=("merged", "unused"))
    parser.add_argument("--scratch-root", default=None)
    parser.add_argument("--tmp-dir", default=None)
    parser.add_argument("--cache-dir", default=None)
    parser.add_argument("--lease-dir", default=None)
    parser.add_argument("--repos-root", default=None)
    args = parser.parse_args()
    mode = args.mode
    if sys.platform not in ("linux", "darwin"):
        raise ValueError("only Linux and macOS are supported")
    home = os.environ.get("HOME", "")
    if not os.path.isabs(home):
        raise ValueError("an absolute HOME is required")
    with ExitStack() as stack:
        if args.builds:  # only the build folders: no scratch, no Trash
            _stop_cleanly_on_sigterm()
            return ScratchRetention(
                stack,
                home=home,
                mode=mode,
                scratch_root=None,
                cache_dir=None,
                tmp_dir=None,
                lease_dir=args.lease_dir or _default_lease_dir(home),
                repos_root=args.repos_root,
                days=36500,  # no scratch here, and a landing passes no retention setting
            ).run_builds(args.builds)
        rc = 0
        if sys.platform == "darwin":
            trash_path = os.path.join(home, ".Trash")
            has_trash = os.path.lexists(trash_path)
        else:
            trash_path = os.path.join(home, ".local", "share", "Trash")
            has_trash = os.path.lexists(trash_path)
        scratch_root = None
        if not args.trash_only:
            try:
                scratch_root = _resolve_scratch_root(home, args.scratch_root)
            except ValueError as exc:
                fail(str(exc))
                rc = 1
        cache_dir = (
            None
            if args.trash_only
            else (
                args.cache_dir
                if args.cache_dir is not None
                else _default_cache_dir(home)
            )
        )
        tmp_dir = (
            None
            if args.trash_only
            else (
                args.tmp_dir
                if args.tmp_dir is not None
                else (
                    "/tmp"
                    if _is_container() and _is_real_home(home) and os.path.isdir("/tmp")
                    else None
                )
            )
        )
        has_scratch_targets = (
            mode != "check"
            and not args.trash_only
            and bool(scratch_root or _has_cache_gate_remote(cache_dir) or tmp_dir)
        )
        # A killed run's move is put back before the Trash is purged, whatever is left to scan.
        unchecked = mode == "apply" and not args.trash_only and _has_unchecked(home)
        if not has_trash and not has_scratch_targets and not unchecked:
            return rc
        if has_scratch_targets or unchecked:
            retention = ScratchRetention(
                stack,
                home=home,
                mode=mode,
                scratch_root=scratch_root,
                cache_dir=cache_dir if _has_cache_gate_remote(cache_dir) else None,
                tmp_dir=tmp_dir,
                lease_dir=args.lease_dir or _default_lease_dir(home),
                repos_root=args.repos_root,
            )
            rc |= retention.run()
            if retention.busy:  # the run that holds the lock purges the Trash
                return rc
        if sys.platform == "darwin":
            home_fd = directory(stack, home)
            trash_fd = (
                directory(stack, ".Trash", home_fd) if home_fd is not None else None
            )
            if trash_fd is not None:
                rc |= MacTrash(
                    stack,
                    trash_fd,
                    trash_path,
                    mode,
                    info_dir=_default_mac_trash_info_dir(home),
                ).run()
        else:
            # pc:trash always writes here, regardless of XDG_DATA_HOME.
            data = directory(stack, os.path.join(home, ".local", "share"))
            root = directory(stack, "Trash", data) if data is not None else None
            if root is not None:
                info = directory(stack, "info", root)
                files = directory(stack, "files", root)
                if files is None:
                    if lookup(root, STAGE) is not None:
                        raise ValueError("Trash/files missing with staging present")
                else:
                    rc |= Trash(stack, root, files, info, mode).run()
        return rc


if __name__ == "__main__":
    for output in (sys.stdout, sys.stderr):
        if isinstance(output, TextIOWrapper):
            output.reconfigure(errors="backslashreplace")
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        fail(str(error))
        sys.exit(1)
