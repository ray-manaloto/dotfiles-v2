"""Run a heavy gate while holding one of three shared host slots (kernel flock, no daemon, no reaping).

Lanes `s1`, `s2`, `s3` are three stable lock files `<dir>/s1.lock` .. `s3.lock`. A lane is admitted at a 1-minute load
below 60, 30 and 20. The facade takes `flock(LOCK_EX | LOCK_NB)` on a lane file, makes that descriptor inheritable and then
`exec`s the gate command. No wrapper stays alive: the gate process itself holds the open file description, every child that
inherits it keeps the lane busy, and the kernel frees the lane when the last holder exits or dies (SIGKILL included).

* Wait: rechecks the load after each acquire and gives the lane back when it is no longer eligible, so a waiter never sits
  on an ineligible lane. A refused attempt closes the descriptor and retries after `DOTFILES_GATE_POLL` seconds (default
  10) with 50% jitter, until `--timeout` (exit 75, the command never runs).
* Fail closed (exit 70): unreadable load, a missing/inaccessible lock dir, or any open/flock error other than "busy".
  The default dir `~/dev/tmp/gate-slots` is never created here (`DOTFILES_GATE_SLOTS_DIR` set explicitly is).
* Status (`--status`): read-only. Each lane is probed with a non-blocking shared flock, so busy/free comes from the kernel.
  The label stored in the lock file is advisory: an unlabelled busy lane prints "held, owner unknown" and a label on a free
  lane is ignored. Holder pids come from `lsof` when it is installed.
* Nested calls: the outer gate passes `DOTFILES_GATE_HELD=<lane>:<fd>`. The inner call admits itself only when that fd is
  open on the lane's lock inode (device and inode match) and a non-blocking flock on it succeeds; an environment marker
  alone never admits anything. A stale marker is dropped and the lane is acquired normally.

Test hooks: `DOTFILES_GATE_LOAD` (load stub, a float), `DOTFILES_GATE_POLL` (poll seconds).
Runs under the mise-managed python3 (`python3 -I -B`): stdlib only.
Usage: gate_slot.py [--status] [--timeout N] [--label X] [--cmd-string "<shell-quoted cmd>"] [-- cmd args...]
"""

from __future__ import annotations

import argparse
import fcntl
import math
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import NoReturn

LANES = (("s1", 60.0), ("s2", 30.0), ("s3", 20.0))
HELD_ENV = "DOTFILES_GATE_HELD"
DEFAULT_DIR = "~/dev/tmp/gate-slots"
EX_USAGE = 64
EX_FAIL_CLOSED = 70
EX_TIMEOUT = 75
HIGH_FD = 100
CONSUMED_ENV = ("usage_status", "usage_timeout", "usage_label", "usage_cmd")


def out(line: str) -> None:
    sys.stdout.write(line + "\n")


def die(code: int, msg: str) -> None:
    sys.stderr.write(f"gate:slot: {msg}\n")
    sys.exit(code)


def read_load() -> float:
    stub = os.environ.get("DOTFILES_GATE_LOAD", "")
    try:
        load = float(stub) if stub else float(os.getloadavg()[0])
    except (ValueError, OSError, AttributeError) as exc:
        die(
            EX_FAIL_CLOSED,
            f"cannot read the 1-minute load average ({stub or exc!r}); refusing to run ungated",
        )
    if not math.isfinite(load) or load < 0:
        die(
            EX_FAIL_CLOSED,
            f"load average {load!r} is not a finite non-negative number; refusing to run ungated",
        )
    return load


def lock_dir(create: bool = True) -> Path:
    explicit = os.environ.get("DOTFILES_GATE_SLOTS_DIR", "")
    path = Path(explicit or DEFAULT_DIR).expanduser()
    if explicit and create:
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            die(EX_FAIL_CLOSED, f"cannot create lock dir {path}: {exc}")
    if not path.is_dir() or not os.access(path, os.R_OK | os.W_OK | os.X_OK):
        die(
            EX_FAIL_CLOSED,
            f"lock dir {path} is missing or inaccessible (the default is only created by the cutover; "
            "set DOTFILES_GATE_SLOTS_DIR to use another one)",
        )
    return path


