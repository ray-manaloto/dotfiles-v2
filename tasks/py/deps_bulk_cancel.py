"""Process cancellation shared by the dependency coordinator and resolvers."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

_ACTIVE_CHILDREN: set[subprocess.Popen[Any]] = set()
_BOUNDARY_DEPTH = 0


def _signal_children() -> None:
    for child in tuple(_ACTIVE_CHILDREN):
        if child.poll() is not None:
            continue
        _signal_child(child)


def _finish_child(child: subprocess.Popen[Any]) -> None:
    if child.poll() is not None:
        return
    try:
        child.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            child.kill()
        child.wait()


@contextmanager
def cancellation_boundary() -> Generator[None]:
    """Convert coordinator SIGTERM into an exception after stopping children."""
    global _BOUNDARY_DEPTH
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
    previous = signal.getsignal(signal.SIGTERM)

    def cancel(signum: int, frame: Any) -> None:
        _signal_children()
        raise InterruptedError("dependency update cancelled by SIGTERM")

    _BOUNDARY_DEPTH = 1
    signal.signal(signal.SIGTERM, cancel)
    try:
        yield
    finally:
        _BOUNDARY_DEPTH = 0
        signal.signal(signal.SIGTERM, previous)


@contextmanager
def managed_popen(*args: Any, **kwargs: Any) -> Generator[subprocess.Popen[Any]]:
    """Track a child process group so the active cancellation boundary can stop it."""
    kwargs.setdefault("start_new_session", True)
    child = subprocess.Popen(*args, **kwargs)
    _ACTIVE_CHILDREN.add(child)
    try:
        yield child
    except BaseException:
        _signal_child(child)
        _finish_child(child)
        raise
    finally:
        _ACTIVE_CHILDREN.discard(child)


def _signal_child(child: subprocess.Popen[Any]) -> None:
    if child.poll() is None:
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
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
