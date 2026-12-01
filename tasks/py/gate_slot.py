"""Run a heavy gate while holding one of three shared host slots (kernel flock, no daemon, no reaping).

Lanes `s1`, `s2`, `s3` are three stable lock files `<dir>/s1.lock` .. `s3.lock`. Concurrency (the holder count, at most three) is
the primary limit: any free lane admits a gate. The facade takes `flock(LOCK_EX | LOCK_NB)` on a lane file, makes that descriptor
inheritable and then `exec`s the gate command. No wrapper stays alive: the gate process itself holds the open file description,
every child that inherits it keeps the lane busy, and the kernel frees the lane when the last holder exits or dies (SIGKILL included).

Resource signals (a lane is admitted only while none is over its limit; the 1-minute load average is shown, never a gate, because
it counts runnable threads regardless of nice or QoS and so cannot tell deprioritised background work from real contention):
* Linux PSI `/proc/pressure/{cpu,memory}` `some avg10` (limits `DOTFILES_GATE_PSI_CPU_MAX` default 90, `DOTFILES_GATE_PSI_MEM_MAX` 25).
* macOS `kern.memorystatus_vm_pressure_level` (blocks at `DOTFILES_GATE_MEMLEVEL_MAX`, default 4 = critical; warn is routine on a busy Mac).
* Opt-in `DOTFILES_GATE_LOAD_PER_CORE_MAX`: load average divided by the core count.
Run long compiler builds through `mise run bg:heavy -- <cmd>` so they are deprioritised.

* Wait: rechecks the signals after each acquire and gives the lane back when they trip, so a waiter never sits on a lane it
  should not hold. A refused attempt retries after `DOTFILES_GATE_POLL` seconds (default 10, 50% jitter). Every
  `DOTFILES_GATE_STATUS_EVERY` seconds (default 60) it says why it waits: signal values, each lane holder and its age.
  The wait is bounded: `--timeout N`, else `DOTFILES_GATE_MAX_WAIT` (default 1800 s). Timeout exits 75 with remediation and never
  runs the command.
* Lead grant (`--grant REASON`, `--revoke`): appends a record to `<dir>/bypass-grants.jsonl` valid for 4 hours. While one is
  unexpired every `gate:slot` runs its command without a lane, logs the use to `<dir>/bypass.log` and says so on stderr.
* Fail closed (exit 70): unreadable load, a missing/inaccessible lock dir, or any open/flock error other than "busy".
  The default dir `~/dev/tmp/gate-slots` is never created here (`DOTFILES_GATE_SLOTS_DIR` set explicitly is).
* Status (`--status`): read-only. Each lane is probed with a non-blocking shared flock, so busy/free comes from the kernel.
  The label stored in the lock file is advisory: an unlabelled busy lane prints "held, owner unknown" and a label on a free
  lane is ignored. Holder pids come from `lsof` when it is installed.
* Nested calls: the outer gate passes `DOTFILES_GATE_HELD=<lane>:<fd>`. The inner call admits itself only when that fd is
  open on the lane's lock inode (device and inode match) and a non-blocking flock on it succeeds; an environment marker
  alone never admits anything. A stale marker is dropped and the lane is acquired normally.

Test hooks: `DOTFILES_GATE_LANE_COUNT`, `DOTFILES_GATE_LOAD` (load stub), `DOTFILES_GATE_POLL`, `DOTFILES_GATE_NCPU`, `DOTFILES_GATE_PSI_CPU`,
`DOTFILES_GATE_PSI_MEM`, `DOTFILES_GATE_MEMPRESSURE` (signal stubs), `DOTFILES_GATE_STATUS_EVERY`, `DOTFILES_GATE_MAX_WAIT`.
Runs under the mise-managed python3 (`python3 -I -B`): stdlib only.
Usage: gate_slot.py [--status] [--grant REASON] [--revoke] [--timeout N] [--label X] [--cmd-string "<shell-quoted cmd>"] [-- cmd args...]
"""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import NoReturn

