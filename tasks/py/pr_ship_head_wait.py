"""pr:ship wrapper: wait out GitHub's stale PR head after a push, then resume.

`shipkit pr ship` pushes and immediately compares the PR's `headRefOid` with the pushed sha. GitHub
lags the push by a few seconds, so shipkit refuses with `#N head is <old>, expected <pushed>` and a
plain rerun passes (learn proposal pr-ship-stale-head-read). The comparison lives inside the compiled
shipkit, so this wrapper runs it, and only when it refuses with exactly that message and the expected
sha is this checkout's HEAD does it poll `gh pr view --json headRefOid` (bounded, exponential backoff)
until GitHub reports the pushed sha, then reruns shipkit once with `--skip-local-gates` (the gates
already passed on this exact head). Any other failure, a mismatched sha, a timeout or a second refusal
fails closed with shipkit's own exit code or exit 3.

Runs under /usr/bin/python3 3.9 (py39-compat); stdlib only.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import threading
import time

STALE_HEAD = re.compile(
    r"^(?:pr:ship: )?(?:REFUSED: )?#(\d+) head is ([0-9a-f]{7,40}),? expected ([0-9a-f]{7,40})\s*$",
    re.MULTILINE,
)
GH_CALL_TIMEOUT = 15
DEFAULT_WAIT_SECONDS = 60.0
MAX_DELAY = 8.0


class Fail(Exception):
    """A fail-closed stop with a human message."""


def say(msg: str) -> None:
    sys.stderr.write("pr:ship: " + msg + "\n")
    sys.stderr.flush()


def stale_head_refusal(output: str):
    """Return (pr, stale, expected) from the last refusal line of shipkit's output, or None."""
    found = STALE_HEAD.findall(output)
    return found[-1] if found else None


def pr_head(cwd: str, pr: str = "", call_timeout: float = GH_CALL_TIMEOUT) -> str:
    argv = [
        "gh",
        "pr",
        "view",
        *([pr] if pr else []),
        "--json",
        "headRefOid",
        "--jq",
        ".headRefOid",
    ]
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=call_timeout,
        )
    except subprocess.TimeoutExpired:
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def wait_for_head(
    expected: str,
    cwd: str,
    timeout: float = DEFAULT_WAIT_SECONDS,
    first_delay: float = 1.0,
    pr: str = "",
    sleep=time.sleep,
    clock=time.monotonic,
) -> None:
    """Poll the PR head until it equals `expected`; raise Fail after `timeout` seconds."""
    deadline = clock() + timeout
    delay = first_delay
    seen = ""
    while True:
        # Never let one gh call run past the overall budget.
        budget = max(deadline - clock(), 0.1)
        seen = pr_head(cwd, pr, min(GH_CALL_TIMEOUT, budget)) or seen
        if seen == expected:
            return
        remaining = deadline - clock()
        if remaining <= 0:
            raise Fail(
                "PR head is still {} after {:g}s, expected the pushed {}; GitHub did not "
                "catch up (or the PR head really moved). Re-run pr:ship once it does.".format(
                    seen or "unreadable", timeout, expected
                )
            )
        sleep(min(delay, remaining))
        delay = min(delay * 2, MAX_DELAY)


def run_shipkit(args: list, cwd: str):
    """Run shipkit, forward stdout and stderr to their own streams, return (exit code, both texts)."""
    proc = subprocess.Popen(
        ["shipkit", "pr", "ship", *args],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
    )
    captured = {"out": [], "err": []}

    def pump(pipe, sink, key):
        # Keep draining even when the sink fails (closed pipe), or shipkit would block on a full pipe.
        forward = True
        for line in pipe:
            captured[key].append(line)
            if forward:
                try:
                    sink.write(line)
                    sink.flush()
                except Exception:  # a dead sink must never stop the drain
                    forward = False

    assert proc.stdout is not None and proc.stderr is not None
    threads = [
        threading.Thread(
            target=pump, args=(proc.stdout, sys.stdout, "out"), daemon=True
        ),
        threading.Thread(
            target=pump, args=(proc.stderr, sys.stderr, "err"), daemon=True
        ),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return proc.wait(), "".join(captured["out"]) + "".join(captured["err"])


def local_head(cwd: str) -> str:
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def tree_dirty(cwd: str) -> bool:
    proc = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    return proc.returncode != 0 or bool(proc.stdout.strip())


def ship(args: list, cwd: str, timeout: float, first_delay: float) -> int:
    code, out = run_shipkit(args, cwd)
    if code == 0:
        return 0
    refusal = stale_head_refusal(out)
    if refusal is None:
        return code
    pr, stale, expected = refusal
    head = local_head(cwd)
    if not head.startswith(expected):
        say(
            f"refusal expects {expected} but HEAD is {head}; not a stale read, failing closed"
        )
        return code
    say(
        f"PR head {stale} lags the push of {expected}; polling GitHub up to {timeout:g}s"
    )
    try:
        wait_for_head(head, cwd, timeout, first_delay, pr)
    except Fail as exc:
        say(str(exc))
        return 3
    if local_head(cwd) != head or tree_dirty(cwd):
        say(
            "HEAD moved or the tracked tree changed while waiting; gates would be skipped, failing closed"
        )
        return 3
    say(
        "PR head caught up; resuming (--skip-local-gates, gates already passed on this head)"
    )
    rerun = list(args)
    if "--skip-local-gates" not in rerun:
        rerun.append("--skip-local-gates")
    code, _ = run_shipkit(rerun, cwd)
    return code


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".")
    # The env overrides exist so tests can shrink the real-time wait; `mise run pr:ship` sets neither.
    parser.add_argument(
        "--wait-seconds",
        type=float,
        default=float(
            os.environ.get("PR_SHIP_HEAD_WAIT_SECONDS", DEFAULT_WAIT_SECONDS)
        ),
    )
    parser.add_argument(
        "--first-delay",
        type=float,
        default=float(os.environ.get("PR_SHIP_HEAD_FIRST_DELAY", 1.0)),
    )
    parser.add_argument("shipkit_args", nargs=argparse.REMAINDER)
    ns = parser.parse_args(argv)
    rest = ns.shipkit_args
    if rest and rest[0] == "--":
        rest = rest[1:]
    return ship(rest, ns.repo, ns.wait_seconds, ns.first_delay)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
