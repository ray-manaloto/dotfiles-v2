"""Run a fixture command so nothing it starts outlives the test.

`subprocess.run(timeout=...)` kills only its direct child. A grandchild (a fake `git` that re-execs a PATH-walking
wrapper which finds the fake again, a daemon a script leaves behind) survives as an orphan of launchd/init and keeps
burning CPU after the test ends; that is how the removed `libexec/sanctioned/git` shim loops reached 70%+ sys CPU.
`run_in_group` starts the command in its own session and kills that whole process group when it returns, fails or
times out.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
from collections.abc import Sequence

DEFAULT_TIMEOUT = 120


def kill_group(pgid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)


def run_in_group(
    argv: Sequence[str],
    *,
    input: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    text: bool = True,
    **kwargs,
) -> subprocess.CompletedProcess:
    """`subprocess.run(argv, capture_output=True, check=False)` in a new session whose group is always killed."""
    if input is not None and "stdin" in kwargs:
        raise ValueError("stdin and input arguments may not both be used.")
    stdin = (
        subprocess.PIPE
        if input is not None
        else kwargs.pop("stdin", subprocess.DEVNULL)
    )
    with subprocess.Popen(
        list(argv),
        stdin=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=text,
        start_new_session=True,
        **kwargs,
    ) as proc:
        try:
            out, err = proc.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_group(proc.pid)
            # Bounded: a descendant that left the group (setsid) may still hold the pipes.
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.communicate(timeout=10)
            raise
        finally:
            kill_group(proc.pid)
    return subprocess.CompletedProcess(list(argv), proc.returncode, out, err)
