#!/usr/bin/env python3
"""Disk guard for a Mac Docker Desktop image build (#649, mac-disk-incident 2026-12-02 section 10).

`mac_build_guard.py [--start-gib N] [--abort-gib N] [--interval S] -- <build argv...>`

- Refuses to start the build unless the Mac data volume has at least `--start-gib` (default 40) GiB free.
- While the build runs, polls free space every `--interval` seconds and stops the whole build process group
  (SIGINT, so buildx cancels its BuildKit solve; SIGKILL after a grace period) once free space drops under
  `--abort-gib` (default 25) GiB.
- An unreadable free-space reading fails closed: no start, or an abort mid-build.

Free space comes from `gate_slot.disk_reading()` (#463's mac-disk-guard reader: `statvfs` of the
`/System/Volumes/Data` volume on macOS, `f_bavail` bytes). Exit status: the build's own on success or
build failure, 73 when the guard refused or aborted, 75 when the docker-build lock stayed busy (another
Mac build or a cache prune held it past the wait; nothing started), 64 on usage errors.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import importlib.util
import math
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from functools import cache
from pathlib import Path
from typing import Any, NoReturn

GIB = 1 << 30
EX_DISK = 73  # gate_slot's EX_DISK_FULL
EX_USAGE = 64
EX_TEMPFAIL = 75  # the docker-build lock stayed busy: retry, nothing was started
START_GIB = 40.0
ABORT_GIB = 25.0
INTERVAL_S = 10.0
GRACE_S = 20.0
# A build holds the docker-build lock exclusively (#1212): Mac builds run one at a time instead of
# splitting Docker Desktop's network and CPU, and a host:reclaim cap prune (fleet/reclaim.py) skips
# instead of evicting warm layers under a build. The wait covers one full image build and is bounded,
# so a build is never blocked forever; DOTFILES_MAC_BUILD_LOCK_WAIT_S overrides it. The holder writes
# one line about itself into the lock file, and a waiter prints it.
LOCK_WAIT_S = 7200.0
LOCK_WAIT_ENV = "DOTFILES_MAC_BUILD_LOCK_WAIT_S"
WAIT_REPORT_S = 300.0
_STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
HERE = Path(__file__).resolve()


def _build_lock_path() -> Path:
    """The docker-build lock file: same convention as flock_exec.lock_path."""
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return state / "dotfiles-v2" / "docker-build.lock"


def acquire_build_lock(wait: float) -> tuple[int | None, str]:
    """Take the docker-build lock exclusively, waiting up to *wait* seconds.

    Returns ``(fd, "")`` on success and ``(None, reason)`` otherwise. Exclusive, so Mac builds run
    one at a time; the size-cap prune in fleet/reclaim.py and docker:desktop-converge take it the
    same way. While waiting it prints the holder's line on entry and every WAIT_REPORT_S. The fd
    stays open for the life of the build; the kernel releases it when this process ends.
    """
    path = _build_lock_path()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        return None, f"cannot open {path}: {exc}"
    start = time.monotonic()
    deadline = start + max(wait, 0.0)
    next_report = start
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            now = time.monotonic()
            if now >= deadline:
                os.close(fd)
                return None, f"busy after {wait:g}s (held by {lock_holder(path)})"
            if now >= next_report:
                say(
                    f"waiting for the docker-build lock ({now - start:.0f}s of {wait:g}s): held by {lock_holder(path)}"
                )
                next_report = now + WAIT_REPORT_S
            time.sleep(min(1.0, max(deadline - time.monotonic(), 0.0)))
        except OSError as exc:
            os.close(fd)
            return None, f"cannot lock {path}: {exc}"
        else:
            record_holder(fd)
            return fd, ""


def lock_wait_s() -> float:
    """The lock wait: LOCK_WAIT_S, or a finite non-negative DOTFILES_MAC_BUILD_LOCK_WAIT_S."""
    try:
        value = float(os.environ.get(LOCK_WAIT_ENV, ""))
    except ValueError:
        return LOCK_WAIT_S
    return value if math.isfinite(value) and value >= 0 else LOCK_WAIT_S


def record_holder(fd: int) -> None:
    """Write who holds the lock into the lock file (best effort: the lock itself is the flock)."""
    line = f"pid {os.getpid()} mac_build_guard build since {time.strftime('%Y-%m-%dT%H:%M:%S%z')}\n"
    with contextlib.suppress(OSError):
        os.ftruncate(fd, 0)
        os.pwrite(fd, line.encode(), 0)


def lock_holder(path: Path) -> str:
    """The holder's line from the lock file, or a description of the holders that write none."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        text = ""
    line = text.splitlines()[0][:200] if text else ""
    parts = line.split()
    if len(parts) > 1 and parts[0] == "pid" and parts[1].isdigit():
        try:
            os.kill(int(parts[1]), 0)
        except ProcessLookupError:
            line = ""  # a finished holder's line; the live holder wrote none
        except OSError:
            pass  # alive under another user
    return line or "a holder that records nothing (the host:reclaim cap prune)"


