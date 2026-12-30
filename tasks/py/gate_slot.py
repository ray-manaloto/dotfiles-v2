"""Run a heavy gate while holding one of the shared host slots (kernel flock, no daemon, no reaping).

Lanes `s1` .. `s12` are stable lock files `<dir>/s1.lock` .. `s12.lock`. Linux full suites additionally require a
host-shared full lock. A lead can give named labels priority for a bounded window. The facade takes
`flock(LOCK_EX | LOCK_NB)` on the required files, makes the descriptors
inheritable and then `exec`s the gate command. No wrapper stays alive: the gate process itself holds the open file description,
every child that inherits it keeps the lane busy, and the kernel frees the lane when the last holder exits or dies (SIGKILL included).

Resource signals (a lane is admitted only while none is over its limit; the 1-minute load average is shown, never a gate, because
it counts runnable threads regardless of nice or QoS and so cannot tell deprioritised background work from real contention):
* Linux PSI `/proc/pressure/{cpu,memory}` `some avg10` (limits `DOTFILES_GATE_PSI_CPU_MAX`, `DOTFILES_GATE_PSI_MEM_MAX`).
* Linux available memory as a percent of the total (`/proc/meminfo` MemAvailable, or less under any finite cgroup v2
  `memory.max` from this process's cgroup up; minimum `DOTFILES_GATE_MEM_AVAILABLE_MIN`). PSI only reports stalls once reclaim has begun; the floor
  keeps a new lane out before many suites together exhaust memory on a host whose runners run without swap.
* macOS `kern.memorystatus_vm_pressure_level` (blocks at `DOTFILES_GATE_MEMLEVEL_MAX`; 4 = critical; warn is routine on a busy Mac).
* macOS CPU availability (idle and nice CPU ticks, minimum `DOTFILES_GATE_CPU_AVAILABLE_MIN`).
The default for each limit is the fleet registry's `admission` block (`unix/home/.config/mise/assets/fleet-registry.json`), the one
source `agents:launch` reads too; an env override applies to one invocation. `--status --json` prints the machine-readable verdict
(`admit`, `hold` naming the signal and its value, `signals`, `thresholds`) and exits 0 to admit, 1 to hold, 70 when the
registry is unreadable. Unlike a lane, the verdict also holds when the load average exceeds `load_factor` x cores.
Run long compiler builds through `mise run bg:heavy -- <cmd>` so they are deprioritised.

* Wait: rechecks the signals after each acquire and gives the lane back when they trip, so a waiter never sits on a lane it
  should not hold. A refused attempt retries after `DOTFILES_GATE_POLL` seconds (default 10, 50% jitter). Every
  `DOTFILES_GATE_STATUS_EVERY` seconds (default 60) it says why it waits: signal values, each lane holder and its age.
  The wait is bounded: `--timeout N`, else `DOTFILES_GATE_MAX_WAIT` (default 1800 s). Timeout exits 75 with remediation and never
  runs the command.
* Lead grant (`--grant REASON --label PLAN --max-uses 1 --ttl 900`, `--revoke`): a single use for the named plan within 15 minutes. While one is
  unexpired it may waive CPU pressure only. A use holds a lane and is logged to `<dir>/bypass-grants.jsonl` and stderr.
* Disk guard (exit 73): a gate never starts while the data volume (`/System/Volumes/Data` on macOS, `/` elsewhere) is
  at or above the fleet registry's `disk_fail_percent` (95%; `unix/home/.config/mise/assets/fleet-registry.json`, the
  same threshold `fleet:status`, the `disk-pressure` doctor check and monit use). Waiting does not free space, so it
  refuses at once with the free GiB and the reclaim command; a lead grant does not waive it (2026-12-02 disk-full).
* Fail closed (exit 70): unreadable pressure, a missing/inaccessible lock dir, or any open/flock error other than "busy".
  Acquisition creates the host-local slot directory with mode 0700. Status is read-only.
* Status (`--status`): read-only. Each lane is probed with a non-blocking shared flock, so busy/free comes from the kernel.
  The label stored in the lock file is advisory: an unlabelled busy lane prints "held, owner unknown" and a label on a free
  lane is ignored. Holder pids come from `lsof` when it is installed.
* Nested calls: the outer gate passes `DOTFILES_GATE_HELD=<lane>:<fd>`. The inner call admits itself only when that fd is
  open on the lane's lock inode (device and inode match) and a non-blocking flock on it succeeds; an environment marker
  alone never admits anything. A stale marker is dropped and the lane is acquired normally.

Test hooks: `DOTFILES_GATE_LANE_COUNT`, `DOTFILES_GATE_LOAD` (load stub), `DOTFILES_GATE_POLL`, `DOTFILES_GATE_NCPU`, `DOTFILES_GATE_PSI_CPU`,
`DOTFILES_GATE_PSI_MEM`, `DOTFILES_GATE_MEMPRESSURE` (signal stubs), and, only with `DOTFILES_GATE_TEST_HOOKS=1` so a
stale shell cannot disable the disk guard, `DOTFILES_GATE_DISK_USED` (disk use percent stub), `DOTFILES_GATE_DISK_PATH`,
`DOTFILES_GATE_REGISTRY`; `DOTFILES_GATE_STATUS_EVERY`, `DOTFILES_GATE_MAX_WAIT`.
Runs under the mise-managed python3 (`python3 -I -B`): stdlib only.
Usage: gate_slot.py [--status] [--grant REASON] [--revoke] [--timeout N] [--label X] [--cmd-string "<shell-quoted cmd>"] [-- cmd args...]
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import fcntl
import json
import math
import os
import random
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import NoReturn

LANES = tuple(f"s{n}" for n in range(1, 13))
MAC_MAX_LANES = 5
GRANT_FILE = "bypass-grants.jsonl"
GRANT_TTL = 900
MIN_REASON = 20
DEFAULT_MAX_WAIT = 1800.0
HELD_ENV = "DOTFILES_GATE_HELD"
FULL_HELD_ENV = "DOTFILES_GATE_FULL_HELD"
PRIORITY_FILE = "full-priority.json"
Lock = tuple[str, int]
SHIP_HELD_ENV = "DOTFILES_GATE_SHIP_HELD"
DEFAULT_DIR = "~/dev/tmp/gate-slots"
EX_USAGE = 64
EX_FAIL_CLOSED = 70
EX_TIMEOUT = 75
EX_DISK_FULL = 73
GIB = 1 << 30
MAC_DATA = "/System/Volumes/Data"
REGISTRY = (
    Path(__file__).resolve().parents[2]
    / "unix/home/.config/mise/assets/fleet-registry.json"
)
EX_GRANT = 65
HIGH_FD = 100
CONSUMED_ENV = (
    "usage_status",
    "usage_json",
    "usage_timeout",
    "usage_label",
    "usage_cmd",
    "usage_grant",
    "usage_priority",
    "usage_max_uses",
    "usage_ttl",
    "usage_revoke",
)


def out(line: str) -> None:
    sys.stdout.write(line + "\n")


def die(code: int, msg: str) -> NoReturn:
    sys.stderr.write(f"gate:slot: {msg}\n")
    sys.exit(code)


def read_load() -> float | None:
    stub = os.environ.get("DOTFILES_GATE_LOAD", "")
    try:
        load = float(stub) if stub else float(os.getloadavg()[0])
    except (ValueError, OSError, AttributeError):
        return None
    return load if math.isfinite(load) and load >= 0 else None


def env_float(name: str, default: float | None) -> float | None:
    raw = os.environ.get(name, "")
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        die(EX_USAGE, f"{name} must be a finite number >= 0")
    if not math.isfinite(val) or val < 0:
        die(EX_USAGE, f"{name} must be a finite number >= 0")
    return val


def ncpu() -> int:
    stub = env_float("DOTFILES_GATE_NCPU", None)
    return max(1, int(stub)) if stub else max(1, os.cpu_count() or 1)


@cache
def cpu_budget() -> int:
    """CPUs a suite is sized against: half the Linux allocation, the Mac performance cores. With many busy lanes the
    total can exceed it; CPU and memory PSI admission, not this number, then protect the other jobs."""
    stub = env_float("DOTFILES_GATE_NCPU", None)
    if stub:
        return max(1, int(stub))
    if sys.platform == "darwin":
        for key in ("hw.perflevel0.physicalcpu", "hw.physicalcpu"):
            value = subprocess.run(
                ["/usr/sbin/sysctl", "-n", key],
                capture_output=True,
                text=True,
                check=False,
            )
            if value.returncode == 0 and value.stdout.strip().isdigit():
                return max(1, int(value.stdout))
        die(EX_FAIL_CLOSED, "cannot measure physical CPU count with sysctl")
    # GNU nproc accounts for affinity and cgroup v2 quotas on the supported Linux hosts.
    # OpenMP variables narrow nproc per caller; the lane and worker budget must not depend on them.
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("OMP_NUM_THREADS", "OMP_THREAD_LIMIT")
    }
    return max(
        1, int(subprocess.check_output(["nproc"], text=True, env=clean_env)) // 2
    )


@cache
def mach_host():
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    return lib, lib.mach_host_self()


def cpu_ticks() -> tuple[int, ...]:
    lib, port = mach_host()
    ticks = (ctypes.c_uint32 * 4)()
    count = ctypes.c_uint32(len(ticks))
    # mach/host_info.h: HOST_CPU_LOAD_INFO. mach/machine.h: user, system, idle, nice.
    if lib.host_statistics(port, 3, ticks, ctypes.byref(count)) or count.value != len(
        ticks
    ):
        die(EX_FAIL_CLOSED, "cannot read Mach host CPU ticks")
    return tuple(ticks)


def mac_cpu_available() -> float | None:
    stub = env_float("DOTFILES_GATE_CPU_AVAILABLE", None)
    if stub is not None or sys.platform != "darwin":
        return stub
    before = cpu_ticks()
    for _ in range(10):
        time.sleep(0.20)
        delta = [(new - old) % 2**32 for new, old in zip(cpu_ticks(), before)]
        if sum(delta):
            return 100 * (delta[2] + delta[3]) / sum(delta)
    die(EX_FAIL_CLOSED, "cannot measure macOS CPU activity across a two-second sample")


def psi_some_avg10(kind: str, stub_env: str) -> float | None:
    """Linux PSI `some avg10` percentage for cpu or memory; required on Linux, None on other platforms."""
    stub = env_float(stub_env, None)
    if stub is not None:
        return stub
    if sys.platform != "linux":
        return None
    root = os.environ.get("DOTFILES_GATE_PROC_PRESSURE", "/proc/pressure")
    try:
        text = (Path(root) / kind).read_text()
    except OSError as exc:
        die(EX_FAIL_CLOSED, f"cannot read Linux {kind} pressure: {exc}")
    match = re.search(r"^some .*?avg10=(\d+(?:\.\d+)?)\s", text, re.M)
    if not match or not 0 <= float(match.group(1)) <= 100:
        die(EX_FAIL_CLOSED, f"cannot decode Linux {kind} pressure some avg10")
    return float(match.group(1))


def mem_available_percent() -> float | None:
    """Linux available memory as a percent: the lowest of the host share and the share left under each finite cgroup v2
    `memory.max` from this process's cgroup up to the mount root. None elsewhere."""
    stub = env_float("DOTFILES_GATE_MEM_AVAILABLE", None)
    if stub is not None:
        return min(stub, 100.0)
    if sys.platform != "linux":
        return None
    path = Path(os.environ.get("DOTFILES_GATE_PROC_MEMINFO", "/proc/meminfo"))
    try:
        text = path.read_text()
    except OSError as exc:
        die(EX_FAIL_CLOSED, f"cannot read Linux memory info: {exc}")
    fields = dict(re.findall(r"^(MemTotal|MemAvailable):\s+(\d+) kB$", text, re.M))
    if (
        "MemTotal" not in fields
        or "MemAvailable" not in fields
        or int(fields["MemTotal"]) <= 0
    ):
        die(EX_FAIL_CLOSED, f"cannot decode MemTotal and MemAvailable from {path}")
    shares = [100.0 * int(fields["MemAvailable"]) / int(fields["MemTotal"])]
    # A container sees the host's meminfo; a limit on this process's cgroup or any ancestor is a separate bound.
    mount = Path(os.environ.get("DOTFILES_GATE_CGROUP", "/sys/fs/cgroup"))
    try:
        own = Path(
            os.environ.get("DOTFILES_GATE_PROC_SELF_CGROUP", "/proc/self/cgroup")
        ).read_text()
    except OSError:
        own = ""
    match = re.search(r"^0::(/\S*)$", own, re.M)
    level = mount / (match.group(1).lstrip("/") if match else "")
    while True:
        share = cgroup_share(level)
        if share is not None:
            shares.append(share)
        if level == mount or mount not in level.parents:
            break
        level = level.parent
    return min(shares)


