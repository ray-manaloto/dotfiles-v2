"""Fast-forward the Mac main checkout to a fetched origin/<ref> commit, or say why it cannot (stdlib only).

One copy of the rule `pr:finish` (`tasks/py/pr_finish.py`) and the lock-step sync (`tasks/py/lockstep_sync.py`) both
apply before they move the main checkout: it must be on <ref>, clean, and its HEAD an ancestor of the target commit.
Nothing here resets, stashes or checks out; a refusal leaves the checkout exactly as it was and names the reason.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import threading
import time
from pathlib import Path

FETCH_TIMEOUT_S = 120
# A merge is never killed mid-write (that leaves index.lock and a half-checked-out tree): it runs to completion,
# and only one still running after this hard cap is stopped (SIGTERM first, so git removes its own lock files).
MERGE_HARD_CAP_S = 1800
TERM_GRACE_S = 10


def _git(
    root: str | Path,
    *args: str,
    timeout: float = 60,
    env: dict | None = None,
    shielded: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run git; a timeout or a missing git comes back as a failed result (rc 1, the error as stderr), never raised.

    git runs in its own process group, so a terminal Ctrl-C never reaches it. A read or a fetch is stopped on every way
    out (timeout, or a SIGTERM that raises SystemExit here): SIGTERM first, so git removes its lock files, then SIGKILL.
    A `shielded` call (the merge that writes the checkout) is never stopped by the caller's timeout or a signal: it runs
    to completion (bounded by MERGE_HARD_CAP_S), then the first interrupting exception is re-raised."""
    argv = ["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", *args]
    if shielded:
        # SIGTERM/SIGINT are held from before the spawn until the write is done, so none can land between the fork
        # and the wait and leave the merge running unwatched; the first one is re-delivered afterwards.
        with _deferred_signals():
            try:
                proc = _spawn(argv, env)
            except OSError as exc:
                return subprocess.CompletedProcess(
                    argv, 1, "", f"git {args[0]} failed: {exc}"
                )
            return _finish_shielded(proc, argv)
    try:
        proc = _spawn(argv, env)
    except OSError as exc:
        return subprocess.CompletedProcess(argv, 1, "", f"git {args[0]} failed: {exc}")
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _stop_group(proc)
        return subprocess.CompletedProcess(argv, 1, "", f"git {args[0]} failed: {exc}")
    except BaseException:
        _stop_group(proc)
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _spawn(argv: list[str], env: dict | None) -> subprocess.Popen:
    return subprocess.Popen(
        argv,
        # Read-only probes of a checkout others commit to never take git's optional index.lock (as rollout_verify).
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", **(env or {})},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


@contextlib.contextmanager
def _deferred_signals():
    """Record SIGTERM/SIGINT instead of acting on them; on exit restore the handlers and re-deliver the first one.

    Handlers (not a blocked mask) so the child git starts with default signal dispositions. Main thread only, as
    `signal.signal` requires; elsewhere the `_finish_shielded` loop still waits through any exception."""
    sigs = (signal.SIGTERM, signal.SIGINT)
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    old = {sig: signal.getsignal(sig) for sig in sigs}
    got: list[int] = []
    for sig in sigs:
        if old[sig] is not None:
            signal.signal(sig, lambda num, _frame: got.append(num))
    try:
        yield
    finally:
        for sig, handler in old.items():
            if handler is not None:
                signal.signal(sig, handler)
        if got:
            signal.raise_signal(got[0])


def _finish_shielded(
    proc: subprocess.Popen, argv: list[str]
) -> subprocess.CompletedProcess[str]:
    """Wait for a writing git to finish, through any number of interrupts; re-raise the first one afterwards."""
    deadline = time.monotonic() + MERGE_HARD_CAP_S
    pending: BaseException | None = None
    out = err = ""
    while True:
        try:
            out, err = proc.communicate(timeout=max(0.0, deadline - time.monotonic()))
            break
        except subprocess.TimeoutExpired:
            _stop_group(proc)
            err = f"git {argv[5]} still running after {MERGE_HARD_CAP_S}s; stopped"
            break
        except (
            BaseException
        ) as exc:  # SIGTERM -> SystemExit, Ctrl-C: let the write finish first
            pending = pending or exc
    if pending is not None:
        raise pending
    rc = proc.returncode if proc.returncode is not None else 1
    return subprocess.CompletedProcess(argv, rc, out or "", err or "")


def _stop_group(proc: subprocess.Popen) -> None:
    """SIGTERM the group (git's signal handler removes its lock files), then SIGKILL whatever is left; reap it."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=TERM_GRACE_S)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


def fetch(root: str | Path, ref: str, url: str = "") -> str:
    """Fetch origin/<ref> by name into its tracking ref; "" on success, else the reason.

    With `url` (a scheduled run: no ssh agent, no credential helper), fetch anonymously from that URL with no global
    or system git config, as `sync_watch.remote_sha` reads the public repo."""
    anon = (
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
        }
        if url
        else None
    )
    done = _git(
        root,
        "fetch",
        "-q",
        "--no-tags",
        url or "origin",
        f"+refs/heads/{ref}:refs/remotes/origin/{ref}",
        timeout=FETCH_TIMEOUT_S,
        env=anon,
    )
    if done.returncode != 0:
        return f"git fetch origin {ref} failed (rc={done.returncode}): {done.stderr.strip()[:300]}"
    return ""


def refusal(root: str | Path, ref: str, tip: str | None = None) -> str:
    """Why the checkout at `root` cannot fast-forward to `tip` ("" when it can). Without `tip` only the branch and
    cleanliness are checked (the half of `pr:finish`'s preflight that runs before its fetch)."""
    branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if branch.returncode != 0:
        return f"cannot read the branch of the main checkout {root}: {branch.stderr.strip()[:200]}"
    name = branch.stdout.strip()
    if name == "HEAD":
        return f"the main checkout {root} is detached; it cannot fast-forward to {ref}"
    if name != ref:
        return (
            f"the main checkout {root} is on {name}, not {ref}; it cannot fast-forward"
        )
    lock = _git(root, "rev-parse", "--git-path", "index.lock")
    lock_path = Path(root) / lock.stdout.strip() if lock.returncode == 0 else None
    if lock_path is not None and lock_path.exists():
        return (
            f"the main checkout {root} has a stale {lock_path} (an interrupted git left it); "
            "remove it once no git runs there"
        )
    status = _git(root, "status", "--porcelain")
    if status.returncode != 0:
        return f"cannot read the status of the main checkout {root}: {status.stderr.strip()[:200]}"
    dirty = status.stdout.strip()
    if dirty:
        return (
            f"the main checkout {root} is not clean ({len(dirty.splitlines())} path(s))"
        )
    if tip is not None:
        behind = _git(root, "merge-base", "--is-ancestor", "HEAD", tip)
        if behind.returncode != 0:
            # rc 1 with no stderr is git's "not an ancestor"; anything else (a missing object, a timeout) is an error.
            if behind.returncode != 1 or behind.stderr.strip():
                return (
                    f"cannot check whether the main checkout {root} can fast-forward to {tip[:12]}: "
                    f"{behind.stderr.strip()[:200]}"
                )
            head = _git(root, "rev-parse", "HEAD").stdout.strip()
            live = _git(root, "rev-parse", f"refs/remotes/origin/{ref}").stdout.strip()
            ahead = (
                _git(root, "merge-base", "--is-ancestor", tip, "HEAD").returncode == 0
            )
            if head and head == live and ahead:
                return (
                    f"the main checkout {root} is already at origin/{ref} {head[:12]}, newer than {tip[:12]}; "
                    "a newer merge moved it first (the next sync covers it)"
                )
            return f"the main checkout {root} has commits origin/{ref} lacks; it cannot fast-forward"
    return ""


def fast_forward(root: str | Path, ref: str, tip: str) -> str:
    """Move the checkout to commit `tip` with `git merge --ff-only`; "" when HEAD is `tip` afterwards, else why not.

    A checkout already at `tip` is left alone before any other check, so an untracked file there never fails a no-op.
    """
    head = _git(root, "rev-parse", "HEAD").stdout.strip()
    if head and head == tip:
        return ""
    reason = refusal(root, ref, tip)
    if reason:
        return reason
    merged = _git(root, "merge", "--ff-only", "-q", tip, shielded=True)
    if merged.returncode != 0:
        return f"git merge --ff-only {tip[:12]} in {root} failed: {(merged.stderr or merged.stdout).strip()[:300]}"
    after = _git(root, "rev-parse", "HEAD").stdout.strip()
    if after != tip:
        return f"the main checkout {root} is at {after[:12]} after the fast-forward, not {tip[:12]}"
    return ""
