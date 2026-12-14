"""Kill-the-launcher probe for `gate:slot`: does the lane outlive its launcher exactly as long as the gate work does?

Usage: gate_slot_kill_probe.py [--impl PATH]   (default: tasks/gate/slot; exit 0 = both scenarios hold, 1 = a violation)

Both scenarios pin one lane (`DOTFILES_GATE_LANE_COUNT=1`), use a temp lock dir and a second invocation of the same
implementation as the contender (`--timeout N -- true`, judged by its exit code).

* A: SIGKILL the holder and its child (the whole process group). A contender must get in within seconds, so no stale
  lane remains. The mkdir design (tests/fixtures/gate-slot-mkdir-v1) leaves `s1/` behind forever after a SIGKILL
  and the contender times out (exit 75): that is the red.
* B: SIGKILL only the launcher while its child keeps running. The lane must stay busy (contender exits 75) until the
  child is gone, then free (the mkdir design is stuck busy forever here too).
"""

from __future__ import annotations

import argparse
import contextlib
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_IMPL = Path(__file__).resolve().parents[1] / "tasks/gate/slot"
GATE = "sh -c 'sleep 60 & echo $! > \"$1\"; wait' gate {pidfile}"


def env_for(slots: Path, cmd: str, timeout: int | None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("usage_", "DOTFILES_GATE"))
    }
    env.update(
        DOTFILES_GATE_SLOTS_DIR=str(slots),
        DOTFILES_GATE_LOAD="45",
        DOTFILES_GATE_LANE_COUNT="1",
        DOTFILES_GATE_CPU_AVAILABLE="50",
        DOTFILES_GATE_MEMPRESSURE="1",
        DOTFILES_GATE_PSI_CPU="1",
        DOTFILES_GATE_PSI_MEM="1",
        DOTFILES_GATE_NCPU="10",
        DOTFILES_GATE_DISK_USED="10",
        DOTFILES_GATE_TEST_HOOKS="1",
        DOTFILES_GATE_POLL="1",  # an integer: the old bash design only does integer arithmetic
        usage_cmd=cmd,
    )
    if timeout is not None:
        env["usage_timeout"] = str(timeout)
    return env


def contend(impl: Path, slots: Path, timeout: int) -> int:
    res = subprocess.run(
        ["bash", str(impl)],
        env=env_for(slots, "true", timeout),
        capture_output=True,
        text=True,
        timeout=timeout + 30,
        check=False,
    )
    return res.returncode


def start_holder(impl: Path, slots: Path, pidfile: Path) -> subprocess.Popen[bytes]:
    holder = subprocess.Popen(
        ["bash", str(impl)],
        env=env_for(slots, GATE.format(pidfile=shlex.quote(str(pidfile))), None),
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 20
    while not (pidfile.exists() and pidfile.read_text().strip()):
        if time.monotonic() > deadline:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(holder.pid, signal.SIGKILL)
            holder.wait(timeout=10)
            raise SystemExit("probe: holder never started its child")
        time.sleep(0.05)
    return holder


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def scenario_a(impl: Path, root: Path) -> list[str]:
    slots, pidfile = root / "a-slots", root / "a.pid"
    holder = start_holder(impl, slots, pidfile)
    try:
        os.killpg(holder.pid, signal.SIGKILL)
        holder.wait(timeout=10)
        rc = contend(impl, slots, 6)
        return (
            []
            if rc == 0
            else [
                f"A: after SIGKILL of holder and child a contender exited {rc}, not 0 (stale lane)"
            ]
        )
    finally:
        reap(pidfile)


def scenario_b(impl: Path, root: Path) -> list[str]:
    slots, pidfile = root / "b-slots", root / "b.pid"
    holder = start_holder(impl, slots, pidfile)
    child = int(pidfile.read_text())
    failures: list[str] = []
    try:
        holder.kill()  # the launcher only; its child keeps working
        holder.wait(timeout=10)
        if not alive(child):
            failures.append("B: probe bug, the child died with its launcher")
        elif (rc := contend(impl, slots, 2)) != 75:
            failures.append(
                f"B: with the child alive a contender exited {rc}, not 75 (lane freed early)"
            )
        os.kill(child, signal.SIGKILL)
        if (rc := contend(impl, slots, 6)) != 0:
            failures.append(
                f"B: after the child exited a contender exited {rc}, not 0 (lane never freed)"
            )
        return failures
    finally:
        reap(pidfile)


def reap(pidfile: Path) -> None:
    with contextlib.suppress(OSError, ValueError):
        os.kill(int(pidfile.read_text()), signal.SIGKILL)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--impl", type=Path, default=DEFAULT_IMPL)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="gate-slot-probe-") as tmp:
        root = Path(tmp)
        failures = scenario_a(args.impl, root) + scenario_b(args.impl, root)
    for line in failures:
        sys.stderr.write(line + "\n")
    sys.stdout.write(f"probe: {'FAIL' if failures else 'ok'} ({args.impl.name})\n")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