def cgroup_share(level: Path) -> float | None:
    """Percent left under one cgroup v2 level's finite `memory.max`, or None when it has no finite limit."""
    try:
        limit = (level / "memory.max").read_text().strip()
        current = (level / "memory.current").read_text().strip()
    except OSError:
        return None
    if not (limit.isdigit() and current.isdigit() and int(limit) > 0):
        return None
    # memory.current counts page cache the kernel reclaims at the limit; like `docker stats`, the inactive file
    # pages are not counted as used, or a cache-filled guest would hold every lane with nothing to free.
    try:
        stat = (level / "memory.stat").read_text()
    except OSError:
        stat = ""
    match = re.search(r"^inactive_file (\d+)$", stat, re.M)
    used = max(0, int(current) - (int(match.group(1)) if match else 0))
    return 100.0 * max(0, int(limit) - used) / int(limit)


def mem_pressure_level() -> int | None:
    """macOS `kern.memorystatus_vm_pressure_level` (1 normal, 2 warn, 4 critical); None elsewhere."""
    stub = env_float("DOTFILES_GATE_MEMPRESSURE", None)
    if stub is not None:
        return int(stub)
    if sys.platform != "darwin":
        return None
    try:
        res = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip() in {"1", "2", "4"}:
            return int(res.stdout.strip())
    except (OSError, subprocess.SubprocessError) as exc:
        die(EX_FAIL_CLOSED, f"cannot read macOS memory pressure: {exc}")
    die(EX_FAIL_CLOSED, "cannot decode macOS memory pressure")


def signals() -> dict[str, float | None]:
    return {
        "load": read_load(),
        "psi_cpu": psi_some_avg10("cpu", "DOTFILES_GATE_PSI_CPU"),
        "psi_mem": psi_some_avg10("memory", "DOTFILES_GATE_PSI_MEM"),
        "mem_available": mem_available_percent(),
        "mem_level": mem_pressure_level(),
        "cpu_available": mac_cpu_available(),
    }


def disk_hook(name: str) -> str | None:
    """A disk test hook, honoured only under DOTFILES_GATE_TEST_HOOKS=1 so an inherited value cannot weaken the guard."""
    if os.environ.get("DOTFILES_GATE_TEST_HOOKS") != "1":
        return None
    return os.environ.get(name) or None


def disk_fail_percent() -> int:
    """The fleet registry's fail threshold; fail closed when it cannot be read."""
    path = Path(disk_hook("DOTFILES_GATE_REGISTRY") or REGISTRY)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))["retention"][
            "disk_fail_percent"
        ]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        die(EX_FAIL_CLOSED, f"cannot read disk_fail_percent from {path}: {exc}")
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 100:
        die(
            EX_FAIL_CLOSED,
            f"{path}: disk_fail_percent must be an integer from 1 to 100",
        )
    return value


ADMISSION_KEYS = (
    "psi_cpu_max",
    "psi_mem_max",
    "mem_level_max",
    "cpu_available_min",
    "mem_available_min",
    "load_factor",
)


