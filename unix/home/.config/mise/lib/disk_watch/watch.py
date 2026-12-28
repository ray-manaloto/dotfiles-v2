"""Record what fills the Mac data volume and tell the owner, as monit asks (docs/disk-watch.md).

Everything here must keep working on a nearly full disk: no package sync, no bytecode, writes that fail are
reported rather than raised, and the alert's notification is tried before any file is written.

- alert(): monit runs `mise run monit:alert` from each rule in monitrc with the alert in MONIT_SERVICE,
  MONIT_EVENT and MONIT_DESCRIPTION (monit splits an exec string on spaces, so the text never goes on a
  command line). It posts a macOS notification (the text passed to osascript as argv, never as script) and
  replaces `monit-alert.json` atomically for agents to read. Nothing goes to any agent's terminal.
- sample(): `disk:log`, once a minute from monit: free space and the processes that wrote most since the
  previous line, from each process's own byte counter (proc_pid_rusage, readable for the user's own processes
  without root). A drop of DROP_BYTES or more starts a snapshot, so a write-then-delete that is back within
  minutes is still named. This is the record that was missing on 2026-12-02.
- snapshot(): `disk:snapshot`, on a low volume or a big drop: the biggest folders two levels down under each
  root (du, each root bounded by its time limit), ps, and big or deleted-but-open files (lsof), in a new folder.
"""

from __future__ import annotations

import contextlib
import ctypes
import fcntl
import json
import math
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psutil

from dotfiles_py.generated.disk_watch_schema import (
    DiskSample,
    DiskSnapshot,
    DiskWriter,
    MonitAlert,
    ProbeSlow,
)
from dotfiles_py.time_ns import now_ns_pair

MAC_DATA = "/System/Volumes/Data"
GIB = 1 << 30
MIB = 1 << 20
DROP_BYTES = 20 * GIB
WRITERS = 8
LOG_BYTES = 20 << 20
SECONDS = 60
FOLDER_LINES = 40
PS_LINES = 80
LSOF_LINES = 200
BIG = GIB
OSASCRIPT = "/usr/bin/osascript"
NOTIFY = [
    "-e",
    "on run argv",
    "-e",
    'display notification (item 2 of argv) with title ("monit: " & item 1 of argv)',
    "-e",
    "end run",
]
LIBPROC = "/usr/lib/libproc.dylib"
LIBSYSTEM = "/usr/lib/libSystem.B.dylib"
RUSAGE_INFO_V2 = 2
PATH_BYTES = 4096
RUSAGE_FIELDS = (
    "user_time system_time pkg_idle_wkups interrupt_wkups pageins wired_size resident_size phys_footprint "
    "proc_start_abstime proc_exit_abstime child_user_time child_system_time child_pkg_idle_wkups "
    "child_interrupt_wkups child_pageins child_elapsed_abstime diskio_bytesread diskio_byteswritten"
)


class RusageInfoV2(ctypes.Structure):
    """struct rusage_info_v2 from <sys/resource.h>: a uuid, then 18 uint64 fields."""

    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [
        (name, ctypes.c_uint64) for name in RUSAGE_FIELDS.split()
    ]


def data_path() -> str:
    return MAC_DATA if os.path.isdir(MAC_DATA) else "/"


def state_dir() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return base / "dotfiles-v2/disk-watch"


def disk_usage(path: str) -> tuple[int, int]:
    """(free bytes a normal user can write, used percent the way df reports it)."""
    st = os.statvfs(path)
    used = (st.f_blocks - st.f_bfree) * st.f_frsize
    free = st.f_bavail * st.f_frsize
    percent = math.ceil(100 * used / (used + free)) if used + free else 100
    return free, min(percent, 100)


# ------------------------------------------------------------------ monit:alert


