"""Run a command while holding a named per-host advisory lock (stdlib only).

    python3 -I -B flock_exec.py [--wait SECONDS] [--lock-dir DIR] NAME -- COMMAND [ARG...]

macOS ships no flock(1), so mutating sync tasks take `fcntl.flock` through this helper. This process
keeps the lock descriptor and runs COMMAND as a child that never inherits it (`close_fds`), so the
lock ends with COMMAND: a backgrounded grandchild that outlives it cannot keep the lock. SIGINT,
SIGTERM and SIGHUP are forwarded to COMMAND. The lock still dies with this helper, even on SIGKILL.

Exit status: COMMAND's own status once it ran; 75 (EX_TEMPFAIL) when another holder keeps the lock
past --wait (default 0: fail at once); 2 for a bad invocation.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import math
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

BUSY = 75


def lock_path(name: str, lock_dir: Path | None = None) -> Path:
    """`<lock_dir>/<name>.lock`; by default `$XDG_STATE_HOME/dotfiles-v2/<name>.lock`."""
    if lock_dir is not None:
        return lock_dir / f"{name}.lock"
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return state / "dotfiles-v2" / f"{name}.lock"


def acquire(name: str, wait: float, lock_dir: Path | None = None) -> int:
    """Open the lock file and take LOCK_EX; return the (non-inheritable) fd, or -1 when still busy."""
    path = lock_path(name, lock_dir)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                os.close(fd)
                return -1
            time.sleep(min(0.2, remaining))
        else:
            return fd


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="flock_exec")
    ap.add_argument(
        "--wait", type=float, default=0.0, help="seconds to wait for the lock"
    )
    ap.add_argument(
        "--lock-dir",
        type=Path,
        help="directory of the lock file (default $XDG_STATE_HOME/dotfiles-v2); must be absolute",
    )
    ap.add_argument("name", help="lock name, [A-Za-z0-9._-]+")
    ap.add_argument("command", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    if not math.isfinite(args.wait) or args.wait < 0:
        ap.error("--wait must be a finite, non-negative number of seconds")
    cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
    if (
        not re.fullmatch(r"[A-Za-z0-9._-]+", args.name)
        or not cmd
        or (args.lock_dir is not None and not args.lock_dir.is_absolute())
    ):
        ap.print_usage(sys.stderr)
        return 2
    if acquire(args.name, args.wait, args.lock_dir) < 0:
        sys.stderr.write(
            f"flock_exec: {args.name} is busy (another run holds {lock_path(args.name, args.lock_dir)})\n"
        )
        return BUSY
    # Handlers go in before COMMAND starts; a signal that lands before the child exists is held and
    # forwarded right after the spawn, so the helper (and the lock) never dies ahead of COMMAND.
    box: dict[str, subprocess.Popen | None] = {"child": None}
    pending: list[int] = []

    def forward(signum: int, _frame: object) -> None:
        child = box["child"]
        if child is None:
            pending.append(signum)
            return
        with contextlib.suppress(ProcessLookupError):
            child.send_signal(signum)

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, forward)
    try:
        child = subprocess.Popen(cmd, close_fds=True)
    except OSError as exc:
        sys.stderr.write(f"flock_exec: cannot run {cmd[0]}: {exc}\n")
        return 126 if isinstance(exc, PermissionError) else 127
    box["child"] = child
    for signum in pending:
        forward(signum, None)
    rc = child.wait()
    return 128 - rc if rc < 0 else rc  # a signal death reads as 128+N, like a shell


if __name__ == "__main__":
    raise SystemExit(main())