def admission_thresholds() -> dict[str, float]:
    """The fleet registry's admission thresholds (the one source); fail closed when unreadable."""
    path = Path(disk_hook("DOTFILES_GATE_REGISTRY") or REGISTRY)
    try:
        block = json.loads(path.read_text(encoding="utf-8"))["admission"]
        values = {key: block[key] for key in ADMISSION_KEYS}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        die(EX_FAIL_CLOSED, f"cannot read admission thresholds from {path}: {exc}")
    for key, value in values.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            die(EX_FAIL_CLOSED, f"{path}: admission.{key} must be a number")
        try:
            ok = math.isfinite(value) and value >= 0
        except OverflowError:  # an int too large for a float
            ok = False
        if not ok:
            die(EX_FAIL_CLOSED, f"{path}: admission.{key} must be a number >= 0")
    return {key: float(value) for key, value in values.items()}


def disk_reading() -> tuple[str, int, int | None]:
    """(path, used percent as df reports it, free bytes or None when stubbed)."""
    # macOS: always the data volume (never a fallback to the sealed system volume `/`); fail closed if unreadable.
    path = disk_hook("DOTFILES_GATE_DISK_PATH") or (
        MAC_DATA if sys.platform == "darwin" else "/"
    )
    stub = disk_hook("DOTFILES_GATE_DISK_USED")
    if stub is not None:
        try:
            value = float(stub)
        except ValueError:
            value = -1.0
        if not (math.isfinite(value) and 0 <= value <= 100):
            die(EX_USAGE, "DOTFILES_GATE_DISK_USED must be a number from 0 to 100")
        return path, math.ceil(value), None
    try:
        st = os.statvfs(path)
    except OSError as exc:
        die(EX_FAIL_CLOSED, f"cannot stat {path}: {exc}")
    used = (st.f_blocks - st.f_bfree) * st.f_frsize
    free = st.f_bavail * st.f_frsize
    if st.f_blocks <= 0 or used + free <= 0:
        die(EX_FAIL_CLOSED, f"{path} reports no capacity; cannot judge free space")
    percent = math.ceil(100 * used / (used + free))
    return path, min(percent, 100), free


def disk_full_reason(
    reading: tuple[str, int, int | None] | None = None, limit: int | None = None
) -> str | None:
    """Why the disk is too full for a gate (same rule as fleet:status: used% >= fail%), or None."""
    path, percent, free = reading or disk_reading()
    limit = disk_fail_percent() if limit is None else limit
    if percent < limit:
        return None
    left = "unknown" if free is None else f"{free / GIB:.1f} GiB"
    return (
        f"{path} is {percent}% used ({left} free), at or above the fleet fail threshold {limit}%. "
        "The command was not run: a full disk fails every agent and gate (2026-12-02). Remediation: preview "
        "`mise run host:reclaim`, then `mise run host:reclaim --apply`, then retry (docs/fleet-registry.md)."
    )


def describe(sig: dict[str, float | None]) -> str:
    cores = ncpu()
    load = sig["load"]
    parts = [
        "load unavailable (advisory)"
        if load is None
        else f"load {load:.1f} ({load / cores:.1f}/core, advisory)"
    ]
    if sig.get("cpu_available") is not None:
        parts.append(f"cpu idle+nice {sig['cpu_available']:.1f}%")
    if sig["psi_cpu"] is not None:
        parts.append(f"cpu-psi {sig['psi_cpu']:.1f}%")
    if sig["psi_mem"] is not None:
        parts.append(f"mem-psi {sig['psi_mem']:.1f}%")
    if sig.get("mem_available") is not None:
        parts.append(f"mem-available {sig['mem_available']:.1f}%")
    if sig["mem_level"] is not None:
        parts.append(f"mem-pressure-level {int(sig['mem_level'])}")
    return ", ".join(parts)


def effective_limits() -> dict[str, float | None]:
    """The registry thresholds with the one-invocation DOTFILES_GATE_* env overrides applied."""
    limits: dict[str, float | None] = dict(admission_thresholds())
    for key, name in (
        ("psi_cpu_max", "DOTFILES_GATE_PSI_CPU_MAX"),
        ("psi_mem_max", "DOTFILES_GATE_PSI_MEM_MAX"),
        ("mem_level_max", "DOTFILES_GATE_MEMLEVEL_MAX"),
        ("cpu_available_min", "DOTFILES_GATE_CPU_AVAILABLE_MIN"),
        ("mem_available_min", "DOTFILES_GATE_MEM_AVAILABLE_MIN"),
    ):
        limits[key] = env_float(name, limits[key])
    return limits


def blocked_reason(
    sig: dict[str, float | None],
    *,
    waive_cpu: bool = False,
    limits: dict[str, float | None] | None = None,
) -> str | None:
    """Why no lane may be admitted right now, or None."""
    limits = limits or effective_limits()
    cpu_max, mem_max = limits["psi_cpu_max"], limits["psi_mem_max"]
    if sig["psi_mem"] is not None and mem_max is not None and sig["psi_mem"] >= mem_max:
        return f"memory pressure {sig['psi_mem']:.1f}% >= {mem_max:g}%"
    floor, free = limits["mem_available_min"], sig.get("mem_available")
    if free is not None and floor is not None and free < floor:
        return f"available memory {free:.1f}% < {floor:g}%"
    level_max = limits["mem_level_max"]
    if (
        sig["mem_level"] is not None
        and level_max is not None
        and sig["mem_level"] >= level_max
    ):
        return f"macOS memory pressure level {int(sig['mem_level'])} >= {level_max:g} (4 = critical)"
    if waive_cpu:
        return None
    if sig["psi_cpu"] is not None and cpu_max is not None and sig["psi_cpu"] >= cpu_max:
        return f"cpu pressure {sig['psi_cpu']:.1f}% >= {cpu_max:g}%"
    minimum = limits["cpu_available_min"]
    available = sig.get("cpu_available")
    if available is not None and minimum is not None and available < minimum:
        return f"macOS CPU idle+nice {available:.1f}% < {minimum:g}%"
    return None


def active_grant(base: Path) -> dict | None:
    """Only a complete, valid final ledger entry may authorize CPU relief."""
    try:
        lines = (base / GRANT_FILE).read_bytes().splitlines(keepends=True)
        if not lines or not lines[-1].endswith(b"\n"):
            return None
        rec = json.loads(lines[-1])
        if not isinstance(rec, dict) or "revoked_at" in rec:
            return None
        exp = rec["expires_epoch"]
        issued = datetime.strptime(rec["granted_at"], "%Y-%m-%dT%H:%M:%S%z").timestamp()
        expires = datetime.strptime(
            rec["expires_at"], "%Y-%m-%dT%H:%M:%S%z"
        ).timestamp()
        if (
            type(exp) in (int, float)
            and math.isfinite(exp)
            and issued <= time.time() < exp
            and int(exp) - issued <= GRANT_TTL
            and int(exp) == expires
            and type(rec["max_uses"]) is int
            and rec["max_uses"] == 1
            and isinstance(rec["label"], str)
            and rec["label"].strip()
            and isinstance(rec["reason"], str)
            and len(rec["reason"].strip()) >= MIN_REASON
        ):
            return rec
    except (ValueError, KeyError, TypeError, OverflowError, OSError):
        return None
    return None


def stamp(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(epoch))


