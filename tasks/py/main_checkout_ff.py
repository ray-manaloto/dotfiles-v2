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
from pathlib import Path

FETCH_TIMEOUT_S = 120


def _git(
    root: str | Path, *args: str, timeout: float = 60, env: dict | None = None
) -> subprocess.CompletedProcess[str]:
    """Run git; a timeout or a missing git comes back as a failed result (rc 1, the error as stderr), never raised.

    git runs in its own process group, killed on every way out (timeout, or a SIGTERM that raises SystemExit here), so
    a fetch and its remote helpers never outlive the caller or the lock it holds."""
    argv = ["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", *args]
    try:
        proc = subprocess.Popen(
            argv,
            # Read-only probes of a checkout others commit to never take git's optional index.lock (as rollout_verify).
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", **(env or {})},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        return subprocess.CompletedProcess(argv, 1, "", f"git {args[0]} failed: {exc}")
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _kill_group(proc)
        return subprocess.CompletedProcess(argv, 1, "", f"git {args[0]} failed: {exc}")
    except BaseException:
        _kill_group(proc)
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _kill_group(proc: subprocess.Popen) -> None:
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
    if name != ref:
        return (
            f"the main checkout {root} is on {name}, not {ref}; it cannot fast-forward"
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
    merged = _git(root, "merge", "--ff-only", "-q", tip)
    if merged.returncode != 0:
        return f"git merge --ff-only {tip[:12]} in {root} failed: {(merged.stderr or merged.stdout).strip()[:300]}"
    after = _git(root, "rev-parse", "HEAD").stdout.strip()
    if after != tip:
        return f"the main checkout {root} is at {after[:12]} after the fast-forward, not {tip[:12]}"
    return ""