def lane_path(base: Path, lane: str) -> Path:
    return base / f"{lane}.lock"


def try_lock(path: Path) -> int | None:
    """Open the lane file and flock it non-blocking; None only when another holder has it (EWOULDBLOCK)."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        die(EX_FAIL_CLOSED, f"cannot open {path}: {exc}")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError as exc:
        os.close(fd)
        die(EX_FAIL_CLOSED, f"flock on {path} failed: {exc}")
    return fd


def clean(text: str, limit: int = 200) -> str:
    return re.sub(r"[^\x20-\x7e]", "?", text)[:limit]


def write_label(fd: int, label: str, cmd: list[str]) -> None:
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    line = f"pid={os.getpid()} who={clean(label, 80)} started={started} cmd={clean(os.path.basename(cmd[0]))}\n"
    try:
        os.ftruncate(fd, 0)
        os.pwrite(fd, line.encode(), 0)
    except OSError:
        pass  # the label is advisory; the lock is the truth


def acquire(base: Path, deadline: float | None, poll: float) -> tuple[str, int]:
    waited_at = time.monotonic()
    announced = 0.0
    while True:
        load = read_load()
        for lane, cap in LANES:
            if load >= cap:
                continue
            fd = try_lock(lane_path(base, lane))
            if fd is None:
                continue
            if read_load() < cap:
                return lane, fd
            os.close(
                fd
            )  # no longer eligible: never hold an ineligible lane while waiting
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            die(
                EX_TIMEOUT,
                f"no slot within the timeout (load {load:.1f}); the command was not run",
            )
        if now - announced >= 60.0:
            sys.stderr.write(
                f"gate:slot: waiting for a slot (load {load:.1f}, {now - waited_at:.0f}s so far)\n"
            )
            announced = now
        pause = poll * random.uniform(0.5, 1.5)
        if deadline is not None:
            pause = min(pause, max(0.0, deadline - now))
        time.sleep(pause)


def nested_fd(base: Path) -> tuple[str, int] | None:
    """Return the (lane, fd) of a valid inherited slot, or None; a bare environment marker never admits."""
    marker = os.environ.get(HELD_ENV, "")
    if not marker:
        return None
    lane, _, raw_fd = marker.partition(":")
    names = [name for name, _cap in LANES]
    if lane not in names or not raw_fd.isdigit():
        return None
    fd = int(raw_fd)
    try:
        held = os.fstat(fd)
        expected = os.stat(lane_path(base, lane))
        if (held.st_dev, held.st_ino) != (expected.st_dev, expected.st_ino):
            return None
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None
    return lane, fd


def holder_pids(path: Path) -> str | None:
    """Holder pids from lsof; None when lsof is missing or fails (--status says so, never silent)."""
    if shutil.which("lsof") is None:
        return None
    try:
        res = subprocess.run(
            ["lsof", "-t", "--", str(path)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode not in (0, 1):  # lsof exits 1 when nothing matches
        return None
    return " ".join(sorted(set(res.stdout.split()), key=int))


def lane_state(path: Path) -> tuple[bool, str]:
    """Kernel truth: (busy, advisory label). A missing file is free; any error other than EWOULDBLOCK fails closed."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except FileNotFoundError:
        return False, ""
    except OSError as exc:
        die(EX_FAIL_CLOSED, f"cannot open {path}: {exc}")
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True, os.pread(fd, 400, 0).decode(errors="replace").strip()
        except OSError as exc:
            die(EX_FAIL_CLOSED, f"flock probe on {path} failed: {exc}")
        return False, ""
    finally:
        os.close(fd)