def append_line(
    path: Path,
    record: dict,
    *,
    deadline: float | None = None,
    expected_grant: dict | None = None,
    enforce_deadline: bool = True,
) -> None:
    try:
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            if deadline is None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            die(
                                EX_TIMEOUT,
                                f"timed out waiting to append {path.name}; the command was not run. "
                                "Remediation: retry with a longer `--timeout` or inspect the audit writer.",
                            )
                        time.sleep(min(0.05, remaining))
            if expected_grant is not None:
                # Recheck after taking the ledger lock: another writer may have
                # held it while pressure rose or the grant expired.
                full = disk_full_reason()
                if full is not None:
                    die(EX_DISK_FULL, full)
                reason = blocked_reason(signals(), waive_cpu=True)
                if reason is not None:
                    die(EX_TIMEOUT, reason)
                if active_grant(path.parent) != expected_grant:
                    die(
                        EX_TIMEOUT,
                        "the lead CPU grant expired or changed; the command was not run",
                    )
                if (
                    enforce_deadline
                    and deadline is not None
                    and time.monotonic() >= deadline
                ):
                    die(
                        EX_TIMEOUT,
                        "the admission timeout expired; the command was not run",
                    )
                record["consumed_at"] = stamp(time.time())
            size = os.fstat(fd).st_size
            if size and os.pread(fd, 1, size - 1) != b"\n":
                # Keep an unterminated, otherwise-valid grant invalid even if this
                # process stops after repairing its delimiter but before appending.
                if os.write(fd, b"#") != 1:
                    raise OSError(
                        "short write while invalidating an unterminated audit record"
                    )
                if os.write(fd, b"\n") != 1:
                    raise OSError(
                        "short write while delimiting an unterminated audit record"
                    )
            payload = (json.dumps(record) + "\n").encode()
            offset = os.fstat(fd).st_size
            try:
                if os.write(fd, payload) != len(payload):
                    raise OSError("short write while appending audit record")
            except OSError:
                # Keep the previous complete record authoritative on a failed
                # append. All ledger writers hold this lock through rollback.
                os.ftruncate(fd, offset)
                raise
        finally:
            os.close(fd)
    except OSError as exc:
        die(EX_FAIL_CLOSED, f"cannot write {path}: {exc}")


def grant(
    base: Path, reason: str, label: str, max_uses: int | None, ttl: int | None
) -> int:
    reason = clean(reason, 300)
    if len(reason.strip()) < MIN_REASON:
        die(EX_GRANT, f"--grant needs a reason of at least {MIN_REASON} characters")
    if (
        not label.strip()
        or label != clean(label, 80)
        or max_uses != 1
        or ttl != GRANT_TTL
    ):
        die(
            EX_GRANT, "--grant requires an explicit --label, --max-uses 1 and --ttl 900"
        )
    now = time.time()
    rec = {
        "granted_at": stamp(now),
        "expires_at": stamp(now + GRANT_TTL),
        "expires_epoch": now + GRANT_TTL,
        "granted_by": os.environ.get("USER", "unknown"),
        "reason": reason,
        "label": label,
        "max_uses": max_uses,
    }
    append_line(base / GRANT_FILE, rec)
    out(
        f"gate:slot: bypass granted to {label} until {rec['expires_at']} (15m, one use, logged in {base / GRANT_FILE}); report it to the owner"
    )
    return 0


def revoke(base: Path) -> int:
    append_line(
        base / GRANT_FILE,
        {
            "revoked_at": stamp(time.time()),
            "revoked_by": os.environ.get("USER", "unknown"),
        },
    )
    out("gate:slot: all bypass grants revoked")
    return 0


def lock_dir(create: bool = True) -> Path:
    explicit = os.environ.get("DOTFILES_GATE_SLOTS_DIR", "")
    path = Path(explicit or DEFAULT_DIR).expanduser()
    if create:
        try:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:
            die(EX_FAIL_CLOSED, f"cannot create lock dir {path}: {exc}")
    if not path.is_dir() or not os.access(path, os.R_OK | os.W_OK | os.X_OK):
        die(
            EX_FAIL_CLOSED,
            f"lock dir {path} is missing or inaccessible",
        )
    return path


def full_slots() -> tuple[str, ...]:
    """Additional Linux tokens for full pytest runs, independent of general admission."""
    path = Path(disk_hook("DOTFILES_GATE_REGISTRY") or REGISTRY)
    try:
        count = json.loads(path.read_text(encoding="utf-8"))["admission"][
            "linux_full_suite_limit"
        ]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        die(EX_FAIL_CLOSED, f"cannot read linux_full_suite_limit from {path}: {exc}")
    if type(count) is not int or not 1 <= count <= len(LANES):
        die(
            EX_FAIL_CLOSED,
            f"{path}: linux_full_suite_limit must be an integer from 1 to {len(LANES)}",
        )
    return tuple(f"full{n}" for n in range(1, count + 1))


def full_dir(*, create: bool) -> Path:
    """Project guests have separate homes and share the host IPC namespace (D46)."""
    override = disk_hook("DOTFILES_GATE_FULL_DIR") or disk_hook(
        "DOTFILES_GATE_SLOTS_DIR"
    )
    path = Path(override or f"/dev/shm/dotfiles-full-runs-{os.getuid()}")
    try:
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
    except FileNotFoundError as exc:
        if not create:
            return path
        die(EX_FAIL_CLOSED, f"cannot create full lock dir {path}: {exc}")
    except OSError as exc:
        die(EX_FAIL_CLOSED, f"cannot access full lock dir {path}: {exc}")
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & (0o022 if override else 0o077)
    ):
        die(
            EX_FAIL_CLOSED,
            f"expected a private full lock dir owned by this user at {path}",
        )
    return path


def set_priority(text: str, ttl: int | None) -> int:
    """Publish an expiring window for the lead's named labels. Never replace a lock inode."""
    labels = [s.strip() for s in text.split(",")]
    if any(not s or s != clean(s, 80) for s in labels):
        die(
            EX_USAGE,
            "--priority requires comma-separated labels of 1 to 80 printable characters",
        )
    seconds = GRANT_TTL if ttl is None else ttl
    if not 0 <= seconds <= 86400:
        die(EX_USAGE, "--priority --ttl must be between 0 and 86400 seconds")
    directory = full_dir(create=True)
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as tmp:
            json.dump({"labels": labels, "expires": time.time() + seconds}, tmp)
        os.replace(tmp.name, directory / PRIORITY_FILE)
    except OSError as exc:
        die(EX_FAIL_CLOSED, f"cannot write full suite priority: {exc}")
    out(
        f"full suite priority: {', '.join(labels)} for {seconds}s"
        if seconds
        else "full suite priority cleared"
    )
    return 0


def priority(directory: Path) -> list[str]:
    try:
        record = json.loads((directory / PRIORITY_FILE).read_text(encoding="utf-8"))
        expires, labels = record["expires"], record["labels"]
        if (
            type(expires) not in (float, int)
            or not math.isfinite(expires)
            or not isinstance(labels, list)
            or not labels
            or not all(isinstance(s, str) and s and clean(s, 80) == s for s in labels)
        ):
            raise ValueError("invalid labels or expiry")
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
        die(EX_FAIL_CLOSED, f"cannot read full suite priority: {exc}")
    return labels if expires > time.time() else []


def full_summary(directory: Path, names: tuple[str, ...]) -> str:
    return f"{holders_summary(directory, names)}; priority: {', '.join(priority(directory)) or 'none'}"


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
    # Keep inherited descriptors out of reach of scripts that redirect fd 3-9.
    try:
        high = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, HIGH_FD)
    except OSError:
        return fd
    os.close(fd)
    return high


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


