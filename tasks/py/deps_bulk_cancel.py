"""Process cancellation shared by the dependency coordinator and resolvers."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from typing import Any

_ACTIVE_CHILDREN: set[subprocess.Popen[Any]] = set()
_BOUNDARY_DEPTH = 0
_ROLLBACK_DEPTH = 0
_DEFERRED_CANCELLATION = False
_GROUP_TERM_GRACE_SECONDS = 2.0


class CancellationRequested(KeyboardInterrupt):
    """Cancellation that cannot be mistaken for a resolver or I/O failure."""

    preserve_paths: tuple[str, ...]

    def __init__(self, message: str, *, preserve_paths: Iterable[str] = ()) -> None:
        super().__init__(message)
        self.preserve_paths = tuple(sorted({str(path) for path in preserve_paths}))


def add_preserved_paths(exc: CancellationRequested, paths: Iterable[str]) -> None:
    """Attach paths changed outside the trial to a cancellation exception."""
    current: set[str] = set(getattr(exc, "preserve_paths", ()))
    current.update(str(path) for path in paths)
    exc.preserve_paths = tuple(sorted(current))


def _signal_children() -> None:
    for child in tuple(_ACTIVE_CHILDREN):
        _signal_child(child)


def _finish_child(child: subprocess.Popen[Any]) -> None:
    _signal_child(child)
    deadline = time.monotonic() + _GROUP_TERM_GRACE_SECONDS
    while _group_exists(child.pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    if _group_exists(child.pid):
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            if child.poll() is None:
                child.kill()
    if child.poll() is None:
        child.wait()


def _group_exists(group_id: int) -> bool:
    try:
        os.killpg(group_id, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _note_deferred_cancellation(signum: int, frame: Any) -> None:
    global _DEFERRED_CANCELLATION
    _DEFERRED_CANCELLATION = True


@contextmanager
def cancellation_boundary() -> Generator[None]:
    """Convert coordinator termination signals into rollback-safe cancellation."""
    global _BOUNDARY_DEPTH, _DEFERRED_CANCELLATION
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    if _BOUNDARY_DEPTH:
        _BOUNDARY_DEPTH += 1
        try:
            yield
        finally:
            _BOUNDARY_DEPTH -= 1
        return
    previous_handlers = {
        signum: signal.getsignal(signum)
        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
    }

    def cancel(signum: int, frame: Any) -> None:
        if _ROLLBACK_DEPTH:
            _note_deferred_cancellation(signum, frame)
            return
        _signal_children()
        raise CancellationRequested(
            f"dependency update cancelled by {signal.Signals(signum).name}"
        )

    _BOUNDARY_DEPTH = 1
    _DEFERRED_CANCELLATION = False
    for signum in previous_handlers:
        signal.signal(signum, cancel)
    try:
        yield
    finally:
        _BOUNDARY_DEPTH = 0
        for signum, previous in previous_handlers.items():
            signal.signal(signum, previous)
    if _DEFERRED_CANCELLATION:
        _DEFERRED_CANCELLATION = False
        raise CancellationRequested("dependency update cancelled during rollback")


@contextmanager
def rollback_boundary() -> Generator[None]:
    """Defer another termination signal until restoration has completed."""
    global _ROLLBACK_DEPTH, _DEFERRED_CANCELLATION
    owned_handlers: dict[int, Any] = {}
    if _BOUNDARY_DEPTH == 0 and threading.current_thread() is threading.main_thread():
        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            owned_handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, _note_deferred_cancellation)
    _ROLLBACK_DEPTH += 1
    pending: BaseException | None = None
    try:
        yield
    except BaseException as exc:
        pending = exc
    finally:
        _ROLLBACK_DEPTH -= 1
        for signum, previous in owned_handlers.items():
            signal.signal(signum, previous)
    deferred = _DEFERRED_CANCELLATION and _ROLLBACK_DEPTH == 0
    if deferred:
        _DEFERRED_CANCELLATION = False
    if deferred and not isinstance(pending, CancellationRequested):
        raise CancellationRequested(
            "dependency update cancelled during rollback"
        ) from pending
    if pending is not None:
        raise pending


@contextmanager
def managed_popen(*args: Any, **kwargs: Any) -> Generator[subprocess.Popen[Any]]:
    """Track a child process group so the active cancellation boundary can stop it."""
    kwargs.setdefault("start_new_session", True)
    child: subprocess.Popen[Any] | None = None
    try:
        # A termination arriving after Popen has created the session but before
        # registration would leave an unowned process group. Defer it through
        # both operations; the outer finally can then reap the registered child.
        with rollback_boundary():
            child = subprocess.Popen(*args, **kwargs)
            _ACTIVE_CHILDREN.add(child)
        assert child is not None
        yield child
    finally:
        if child is not None:
            # Repeated TERM/HUP/INT must not interrupt escalation, wait, or
            # registry removal while a caller is already unwinding cancellation.
            with rollback_boundary():
                try:
                    _finish_child(child)
                finally:
                    _ACTIVE_CHILDREN.discard(child)


def _signal_child(child: subprocess.Popen[Any]) -> None:
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except PermissionError:
        if child.poll() is None:
            child.terminate()


def run(*popenargs: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    """Cancellation-aware subset of subprocess.run used by resolver children."""
    check = kwargs.pop("check", False)
    timeout = kwargs.pop("timeout", None)
    input_data = kwargs.pop("input", None)
    capture_output = kwargs.pop("capture_output", False)
    if input_data is not None:
        if kwargs.get("stdin") is not None:
            raise ValueError("stdin and input arguments may not both be used")
        kwargs["stdin"] = subprocess.PIPE
    if capture_output:
        if "stdout" in kwargs or "stderr" in kwargs:
            raise ValueError(
                "stdout and stderr arguments may not be used with capture_output"
            )
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
    with managed_popen(*popenargs, **kwargs) as child:
        try:
            stdout, stderr = child.communicate(input=input_data, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _signal_child(child)
            try:
                stdout, stderr = child.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    child.kill()
                stdout, stderr = child.communicate()
            exc.output = stdout
            exc.stderr = stderr
            raise exc
        result = subprocess.CompletedProcess(
            child.args, child.returncode, stdout=stdout, stderr=stderr
        )
    if check:
        result.check_returncode()
    return result
