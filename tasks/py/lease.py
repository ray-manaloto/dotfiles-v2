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
    out = subprocess.run(
        ["ps", "-A", "-o", "pid=,pgid=,stat=,lstart="],
        capture_output=True,
        text=True,
        check=False,
    )
    if out.returncode != 0 or not out.stdout.strip():
        return None
    members = []
    for line in out.stdout.splitlines():
        fields = line.split(None, 3)
        if len(fields) < 4 or fields[1] != str(pgid):
            continue
        if (
            started is not None
            and fields[0] == str(pgid)
            and " ".join(fields[3].split()) != " ".join(started.split())
        ):
            return []
        if not fields[2].startswith("Z"):
            members.append(int(fields[0]))
    return members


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
    tmp.write_text(json.dumps(lease, indent=1) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load(lease_id: str) -> dict:
    path = lease_path(lease_id)
    if not path.is_file():
        raise SystemExit(
            f"lease: unknown lease {lease_id!r} (run `mise run lease -- list`)"
        )
    return json.loads(path.read_text())


def all_leases() -> list[dict]:
    root = state_dir()
    if not root.is_dir():
        return []
    leases = []
    for path in sorted(root.glob("*.json")):
        try:
            leases.append(json.loads(path.read_text()))
        except (OSError, json.JSONDecodeError):
            continue
    return leases


def pid_state(lease: dict) -> str:
    """alive, gone, or unknown (the pid exists but ps could not read it)."""
    pid = int(lease["pid"])
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        pass
    started = ps_start(pid)
    if started is None:
        return "unknown"
    # A different start time means the leased process exited and the pid was
    # reused; the lease is stale, and we never signal a process we cannot match.
    return "alive" if started == lease.get("started") else "gone"


def alive(lease: dict) -> bool:
    """True only when the recorded pid still is the recorded process."""
    return pid_state(lease) == "alive"


def kill_lease(lease: dict, reason: str) -> str:
    state = pid_state(lease)
    if state == "gone":
        lease_path(lease["id"]).unlink(missing_ok=True)
        return "already gone"
    if state == "unknown":
        raise SystemExit(
            f"lease: refusing to signal {lease['id']}: pid {lease['pid']} exists but ps cannot read it"
        )
    pgid = int(lease["pgid"])
    started = lease.get("started")
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        lease_path(lease["id"]).unlink(missing_ok=True)
        return "already gone"
    except PermissionError:
        # macOS refuses killpg with EPERM on a group that holds only an exited, unreaped
        # leader: nothing is left to signal. Any other EPERM is a real failure.
        if group_live(pgid, started):
            raise
        lease_path(lease["id"]).unlink(missing_ok=True)
        return "already gone"
    deadline = time.time() + KILL_GRACE_SECONDS
    while time.time() < deadline and group_live(pgid, started):
        time.sleep(0.2)
    if group_live(pgid, started):
        kill_error = None
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError as exc:
            kill_error = exc
        verify = time.time() + KILL_VERIFY_SECONDS
        survivors = live_members(pgid, started)
        while (survivors is None or survivors) and time.time() < verify:
            time.sleep(0.1)
            survivors = live_members(pgid, started)
        if survivors is None or survivors:
            # Keep the lease so the survivors stay tracked and a later sweep can retry.
            detail = f"; SIGKILL failed: {kill_error}" if kill_error else ""
            raise SystemExit(
                f"lease: {lease['id']}: group {pgid} still has live members after SIGKILL "
                f"(pids {survivors if survivors is not None else 'unknown: ps unreadable'}){detail}; lease kept"
            )
    lease_path(lease["id"]).unlink(missing_ok=True)
    return f"killed ({reason})"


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
    log.touch(mode=0o600, exist_ok=True)
    with open(log, "wb") as log_file:
        proc = subprocess.Popen(
            argv,
            pass_fds=locks,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    started = ps_start(proc.pid)
    if started is None:
        raise SystemExit("lease: the process exited before it could be recorded")
    lease = {
        "id": lease_id,
        "name": args.name or " ".join(argv[:2]),
        "pid": proc.pid,
        "pgid": os.getpgid(proc.pid),
        "started": started,
        "command": ps_command(proc.pid),
        "port": args.port,
        "deadline": deadline,
        "log": str(log),
        "created": time.time(),
    }
    try:
        save(lease)
        subprocess.Popen(
            [sys.executable, "-I", "-B", __file__, "_watch", lease_id],
            pass_fds=locks,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        # No watchdog will enforce the deadline. Verify identity and reap the
        # group before the parent releases its share of the linked-tree lock.
        kill_lease(lease, "startup failed")
        proc.wait(timeout=KILL_VERIFY_SECONDS)
        raise SystemExit(
            f"lease: startup failed ({type(exc).__name__}), child stopped"
        ) from None
    emit(lease_id)
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    lease = load(args.id)
    deadline = float(lease["deadline"])
    while time.time() < deadline and alive(lease):
        time.sleep(min(60.0, max(0.2, deadline - time.time())))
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
    for lease in all_leases():
        state = pid_state(lease)
        if state == "gone":
            dead += 1
            if args.check:
                emit(f"DEAD {lease['id']} {lease['name']}")
            else:
                lease_path(lease["id"]).unlink(missing_ok=True)
        elif state == "unknown":
            emit(
                f"UNKNOWN {lease['id']} {lease['name']} pid={lease['pid']} ps cannot read it; kept"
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