def notify(service: str, description: str, osascript: str = OSASCRIPT) -> str | None:
    """None once the notification is posted, else why it wasn't."""
    try:
        done = subprocess.run(
            [osascript, *NOTIFY, service, description],
            capture_output=True,
            text=True,
            timeout=SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as failed:
        return f"{osascript}: {type(failed).__name__}"
    if done.returncode:
        return f"{osascript} exited {done.returncode}: {done.stderr.strip()[:200]}"
    return None


def write_atomic(path: Path, text: str) -> str | None:
    """None once *path* holds *text*; else why not. A failed write leaves the old file and no temporary."""
    temporary: Path | None = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", dir=path.parent, prefix=f".{path.name}-", delete=False
        ) as out:
            temporary = Path(out.name)
            out.write(text)
        temporary.replace(path)
    except OSError as failed:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        return f"{path}: {failed.strerror or type(failed).__name__}"
    return None


def swap_status(description: str) -> str:
    """Show current values when available. A failed measurement must never swallow the alert."""
    try:
        swap = f"{psutil.swap_memory().used / GIB:.1f} GB of swap in use"
    except (OSError, psutil.Error, NotImplementedError):
        swap = description
    try:
        free, _ = disk_usage(data_path())
    except OSError:
        return f"{swap}. Free disk space unknown."
    return f"{swap}. {free // GIB} GB free on disk."


def alert(
    env: dict[str, str], folder: Path, osascript: str = OSASCRIPT
) -> tuple[MonitAlert, list[str]]:
    """Post the notification first (it needs no disk), then record the alert. Returns the record and failures."""
    service = env.get("MONIT_SERVICE") or "monit"
    description = env.get("MONIT_DESCRIPTION") or "an alert with no description"
    event = env.get("MONIT_EVENT") or ""
    if event == "Swap usage matched limit":
        unsent = notify("Mac swap usage", swap_status(description), osascript)
    else:
        unsent = notify(service, description, osascript)
    ts, ns = now_ns_pair()
    record = MonitAlert(
        timestamp=ts,
        timestamp_unix_ns=ns,
        service=service,
        event=event,
        description=description,
        notified=unsent is None,
    )
    unwritten = write_atomic(
        folder / "monit-alert.json", record.model_dump_json() + "\n"
    )
    failed = [f"notification: {unsent}"] * bool(unsent) + [
        f"monit-alert.json: {unwritten}"
    ] * bool(unwritten)
    return record, failed


# Below monit's own `repeat every 240 cycles` (4 h): the stamp is taken after mise start-up, which is slow under
# load, so a 4 h window would swallow monit's next repeat and make the warnings 8 h apart.
QUIET_NS = 3 * 3600 * 1_000_000_000 + 1800 * 1_000_000_000


def probe_slow(
    env: dict[str, str],
    folder: Path,
    osascript: str = OSASCRIPT,
    *,
    load: float | None = None,
    cores: int | None = None,
) -> tuple[ProbeSlow, list[str]]:
    """A monit disk:log timeout or kill gives no reading of the current disk status.
    Records probe-slow.json every time, but posts the (differently titled) notification at most once per QUIET_NS,
    so a sustained overload gives one warning, not one per minute. Returns the record and failures."""
    service = env.get("MONIT_SERVICE") or "monit"
    description = env.get("MONIT_DESCRIPTION") or "a probe was killed or timed out"
    if load is None:
        try:
            load = os.getloadavg()[0]
        except OSError:
            load = 0.0
    cores = cores or os.cpu_count() or 1
    ts, ns = now_ns_pair()
    target = folder / "probe-slow.json"
    previous: ProbeSlow | None = None
    with contextlib.suppress(OSError, ValueError):
        previous = ProbeSlow.model_validate_json(target.read_text())
    last = previous.last_notified_unix_ns if previous else None
    occurrences = (previous.occurrences if previous else 0) + 1
    quiet = last is not None and 0 <= ns - last < QUIET_NS
    unsent: str | None = None
    if not quiet:
        sample = last_sample(folder)
        space = (
            f"{sample.free_bytes // GIB} GB free at the last sample."
            if sample is not None
            else "No previous sample, disk status is unknown."
        )
        unsent = notify(
            "Mac overloaded",
            f"Load average {load:.0f} on {cores} cores. Disk check cut off. {space}",
            osascript,
        )
    notified = not quiet and unsent is None
    record = ProbeSlow(
        timestamp=ts,
        timestamp_unix_ns=ns,
        service=service,
        description=description,
        load_average_1m=load,
        cores=cores,
        occurrences=1 if notified else occurrences,
        notified=notified,
        last_notified_unix_ns=ns if notified else last,
    )
    unwritten = write_atomic(target, record.model_dump_json() + "\n")
    failed = [f"notification: {unsent}"] * bool(unsent) + [
        f"probe-slow.json: {unwritten}"
    ] * bool(unwritten)
    return record, failed


