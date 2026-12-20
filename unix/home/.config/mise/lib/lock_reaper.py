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
  Assumption: the git process is visible in this pid namespace and runs with its cwd inside the repo (a worktree or
  the common dir); a git started elsewhere with --git-dir, or in another container sharing a bind mount, is not seen.
  The one-hour floor is what covers those.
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


def out(caller: str, line: str) -> None:
    sys.stdout.write(f"{caller}: lock-reap: {line}\n")
    sys.stdout.flush()


# --- process view -----------------------------------------------------------------------------------------


class Unknown(Exception):
    """The process table could not be read well enough to decide; the caller keeps the lock."""


def _proc_scan(
    proc: str = "/proc",
) -> tuple[dict[str, set[int]], list[tuple[int, str]]]:
    """Linux: (open path -> pids, [(pid, cwd) of git processes]) from /proc. Raises Unknown on doubt."""
    opened: dict[str, set[int]] = {}
    git_cwds: list[tuple[int, str]] = []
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
            fds = os.listdir(f"{base}/fd")
        except FileNotFoundError:
            continue
        except PermissionError:
            continue  # another user's process: it cannot hold a lock in this user's private dirs
        for fd in fds:
            try:
                target = os.readlink(f"{base}/fd/{fd}")
            except OSError:
                continue
            opened.setdefault(target, set()).add(pid)
    return opened, git_cwds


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
        self._scan: tuple[dict[str, set[int]], list[tuple[int, str]]] | None = None

    def _linux(self) -> tuple[dict[str, set[int]], list[tuple[int, str]]]:
        if self._scan is None:
            self._scan = _proc_scan()
        return self._scan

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
        env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"),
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
            pid, cwd = busy[0]
            out(caller, f"KEPT {lock}: git pid {pid} runs in {cwd}")
            continue
        try:
            holders = view.holders(lock)
        except Unknown as exc:
            out(caller, f"KEPT {lock}: cannot tell who has it open ({exc})")
            continue
        if holders:
            out(caller, f"KEPT {lock}: open by pid {sorted(holders)}")
            continue
        why = f"{int(age)}s old, no holder, no git process in the repo"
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


def reap_scratch_dir(caller: str, path: Path, check: bool, now: float) -> None:
    try:
        entries = sorted(path.iterdir())
        newest = max([path.lstat().st_mtime] + [e.lstat().st_mtime for e in entries])
    except OSError as exc:
        out(caller, f"KEPT {path}: cannot read it ({exc})")
        return
    if now - newest < SCRATCH_QUIET_S:
        out(caller, f"KEPT {path}: changed {int(now - newest)}s ago")
        return
    flocks: list[Path] = []
    markers: list[Path] = []
    for entry in entries:
        mode = entry.lstat().st_mode
        if stat.S_ISLNK(mode):
            markers.append(entry)
        elif stat.S_ISREG(mode) and entry.name.endswith(".flock"):
            flocks.append(entry)
        else:
            out(caller, f"KEPT {path}: unexpected entry {entry.name}")
            return
    fds: list[int] = []
    try:
        for lock in flocks:
            fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW)
            fds.append(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                out(caller, f"KEPT {path}: {lock.name} is held by a live process")
                return
        what = f"{len(flocks)} free lock(s), {len(markers)} marker(s)"
        if check:
            out(caller, f"WOULD REMOVE {path}: {what}")
            return
        # The flocks stay held until every entry is gone, so no run can take one of them meanwhile.
        for entry in markers + flocks:
            entry.unlink()
        path.rmdir()
        out(caller, f"REMOVED {path}: {what}")
    except OSError as exc:
        out(caller, f"KEPT {path}: {exc}")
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
    for daemon in daemons:
        if daemon.name.startswith(SCRATCH_PREFIX):
            reap_scratch_dir(caller, daemon, check, now)
            continue
        try:
            markers = sorted(p for p in daemon.iterdir() if p.is_symlink())
        except OSError as exc:
            out(caller, f"project locks in {daemon}: cannot list ({exc})")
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
    return True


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
    # --check exits 1 after listing an EXPIRED lease: a report, not a failure. Any other non-zero exit is a failure.
    if res.returncode == 0:
        return True
    return check and res.returncode == 1 and "EXPIRED " in res.stdout


# --- main -------------------------------------------------------------------------------------------------


def default_project_lock_root() -> Path:
    raw = (
        os.environ.get("DOTFILES_PROJECT_LOCK_ROOT")
        or ".local/state/dotfiles-v2/project-locks"
    )
    path = Path(raw).expanduser()
    # Relative like tasks/lib/project-lock.sh, whose remote shell starts in the home directory.
    return path if path.is_absolute() else Path.home() / path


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
        lease_py = args.lease_py or (
            args.repo[0] / "tasks" / "py" / "lease.py" if args.repo else None
        )
        if lease_py is not None:
            ok = reap_leases(caller, lease_py, args.check) and ok
        view = ProcessView()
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
