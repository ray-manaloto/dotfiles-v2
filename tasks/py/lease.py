"""Lease-owned background processes: start, inspect, wait for readiness, and kill.

A background process that outlives its launcher is a leak: `ssh -N -L ...` never
exits, gets reparented to the pty daemon, and nothing owns or stops it. A lease
makes ownership explicit:

    mise run lease -- start --name tunnel --deadline 15m --cmd "ssh -N -L 40895:127.0.0.1:40895 pc"

`start` runs the command in its own session (so the process group id equals the
child pid), records a lease under ~/.local/state/dotfiles-v2/leases/<id>.json
(pid, process-group id, start time, command line, port, deadline, log path), and
spawns a detached watchdog bounded by the deadline. `kill` re-checks the process
identity (pinned start time) before signalling the group, so a reused pid is
never killed. `sweep` removes dead leases and kills expired ones.

Subcommands: start, status, wait, kill, list, sweep; `_watch` is internal.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import math
import os
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_DEADLINE = "15m"
KILL_GRACE_SECONDS = 5.0
KILL_VERIFY_SECONDS = 2.0


def watcher_landing_enabled() -> bool:
    """Only an explicit opt-in may enable unattended worktree removal."""
    return os.environ.get("DOTFILES_SYNC_WATCH_LAND") == "1"


def emit(message: str) -> None:
    sys.stdout.write(message + "\n")


def state_dir() -> Path:
    override = os.environ.get("LEASE_STATE_DIR")
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(xdg) / "dotfiles-v2" / "leases"


def parse_duration(value: str) -> float:
    """Seconds for `90`, `90s`, `15m` or `1h`."""
    text = value.strip().lower()
    if not text:
        raise SystemExit("lease: empty deadline")
    unit = text[-1]
    factor = {"s": 1, "m": 60, "h": 3600}.get(unit)
    number = text[:-1] if factor else text
    try:
        amount = float(number)
    except ValueError:
        raise SystemExit(f"lease: invalid deadline {value!r}") from None
    if amount <= 0:
        raise SystemExit(f"lease: deadline must be positive: {value!r}")
    return amount * (factor or 1)


def ps_start(pid: int) -> str | None:
    """The kernel-pinned process start time, or None when the pid is gone."""
    out = subprocess.run(
        ["ps", "-o", "lstart=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    value = out.stdout.strip()
    return value or None


def live_members(pgid: int, started: str | None = None) -> list[int] | None:
    """Pids in the process group that have not exited (ps state not Z); None when ps is unreadable.

    An exited, unreaped leader (a zombie) is not live: nothing in a zombie-only group can be
    signalled, and macOS killpg on such a group fails with EPERM. When `started` (the leader's
    recorded start time) is given and a process holding pid == pgid has a different start time,
    the group id was reused by an unrelated group and nothing here belongs to the lease.
    """
    # A lease starts a new session, so the SID and original PGID are equal.
    # Darwin selects a group with -g, Linux selects the launch session with -s.
    # Also select this process so ps succeeds even after the last member exits.
    selector = "-g" if sys.platform == "darwin" else "-s"
    observer = str(os.getpid())
    try:
        out = subprocess.run(
            [
                "ps",
                selector,
                str(pgid),
                "-p",
                observer,
                "-o",
                "pid=,pgid=,stat=,lstart=",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    if out.returncode or out.stderr or not out.stdout.strip():
        return None
    members = []
    saw_observer = False
    for line in out.stdout.splitlines():
        fields = line.split(None, 3)
        if len(fields) < 4 or not fields[0].isdecimal() or not fields[1].isdecimal():
            return None
        if fields[0] == observer:
            saw_observer = True
        if fields[1] != str(pgid):
            continue
        if (
            started is not None
            and fields[0] == str(pgid)
            and " ".join(fields[3].split()) != " ".join(started.split())
        ):
            return []
        if not fields[2].startswith("Z"):
            members.append(int(fields[0]))
    return members if saw_observer else None


def group_live(pgid: int, started: str | None = None) -> bool:
    """True while the lease's process group has a live member (fail closed when ps is unreadable)."""
    members = live_members(pgid, started)
    return members is None or bool(members)