# ------------------------------------------------------------------ disk:log


def written(
    lib_path: str = LIBPROC,
) -> tuple[dict[str, tuple[int, int, str]], int]:
    """Each readable process's (pid, bytes written since it started, executable), keyed pid:start time so a
    reused pid counts as a new process; and how many processes macOS refused (another user's, root's)."""
    lib = ctypes.CDLL(lib_path)
    room = lib.proc_listallpids(None, 0) * 2
    if room <= 0:
        raise OSError(ctypes.get_errno(), "proc_listallpids could not count processes")
    pids = (ctypes.c_int * room)()
    count = lib.proc_listallpids(pids, ctypes.sizeof(pids))
    if count <= 0:
        raise OSError(ctypes.get_errno(), "proc_listallpids returned no processes")
    found: dict[str, tuple[int, int, str]] = {}
    refused = 0
    for pid in pids[:count]:
        usage = RusageInfoV2()
        if lib.proc_pid_rusage(pid, RUSAGE_INFO_V2, ctypes.byref(usage)) != 0:
            refused += 1
            continue
        path = ctypes.create_string_buffer(PATH_BYTES)
        lib.proc_pidpath(pid, path, PATH_BYTES)
        key = f"{pid}:{usage.proc_start_abstime}"
        found[key] = (
            pid,
            usage.diskio_byteswritten,
            path.value.decode(errors="replace"),
        )
    return found, refused


def mach_now(lib_path: str = LIBSYSTEM) -> int:
    """mach_absolute_time(): the clock proc_start_abstime (the second half of each process key) is in."""
    clock = ctypes.CDLL(lib_path).mach_absolute_time
    clock.restype = ctypes.c_uint64
    return int(clock())


def _started(key: str) -> int | None:
    try:
        return int(key.partition(":")[2])
    except ValueError:
        return None


def writers(
    before: dict[str, int],
    now: dict[str, tuple[int, int, str]],
    since: int | None = None,
) -> list[DiskWriter]:
    """The WRITERS processes that wrote the most since *before*, at least 1 MiB each; most first.

    A process missing from *before* counts with its whole counter only when its start time (key `pid:start`, mach
    absolute time) is at or after *since*, the previous scan's clock: one that was running but unreadable then would
    otherwise be credited with its lifetime writes."""
    grown = []
    for key, (pid, total, path) in now.items():
        if key in before:
            grown.append((total - before[key], pid, path))
            continue
        start = _started(key)
        if since is not None and start is not None and start >= since:
            grown.append((total, pid, path))
    top = sorted(
        (item for item in grown if item[0] >= MIB), key=lambda item: (-item[0], item[1])
    )[:WRITERS]
    return [
        DiskWriter(pid=pid, path=path, written_mib=size // MIB)
        for size, pid, path in top
    ]


def spawn_snapshot() -> str | None:
    """Start disk:snapshot in its own session and don't wait: it takes minutes, and monit times a program out.
    Its stderr goes to snapshot.err in the state folder, so a snapshot that failed to start leaves its reason.
    Never raises: every failure comes back as a problem, so the sample and its baseline are still saved."""
    quiet = subprocess.DEVNULL
    problems: list[str] = []
    try:
        errors = (state_dir() / "snapshot.err").open("a")
    except OSError as failed:
        # Without its log the child inherits this process's stderr (monit's capture), and disk:log reports why.
        errors = None
        problems.append(
            f"snapshot.err cannot be opened ({failed.strerror or failed}); snapshot errors go to disk:log's stderr"
        )
    try:
        with contextlib.ExitStack() as stack:
            if errors is not None:
                stack.enter_context(errors)
            _start_snapshot(quiet, errors)
    except OSError as failed:
        problems.append(f"disk:snapshot could not start ({failed.strerror or failed})")
    return "; ".join(problems) or None


def _start_snapshot(quiet: int, errors) -> None:
    subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); from disk_watch.cli import main; "
            "raise SystemExit(main(['snapshot']))",
            str(Path(__file__).resolve().parents[1]),
        ],
        stdin=quiet,
        stdout=quiet,
        stderr=errors,
        start_new_session=True,
    )