LANES = ("s1", "s2", "s3")
GRANT_FILE = "bypass-grants.jsonl"
BYPASS_LOG = "bypass.log"
GRANT_TTL = 4 * 3600
MIN_REASON = 20
DEFAULT_MAX_WAIT = 1800.0
PSI_CPU_MAX = 90.0
PSI_MEM_MAX = 25.0
MEM_LEVEL_MAX = 4.0
HELD_ENV = "DOTFILES_GATE_HELD"
DEFAULT_DIR = "~/dev/tmp/gate-slots"
EX_USAGE = 64
EX_FAIL_CLOSED = 70
EX_TIMEOUT = 75
EX_GRANT = 65
HIGH_FD = 100
CONSUMED_ENV = (
    "usage_status",
    "usage_timeout",
    "usage_label",
    "usage_cmd",
    "usage_grant",
    "usage_revoke",
)


def out(line: str) -> None:
    sys.stdout.write(line + "\n")


def die(code: int, msg: str) -> None:
    sys.stderr.write(f"gate:slot: {msg}\n")
    sys.exit(code)


def read_load() -> float:
    stub = os.environ.get("DOTFILES_GATE_LOAD", "")
    try:
        load = float(stub) if stub else float(os.getloadavg()[0])
    except (ValueError, OSError, AttributeError) as exc:
        die(
            EX_FAIL_CLOSED,
            f"cannot read the 1-minute load average ({stub or exc!r}); refusing to run ungated",
        )
    if not math.isfinite(load) or load < 0:
        die(
            EX_FAIL_CLOSED,
            f"load average {load!r} is not a finite non-negative number; refusing to run ungated",
        )
    return load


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


def psi_some_avg10(kind: str, stub_env: str) -> float | None:
    """Linux PSI `some avg10` percentage for cpu or memory; None where the kernel offers no PSI (not an error)."""
    stub = env_float(stub_env, None)
    if stub is not None:
        return stub
    root = os.environ.get("DOTFILES_GATE_PROC_PRESSURE", "/proc/pressure")
    try:
        text = (Path(root) / kind).read_text()
    except OSError:
        return None
    match = re.search(r"^some .*?avg10=([0-9.]+)", text, re.M)
    return float(match.group(1)) if match else None