def status(base: Path) -> int:
    out(f"slots dir: {base} (load {read_load():.2f})")
    for lane, cap in LANES:
        path = lane_path(base, lane)
        busy, label = lane_state(path)
        if not busy:
            out(f"{lane} (load<{cap:g}): free")
            continue
        pids = holder_pids(path)
        who = clean(label, 300) if label else "held, owner unknown"
        out(
            f"{lane} (load<{cap:g}): busy {who}"
            + (
                " [holder pids unavailable: lsof missing or failed]"
                if pids is None
                else f" [open by pids {pids}]"
                if pids
                else ""
            )
        )
    return 0


class UsageParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:  # EX_USAGE (64), not argparse's 2
        self.exit(EX_USAGE, f"gate:slot: {message}\n")


def parse(argv: list[str]) -> argparse.Namespace:
    parser = UsageParser(prog="gate_slot.py", add_help=True)
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--timeout", type=float, default=None)
    parser.add_argument("--label", default="")
    parser.add_argument("--cmd-string", default="")
    parser.add_argument("cmd", nargs="*")
    args = parser.parse_args(argv)
    if args.timeout is not None and not (
        math.isfinite(args.timeout) and args.timeout >= 0
    ):
        parser.error("--timeout must be a finite number >= 0")
    if args.cmd_string:
        try:
            args.cmd = shlex.split(args.cmd_string)
        except ValueError as exc:
            parser.error(f"--cmd-string: {exc}")
    return args


def exec_gate(cmd: list[str], lane: str, fd: int) -> None:
    env = {k: v for k, v in os.environ.items() if k not in CONSUMED_ENV}
    env[HELD_ENV] = f"{lane}:{fd}"
    os.set_inheritable(fd, True)
    # Python ignores these at startup and an ignored signal survives exec; the gate must see the defaults.
    for name in ("SIGPIPE", "SIGXFSZ"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_DFL)
    try:
        os.execvpe(cmd[0], cmd, env)
    except OSError as exc:
        die(
            127 if isinstance(exc, FileNotFoundError) else 126,
            f"cannot exec {cmd[0]}: {exc}",
        )


def main(argv: list[str] | None = None) -> int:
    args = parse(sys.argv[1:] if argv is None else argv)
    base = lock_dir(create=not args.status)
    if args.status:
        return status(base)
    if not args.cmd:
        die(
            EX_USAGE,
            "no command given; use: mise run gate:slot [--status] [--timeout N] [--label X] -- <cmd> [args...]",
        )
    if shutil.which(args.cmd[0]) is None:
        die(127, f"command not found: {args.cmd[0]}")
    held = nested_fd(base)
    if held is not None:
        exec_gate(args.cmd, *held)
    if os.environ.get(HELD_ENV):
        sys.stderr.write(
            "gate:slot: ignoring a stale DOTFILES_GATE_HELD marker (no matching open lock); acquiring\n"
        )
    deadline = None if args.timeout is None else time.monotonic() + args.timeout
    try:
        poll = float(os.environ.get("DOTFILES_GATE_POLL", "10") or "10")
    except ValueError:
        poll = -1.0
    if not (math.isfinite(poll) and poll > 0):
        die(EX_USAGE, "DOTFILES_GATE_POLL must be a finite number > 0")
    try:
        lane, fd = acquire(base, deadline, poll)
    except KeyboardInterrupt:
        return 130
    label = (
        args.label
        or os.environ.get("PLAN_ID")
        or f"{os.environ.get('USER', 'agent')}@{Path.cwd().name}"
    )
    write_label(fd, label, args.cmd)
    try:
        high = fcntl.fcntl(
            fd, fcntl.F_DUPFD, HIGH_FD
        )  # out of reach of scripts that redirect fd 3-9
        os.close(fd)
        fd = high
    except OSError:
        pass
    exec_gate(args.cmd, lane, fd)
    return 0  # unreachable: exec replaced the process


if __name__ == "__main__":
    sys.exit(main())