def last_record(log: Path) -> DiskSample | None:
    """The newest complete, valid sample (a torn last line, as after ENOSPC, is skipped)."""
    try:
        lines = log.read_bytes().splitlines()
    except OSError:
        return None
    for line in reversed(lines[-50:]):
        try:
            return DiskSample.model_validate_json(line)
        except ValueError:
            continue
    return None


def last_sample(folder: Path) -> DiskSample | None:
    """After rotation the first append may have failed, leaving the last good sample in the older log."""
    return last_record(folder / "samples.jsonl") or last_record(
        folder / "samples.jsonl.1"
    )


def repair_tail(log: Path) -> None:
    """Cut a partial last line (an append that hit ENOSPC) so the next record starts on a line of its own."""
    with contextlib.suppress(OSError):
        data = log.read_bytes()
        if data and not data.endswith(b"\n"):
            os.truncate(log, data.rfind(b"\n") + 1)


def sample(
    folder: Path,
    path: str | None = None,
    *,
    usage: Callable[[str], tuple[int, int]] | None = None,
    counters: Callable[[], tuple[dict[str, tuple[int, int, str]], int]] | None = None,
    snap: Callable[[], str | None] | None = None,
    clock: Callable[[], int] | None = None,
) -> tuple[DiskSample, str | None]:
    """Append one DiskSample to folder/samples.jsonl and keep each process's counter in folder/written.json.
    The log moves to samples.jsonl.1 past LOG_BYTES (about two weeks of lines). One run at a time (a lock across
    read, repair, rotation, append and baseline), so a manual run cannot interleave with monit's."""
    # Defaults resolve at call time, so tests (and Linux CI) can replace the module's functions.
    usage = usage or disk_usage
    counters = counters or written
    snap = snap or spawn_snapshot
    clock = clock or mach_now
    path = path or data_path()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / ".sample.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _sample(folder, path, usage, counters, snap, clock)


def _sample(
    folder: Path,
    path: str,
    usage: Callable[[str], tuple[int, int]],
    counters: Callable[[], tuple[dict[str, tuple[int, int, str]], int]],
    snap: Callable[[], str | None],
    clock: Callable[[], int],
) -> tuple[DiskSample, str | None]:
    log, kept = folder / "samples.jsonl", folder / "written.json"
    previous = last_sample(folder)
    since: int | None = None
    # The baseline names the sample it was taken with; any other baseline (missing, from an older sample because
    # its write failed, unreadable) would credit several intervals' writes to this one, so it is not used.
    boot = psutil.boot_time()
    before: dict[str, int] | None = None
    with contextlib.suppress(OSError, ValueError, AttributeError, KeyError, TypeError):
        saved = json.loads(kept.read_text())
        if (
            previous is not None
            and saved.get("boot") == boot
            and saved["at_ns"] == previous.timestamp_unix_ns
        ):
            before = {str(key): int(value) for key, value in saved["counters"].items()}
            since = int(saved["at_abs"])
    at_abs = clock()
    scan_problem = None
    try:
        now, refused = counters()
    except OSError as failed:
        # A failed process scan is reported, never saved as an empty baseline that looks like a quiet minute.
        now, refused, before = {}, 0, None
        scan_problem = f"process scan failed: {failed}"
    free, percent = usage(path)
    drop = None if previous is None else previous.free_bytes - free
    ts, ns = now_ns_pair()
    record = DiskSample(
        timestamp=ts,
        timestamp_unix_ns=ns,
        path=path,
        free_bytes=free,
        used_percent=percent,
        drop_bytes=drop,
        writers=writers(before, now, since) if before is not None else [],
        writers_measured=before is not None,
        unreadable_pids=refused,
        snapshot=drop is not None and drop >= DROP_BYTES,
    )
    snap_problem = snap() if record.snapshot else None
    if log.exists() and log.stat().st_size > LOG_BYTES:
        log.replace(folder / "samples.jsonl.1")
    repair_tail(log)
    with log.open("a") as out:
        out.write(record.model_dump_json() + "\n")
    if scan_problem is not None:
        return record, "; ".join(p for p in (scan_problem, snap_problem) if p)
    # A good scan always saves its baseline, even when the snapshot could not log; both problems are reported.
    baseline_problem = write_atomic(
        kept,
        json.dumps(
            {
                "at_ns": ns,
                "at_abs": at_abs,
                "boot": boot,
                "counters": {key: total for key, (_, total, _) in now.items()},
            }
        ),
    )
    problem = "; ".join(p for p in (snap_problem, baseline_problem) if p) or None
    return record, problem