def ps_command(pid: int) -> str | None:
    out = subprocess.run(
        ["ps", "-o", "command=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    value = out.stdout.strip()
    return value or None


def lease_path(lease_id: str) -> Path:
    return state_dir() / f"{lease_id}.json"


def save(lease: dict) -> None:
    path = lease_path(lease["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp.{os.getpid()}")
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w") as pending:
            pending.write(json.dumps(lease, indent=1) + "\n")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def load(lease_id: str) -> dict:
    path = lease_path(lease_id)
    if not path.is_file():
        raise SystemExit(
            f"lease: unknown lease {lease_id!r} (run `mise run lease -- list`)"
        )
    return json.loads(path.read_text())


def all_leases(*, strict: bool = False) -> list[dict]:
    try:
        records = sorted(state_dir().iterdir())
    except FileNotFoundError:
        return []
    except OSError:
        if strict:
            raise SystemExit("lease: restore lease directory access") from None
        return []
    leases = []
    for path in records:
        if path.suffix != ".json":
            continue
        try:
            record = json.loads(path.read_text())
            if strict and (
                not isinstance(record, dict)
                or not all(isinstance(record.get(k), str) for k in ("id", "name"))
                or any(type(record.get(k)) is not int for k in ("pid", "pgid"))
                or not isinstance(record.get("started"), (str, type(None)))
                or type(record.get("deadline")) not in (int, float)
                or not math.isfinite(record["deadline"])
            ):
                raise ValueError
            leases.append(record)
        except FileNotFoundError:
            continue  # The watchdog removed it after enumeration.
        except (OSError, ValueError, OverflowError, RecursionError):
            if strict:
                raise SystemExit(f"lease: repair record {path.name}") from None
    return leases


def worktree_key(file: os.stat_result) -> str:
    return f"{file.st_dev}:{file.st_ino}"


def protects_worktree(marker: os.stat_result) -> bool:
    """A failed watchdog leaves a record for sweep, even if a child closed its inherited fd."""
    key = worktree_key(marker)
    try:
        records = list(state_dir().iterdir())
    except FileNotFoundError:
        return False
    for path in records:
        if path.suffix != ".json":
            continue
        try:
            record = json.loads(path.read_text())
        except FileNotFoundError:
            continue  # concurrently removed after verified exit
        if not isinstance(record, dict):
            raise ValueError("invalid lease record")
        if "worktrees" not in record:
            # Older leases cannot identify their worktrees after chdir.
            if pid_state(record) != "gone":
                return True
            continue
        keys = record["worktrees"]
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            raise ValueError("invalid lease worktree identity")
        if key in keys and pid_state(record) != "gone":
            return True
    return False


def can_release_after_group_exit(lease: dict) -> bool:
    """Only unattended landing needs a session census beyond the original group.

    Children may change process group and close their marker. Darwin ps's
    sess field is not the numeric SID. Use getsid for every live process,
    including other users, and defer cleanup on an incomplete snapshot.
    """
    if not watcher_landing_enabled() or lease.get("worktrees") == []:
        return True
    # Older leases also used start_new_session=True.
    sid = lease.get("sid", lease["pid"])
    if type(sid) is not int or sid <= 1 or sid != lease["pid"]:
        return False
    try:
        with subprocess.Popen(
            ["ps", "-A", "-o", "pid=,stat="],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as ps:
            try:
                table, errors = ps.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                ps.kill()
                return False
        if ps.returncode or errors:
            return False
        saw_self = False
        for row in table.splitlines():
            number, state = row.split()
            pid = int(number)
            if pid == ps.pid or state.startswith("Z"):
                continue  # The census itself has already exited.
            process_sid = os.getsid(pid)
            if process_sid < 0 or process_sid == sid:
                return False
            if pid == os.getpid():
                saw_self = True
        return saw_self
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError):
        return False


def pid_state(lease: dict) -> str:
    """Only signal the verified original group, even during startup rollback."""
    pid = int(lease["pid"])
    if pid <= 1 or pid != int(lease["pgid"]) or lease.get("sid", pid) != pid:
        return "unknown"
    started = lease.get("started")
    if not started and not lease.get("sid"):
        return "unknown"
    # live_members checks the leader's pinned start time for reuse and
    # excludes zombies. A leader-only probe can drop a live child's lease.
    members = live_members(pid, started)
    if members is None or (members and not started):
        return "unknown"
    if not members:
        return "gone" if can_release_after_group_exit(lease) else "unknown"
    if pid not in members:
        # A later job in some other session can recycle a group number.
        # Only the session created by start_new_session owns our children.
        try:
            if any(os.getsid(member) != pid for member in members):
                return "unknown"
        except OSError:
            return "unknown"
    return "alive"


def alive(lease: dict) -> bool:
    """True while a verified lease group still has live members."""
    return pid_state(lease) == "alive"


def remaining_members(lease: dict) -> list[int] | None:
    """Keep the reservation through shutdown until a complete census proves exit."""
    verify = time.monotonic() + KILL_VERIFY_SECONDS
    while True:
        survivors = live_members(lease["pgid"], lease["started"])
        if survivors == [] and not can_release_after_group_exit(lease):
            survivors = None
        if survivors == [] or time.monotonic() >= verify:
            return survivors
        time.sleep(0.1)


def kill_lease(lease: dict, reason: str) -> str:
    state = pid_state(lease)
    if state == "gone":
        lease_path(lease["id"]).unlink(missing_ok=True)
        return "already gone"
    if state == "unknown":
        raise SystemExit(
            f"lease: refusing to signal {lease['id']}: cannot verify session {lease['pid']}"
        )
    pgid = int(lease["pgid"])
    started = lease.get("started")
    result = "already gone"
    kill_error = None
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except PermissionError:
        # macOS refuses killpg with EPERM on a group that holds only an exited, unreaped
        # leader: nothing is left to signal. Any other EPERM is a real failure.
        if group_live(pgid, started):
            raise
    else:
        result = f"killed ({reason})"
        deadline = time.time() + KILL_GRACE_SECONDS
        while time.time() < deadline and group_live(pgid, started):
            time.sleep(0.2)
        if group_live(pgid, started):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError as exc:
                kill_error = exc
    survivors = remaining_members(lease)
    if survivors is None:
        raise SystemExit(
            f"lease: {lease['id']}: cannot confirm session exit; lease kept"
        )
    if survivors:
        detail = f"; SIGKILL failed: {kill_error}" if kill_error else ""
        raise SystemExit(
            f"lease: {lease['id']}: group {pgid} still has live members after SIGKILL "
            f"(pids {survivors}){detail}; lease kept"
        )
    lease_path(lease["id"]).unlink(missing_ok=True)
    return result


def port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def cmd_start(args: argparse.Namespace) -> int:
    # Hold the linked worktree's Git file shared from before spawn through the watchdog's
    # lifetime, even if the leased program changes directory. Both inherit the
    # lock so a watchdog failure cannot drop the only protection for a live child.
    cwd = Path.cwd()
    with contextlib.ExitStack() as stack:
        locks = []
        for directory in (cwd, *cwd.parents):
            marker = directory / ".git"
            if marker.is_file() and not marker.is_symlink():
                handle = stack.enter_context(marker.open("rb"))
                try:
                    fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise SystemExit(
                        "lease: sync:watch is landing this worktree"
                    ) from None
                locks.append(handle.fileno())
        return _start(args, tuple(locks))


def _start(args: argparse.Namespace, locks: tuple[int, ...]) -> int:
    if not args.cmd:
        raise SystemExit("lease: start needs --cmd")
    argv = shlex.split(args.cmd)
    if not argv:
        raise SystemExit("lease: empty --cmd")
    lease_id = secrets.token_hex(4)
    root = state_dir()
    root.mkdir(parents=True, exist_ok=True)
    log = root / f"{lease_id}.log"
    deadline = time.time() + parse_duration(args.deadline)
    # Reserve the worktree before any child can close its lock or chdir.
    # pid_state treats an unassigned PID as unknown and never signals it.
    lease = {
        "id": lease_id,
        "name": args.name or " ".join(argv[:2]),
        "pid": 0,
        "pgid": 0,
        "sid": 0,
        "worktrees": [worktree_key(os.fstat(fd)) for fd in locks],
        "started": None,
        "command": None,
        "port": args.port,
        "deadline": deadline,
        "log": str(log),
        "created": time.time(),
    }
    if lease_path(lease_id).exists():
        raise SystemExit("lease: ID already in use, retry startup")
    try:
        log.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        raise SystemExit("lease: ID already in use, retry startup") from None
    proc = None
    try:
        if locks:
            save(lease)
        with open(log, "wb") as log_file:
            proc = subprocess.Popen(
                argv,
                pass_fds=locks,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        # Popen returns after setsid succeeds. Bind the provisional
        # reservation immediately, before any fallible metadata lookups.
        lease.update(pid=proc.pid, pgid=proc.pid, sid=proc.pid)
        if locks:
            save(lease)
        started = ps_start(proc.pid)
        if not started or not live_members(proc.pid, started):
            raise ProcessLookupError("cannot confirm a live lease group")
        lease.update(started=started, command=ps_command(proc.pid))
        save(lease)
        subprocess.Popen(
            [sys.executable, "-I", "-B", __file__, "_watch", lease_id],
            pass_fds=locks,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        # Our new session leader is still an unreaped child. Its PID cannot
        # be reused until wait(), even if it already left children behind.
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                if group_live(proc.pid):
                    raise
            proc.wait(timeout=KILL_VERIFY_SECONDS)
            # A successful group signal and a reaped leader do not prove
            # that every descendant exited. Keep the reservation on doubt.
            if remaining_members(lease) != []:
                raise SystemExit(
                    f"lease: startup failed for {lease_id}, cannot confirm group exit or session exit "
                    f"(pgid {proc.pid}). Inspect before cleanup."
                ) from None
        lease_path(lease_id).unlink(missing_ok=True)
        log.unlink(missing_ok=True)
        raise SystemExit(
            f"lease: startup failed ({type(exc).__name__}), no live group"
        ) from None
    emit(lease_id)
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    lease = load(args.id)
    deadline = float(lease["deadline"])
    while time.time() < deadline:
        # A transient inspection failure is not a deadline. Keep protecting
        # the worktree unless the process group is confirmed gone.
        if pid_state(lease) == "gone":
            lease_path(args.id).unlink(missing_ok=True)
            return 0
        # Release the worktree lock promptly after a successful explicit
        # kill, without running a full process census on every wakeup.
        check_at = min(deadline, time.time() + 60)
        while (remaining := check_at - time.time()) > 0:
            if not lease_path(args.id).exists():
                return 0
            time.sleep(min(1.0, remaining))
    state = pid_state(lease)
    if state == "alive":
        kill_lease(lease, "deadline")
    elif state == "gone":
        lease_path(lease["id"]).unlink(missing_ok=True)
    # unknown: keep the record so a human or sweep can inspect it.
    return 0


def lease_view(lease: dict) -> dict:
    return {
        **lease,
        "alive": alive(lease),
        "expired": time.time() >= float(lease["deadline"]),
        "remaining_seconds": round(max(0.0, float(lease["deadline"]) - time.time()), 1),
    }


def cmd_status(args: argparse.Namespace) -> int:
    leases = [load(args.id)] if args.id else all_leases()
    views = [lease_view(lease) for lease in leases]
    if args.json or not args.id:
        emit(json.dumps(views, indent=1))
    else:
        view = views[0]
        emit(
            f"{view['id']} {view['name']}: alive={view['alive']} pid={view['pid']} "
            f"pgid={view['pgid']} port={view['port']} remaining={view['remaining_seconds']}s"
        )
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    views = [lease_view(lease) for lease in all_leases()]
    if args.json:
        emit(json.dumps(views, indent=1))
        return 0
    for view in views:
        emit(
            f"{view['id']}  {view['name']:<30} alive={view['alive']!s:<5} "
            f"pid={view['pid']:<8} port={view['port']} remaining={view['remaining_seconds']}s"
        )
    if not views:
        emit("no leases")
    return 0


def cmd_wait(args: argparse.Namespace) -> int:
    lease = load(args.id)
    port = args.port if args.port is not None else lease.get("port")
    deadline = float(lease["deadline"])
    ready = False
    while time.time() < deadline:
        if not alive(lease):
            emit(f"EXITED {lease['id']}")
            return 1 if (args.until_ready and not ready) else 0
        if port and port_open(int(port)):
            if not ready:
                emit(f"READY {lease['id']} port {port}")
                ready = True
            if args.until_ready:
                return 0
        time.sleep(1.0)
    emit(f"EXPIRED {lease['id']}")
    return 1


def cmd_kill(args: argparse.Namespace) -> int:
    lease = load(args.id)
    emit(f"{lease['id']}: {kill_lease(lease, 'requested')}")
    return 0


def cmd_sweep(args: argparse.Namespace) -> int:
    expired = dead = survivors = 0
    for lease in all_leases(strict=args.check):
        state = pid_state(lease)
        if state == "gone":
            dead += 1
            if args.check:
                emit(f"DEAD {lease['id']} {lease['name']}")
            else:
                lease_path(lease["id"]).unlink(missing_ok=True)
        elif state == "unknown":
            if args.check and time.time() >= float(lease["deadline"]):
                expired += 1
                emit(
                    f"UNKNOWN {lease['id']} expired, kept. Check with `ps -p {lease['pid']}`"
                )
                continue
            emit(
                f"UNKNOWN {lease['id']} {lease['name']} pid={lease['pid']} cannot verify session; kept"
            )
        elif time.time() >= float(lease["deadline"]):
            expired += 1
            if args.check:
                emit(f"EXPIRED {lease['id']} {lease['name']} pid={lease['pid']}")
            else:
                try:
                    emit(f"{lease['id']}: {kill_lease(lease, 'expired')}")
                except SystemExit as exc:
                    survivors += 1
                    emit(f"{lease['id']}: skipped: {exc}")
    if args.check and expired:
        return 1
    emit(f"sweep: {expired} expired, {dead} dead, {survivors} not killed")
    return 1 if survivors else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lease")
    sub = parser.add_subparsers(dest="action", required=True)
    start = sub.add_parser("start")
    start.add_argument("--name")
    start.add_argument("--deadline", default=DEFAULT_DEADLINE)
    start.add_argument("--port", type=int)
    start.add_argument("--cmd", required=True)
    start.set_defaults(func=cmd_start)
    watch = sub.add_parser("_watch")
    watch.add_argument("id")
    watch.set_defaults(func=cmd_watch)
    for name, func in (("status", cmd_status), ("list", cmd_list)):
        p = sub.add_parser(name)
        p.add_argument("--id")
        p.add_argument("--json", action="store_true")
        p.set_defaults(func=func)
    wait = sub.add_parser("wait")
    wait.add_argument("--id", required=True)
    wait.add_argument("--port", type=int)
    wait.add_argument("--until-ready", action="store_true")
    wait.set_defaults(func=cmd_wait)
    kill = sub.add_parser("kill")
    kill.add_argument("--id", required=True)
    kill.set_defaults(func=cmd_kill)
    sweep = sub.add_parser("sweep")
    sweep.add_argument("--check", action="store_true")
    sweep.set_defaults(func=cmd_sweep)
    return parser


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
