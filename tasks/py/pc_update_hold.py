"""Run a command that needs pc (a sync, an image build) while pc:update cannot start, and wait for a running one (#1480).

`pc_update_hold.py [--host pc] [--wait S] -- <argv...>`

The lock is Omarchy's own update lock on pc, which `pc:update` holds exclusively for its whole run. This takes it
shared, so syncs and builds never wait for each other. One ssh session holds it and ends with this process, so a dead
holder frees it. `HOLD_MAX_S` ends a session whose client vanished without closing the connection.

Exit status: the command's own; 75 when the update did not end within `--wait`, 4 when pc cannot be asked, 2 on usage.
"""

from __future__ import annotations

import argparse
import os
import shlex
import signal
import subprocess
import sys
import time

WAIT_S = 3600.0
RETRY_S = 15.0
HOLD_MAX_S = 6 * 3600
EX_OFFLINE, EX_BUSY = 4, 75

# A rebooting update has no lock until pc-update-resume takes it: its run.json is read before the lock is touched, so a
# waiting sync can never make the resume fail.
REMOTE = f"""
state="${{XDG_STATE_HOME:-$HOME/.local/state}}/dotfiles-v2/pc-update/run.json"
if grep -qs '"phase": "rebooting"' "$state"; then echo BUSY; exit 0; fi
umask 077
exec 9<>"${{XDG_RUNTIME_DIR:-/run/user/$(id -u)}}/omarchy-update.lock" || exit 1
if ! flock --shared --nonblock 9; then echo BUSY; exit 0; fi
echo LOCKED
read -r -t {HOLD_MAX_S} _ || true
"""


def say(text: str) -> None:
    sys.stderr.write(f"pc_update_hold: {text}\n")
    sys.stderr.flush()


def session(host: str) -> subprocess.Popen[str]:
    argv = ["bash", "-c", REMOTE]
    if host != "pc" or "pc" not in os.environ.get("MISE_ENV", "").split(","):
        options = ("BatchMode=yes", "ConnectTimeout=10", "ServerAliveInterval=15")
        ssh = ["ssh", *(part for option in options for part in ("-o", option))]
        argv = [*ssh, "--", host, shlex.join(argv)]
    # Its own process group: a signal to the caller's group reaches the command first, and the lock goes last.
    return subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


def acquire(host: str, wait: float) -> subprocess.Popen[str] | int:
    """The session that holds the lock, or the exit status that says why there is none."""
    deadline = time.monotonic() + wait
    waited = False
    while True:
        held = session(host)
        assert held.stdout is not None
        reply = held.stdout.readline().strip()
        if reply == "LOCKED":
            return held
        held.communicate()
        # pc goes away while an update restarts it: only a first try that gets no answer is an offline pc.
        if reply != "BUSY" and not waited:
            say(f"{host} did not answer")
            return EX_OFFLINE
        if time.monotonic() >= deadline:
            say(
                f"pc:update still runs on {host} after {wait:g}s; nothing started. If none runs, finish"
                " a stuck one with `mise run pc:update --resume`"
            )
            return EX_BUSY
        if not waited:
            say(f"waiting for pc:update on {host}")
        waited = True
        time.sleep(min(RETRY_S, max(deadline - time.monotonic(), 0.0)))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="pc_update_hold.py")
    parser.add_argument("--host", default="pc")
    parser.add_argument("--wait", type=float, default=WAIT_S)
    # Split here: the command has its own `--` (ssh), and argparse versions differ in which one they drop.
    split = argv.index("--") if "--" in argv else len(argv)
    args, command = parser.parse_args(argv[:split]), argv[split + 1 :]
    if not command:
        parser.error("no command after --")
    held = acquire(args.host, args.wait)
    if isinstance(held, int):
        return held
    child: subprocess.Popen[bytes] | None = None

    def forward(signum: int, _frame: object) -> None:
        if child is None:
            raise SystemExit(128 + signum)
        child.send_signal(signum)

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, forward)
    try:
        child = subprocess.Popen(command)
        rc = child.wait()
    except OSError as exc:
        say(str(exc))
        return 127
    finally:
        held.communicate()  # closes its stdin: the session ends and the kernel frees the lock
    return rc if rc >= 0 else 128 - rc


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