# ------------------------------------------------------------------ disk:snapshot


def roots(home: Path | None = None) -> list[Path]:
    """Where space went on this Mac before: temporary folders first, then caches, tool installs, VMs, ~/dev."""
    home = home or Path.home()
    mine = [
        ".cache",
        "Library/Caches",
        ".local/share",
        ".local/state",
        # Only Docker's: the rest is other apps' private data, and reading it makes macOS warn about monit (#1485).
        "Library/Containers/com.docker.docker",
        ".tart",
        ".codex",
        ".agentsview",
        "dev",
    ]
    temporary = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
    return [temporary, Path("/private/tmp")] + [home / name for name in mine]


def bounded(argv: Sequence[str], seconds: float) -> tuple[str, bool, str | None]:
    """argv's stdout (or what it printed before its time limit), whether the limit stopped it, and a short
    problem when it could not start or exited non-zero (first stderr line), so a partial result is never shown
    as a complete one."""
    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
        )
    except OSError as failed:
        return "", False, f"{argv[0]}: {failed.strerror or type(failed).__name__}"
    with proc:
        try:
            out, err = proc.communicate(timeout=seconds)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
            return out, True, f"{argv[0]} stopped at its {seconds:g} s limit"
    if proc.returncode:
        first = next((ln.strip() for ln in err.splitlines() if ln.strip()), "")
        return out, False, f"{argv[0]} exited {proc.returncode}: {first[:200]}"
    return out, False, None


def quiet_lsof(problem: str | None) -> str | None:
    """lsof exits 1 with nothing on stderr when a selection matched no file; that is an empty result, not a failure."""
    return None if problem == "lsof exited 1: " else problem


def section(title: str, problem: str | None) -> str:
    return f"== {title}" + (f" (partial: {problem})" if problem else "") + "\n"


def inert(name: str) -> str:
    """A name as one report line: one with a newline or other control character is JSON-quoted."""
    return name if name.isprintable() else json.dumps(name, ensure_ascii=False)


def ranked_du(out: str) -> list[str]:
    """`du -k` lines (`<KiB>\\t<path>`) as report lines, largest first, in GiB with one decimal."""
    sizes: list[tuple[int, str]] = []
    for line in out.splitlines():
        size, _, name = line.partition("\t")
        if size.isdigit() and name:
            sizes.append((int(size) * 1024, name))
    sizes.sort(key=lambda item: (-item[0], item[1]))
    return [
        f"{size / GIB:8.1f} GiB  {inert(name)}" for size, name in sizes[:FOLDER_LINES]
    ]


def biggest(root: Path, seconds: float) -> tuple[str, bool]:
    """root's biggest folders two levels down, by allocated size (du -k counts allocated blocks, so sparse
    Docker.raw and Tart disks show their real use)."""
    if not root.is_dir():
        return f"== {root}: not a folder\n", False
    # Apple's own caches include media data: reading it opens a macOS permission dialog for monit (#1485).
    skip = ["-I", "com.apple.*"] if root.parts[-2:] == ("Library", "Caches") else []
    out, stopped, problem = bounded(
        ["du", "-x", "-k", *skip, "-d", "2", str(root)], seconds
    )
    return section(str(root), problem) + "".join(
        f"{line}\n" for line in ranked_du(out)
    ), stopped