def mem_pressure_level() -> int | None:
    """macOS `kern.memorystatus_vm_pressure_level` (1 normal, 2 warn, 4 critical); None elsewhere."""
    stub = env_float("DOTFILES_GATE_MEMPRESSURE", None)
    if stub is not None:
        return int(stub)
    if sys.platform != "darwin" or shutil.which("sysctl") is None:
        return None
    try:
        res = subprocess.run(
            ["sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return int(res.stdout.strip()) if res.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def signals() -> dict[str, float | None]:
    return {
        "load": read_load(),
        "psi_cpu": psi_some_avg10("cpu", "DOTFILES_GATE_PSI_CPU"),
        "psi_mem": psi_some_avg10("memory", "DOTFILES_GATE_PSI_MEM"),
        "mem_level": mem_pressure_level(),
    }


def describe(sig: dict[str, float | None]) -> str:
    cores = ncpu()
    load = sig["load"] or 0.0
    parts = [f"load {load:.1f} ({load / cores:.1f}/core, advisory)"]
    if sig["psi_cpu"] is not None:
        parts.append(f"cpu-psi {sig['psi_cpu']:.1f}%")
    if sig["psi_mem"] is not None:
        parts.append(f"mem-psi {sig['psi_mem']:.1f}%")
    if sig["mem_level"] is not None:
        parts.append(f"mem-pressure-level {int(sig['mem_level'])}")
    return ", ".join(parts)


def blocked_reason(sig: dict[str, float | None] | None = None) -> str | None:
    """Why no lane may be admitted right now, or None. Load is only a gate when the per-core limit is opted in."""
    sig = sig or signals()
    cpu_max = env_float("DOTFILES_GATE_PSI_CPU_MAX", PSI_CPU_MAX)
    mem_max = env_float("DOTFILES_GATE_PSI_MEM_MAX", PSI_MEM_MAX)
    per_core = env_float("DOTFILES_GATE_LOAD_PER_CORE_MAX", None)
    if sig["psi_cpu"] is not None and cpu_max is not None and sig["psi_cpu"] >= cpu_max:
        return f"cpu pressure {sig['psi_cpu']:.1f}% >= {cpu_max:g}%"
    if sig["psi_mem"] is not None and mem_max is not None and sig["psi_mem"] >= mem_max:
        return f"memory pressure {sig['psi_mem']:.1f}% >= {mem_max:g}%"
    level_max = env_float("DOTFILES_GATE_MEMLEVEL_MAX", MEM_LEVEL_MAX)
    if (
        sig["mem_level"] is not None
        and level_max is not None
        and sig["mem_level"] >= level_max
    ):
        return f"macOS memory pressure level {int(sig['mem_level'])} >= {level_max:g} (4 = critical)"
    if per_core is not None and (sig["load"] or 0.0) / ncpu() >= per_core:
        return f"load per core {(sig['load'] or 0.0) / ncpu():.1f} >= {per_core:g}"
    return None


def active_grant(base: Path) -> dict | None:
    """The newest unexpired lead grant. Malformed lines are ignored (the safe direction: no bypass)."""
    try:
        lines = (base / GRANT_FILE).read_text().splitlines()
    except OSError:
        return None
    now = time.time()
    best = None
    for line in lines:
        try:
            rec = json.loads(line)
            exp = rec["expires_epoch"]
            if not (
                isinstance(exp, (int, float))
                and not isinstance(exp, bool)
                and isinstance(rec["expires_at"], str)
                and isinstance(rec["reason"], str)
                and math.isfinite(exp)
                and now < exp <= now + GRANT_TTL + 60  # never longer than the 4h grant
            ):
                continue
        except (ValueError, KeyError, TypeError, OverflowError):
            continue
        if best is None or exp > best["expires_epoch"]:
            best = rec
    return best


def stamp(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(epoch))


def append_line(path: Path, text: str) -> None:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            os.write(fd, (text + "\n").encode())
        finally:
            os.close(fd)
    except OSError as exc:
        die(EX_FAIL_CLOSED, f"cannot write {path}: {exc}")


def grant(base: Path, reason: str) -> int:
    reason = clean(reason, 300)
    if len(reason.strip()) < MIN_REASON:
        die(EX_GRANT, f"--grant needs a reason of at least {MIN_REASON} characters")
    now = time.time()
    rec = {
        "granted_at": stamp(now),
        "expires_at": stamp(now + GRANT_TTL),
        "expires_epoch": now + GRANT_TTL,
        "granted_by": os.environ.get("USER", "unknown"),
        "reason": reason,
    }
    append_line(base / GRANT_FILE, json.dumps(rec))
    out(
        f"gate:slot: bypass granted until {rec['expires_at']} (4h, logged in {base / GRANT_FILE}); report it to the owner"
    )
    return 0


def revoke(base: Path) -> int:
    try:
        (base / GRANT_FILE).write_text("")
    except OSError as exc:
        die(EX_FAIL_CLOSED, f"cannot clear {base / GRANT_FILE}: {exc}")
    out("gate:slot: all bypass grants revoked")
    return 0


def lock_dir(create: bool = True) -> Path:
    explicit = os.environ.get("DOTFILES_GATE_SLOTS_DIR", "")
    path = Path(explicit or DEFAULT_DIR).expanduser()
    if explicit and create:
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            die(EX_FAIL_CLOSED, f"cannot create lock dir {path}: {exc}")
    if not path.is_dir() or not os.access(path, os.R_OK | os.W_OK | os.X_OK):
        die(
            EX_FAIL_CLOSED,
            f"lock dir {path} is missing or inaccessible (the default is only created by the cutover; "
            "set DOTFILES_GATE_SLOTS_DIR to use another one)",
        )
    return path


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
    return fd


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


def lanes() -> tuple[str, ...]:
    """Admission lanes; `DOTFILES_GATE_LANE_COUNT` (1-3) narrows them (test hook, and a way to run one gate at a time)."""
    count = env_float("DOTFILES_GATE_LANE_COUNT", float(len(LANES)))
    return LANES[: max(1, min(len(LANES), int(count or 1)))]


def holders_summary(base: Path) -> str:
    """One line per lane: what holds it and for how long (the advisory label; the kernel decides busy)."""
    parts = []
    for lane in lanes():
        busy, label = lane_state(lane_path(base, lane))
        if not busy:
            parts.append(f"{lane} free")
            continue
        age = ""
        match = re.search(r"started=(\S+)", label)
        if match:
            try:
                begun = time.mktime(
                    time.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S%z")
                )
            except (ValueError, OverflowError):
                begun = 0.0
            if begun and begun <= time.time() + 86400:
                age = f" for {max(0, time.time() - begun) / 60:.0f}m"
        who = re.search(r"who=(\S+)", label)
        parts.append(f"{lane} held by {who.group(1) if who else 'unknown owner'}{age}")
    return "; ".join(parts)


def acquire(base: Path, deadline: float | None, poll: float) -> tuple[str, int]:
    waited_at = time.monotonic()
    announced: float | None = None
    every = env_float("DOTFILES_GATE_STATUS_EVERY", 60.0) or 60.0
    while True:
        sig = signals()
        reason = blocked_reason(sig)
        if reason is None:
            for lane in lanes():
                fd = try_lock(lane_path(base, lane))
                if fd is None:
                    continue
                sig = signals()
                reason = blocked_reason(sig)
                if reason is None:
                    return lane, fd
                os.close(
                    fd
                )  # signals tripped meanwhile: never hold a lane while waiting
                break
        now = time.monotonic()
        waited = now - waited_at
        if deadline is not None and now >= deadline:
            die(
                EX_TIMEOUT,
                f"no slot after {waited:.0f}s; the command was not run. {describe(sig)}. "
                f"{reason or 'all lanes busy'}. {holders_summary(base)}. "
                "Remediation: wait for a holder (`mise run gate:slot --status`), run heavy background "
                "work through `mise run bg:heavy -- <cmd>`, or ask the lead for a logged `--grant`.",
            )
        if announced is None or now - announced >= every:
            sys.stderr.write(
                f"gate:slot: waiting {waited:.0f}s"
                + (
                    ""
                    if deadline is None
                    else f" of {waited + deadline - now:.0f}s max"
                )
                + f": {reason or 'all lanes busy'}; {describe(sig)}; {holders_summary(base)}\n"
            )
            announced = now
        pause = poll * random.uniform(0.5, 1.5)
        if deadline is not None:
            pause = min(pause, max(0.0, deadline - now))
        time.sleep(pause)


def nested_fd(base: Path) -> tuple[str, int] | None:
    """Return the (lane, fd) of a valid inherited slot, or None; a bare environment marker never admits."""
    marker = os.environ.get(HELD_ENV, "")
    if not marker:
        return None
    lane, _, raw_fd = marker.partition(":")
    names = list(LANES)
    if lane not in names or not raw_fd.isdigit():
        return None
    fd = int(raw_fd)
    try:
        held = os.fstat(fd)
        expected = os.stat(lane_path(base, lane))
        if (held.st_dev, held.st_ino) != (expected.st_dev, expected.st_ino):
            return None
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None
    return lane, fd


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


def status(base: Path) -> int:
    sig = signals()
    reason = blocked_reason(sig)
    gnt = active_grant(base)
    out(
        f"slots dir: {base} ({describe(sig)}; admission: {reason or 'open'}"
        + (
            f"; BYPASS GRANT until {clean(gnt['expires_at'], 40)}: {clean(gnt['reason'], 120)}"
            if gnt
            else ""
        )
        + ")"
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
    parser.add_argument("--grant", default="", metavar="REASON")
    parser.add_argument("--revoke", action="store_true")
    parser.add_argument("--timeout", type=float, default=None)
    parser.add_argument("--label", default="")
    parser.add_argument("--cmd-string", default="")
    parser.add_argument("cmd", nargs="*")
    args = parser.parse_args(argv)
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


def exec_gate(cmd: list[str], lane: str | None, fd: int | None) -> None:
    env = {k: v for k, v in os.environ.items() if k not in CONSUMED_ENV}
    if lane is not None and fd is not None:
        env[HELD_ENV] = f"{lane}:{fd}"
        os.set_inheritable(fd, True)
    else:
        env.pop(HELD_ENV, None)  # a bypassed gate holds no lane: never advertise one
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


def main(argv: list[str] | None = None) -> int:
    args = parse(sys.argv[1:] if argv is None else argv)
    base = lock_dir(create=not args.status)
    if args.status:
        return status(base)
    if args.grant or args.revoke:
        if args.cmd or (args.grant and args.revoke):
            die(EX_USAGE, "--grant and --revoke take no command and exclude each other")
        return grant(base, args.grant) if args.grant else revoke(base)
    if not args.cmd:
        die(
            EX_USAGE,
            "no command given; use: mise run gate:slot [--status] [--timeout N] [--label X] -- <cmd> [args...]",
        )
    if shutil.which(args.cmd[0]) is None:
        die(127, f"command not found: {args.cmd[0]}")
    held = nested_fd(base)
    if held is not None:
        exec_gate(args.cmd, *held)
    if os.environ.get(HELD_ENV):
        sys.stderr.write(
            "gate:slot: ignoring a stale DOTFILES_GATE_HELD marker (no matching open lock); acquiring\n"
        )
    gnt = active_grant(base)
    if gnt is not None:
        append_line(
            base / BYPASS_LOG,
            f"{stamp(time.time())} pid={os.getpid()} who={clean(os.environ.get('PLAN_ID') or args.label or 'unknown', 80)} "
            f"cmd={clean(os.path.basename(args.cmd[0]))} grant_expires={clean(gnt['expires_at'], 40)} reason={clean(gnt['reason'], 120)}",
        )
        sys.stderr.write(
            f"gate:slot: running WITHOUT a lane under a lead bypass grant until {clean(gnt['expires_at'], 40)} ({clean(gnt['reason'], 120)})\n"
        )
        exec_gate(args.cmd, None, None)
    max_wait = (
        args.timeout
        if args.timeout is not None
        else env_float("DOTFILES_GATE_MAX_WAIT", DEFAULT_MAX_WAIT)
    )
    deadline = (
        None
        if not max_wait and args.timeout is None
        else time.monotonic() + (max_wait or 0.0)
    )
    try:
        poll = float(os.environ.get("DOTFILES_GATE_POLL", "10") or "10")
    except ValueError:
        poll = -1.0
    if not (math.isfinite(poll) and poll > 0):
        die(EX_USAGE, "DOTFILES_GATE_POLL must be a finite number > 0")
    try:
        lane, fd = acquire(base, deadline, poll)
    except KeyboardInterrupt:
        return 130
    label = (
        args.label
        or os.environ.get("PLAN_ID")
        or f"{os.environ.get('USER', 'agent')}@{Path.cwd().name}"
    )
    write_label(fd, label, args.cmd)
    try:
        high = fcntl.fcntl(
            fd, fcntl.F_DUPFD, HIGH_FD
        )  # out of reach of scripts that redirect fd 3-9
        os.close(fd)
        fd = high
    except OSError:
        pass
    exec_gate(args.cmd, lane, fd)
    return 0  # unreachable: exec replaced the process


if __name__ == "__main__":
    sys.exit(main())