@cache
def _gate_slot():
    spec = importlib.util.spec_from_file_location(
        "gate_slot_for_mac_build_guard", HERE.parent / "gate_slot.py"
    )
    if spec is None or spec.loader is None:
        raise ImportError("cannot load gate_slot.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def free_bytes() -> int | None:
    """Free bytes on the Mac data volume, or None when it cannot be read (callers fail closed)."""
    if os.environ.get("DOTFILES_GATE_TEST_HOOKS") == "1":
        # Test hook, honoured only with the gate test switch (gate_slot.disk_hook's rule): a file holding free GiB.
        stub = os.environ.get("DOTFILES_MAC_BUILD_FREE_GIB_FILE")
        if stub:
            # Parenthesized tuple / 3.9 syntax: this file runs under macOS /usr/bin/python3 (3.9.6).
            try:
                value = float(Path(stub).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            if not (math.isfinite(value) and value >= 0):
                return None
            try:
                return int(value * GIB)
            except OverflowError:
                return None
    try:
        _path, _percent, free = _gate_slot().disk_reading()
    except SystemExit:  # disk_reading() exits on an unreadable volume
        return None
    except Exception:
        return None
    if free is None or free < 0:
        return None
    return int(free)


def say(msg: str) -> None:
    sys.stderr.write(f"mac-build-guard: {msg}\n")
    sys.stderr.flush()


def gib(value: int) -> str:
    return f"{value / GIB:.1f} GiB"


def stop_group(proc: subprocess.Popen, grace: float) -> None:
    """SIGINT the build's group (buildx cancels its solve), then SIGKILL whatever is left of it.

    The SIGKILL is sent even when the leader exits in time: a group member that ignores SIGINT (a
    background job of a non-interactive shell does) would otherwise keep building.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGINT)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=grace)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


def start_problem(free: int | None, start_gib: float) -> str | None:
    """Why a build must not start (fail-closed), or None when it may."""
    if free is None:
        return "cannot read free space on the Mac data volume; refusing to start the build (fail-closed)"
    if free < start_gib * GIB:
        return (
            f"only {gib(free)} free on the Mac data volume, below the {start_gib:g} GiB needed to start an image "
            "build; the build was not started. Free space first (`mise run host:reclaim`, docs/disk-watch.md)."
        )
    return None


def run(
    argv: Sequence[str],
    *,
    start_gib: float = START_GIB,
    abort_gib: float = ABORT_GIB,
    interval: float = INTERVAL_S,
    grace: float = GRACE_S,
    lock_wait: float | None = None,
    reader: Callable[[], int | None] = free_bytes,
    restore_signals: bool = True,
) -> int:
    free = reader()
    problem = start_problem(free, start_gib)
    if problem:
        say(problem)
        return EX_DISK
    # The build runs in its own process group so an abort can stop all of it. A watcher in that group
    # SIGKILLs the group once the guard is gone (killed by a step timeout, OOM or a crash), so a build can
    # never outlive its disk guard. `exec` keeps the build in the foreground: a non-interactive shell's
    # async jobs ignore SIGINT, which must still reach buildx so it cancels its solve.
    keeper = f'(while kill -0 {os.getpid()} 2>/dev/null; do sleep 1; done; kill -KILL 0) & exec "$@"'
    # Held for the whole build: the scheduled BuildKit cap prune in fleet/reclaim.py takes the
    # same lock exclusively and skips while any build runs.
    if lock_wait is None:
        lock_wait = lock_wait_s()
    try:
        lock_fd, lock_problem = acquire_build_lock(lock_wait)
    except KeyboardInterrupt:
        # Nothing is spawned yet, so there is no group to tear down; exit like the mid-build case.
        say("interrupted while waiting for the docker-build lock; nothing was started")
        return 128 + signal.SIGINT
    if lock_fd is None:
        if lock_problem.startswith("busy"):
            say(
                f"docker-build lock {lock_problem}; not starting the build (retry once it is free)"
            )
            return EX_TEMPFAIL
        # Not busy: the lock itself is unusable (state dir unwritable, unsupported filesystem).
        # The cap prune opens the same path and fails the same way, so no prune can evict this
        # build's cache; only a busy lock (a prune actually running) refuses with exit 75.
        say(
            f"docker-build lock unavailable ({lock_problem}); starting the build without it"
        )
    # The lock wait can last up to lock_wait seconds, so the reading above may be stale:
    # free space is checked again right before the build is spawned (same fail-closed exit 73).
    free = reader()
    problem = start_problem(free, start_gib)
    if problem:
        say(f"{problem} (rechecked after the docker-build lock wait)")
        if lock_fd is not None:
            with contextlib.suppress(OSError):
                os.close(lock_fd)
        return EX_DISK
    assert free is not None  # start_problem returned None: the reading is usable
    say(
        f"{gib(free)} free (start floor {start_gib:g} GiB, abort under {abort_gib:g} GiB); starting the build"
    )

    class Stop(Exception):
        pass

    stopped: list[int] = []
    defer: list[bool] = [True]
    old: dict[int, Any] = {}
    proc: subprocess.Popen | None = None

    def forward(signum: int, _frame: object) -> None:
        # Only the first signal raises out of Popen.wait; later signals are ignored cleanly
        # while keeping `forward` active so Python 3.15 never logs an OSError race.
        if stopped:
            return
        stopped.append(signum)
        if not defer[0]:
            raise Stop(signum)

    def teardown() -> None:
        if not stopped:
            stopped.append(0)
        if proc is not None:
            stop_group(proc, grace)

    try:
        # Register signal handlers BEFORE spawning Popen so a signal arriving during or right
        # after spawn is latched safely instead of killing the guard with an unowned child.
        for s in _STOP_SIGNALS:
            old[s] = signal.signal(s, forward)
        if stopped:
            raise Stop(stopped[0])
        try:
            proc = subprocess.Popen(
                ["/bin/sh", "-c", keeper, "mac-build-guard", *argv],
                start_new_session=True,
            )
        except OSError as exc:
            say(f"cannot start the build: {exc}")
            return 127
        defer[0] = False
        if stopped:
            raise Stop(stopped[0])
        while True:
            try:
                code = proc.wait(timeout=interval)
            except subprocess.TimeoutExpired:
                pass
            else:
                if not stopped:
                    stopped.append(0)
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(
                        proc.pid, signal.SIGKILL
                    )  # the watcher, now that the build is done
                return 128 - code if code < 0 else code
            free = reader()
            if free is None or free < abort_gib * GIB:
                left = "an unreadable amount of" if free is None else gib(free)
                say(
                    f"{left} free on the Mac data volume, under the {abort_gib:g} GiB abort floor; "
                    "stopping the build (its process group gets SIGINT, then SIGKILL)"
                )
                teardown()
                return EX_DISK
    except Stop as stop:
        teardown()
        return 128 + stop.args[0]
    finally:
        defer[0] = True
        if lock_fd is not None:
            with contextlib.suppress(OSError):
                os.close(lock_fd)
        if not stopped:
            stopped.append(0)
        old_mask = None
        if hasattr(signal, "pthread_sigmask"):
            old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, _STOP_SIGNALS)
        # Drain any already-tripped signal through `forward` (now a no-op because `stopped`
        # is non-empty) before changing handlers so Python 3.15 cannot raise OSError.
        time.sleep(0)
        # Install SIG_IGN before unblocking `_STOP_SIGNALS` so any signal queued while
        # blocked during teardown is discarded rather than firing the caller's handler.
        for s in old:
            with contextlib.suppress(OSError):
                signal.signal(s, signal.SIG_IGN)
        if old_mask is not None:
            signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
        if restore_signals:
            for s, handler in old.items():
                with contextlib.suppress(OSError):
                    signal.signal(s, handler)


class _GuardParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        say(message)
        self.exit(EX_USAGE)


def main(argv: Sequence[str] | None = None, *, restore_signals: bool = True) -> int:
    parser = _GuardParser(
        prog="mac_build_guard.py",
        description=__doc__.splitlines()[0],
        allow_abbrev=False,
    )
    parser.add_argument("--start-gib", type=float, default=START_GIB)
    parser.add_argument("--abort-gib", type=float, default=ABORT_GIB)
    parser.add_argument("--interval", type=float, default=INTERVAL_S)
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    if (
        not cmd
        or not (
            math.isfinite(args.start_gib)
            and math.isfinite(args.abort_gib)
            and math.isfinite(args.interval)
        )
        or not 0 < args.abort_gib <= args.start_gib
        or args.interval <= 0
    ):
        say(
            "usage: mac_build_guard.py [--start-gib N] [--abort-gib N<=start] [--interval S] -- <build argv>"
        )
        return EX_USAGE
    return run(
        cmd,
        start_gib=args.start_gib,
        abort_gib=args.abort_gib,
        interval=args.interval,
        restore_signals=restore_signals,
    )


if __name__ == "__main__":
    sys.exit(main(restore_signals=False))
