"""Remove locks the kernel proves unheld; keep and report everything else (stdlib only).

    python3 -I -B lock_reaper.py [--check] [--caller NAME] [--repo PATH]... [--lease-py PATH]
                                 [--project-lock-root PATH] [--git-lock-age SECONDS]

Runs at the start of `sync:all` and `pr:land` and in `maintenance:daily` (owner ruling 2026-12-20, #1117).
Each leaf removes a lock only on positive proof that nothing holds it, and keeps it on any doubt:

* leases: `lease.py sweep` (dead lease records are removed, expired leases are killed by their own contract).
* git locks (D96 `git:clear-stale-locks`): `index.lock`, `HEAD.lock`, `ORIG_HEAD.lock`, `packed-refs.lock` and
  `refs/**/*.lock` in a repo's common dir and its linked worktrees. Removed only when older than --git-lock-age, no
  process has it open, and no git process runs with its working directory in that repo. An empty `lsof` alone is not
  proof: git closes `index.lock` while the pre-commit hook of `git commit -a` runs, so the git process is the holder.
  A git process can target the repo from anywhere (`git -C`, `--git-dir`, `GIT_DIR`), so its cwd does not prove its
  target: while any git process on this host runs a command outside a short list that never takes a lock in an
  existing repo (`GIT_READONLY_SUBCOMMANDS`: readers such as `cat-file`, `log`, `rev-parse`, `ls-remote`, plus `clone`,
  `index-pack`, `fsmonitor--daemon` and remote transports), every git lock is kept. On a busy host this keeps locks
  often; a later run reaps them. Assumption: such a process is
  visible in this pid namespace; one in another container sharing a bind mount is not seen, and the one-hour floor is
  what covers it.
  A process whose open files this user cannot list (another user's, or a non-dumpable one of this user such as
  sshd-session) counts as a possible holder only when its comm or argv is git or a known git library host
  (`GIT_LIBRARY_HOSTS`); root git is also caught by the argv rule above. Residual risk, accepted by the lead
  (2026-12-20, rule B1): a process that is neither git nor a git host, whose open files cannot be listed, holding a
  repo's index.lock is not seen; the one-hour age floor mitigates it.
* project locks (#891, #1004): `scratchdaemon-*` directories left by lock probes are removed when every `*.flock` in
  them is free (taken exclusively and held across the unlinks), nothing in them changed for an hour, and they hold
  only lock files and marker symlinks. A RETAINED marker of a real daemon is never removed: it is written exactly when
  the flock is free and the guest state is unverified, so no kernel fact proves it stale. It is reported with the
  command that clears it after a human check. Real `*.flock` files are never probed (a probe could make a starting
  sync see BUSY).

The reaper serializes itself with `flock_exec` and skips when another reaper runs. Exit 0 when every leaf ran (a
kept lock is not a failure), 1 when a leaf could not run. `sync:all` and `pr:land` only warn on 1.
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import flock_exec

GIT_LOCK_NAMES = ("index.lock", "HEAD.lock", "ORIG_HEAD.lock", "packed-refs.lock")
SCRATCH_PREFIX = "scratchdaemon-"
SCRATCH_QUIET_S = 3600
DEFAULT_GIT_LOCK_AGE_S = 3600
LEAF_TIMEOUT_S = 60
# git commands that never take index or ref locks; any other running git keeps every git lock (its target is unknown).
GIT_READONLY_SUBCOMMANDS = frozenset(
    {
        "cat-file",
        "fsmonitor--daemon",
        "credential-cache--daemon",
        "upload-pack",
        "remote-http",
        "remote-https",
        # clone writes only into a new, empty directory; index-pack writes pack objects (its fetch parent still counts).
        "clone",
        "index-pack",
        # Readers that never write the index or a ref (status and diff are absent: they may refresh the index).
        "ls-remote",
        "rev-parse",
        "rev-list",
        "log",
        "show",
        "show-ref",
        "for-each-ref",
        "ls-files",
        "ls-tree",
        "merge-base",
        "hash-object",
        "var",
        "version",
    }
)
# Programs that embed git (libgit2 and the like): run as root they may hold a repo lock, so they count as holders.
GIT_LIBRARY_HOSTS = frozenset({"gitstatusd", "git-lfs", "lazygit", "tig", "gitui"})
# Repository-location overrides (`git rev-parse --local-env-vars`): inherited from a hook, they would point the
# reaper's own git calls at another repo.
GIT_LOCATION_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_CONFIG",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_GRAFT_FILE",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_NO_REPLACE_OBJECTS",
)


def out(caller: str, line: str) -> None:
    sys.stdout.write(f"{caller}: lock-reap: {line}\n")
    sys.stdout.flush()


# --- process view -----------------------------------------------------------------------------------------


class Unknown(Exception):
    """The process table could not be read well enough to decide; the caller keeps the lock."""


def git_subcommand(argv: list[str] | None) -> str | None:
    """The subcommand a git argv runs (`git -C x commit` -> commit, `git-upload-pack` -> upload-pack); None if unclear."""
    if not argv:
        return None
    name = os.path.basename(argv[0])
    if name.startswith("git-"):
        return name[4:]
    if name != "git":
        return None
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg in (
            "-C",
            "-c",
            "--git-dir",
            "--work-tree",
            "--namespace",
            "--attr-source",
            "--super-prefix",
            "--config-env",
        ):
            i += 2
        elif arg.startswith("-"):
            i += 1
        else:
            return arg
    return None


def git_is_readonly(argv: list[str] | None) -> bool:
    return git_subcommand(argv) in GIT_READONLY_SUBCOMMANDS


# A process whose open files this user cannot list: (pid, uid, comm, argv or None).
Opaque = tuple[int, int, str, "list[str] | None"]
Scan = tuple[
    dict[str, set[int]],
    list[tuple[int, str]],
    dict[int, list[str] | None],
    list[Opaque],
]


def git_like(comm: str, argv: list[str] | None) -> bool:
    names = {os.path.basename(comm)}
    if argv:
        names.add(os.path.basename(argv[0]))
    return any(
        n == "git" or n.startswith("git-") or n in GIT_LIBRARY_HOSTS for n in names
    )


def _status_uid(base: str) -> int:
    """Linux: the real uid of a process from /proc/<pid>/status (-1 when the line is missing)."""
    with open(f"{base}/status", encoding="utf-8") as fh:
        for line in fh:
            if line.startswith("Uid:"):
                return int(line.split()[1])
    return -1


def _proc_scan(proc: str = "/proc") -> Scan:
    """Linux: (open path -> pids, [(pid, cwd)] and {pid: argv} of git processes, processes whose fds are unreadable)
    from /proc. Raises Unknown on doubt."""
    opened: dict[str, set[int]] = {}
    git_cwds: list[tuple[int, str]] = []
    git_argv: dict[int, list[str] | None] = {}
    opaque: list[Opaque] = []
    try:
        pids = [int(p) for p in os.listdir(proc) if p.isdigit()]
    except OSError as exc:
        raise Unknown(f"cannot list {proc}: {exc}") from exc
    # /proc mounted with hidepid hides other users' processes (pid 1 is the tell): the view would be incomplete.
    if 1 not in pids or _hidepid(proc):
        raise Unknown(f"{proc} does not show every process (hidepid)")
    for pid in pids:
        base = f"{proc}/{pid}"
        try:
            with open(f"{base}/comm", encoding="utf-8", errors="replace") as fh:
                comm = fh.read().strip()
        except OSError:
            continue  # exited
        if comm == "git" or comm.startswith("git-"):
            try:
                git_cwds.append((pid, os.readlink(f"{base}/cwd")))
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise Unknown(f"cannot read the cwd of git pid {pid}: {exc}") from exc
            try:
                with open(f"{base}/cmdline", "rb") as fh:
                    raw = fh.read()
                git_argv[pid] = [
                    a.decode("utf-8", "replace") for a in raw.rstrip(b"\0").split(b"\0")
                ] or None
            except OSError:
                git_argv[pid] = None  # unreadable: not provably read-only
        try:
            fds = os.listdir(f"{base}/fd")
        except FileNotFoundError:
            continue
        except PermissionError:
            # Its open files cannot be listed: a possible holder, judged per lock by possible_holders().
            try:
                uid = _status_uid(base)
            except FileNotFoundError:
                continue
            except OSError:
                uid = -1  # only shown in the report
            try:
                with open(f"{base}/cmdline", "rb") as fh:
                    raw = fh.read()
                argv = [
                    a.decode("utf-8", "replace") for a in raw.rstrip(b"\0").split(b"\0")
                ] or None
            except OSError:
                argv = None
            opaque.append((pid, uid, comm, argv))
            continue
        for fd in fds:
            try:
                target = os.readlink(f"{base}/fd/{fd}")
            except OSError:
                continue
            opened.setdefault(target, set()).add(pid)
    return opened, git_cwds, git_argv, opaque


def _hidepid(proc: str) -> bool:
    try:
        with open(f"{proc}/self/mountinfo", encoding="utf-8") as fh:
            for line in fh:
                fields = line.split()
                if (
                    len(fields) > 4
                    and fields[4] == proc
                    and "hidepid=" in line
                    and "hidepid=0" not in line
                ):
                    return True
    except OSError:
        return False
    return False


def _ps_git_pids() -> set[int]:
    """Every git process on this host (macOS `ps` lists all users' processes). Raises Unknown when ps fails."""
    try:
        res = subprocess.run(
            ["ps", "-axo", "pid=,comm="],
            capture_output=True,
            text=True,
            timeout=LEAF_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unknown(f"ps failed: {exc}") from exc
    if res.returncode != 0:
        raise Unknown(f"ps exit {res.returncode}: {res.stderr.strip()[:200]}")
    pids: set[int] = set()
    for line in res.stdout.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            name = os.path.basename(parts[1].strip())
            if name == "git" or name.startswith("git-"):
                pids.add(int(parts[0]))
    return pids


def _kern_procargs(pid: int) -> list[str] | None:
    """macOS: the exact argv of a pid this user may read (sysctl KERN_PROCARGS2); None when it cannot be read."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
        size = ctypes.c_size_t(0)
        if (
            libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0
            or size.value < 4
        ):
            return None
        buf = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
            return None
    except (OSError, AttributeError):
        return None
    raw = buf.raw[: size.value]
    argc = int.from_bytes(raw[:4], sys.byteorder)
    # Layout: argc, the exec path, NUL padding, then argc NUL-terminated arguments.
    rest = raw[4:]
    end = rest.find(b"\0")
    if end < 0:
        return None
    rest = rest[end:].lstrip(b"\0")
    args = rest.split(b"\0")[:argc]
    if len(args) != argc or argc == 0:
        return None
    return [a.decode("utf-8", "replace") for a in args]


def _ps_git_argv(pids: set[int]) -> dict[int, list[str] | None]:
    """macOS: the exact argv of each git pid (sysctl KERN_PROCARGS2). A pid it cannot read maps to None, which keeps
    every git lock: a `ps` line split on blanks is ambiguous (`git -C "/x/my log" commit` would read as `log`)."""
    return {pid: _kern_procargs(pid) for pid in pids}


def _ps_others() -> list[Opaque]:
    """macOS: every process of another uid. This user's lsof cannot list their open files, so each is opaque."""
    me = os.getuid()
    try:
        res = subprocess.run(
            ["ps", "-axo", "pid=,uid=,comm="],
            capture_output=True,
            text=True,
            timeout=LEAF_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unknown(f"ps failed: {exc}") from exc
    if res.returncode != 0:
        raise Unknown(f"ps exit {res.returncode}: {res.stderr.strip()[:200]}")
    found: list[Opaque] = []
    for line in res.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3 or not (parts[0].isdigit() and parts[1].isdigit()):
            continue
        pid, uid = int(parts[0]), int(parts[1])
        if uid == me:
            continue
        found.append((pid, uid, parts[2].strip(), _kern_procargs(pid)))
    return found


def _lsof(args: list[str]) -> str:
    lsof = shutil.which("lsof")
    if lsof is None:
        raise Unknown("lsof is not installed")
    try:
        res = subprocess.run(
            [lsof, "-w", *args],
            capture_output=True,
            text=True,
            timeout=LEAF_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unknown(f"lsof failed: {exc}") from exc
    # lsof exits 1 both for "nothing matched" and for errors: only an empty stderr makes 1 mean "nothing".
    if res.returncode == 0 or (res.returncode == 1 and not res.stderr.strip()):
        return res.stdout
    raise Unknown(f"lsof exit {res.returncode}: {res.stderr.strip()[:200]}")


class ProcessView:
    """Who has a file open, and which git processes run where: /proc on Linux, lsof elsewhere."""

    def __init__(self, linux: bool | None = None) -> None:
        self.linux = sys.platform.startswith("linux") if linux is None else linux
        self._scan: Scan | None = None

    def _linux(self) -> Scan:
        if self._scan is None:
            self._scan = _proc_scan()
        return self._scan

    def opaque(self) -> list[Opaque]:
        """Processes whose open files this user cannot list."""
        if self.linux:
            return list(self._linux()[3])
        return _ps_others()

    def possible_holders(self, path: Path) -> list[tuple[int, str]]:
        """Opaque processes that may hold path open (rule B1, lead 2026-12-20): those whose comm or argv is git or
        a git library host, whatever their uid."""
        del path  # the rule does not depend on the lock: git may hold any of them
        return [
            (pid, f"uid {uid} {os.path.basename(comm)}")
            for pid, uid, comm, argv in self.opaque()
            if git_like(comm, argv)
        ]

    def holders(self, path: Path) -> set[int]:
        if self.linux:
            return set(self._linux()[0].get(str(path), set()))
        text = _lsof(["-t", "--", str(path)])
        return {int(x) for x in text.split() if x.isdigit()}

    def git_cwds(self) -> list[tuple[int, str]]:
        if self.linux:
            return list(self._linux()[1])
        everyone = _ps_git_pids()
        text = _lsof(["-a", "-c", "git", "-d", "cwd", "-Fpn"])
        rows: list[tuple[int, str]] = []
        pid = -1
        for line in text.splitlines():
            if line.startswith("p") and line[1:].isdigit():
                pid = int(line[1:])
            elif line.startswith("n") and pid >= 0:
                rows.append((pid, line[1:]))
        # lsof run by this user does not see other users' processes: a git pid that ps lists and lsof could not place
        # (another user's, or one that started between the two calls) makes the view incomplete, so nothing is removed.
        unseen = everyone - {p for p, _ in rows} - set(_ps_git_pids_gone(everyone))
        # `lsof -c git` matches every command starting with "git" (github-mcp-server, gitstatusd): keep real git only.
        rows = [(p, c) for p, c in rows if p in everyone]
        if unseen:
            raise Unknown(f"cannot read the cwd of git pid(s) {sorted(unseen)}")
        return rows

    def git_argv(self) -> dict[int, list[str] | None]:
        """Every git process on this host and its argv (None when it cannot be read)."""
        if self.linux:
            return dict(self._linux()[2])
        return _ps_git_argv(_ps_git_pids())


def make_view() -> ProcessView:
    """The process view main() uses (tests replace it to drive the entry point)."""
    return ProcessView()


def _ps_git_pids_gone(pids: set[int]) -> list[int]:
    """The pids that exited since ps listed them (they hold nothing now)."""
    gone = []
    for pid in pids:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            gone.append(pid)
        except PermissionError:
            pass
    return gone


def _inside(path: str, roots: list[str]) -> bool:
    real = os.path.realpath(path)
    return any(
        p == r or p.startswith(r.rstrip("/") + "/") for p in (path, real) for r in roots
    )


# --- git locks --------------------------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=LEAF_TIMEOUT_S,
        check=False,
        env={
            **{k: v for k, v in os.environ.items() if k not in GIT_LOCATION_ENV},
            "GIT_OPTIONAL_LOCKS": "0",
        },
    )
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {res.stderr.strip()[:200]}")
    return res.stdout


def git_lock_candidates(common: Path) -> list[Path]:
    found: list[Path] = []
    worktrees = common / "worktrees"
    gitdirs = [common] + (
        sorted(p for p in worktrees.iterdir() if p.is_dir())
        if worktrees.is_dir()
        else []
    )
    for gitdir in gitdirs:
        found.extend(gitdir / n for n in GIT_LOCK_NAMES if (gitdir / n).is_file())
    refs = common / "refs"
    if refs.is_dir():
        found.extend(sorted(p for p in refs.rglob("*.lock") if p.is_file()))
    return found


def reap_git(
    caller: str, repo: Path, view: ProcessView, min_age: float, check: bool
) -> bool:
    try:
        common = Path(
            _git(
                repo, "rev-parse", "--path-format=absolute", "--git-common-dir"
            ).strip()
        ).resolve()
        porcelain = _git(repo, "worktree", "list", "--porcelain")
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        out(caller, f"git locks in {repo}: skipped, cannot read the repo ({exc})")
        return False
    try:
        locks = git_lock_candidates(common)
    except OSError as exc:
        out(caller, f"git locks in {repo}: skipped, cannot list them ({exc})")
        return False
    if not locks:
        return True
    roots = [str(common)] + [
        str(Path(line[len("worktree ") :]).resolve())
        for line in porcelain.splitlines()
        if line.startswith("worktree ")
    ]
    try:
        busy = [(pid, cwd) for pid, cwd in view.git_cwds() if _inside(cwd, roots)]
        # cwd is not identity: `git -C`, --git-dir or GIT_DIR reach this repo from anywhere, so any git that may write
        # (anything but the read-only list) counts as a possible holder wherever it runs.
        seen = {p for p, _ in busy}
        busy += [
            (pid, f"an unprovable repo ({git_subcommand(argv) or 'argv unreadable'})")
            for pid, argv in sorted(view.git_argv().items())
            if pid not in seen and not git_is_readonly(argv)
        ]
    except Unknown as exc:
        for lock in locks:
            out(
                caller,
                f"KEPT {lock}: cannot tell whether git runs in this repo ({exc})",
            )
        return True
    now = time.time()
    ok = True
    for lock in locks:
        try:
            st = lock.stat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            out(caller, f"KEPT {lock}: cannot stat it ({exc})")
            ok = False
            continue
        age = now - st.st_mtime
        if age < min_age:
            out(caller, f"KEPT {lock}: {int(age)}s old, younger than {int(min_age)}s")
            continue
        if busy:
            shown = "; ".join(
                f"git pid {pid} runs in {where}" for pid, where in busy[:20]
            )
            more = f" (+{len(busy) - 20} more)" if len(busy) > 20 else ""
            out(caller, f"KEPT {lock}: {shown}{more}")
            continue
        try:
            holders = view.holders(lock)
        except Unknown as exc:
            out(caller, f"KEPT {lock}: cannot tell who has it open ({exc})")
            continue
        if holders:
            out(caller, f"KEPT {lock}: open by pid {sorted(holders)}")
            continue
        try:
            maybe = view.possible_holders(lock)
        except Unknown as exc:
            out(caller, f"KEPT {lock}: cannot tell who has it open ({exc})")
            continue
        if maybe:
            shown = ", ".join(f"pid {pid} ({who})" for pid, who in maybe[:10])
            more = f" (+{len(maybe) - 10} more)" if len(maybe) > 10 else ""
            out(
                caller,
                f"KEPT {lock}: its open files cannot be listed and it may open the lock: {shown}{more}",
            )
            continue
        why = f"{int(age)}s old, no holder, no git process that may write"
        if check:
            out(caller, f"WOULD REMOVE {lock}: {why}")
            continue
        try:
            again = lock.stat()
        except FileNotFoundError:
            continue
        if (again.st_ino, again.st_mtime_ns) != (st.st_ino, st.st_mtime_ns):
            out(caller, f"KEPT {lock}: it changed while being checked")
            continue
        try:
            lock.unlink()
        except OSError as exc:
            out(caller, f"FAILED {lock}: {exc}")
            ok = False
            continue
        out(caller, f"REMOVED {lock}: {why}")
    return ok


# --- project locks ----------------------------------------------------------------------------------------


def reap_scratch_dir(caller: str, path: Path, check: bool, now: float) -> bool:
    """False when the directory could not be read or cleaned (a kept, held or changed one is not a failure)."""
    flocks: list[Path] = []
    markers: list[Path] = []
    try:
        entries = sorted(path.iterdir())
        modes = {e: e.lstat() for e in entries}
        newest = max([path.lstat().st_mtime] + [m.st_mtime for m in modes.values()])
    except FileNotFoundError:
        return True  # removed meanwhile
    except OSError as exc:
        out(caller, f"FAILED {path}: cannot read it ({exc})")
        return False
    if now - newest < SCRATCH_QUIET_S:
        out(caller, f"KEPT {path}: changed {int(now - newest)}s ago")
        return True
    for entry in entries:
        mode = modes[entry].st_mode
        if stat.S_ISLNK(mode):
            markers.append(entry)
        elif stat.S_ISREG(mode) and entry.name.endswith(".flock"):
            flocks.append(entry)
        else:
            out(caller, f"KEPT {path}: unexpected entry {entry.name}")
            return True
    fds: list[int] = []
    try:
        for lock in flocks:
            fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW)
            fds.append(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                out(caller, f"KEPT {path}: {lock.name} is held by a live process")
                return True
        what = f"{len(flocks)} free lock(s), {len(markers)} marker(s)"
        if check:
            out(caller, f"WOULD REMOVE {path}: {what}")
            return True
        # The flocks stay held until every entry is gone, so no run can take one of them meanwhile.
        for entry in markers + flocks:
            entry.unlink()
        path.rmdir()
        out(caller, f"REMOVED {path}: {what}")
        return True
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTEMPTY):
            out(caller, f"KEPT {path}: it changed during cleanup ({exc})")
            return True
        out(caller, f"FAILED {path}: {exc}")
        return False
    finally:
        for fd in fds:
            os.close(fd)


def reap_project_locks(caller: str, root: Path, check: bool) -> bool:
    if not root.is_dir():
        return True
    now = time.time()
    try:
        daemons = sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink())
    except OSError as exc:
        out(caller, f"project locks in {root}: cannot list ({exc})")
        return False
    ok = True
    for daemon in daemons:
        if daemon.name.startswith(SCRATCH_PREFIX):
            ok = reap_scratch_dir(caller, daemon, check, now) and ok
            continue
        try:
            markers = sorted(p for p in daemon.iterdir() if p.is_symlink())
        except OSError as exc:
            out(caller, f"project locks in {daemon}: cannot list ({exc})")
            ok = False
            continue
        for marker in markers:
            try:
                owner = os.readlink(marker)
            except OSError:
                continue  # removed meanwhile
            out(
                caller,
                f"KEPT RETAINED {marker} (owner {owner}): a retained project lock means the guest "
                f"state is unverified; verify the helper, workspace and guest, then on this host: unlink {marker}",
            )
    return ok


# --- leases -----------------------------------------------------------------------------------------------


def reap_leases(caller: str, lease_py: Path, check: bool) -> bool:
    if not lease_py.is_file():
        out(caller, f"leases: skipped ({lease_py} is absent)")
        return True
    argv = [sys.executable, "-I", "-B", str(lease_py), "sweep"] + (
        ["--check"] if check else []
    )
    try:
        res = subprocess.run(
            argv, capture_output=True, text=True, timeout=LEAF_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        out(caller, f"leases: sweep failed ({exc})")
        return False
    for line in (res.stdout + res.stderr).splitlines():
        if line.strip():
            out(caller, f"leases: {line.strip()}")
    # --check exits 1 after listing an EXPIRED lease: a report, not a failure. A crash also exits 1 (a traceback on
    # stderr), so exit 1 counts as a report only with an EXPIRED line on stdout and nothing on stderr.
    if res.returncode == 0:
        return True
    return (
        check
        and res.returncode == 1
        and not res.stderr.strip()
        and any(line.startswith("EXPIRED ") for line in res.stdout.splitlines())
    )


# --- main -------------------------------------------------------------------------------------------------


def default_project_lock_root() -> Path:
    raw = (
        os.environ.get("DOTFILES_PROJECT_LOCK_ROOT")
        or ".local/state/dotfiles-v2/project-locks"
    )
    path = Path(raw).expanduser()
    # Relative like tasks/lib/project-lock.sh, whose remote shell starts in the home directory.
    return path if path.is_absolute() else Path.home() / path


def default_lease_py() -> Path | None:
    """lease.py of the dotfiles-v2 checkout this reaper belongs to, never of the repo whose git locks are checked."""
    roots = [Path(r) for r in [os.environ.get("DOTFILES_V2_ROOT", "")] if r]
    roots += list(Path(__file__).resolve().parents)
    for root in roots:
        if (root / "tasks/py/lease.py").is_file():
            return root / "tasks/py/lease.py"
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lock_reaper")
    ap.add_argument(
        "--check",
        action="store_true",
        help="report what would be removed; remove nothing",
    )
    ap.add_argument("--caller", default="host:lock-reap")
    ap.add_argument("--repo", action="append", default=[], type=Path)
    ap.add_argument("--lease-py", type=Path)
    ap.add_argument("--project-lock-root", type=Path)
    ap.add_argument("--git-lock-age", type=float, default=DEFAULT_GIT_LOCK_AGE_S)
    args = ap.parse_args(argv)
    if not args.git_lock_age >= 60:
        ap.error("--git-lock-age must be at least 60 seconds")
    caller = args.caller
    if os.environ.get("DOTFILES_LOCK_REAPER") == "0":
        out(caller, "skipped (DOTFILES_LOCK_REAPER=0)")
        return 0
    try:
        lock_fd = flock_exec.acquire("lock-reaper", 0)
    except OSError as exc:
        out(caller, f"failed: cannot take the reaper lock ({exc})")
        return 1
    if lock_fd < 0:
        out(caller, "skipped: another lock reaper is running")
        return 0
    ok = True
    try:
        lease_py = args.lease_py or default_lease_py()
        if lease_py is None:
            out(
                caller,
                "leases: skipped (no dotfiles-v2 checkout with tasks/py/lease.py)",
            )
        else:
            ok = reap_leases(caller, lease_py, args.check) and ok
        view = make_view()
        for repo in args.repo:
            ok = reap_git(caller, repo, view, args.git_lock_age, args.check) and ok
        root = args.project_lock_root or default_project_lock_root()
        ok = reap_project_locks(caller, root, args.check) and ok
    # A reaper bug must never end the sync or land with a traceback.
    except Exception as exc:
        out(caller, f"failed: {type(exc).__name__}: {exc}")
        ok = False
    finally:
        os.close(lock_fd)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