def big_open(lsof: str) -> list[str]:
    """Regular files of BIG or more in `lsof -F pcnst` output, one line each, pid and command first."""
    found: set[tuple[int, str]] = set()
    pid, command, kind, size = "", "", "", 0
    for field in lsof.splitlines():
        tag, value = field[:1], field[1:]
        if tag == "p":
            pid = value
        elif tag == "c":
            command = value
        elif tag == "f":
            kind, size = "", 0
        elif tag == "t":
            kind = value
        elif tag == "s" and value.isdigit():
            size = int(value)
        elif tag == "n" and kind == "REG" and size >= BIG:
            found.add((size, f"{size / GIB:8.1f} GiB  pid {pid} {command}  {value}"))
    return [line for _, line in sorted(found, reverse=True)]


@contextlib.contextmanager
def locked(folder: Path) -> Generator[bool]:
    """True while this run holds the snapshot lock; False when another run has it."""
    with (folder / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def fresh(parent: Path, stamp: str) -> Path:
    """A new folder named by the time; a second run in the same nanosecond gets -2, -3, ..."""
    for n in range(1, 1000):
        folder = parent / (stamp if n == 1 else f"{stamp}-{n}")
        try:
            folder.mkdir(mode=0o700)
        except FileExistsError:
            continue
        return folder
    msg = f"{parent}: 999 snapshots with one name"
    raise FileExistsError(msg)


def snapshot(
    parent: Path,
    where: Sequence[Path],
    seconds: float = SECONDS,
    data: str | None = None,
) -> DiskSnapshot:
    """Write one new snapshot folder; never deletes and never reuses a folder."""
    data = data or data_path()
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with locked(parent) as mine:
        if not mine:
            return DiskSnapshot(folder=None, timed_out=[])
        folder = fresh(parent, now_ns_pair()[0])
        problems = []

        def save(name: str, content: str) -> None:
            try:
                (folder / name).write_text(content)
            except OSError as exc:
                problems.append(f"{name}: {exc}")

        free, percent = disk_usage(data)
        save("free.txt", f"{data}: {free / GIB:.1f} GiB free, {percent}% used\n")
        with ThreadPoolExecutor(max_workers=4) as pool:
            sizes = pool.submit(lambda: [biggest(root, seconds) for root in where])
            ps = pool.submit(
                # comm (the executable), never command: arguments can carry tokens and would persist here.
                bounded,
                ["ps", "-Ao", "pid,ppid,etime,%cpu,rss,comm", "-r"],
                seconds,
            )
            files = pool.submit(bounded, ["lsof", "-nP", "-F", "pcnst", data], seconds)
            unlinked = pool.submit(bounded, ["lsof", "-nP", "+L1"], seconds)
            measured = sizes.result()
            save("folders.txt", "".join(text for text, _ in measured))
            ps_out, _, ps_problem = ps.result()
            save(
                "ps.txt",
                section("processes, highest CPU first", ps_problem)
                + "".join(f"{ln}\n" for ln in ps_out.splitlines()[:PS_LINES]),
            )
            files_out, _, files_problem = files.result()
            # lsof exits 1 when one of its selections matched nothing; that is not a failure here.
            gone_out, _, gone_problem = unlinked.result()
            big = big_open(files_out)[:LSOF_LINES]
            gone = gone_out.splitlines()[:LSOF_LINES]
            save(
                "lsof.txt",
                section(
                    f"open regular files of {BIG // GIB} GiB or more",
                    quiet_lsof(files_problem),
                )
                + "".join(f"{ln}\n" for ln in big)
                + section(
                    "deleted while still open (lsof +L1)", quiet_lsof(gone_problem)
                )
                + "".join(f"{ln}\n" for ln in gone),
            )
        if problems:
            raise OSError("; ".join(problems))
        late = [
            str(root)
            for root, (_, stopped) in zip(where, measured, strict=True)
            if stopped
        ]
        return DiskSnapshot(folder=str(folder), timed_out=late)