def lane_limit() -> int:
    """One lane per two cores: macOS physical cores (efficiency cores included, up to five); Linux `nproc`, which
    is twice the CPU budget (up to twelve). Pressure signals, not this count, hold a gate back on a busy host."""
    if sys.platform == "darwin":
        return max(1, min(MAC_MAX_LANES, mac_physical_cores() // 2))
    return max(1, min(len(LANES), cpu_budget()))


@cache
def mac_physical_cores() -> int:
    stub = env_float("DOTFILES_GATE_NCPU", None)
    if stub:
        return max(1, int(stub))
    value = subprocess.run(
        ["/usr/sbin/sysctl", "-n", "hw.physicalcpu"],
        capture_output=True,
        text=True,
        check=False,
    )
    if value.returncode == 0 and value.stdout.strip().isdigit():
        return max(1, int(value.stdout))
    die(EX_FAIL_CLOSED, "cannot measure physical CPU count with sysctl")


def lanes() -> tuple[str, ...]:
    """Admission lanes; `DOTFILES_GATE_LANE_COUNT` (1 to the host limit) narrows them (test hook, and a way to run one gate at a time)."""
    host_limit = lane_limit()
    count = env_float("DOTFILES_GATE_LANE_COUNT", float(host_limit))
    return LANES[: max(1, min(host_limit, int(count or 1)))]


def holders_summary(base: Path, names: tuple[str, ...] = ()) -> str:
    """One line per lane: what holds it and for how long (the advisory label; the kernel decides busy)."""
    parts = []
    for lane in names or lanes():
        busy, label = lane_state(lane_path(base, lane))
        if not busy:
            parts.append(f"{lane} free")
            continue
        age = ""
        match = re.search(r"started=(\S+)", label)
        if match:
            try:
                begun = datetime.strptime(
                    match.group(1), "%Y-%m-%dT%H:%M:%S%z"
                ).timestamp()
            except (ValueError, OverflowError):
                begun = 0.0
            if begun and begun <= time.time() + 86400:
                age = f" for {max(0, time.time() - begun) / 60:.0f}m"
        who = re.search(r"who=(.+?)(?= started=|$)", clean(label))
        parts.append(f"{lane} held by {who.group(1) if who else 'unknown owner'}{age}")
    return "; ".join(parts)


def admission(
    base: Path, sig: dict[str, float | None], label: str
) -> tuple[str | None, dict | None]:
    reason = blocked_reason(sig)
    if reason:
        grant = active_grant(base)
        if (
            grant
            and grant["label"] == label
            and blocked_reason(sig, waive_cpu=True) is None
        ):
            return None, grant
    return reason, None


def lock_one(
    base: Path, names: tuple[str, ...], taken: contextlib.ExitStack
) -> Lock | None:
    for name in names:
        fd = try_lock(lane_path(base, name))
        if fd is not None:
            taken.callback(os.close, fd)
            return name, fd
    return None


def acquire(
    base: Path,
    deadline: float,
    poll: float,
    *,
    label: str = "",
    allow_zero_timeout_attempt: bool = False,
    inherited: Lock | None = None,
    suites: tuple[str, ...] = (),
) -> tuple[Lock, Lock | None, dict | None]:
    directory = full_dir(create=True) if suites else None

    def holders() -> str:
        summary = holders_summary(base)
        return f"{summary}; {full_summary(directory, suites)}" if directory else summary

    waited_at = time.monotonic()
    announced: float | None = None
    every = env_float("DOTFILES_GATE_STATUS_EVERY", 60.0) or 60.0
    while True:
        # A job running in another lane can fill the disk while this gate waits.
        full = disk_full_reason()
        if full is not None:
            die(EX_DISK_FULL, full)
        sig = signals()
        reason, used_grant = admission(base, sig, label)
        # Take both or give back everything acquired here before waiting. An
        # outer command still owns its original lane when a nested suite queues.
        with contextlib.ExitStack() as taken:
            suite = None
            if reason is None and directory:
                first = priority(directory)
                if first and label not in first:
                    reason = "waiting for priority full runs"
                else:
                    suite = lock_one(directory, suites, taken)
                    if suite is None:
                        reason = "all full suite locks busy"
            if reason is None:
                slot = inherited or lock_one(base, lanes(), taken)
                if slot is not None:
                    sig = signals()
                    reason, used_grant = admission(base, sig, label)
                    if (
                        reason is None
                        and not allow_zero_timeout_attempt
                        and time.monotonic() >= deadline
                    ):
                        reason = "Admission sampling exhausted the timeout"
                    if reason is None:
                        taken.pop_all()
                        return slot, suite, used_grant
        now = time.monotonic()
        waited = now - waited_at
        if now >= deadline:
            # A disk that filled during this last pass is the reason to report, not the timeout.
            full = disk_full_reason()
            if full is not None:
                die(EX_DISK_FULL, full)
            die(
                EX_TIMEOUT,
                f"no slot after {waited:.0f}s; the command was not run. {describe(sig)}. "
                f"{reason or 'all lanes busy'}. {holders()}. "
                "Remediation: wait for a holder (`mise run gate:slot --status`), run heavy background "
                "work through `mise run bg:heavy -- <cmd>`, or ask the lead for a logged `--grant`.",
            )
        if announced is None or now - announced >= every:
            sys.stderr.write(
                f"gate:slot: waiting {waited:.0f}s"
                + f" of {waited + deadline - now:.0f}s max"
                + f": {reason or 'all lanes busy'}; {describe(sig)}; {holders()}\n"
            )
            announced = now
        pause = min(
            poll * random.uniform(0.5, 1.5), max(0.0, every - (now - announced))
        )
        pause = min(pause, max(0.0, deadline - now))
        time.sleep(pause)


def nested_fd(
    base: Path, marker_name: str = HELD_ENV, names: tuple[str, ...] = LANES
) -> Lock | None:
    """Return the (lane, fd) of a valid inherited slot, or None; a bare environment marker never admits."""
    marker = os.environ.get(marker_name, "")
    if not marker:
        return None
    lane, _, raw_fd = marker.partition(":")
    if (
        lane not in names
        or not raw_fd.isascii()
        or not raw_fd.isdigit()
        or len(raw_fd) > 9
    ):
        return None
    fd = int(raw_fd)
    try:
        held = os.fstat(fd)
        expected = os.stat(lane_path(base, lane))
        if (held.st_dev, held.st_ino) != (expected.st_dev, expected.st_ino):
            return None
        # A descriptor whose lock was released (for example after the shipping push) is still
        # open and could silently re-take a free lane, skipping admission. A fresh open
        # file description conflicts only while the inherited one really holds the lock.
        probe = os.open(lane_path(base, lane), os.O_RDONLY | os.O_CLOEXEC)
        try:
            try:
                fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                return None
        finally:
            os.close(probe)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None
    return lane, fd


def release_held() -> str | None:
    """Unlock the lane this process inherited (`DOTFILES_GATE_HELD`) and return its name, or None when there is none.

    For a gate that has finished its local work and only waits on another machine. Unlocking the shared open file
    description frees the lane for every holder; a nested call that inherits the stale marker re-acquires."""
    if not os.environ.get(HELD_ENV):
        return None
    try:
        held = nested_fd(lock_dir(create=False))
    except SystemExit:  # a missing lock dir means no inherited lane
        return None
    if held is None:
        return None
    lane, fd = held
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        return None
    return lane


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


def status(base: Path, as_json: bool = False) -> int:
    sig = signals()
    gnt = active_grant(base)
    limits = effective_limits()
    reason = blocked_reason(sig, limits=limits)
    reading, limit = disk_reading(), disk_fail_percent()
    full = disk_full_reason(reading, limit)
    path, percent, _ = reading
    if as_json:
        load = sig["load"]
        over = (
            "load average unavailable"
            if load is None
            else f"load {load:.1f} exceeds {limits['load_factor']:g}x {ncpu()} cores"
            if load > (limits["load_factor"] or 0) * ncpu()
            else None
        )
        hold = full or reason or over
        out(
            json.dumps(
                {
                    "admit": hold is None,
                    "hold": hold,
                    "signals": {**sig, "disk_percent": percent},
                    "thresholds": {
                        **limits,
                        "disk_fail_percent": limit,
                    },
                },
                sort_keys=True,
            )
        )
        return 0 if hold is None else 1
    out(
        f"slots dir: {base} ({describe(sig)}; disk {path} {percent}% used (fail at {limit}%)"
        f"; admission: {('DISK FULL' if full else None) or reason or 'open'}"
        f"; {len(lanes())} lanes"
        + (
            f"; BYPASS GRANT for {clean(gnt['label'], 80)} until {clean(gnt['expires_at'], 40)}: {clean(gnt['reason'], 120)}"
            if gnt
            else ""
        )
        + ")"
        + (
            f" [{full_summary(full_dir(create=False), full_slots())}]"
            if sys.platform == "linux"
            else ""
        )
    )
    for lane in lanes():
        path = lane_path(base, lane)
        busy, label = lane_state(path)
        if not busy:
            out(f"{lane}: free")
            continue
        pids = holder_pids(path)
        who = clean(label, 300) if label else "held, owner unknown"
        out(
            f"{lane}: busy {who}"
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
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--grant", default=None, metavar="REASON")
    parser.add_argument("--priority", metavar="LABELS")
    parser.add_argument("--max-uses", type=int)
    parser.add_argument("--ttl", type=int)
    parser.add_argument("--revoke", action="store_true")
    parser.add_argument("--timeout", type=float, default=None)
    parser.add_argument("--label", default="")
    parser.add_argument("--cmd-string", default="")
    parser.add_argument("cmd", nargs="*")
    args = parser.parse_args(argv)
    if args.priority is not None and (
        sys.platform != "linux"
        or args.grant is not None
        or args.status
        or args.revoke
        or args.cmd
        or args.cmd_string
    ):
        parser.error("--priority is a standalone Linux action")
    if args.grant is None and (
        args.max_uses is not None or (args.ttl is not None and args.priority is None)
    ):
        parser.error("--max-uses and --ttl require --grant")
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


def worker_environment(
    base: Path, lane: str, *, nested: bool, full_count: int
) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in CONSUMED_ENV}
    # Only a fresh acquisition for the direct ship task can mint this capability.
    env.pop(SHIP_HELD_ENV, None)
    budget = cpu_budget()
    if full_count:
        # xdist fixes its pool at startup. Short-lived focused jobs must not
        # reduce either full suite's share for the rest of its run.
        workers = max(1, min(6, budget // full_count))
    else:
        siblings = sum(
            lane_state(lane_path(base, other))[0] for other in LANES if other != lane
        )
        minimum = 2 if sys.platform == "linux" and budget >= 2 else 1
        target = max(2, 6 - 2 * siblings)
        workers = max(minimum, min(target, budget // (siblings + 1)))
    requested = env.get("PYTEST_XDIST_AUTO_NUM_WORKERS", "")
    # A lane can be upgraded by the actual pytest command inside hk. Retain
    # the caller's cap across that upgrade, not the lane's computed value.
    applied, _, original = env.pop("DOTFILES_GATE_WORKERS", "").partition(":")
    if not (nested and applied and requested == applied):
        original = requested
    if full_count:
        requested = original
    if requested.isdecimal():
        # An oversized digit string exceeds the interpreter's int limit and keeps the computed cap.
        with contextlib.suppress(ValueError):
            workers = min(workers, int(requested))
    env["DOTFILES_GATE_WORKERS"] = f"{workers}:{original}"
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = str(workers)
    return env


def exec_gate(cmd: list[str], env: dict[str, str]) -> None:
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


def direct_ship_invocation(cmd: list[str]) -> bool:
    """Only the isolated shipping task can receive the post-push release capability."""
    if (
        len(cmd) >= 3
        and cmd[1] in ("-C", "--cd")
        and cmd[2]
        and not cmd[2].startswith("-")
    ):
        cmd = [cmd[0], *cmd[3:]]
    return (
        len(cmd) >= 3
        and Path(cmd[0]).name == "mise"
        and cmd[1:3] == ["run", "pr:ship"]
        and ":::" not in cmd[3:]
    )


EX_PUBLISH = 2
GIT_PUBLISH = frozenset({"push", "send-pack", "http-push"})
GIT_VALUE_OPTS = frozenset(
    {"-C", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--super-prefix"}
)
GH_WRITE_FLAGS = ("-X", "--method", "-f", "-F", "--field", "--raw-field", "--input")
GH_WRITE_ROUTES = (
    "git/refs",
    "/contents/",
    "actions/secrets",
    "actions/workflows",
    "dispatches",
    "/merges",
    "/merge",
    "/releases",
)


SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
# wrapper -> options that consume a value, for wrappers whose trailing argv is a command (possibly one quoted string)
WRAPPER_VALUE_OPTS = {
    "watch": frozenset({"-n", "--interval"}),
    "xargs": frozenset({"-I", "-n", "-P", "-L", "-s", "-d", "-E", "-a"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "nohup": frozenset(),
    "stdbuf": frozenset({"-i", "-o", "-e"}),
    "time": frozenset({"-f", "-o", "--format", "--output"}),
}
SSH_VALUE_OPTS = frozenset("BbcDEeFIiJLlmOopQRSWw")


def _shell_strings(argv: list[str], i: int) -> list[str]:
    """Strings that the command at argv[i] hands to a shell or runs as a command line (fixed wrapper list only)."""
    name = Path(argv[i]).name
    rest = argv[i + 1 :]
    out: list[str] = []
    if name in SHELLS or name == "eval":
        if name == "eval":
            return [" ".join(rest)] if rest else []
        for j, tok in enumerate(rest):
            if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*|--command", tok):
                k = j + 1
                while k < len(rest):
                    if rest[k] == "--":
                        k += 1
                        break
                    if rest[k][:1] in "-+" and len(rest[k]) > 1:
                        k += 2 if rest[k] in ("-o", "+o", "-O", "+O") else 1
                    else:
                        break
                if k < len(rest):
                    out.append(rest[k])
            elif tok.startswith("--command="):
                out.append(tok.split("=", 1)[1])
    elif name == "env":
        for j, tok in enumerate(rest):
            if tok.startswith("--split-string="):
                out.append(tok.split("=", 1)[1])
            elif tok == "--split-string" and j + 1 < len(rest):
                out.append(rest[j + 1])
            elif re.fullmatch(r"-[A-Za-z]*S.*", tok) and not tok.startswith("--"):
                tail = tok.split("S", 1)[1]
                if tail:
                    out.append(tail)
                elif j + 1 < len(rest):
                    out.append(rest[j + 1])
    elif name == "ssh":
        j = 0
        host_seen = False
        cmd: list[str] = []
        while j < len(rest):
            tok = rest[j]
            if host_seen:
                cmd.append(tok)
            elif tok.startswith("-") and len(tok) > 1:
                j += 1 if tok[1] not in SSH_VALUE_OPTS or len(tok) > 2 else 2
                continue
            else:
                host_seen = True
            j += 1
        if cmd:
            out.append(" ".join(cmd))
    elif name in WRAPPER_VALUE_OPTS:
        value_opts = WRAPPER_VALUE_OPTS[name]
        j = 0
        while j < len(rest):
            tok = rest[j]
            if tok in value_opts:
                j += 2
            elif tok.startswith("-") or re.fullmatch(
                r"(?i)(\d[\d.]*|\.\d[\d.]*)(e[+-]?\d+)?[smhd]?|inf(inity)?|nan", tok
            ):
                j += 1
            else:
                out.append(" ".join(rest[j:]) if name == "xargs" else tok)
                break
    return out


def _segments(argv: list[str], depth: int = 0) -> list[list[str]]:
    """The argv plus the commands inside the shell strings of a fixed list of wrappers (sh -c, env -S, ssh, eval,
    watch, xargs, timeout, nice, nohup, stdbuf, time). Every other literal argument stays literal."""
    segs = [list(argv)]
    if depth >= 3:
        return segs
    for i in range(len(argv)):
        for arg in _shell_strings(argv, i):
            if not re.search(r"[\s;&|()`]", arg):
                continue
            arg = arg.replace("`", " ; ")
            try:
                lex = shlex.shlex(arg, posix=True, punctuation_chars=True)
                lex.whitespace_split = True
                toks = list(lex)
            except ValueError:
                toks = arg.split()
            cur: list[str] = []
            for tok in toks:
                if tok and set(tok) <= set(";&|()"):
                    if cur:
                        segs.extend(_segments(cur, depth + 1))
                    cur = []
                else:
                    cur.append(tok)
            if cur:
                segs.extend(_segments(cur, depth + 1))
    return segs


PYTEST_COMMANDS = frozenset({"pytest", "py.test", "py:test"})
# Pytest selectors and option values (including paths such as -c and --ignore)
# do not scope collection. An unrecognized option alone cannot earn a focused lane.
PYTEST_VALUES = frozenset({
    "-c", "-k", "-m", "-n", "-o", "-p", "-W", "-r", "--numprocesses", "--dist",
    "--maxfail", "--maxprocesses", "--max-worker-restart", "--durations", "--durations-min",
    "--rootdir", "--basetemp", "--ignore", "--ignore-glob", "--deselect", "--confcutdir",
    "--override-ini", "--junitxml", "--junit-xml", "--junit-prefix", "--log-file",
    "--log-level", "--log-format", "--cov", "--cov-config", "--cov-report", "--tb",
    "--capture", "--color", "--import-mode", "--verbosity", "--timeout",
})  # fmt: skip


def whole_suite(path: str) -> bool:
    """True for the test folder and for a folder above it: naming it selects nothing (#1635)."""
    folder = Path(path).resolve()
    above = (Path.cwd(), *Path.cwd().parents)
    return folder.name == "tests" or (folder / "tests").is_dir() or folder in above


def pytest_without_paths(args: list[str]) -> bool:
    paths: list[str] = []
    tokens = iter(args)
    for arg in tokens:
        if arg == "--":
            paths.extend(tokens)
            break
        if arg in {"--help", "-h", "--version", "-V"}:
            return False
        if arg in PYTEST_VALUES:
            next(tokens, None)
        elif not arg.startswith("-"):
            path = arg.partition("::")[0]
            if "/" in path or path.endswith(".py") or Path(path).exists():
                paths.append(path)
    return not paths or any(map(whole_suite, paths))


def fitting_tests_only() -> bool:
    """True when hk's pytest step will pick test modules (#1179). Its own code decides, and any doubt is a full run."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import local_gate_receipt as receipt

        root = Path(receipt.git("rev-parse", "--show-toplevel"))
        return bool(receipt.suite_focus([], root)[1])
    except (ImportError, OSError, ValueError, subprocess.SubprocessError, SystemExit):
        return False


def hk_full(args: list[str]) -> bool:
    """Respect explicit step selection. A plan never runs a step."""
    if "check" not in args or not {"-a", "--all"}.intersection(args):
        return False
    only: set[str] = set()
    skip = set(os.environ.get("HK_SKIP_STEPS", "").split(","))
    tokens = iter(args)
    for arg in tokens:
        flag, eq, value = arg.partition("=")
        if flag in {"--help", "-h", "--plan", "-P", "--why", "-W"}:
            return False
        if flag in {"--step", "-S", "--skip-step"}:
            (skip if flag == "--skip-step" else only).update(
                (value if eq else next(tokens, "")).split(",")
            )
        elif arg.startswith("-S"):
            only.update(arg[2:].split(","))
    if "pytest" in skip or (only and "pytest" not in only):
        return False
    return not fitting_tests_only()


def full_suite(command: list[str]) -> bool:
    """Recognize the repository's direct and wrapped test commands, never the holder label."""
    for argv in _segments(command):
        # What follows a wrapper option we don't know: its first word can be the option's value or the command.
        doubt: list[str] = []
        while argv:
            name, args = Path(argv[0]).name, argv[1:]
            # _segments expands compound shell strings only, so also handle sh -c pytest.
            if name in SHELLS and any(
                Path(s).name in {"pytest", "py.test"}
                for s in _shell_strings(argv, 0)
                if not re.search(r"\s", s)
            ):
                return True
            if name in PYTEST_COMMANDS:
                if pytest_without_paths(args):
                    return True
                doubt = []
                break
            if name == "hk":
                if hk_full(args):
                    return True
                break
            if re.fullmatch(r"python[0-9.]*", name):
                # Only -m selects a module. A script's own -m is unrelated.
                while (
                    args
                    and args[0].startswith("-")
                    and args[0] not in {"-m", "-c", "--"}
                ):
                    args = args[2 if args[0] in {"-X", "-W"} else 1 :]
                if args[:1] != ["-m"]:
                    break
                argv = args[1:]
                continue
            if name in {"uv", "mise"}:
                start = next(
                    (
                        i
                        for i, token in enumerate(args)
                        if token in {"run", "exec", "x"}
                    ),
                    None,
                )
                if start is None:
                    break
                argv = args[start + 1 :]
                values = {
                    "--project",
                    "--directory",
                    "-C",
                    "--group",
                    "--with",
                    "--python",
                    "-p",
                }
            elif name in WRAPPER_VALUE_OPTS or name in {"env", "command", "exec"}:
                argv = args
                values = WRAPPER_VALUE_OPTS.get(
                    name, {"-u", "--unset", "-C", "--chdir"}
                )
            else:
                break
            while argv and (argv[0].startswith("-") or re.match(r"\w+=", argv[0])):
                option = argv[0]
                argv = argv[2 if option in values else 1 :]
                if option == "--":
                    doubt = []
                elif option.startswith("-") and option not in values:
                    doubt = argv
            if name == "timeout":
                argv = argv[1:]
        if any(Path(word).name in PYTEST_COMMANDS for word in doubt):
            return True
    return False


def _git_reason(rest: list[str]) -> str | None:
    j = 0
    while j < len(rest):
        tok = rest[j]
        if tok == "-c" or (tok.startswith("-c") and len(tok) > 2):
            val = rest[j + 1] if tok == "-c" and j + 1 < len(rest) else tok[2:]
            if re.match(r"(?i)alias\.", val) or re.search(r"(?i)\bpush\b", val):
                return "a git -c override that defines an alias or names push"
            j += 2 if tok == "-c" else 1
        elif tok == "--config-env" or tok.startswith("--config-env="):
            return "a git --config-env override"
        elif tok in GIT_VALUE_OPTS:
            j += 2
        elif tok.startswith("-"):
            j += 1
        else:
            break
    else:
        return None
    sub_cmd, tail = rest[j], rest[j + 1 :]
    if sub_cmd in GIT_PUBLISH:
        return f"git {sub_cmd}"
    if sub_cmd == "subtree" and "push" in tail:
        return "git subtree push"
    if sub_cmd in ("svn", "lfs") and any(t in ("dcommit", "push") for t in tail):
        return f"git {sub_cmd} publish"
    if sub_cmd == "submodule" and "foreach" in tail:
        return "git submodule foreach"
    if sub_cmd == "rebase" and any(
        t in ("-x", "--exec") or t.startswith("--exec=") for t in tail
    ):
        return "git rebase --exec"
    return None


GH_API_VALUE_OPTS = frozenset(
    {
        "-X", "--method", "-f", "--raw-field", "-F", "--field", "-H", "--header",
        "--input", "-q", "--jq", "-t", "--template", "--cache", "--hostname",
        "-p", "--preview", "-R", "--repo",
    }
)  # fmt: skip
GH_API_BODY_OPTS = frozenset({"-f", "--raw-field", "-F", "--field", "--input"})


def _gh_api_writes(rest: list[str]) -> bool:
    """True when the gh api call can write. Options come from an option table, so a value such as a file
    name never counts as an option; a repeated or conflicting method, or one without a value, fails closed."""
    methods: list[str] = []
    body = False
    i = 0
    while i < len(rest):
        t = rest[i]
        i += 1
        if t in GH_API_VALUE_OPTS:
            if i >= len(rest):
                return True  # a value-taking option with no value is ambiguous
            value = rest[i]
            i += 1
            if t in ("-X", "--method"):
                methods.append(value.upper())
            elif t in GH_API_BODY_OPTS:
                body = True
        elif t.startswith("--method="):
            methods.append(t[len("--method=") :].upper())
        elif t.startswith("-X") and len(t) > 2:
            methods.append(t[2:].upper())
        elif re.fullmatch(r"-[A-Za-z]{2,}.*", t) and not t.startswith("--"):
            # A short-flag cluster such as -iXPOST or -ifk=v: boolean letters (i, s, v) are skipped, the first
            # value-taking letter owns the rest of the token (or the next argument when nothing follows it).
            for j, ch in enumerate(t[1:], 1):
                if ch in "isv":
                    continue
                tail = t[j + 1 :]
                if ch == "X":
                    if not tail:
                        if i >= len(rest):
                            return True
                        tail = rest[i]
                        i += 1
                    methods.append(tail.upper())
                elif ch in "fF":
                    body = True
                    if not tail:
                        i += 1
                elif ch in "HqtpR":
                    if not tail:
                        i += 1
                else:
                    return True  # an unknown letter is ambiguous
                break
        elif t.startswith(GH_WRITE_FLAGS) and t != "--":
            body = True  # attached -fk=v, -Fk=v, --field=k=v, --input=file
    if len(set(methods)) > 1 or len(methods) > 1:
        return True
    if methods:
        return methods[0] not in ("GET", "HEAD")
    return body


def _gh_reason(rest: list[str]) -> str | None:
    # Global flags such as -R <repo> come before the group; skip them and their values.
    words: list[str] = []
    skip = False
    for t in rest:
        if skip:
            skip = False
        elif t in ("-R", "--repo", "--hostname"):
            skip = True
        elif not t.startswith("-"):
            words.append(t)
    if not words:
        return None
    group, tail = words[0], words[1:]
    if group == "release" and any(
        v in tail for v in ("create", "upload", "edit", "delete")
    ):
        return "gh release write"
    if group == "workflow" and "run" in tail:
        return "gh workflow run"
    if group == "secret":
        return "gh secret"
    if group == "pr" and "merge" in tail:
        return "gh pr merge"
    if (
        group == "api"
        and _gh_api_writes(rest)
        and any(h in " ".join(rest) for h in (*GH_WRITE_ROUTES, "graphql"))
    ):
        return "gh api write"
    return None


def publish_reason(cmd: list[str]) -> str | None:
    """Why this payload publishes refs (git push family, gh release/workflow/secret/admin merge, gh api writes), or
    None. Exactly the `pr:ship` or `pr:finish` mise task (reached through the launcher) is the sanctioned publisher and is exempt."""
    probe = cmd
    if len(probe) >= 3 and probe[1] in ("-C", "--cd") and not probe[2].startswith("-"):
        probe = [probe[0], *probe[3:]]
    if (
        len(probe) >= 3
        and Path(probe[0]).name == "mise"
        and probe[1] == "run"
        and probe[2] in ("pr:ship", "pr:finish")
    ):
        return None
    if any(re.match(r"GIT_CONFIG_(KEY|VALUE|COUNT|PARAMETERS)", t) for t in cmd):
        return "a GIT_CONFIG_* alias override"
    for seg in _segments(cmd):
        for i, tok in enumerate(seg):
            name = Path(tok).name
            reason = None
            if name == "git":
                reason = _git_reason(seg[i + 1 :])
            elif name == "gh":
                reason = _gh_reason(seg[i + 1 :])
            if reason:
                return reason
    return None


@contextlib.contextmanager
def gate_environment(
    cmd: list[str], *, label: str = "", timeout: float | None = None
) -> Generator[dict[str, str]]:
    """Hold the needed descriptors until exec or until the caller's subprocess exits."""
    # Before directory creation and nested admission: the outer job can fill the disk.
    full = disk_full_reason()
    if full is not None:
        die(EX_DISK_FULL, full)
    base = lock_dir()
    inherited = nested_fd(base)
    if inherited is None and os.environ.get(HELD_ENV):
        sys.stderr.write(
            "gate:slot: ignoring a stale DOTFILES_GATE_HELD marker (no matching open lock); acquiring\n"
        )
    suites = full_slots() if sys.platform == "linux" and full_suite(cmd) else ()
    suite = nested_fd(full_dir(create=False), FULL_HELD_ENV, suites) if suites else None
    label = (
        label
        or (inherited and os.environ.get("DOTFILES_GATE_LABEL"))
        or os.environ.get("PLAN_ID")
        or f"{os.environ.get('USER', 'agent')}@{Path.cwd().name}"
    )
    slot = inherited
    with contextlib.ExitStack() as owned:
        if slot is None or (suites and suite is None):
            max_wait = (
                timeout
                if timeout is not None
                else (env_float("DOTFILES_GATE_MAX_WAIT", DEFAULT_MAX_WAIT) or 0.0)
            )
            deadline = time.monotonic() + max_wait
            poll = env_float("DOTFILES_GATE_POLL", 10.0)
            if not poll:
                die(EX_USAGE, "DOTFILES_GATE_POLL must be a finite number > 0")
            slot, new_suite, gnt = acquire(
                base,
                deadline,
                poll,
                label=label,
                allow_zero_timeout_attempt=max_wait == 0,
                inherited=inherited,
                suites=() if suite else suites,
            )
            if not inherited:
                owned.callback(os.close, slot[1])
            if new_suite:
                owned.callback(os.close, new_suite[1])
                suite = new_suite
            if gnt is not None:
                append_line(
                    base / GRANT_FILE,
                    {
                        "pid": os.getpid(),
                        "lane": slot[0],
                        "label": label,
                        "cmd": clean(os.path.basename(cmd[0])),
                        "grant_expires": gnt["expires_at"],
                        "reason": gnt["reason"],
                    },
                    deadline=deadline,
                    expected_grant=gnt,
                    enforce_deadline=max_wait > 0,
                )
                sys.stderr.write(
                    f"gate:slot: holding {slot[0]} under a lead CPU pressure grant until {clean(gnt['expires_at'], 40)} ({clean(gnt['reason'], 120)})\n"
                )
            else:
                full = disk_full_reason()
                if full is not None:
                    die(EX_DISK_FULL, full)
            if not inherited:
                write_label(slot[1], label, cmd)
            if new_suite:
                write_label(new_suite[1], label, cmd)

        env = worker_environment(
            base, slot[0], nested=inherited is not None, full_count=len(suites)
        )
        env[HELD_ENV] = f"{slot[0]}:{slot[1]}"
        env["DOTFILES_GATE_LABEL"] = label
        os.set_inheritable(slot[1], True)
        if suite:
            env[FULL_HELD_ENV] = f"{suite[0]}:{suite[1]}"
            os.set_inheritable(suite[1], True)
        if not inherited and direct_ship_invocation(cmd):
            env[SHIP_HELD_ENV] = "1"
        yield env


def main(argv: list[str] | None = None) -> int:
    args = parse(sys.argv[1:] if argv is None else argv)
    if args.json and not args.status:
        die(EX_USAGE, "--json requires --status")
    if args.status and (args.grant is not None or args.revoke or args.cmd):
        die(
            EX_USAGE, "--status cannot be combined with --grant, --revoke, or a command"
        )
    if args.priority is not None:
        return set_priority(args.priority, args.ttl)
    if not args.status and args.grant is None and not args.revoke and args.cmd:
        why = publish_reason(args.cmd)
        if why is not None:
            die(
                EX_PUBLISH,
                f"refusing a payload that publishes refs ({why}); only `~/.local/bin/dotfiles-sanctioned pr:ship` and "
                "`~/.local/bin/dotfiles-sanctioned pr:finish` publish",
            )
        if shutil.which(args.cmd[0]) is None:
            die(127, f"command not found: {args.cmd[0]}")
        try:
            with gate_environment(
                args.cmd, label=args.label, timeout=args.timeout
            ) as env:
                exec_gate(args.cmd, env)
        except KeyboardInterrupt:
            return 130
        return 0  # unreachable: exec replaced the process
    base = lock_dir(create=not args.status)
    if args.status:
        return status(base, args.json)
    if args.grant is not None or args.revoke:
        if args.cmd or (args.grant is not None and args.revoke):
            die(EX_USAGE, "--grant and --revoke take no command and exclude each other")
        return (
            grant(base, args.grant, args.label, args.max_uses, args.ttl)
            if args.grant is not None
            else revoke(base)
        )
    die(
        EX_USAGE,
        "no command given; use: mise run gate:slot [--status] [--timeout N] [--label X] -- <cmd> [args...]",
    )


if __name__ == "__main__":
    sys.exit(main())
