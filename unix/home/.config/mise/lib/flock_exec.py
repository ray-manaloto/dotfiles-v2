"""Run a command while holding a named per-host advisory lock (stdlib only).

    python3 -I -B flock_exec.py [--wait SECONDS] NAME -- COMMAND [ARG...]

macOS ships no flock(1), so mutating sync tasks take `fcntl.flock` through this helper. The lock
file descriptor is inherited across `exec`, so the lock is held for the whole life of COMMAND (and
dies with it, even on SIGKILL) instead of only while this helper runs.

Exit status: COMMAND's own status once it ran; 75 (EX_TEMPFAIL) when another holder keeps the lock
past --wait (default 0: fail at once); 2 for a bad invocation.
"""

from __future__ import annotations

import argparse
import fcntl
import math
import os
import re
import sys
import time
from pathlib import Path

BUSY = 75


def lock_path(name: str) -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return state / "dotfiles-v2" / f"{name}.lock"


def acquire(name: str, wait: float) -> int:
    """Open the lock file and take LOCK_EX; return the inheritable fd, or -1 when still busy."""
    path = lock_path(name)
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
            os.set_inheritable(fd, True)
            return fd


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="flock_exec")
    ap.add_argument(
        "--wait", type=float, default=0.0, help="seconds to wait for the lock"
    )
    ap.add_argument("name", help="lock name, [A-Za-z0-9._-]+")
    ap.add_argument("command", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    if not math.isfinite(args.wait) or args.wait < 0:
        ap.error("--wait must be a finite, non-negative number of seconds")
    cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not re.fullmatch(r"[A-Za-z0-9._-]+", args.name) or not cmd:
        ap.print_usage(sys.stderr)
        return 2
    if acquire(args.name, args.wait) < 0:
        sys.stderr.write(
            f"flock_exec: {args.name} is busy (another run holds {lock_path(args.name)})\n"
        )
        return BUSY
    try:
        os.execvp(cmd[0], cmd)
    except OSError as exc:
        sys.stderr.write(f"flock_exec: cannot run {cmd[0]}: {exc}\n")
        return 127


if __name__ == "__main__":
    raise SystemExit(main())
