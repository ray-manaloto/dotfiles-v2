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

from dotfiles_py.generated.disk_watch_schema import (
    DiskSample,
    DiskSnapshot,
    DiskWriter,
    MonitAlert,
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
    percent = math.ceil(100 * used / (used + free)) if used + free else 0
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


def alert(
    env: dict[str, str], folder: Path, osascript: str = OSASCRIPT
) -> tuple[MonitAlert, list[str]]:
    """Post the notification first (it needs no disk), then record the alert. Returns the record and failures."""
    service = env.get("MONIT_SERVICE") or "monit"
    description = env.get("MONIT_DESCRIPTION") or "an alert with no description"
    unsent = notify(service, description, osascript)
    ts, ns = now_ns_pair()
    record = MonitAlert(
        timestamp=ts,
        timestamp_unix_ns=ns,
        service=service,
        event=env.get("MONIT_EVENT") or "",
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


# ------------------------------------------------------------------ disk:log


def written(
    lib_path: str = LIBPROC,
) -> tuple[dict[str, tuple[int, int, str]], int]:
    """Each readable process's (pid, bytes written since it started, executable), keyed pid:start time so a
    reused pid counts as a new process; and how many processes macOS refused (another user's, root's)."""
    lib = ctypes.CDLL(lib_path)
    room = lib.proc_listallpids(None, 0) * 2
    pids = (ctypes.c_int * room)()
    count = lib.proc_listallpids(pids, ctypes.sizeof(pids))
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


def writers(
    before: dict[str, int], now: dict[str, tuple[int, int, str]]
) -> list[DiskWriter]:
    """The WRITERS processes that wrote the most since *before*, at least 1 MiB each; most first."""
    grown = [
        (total - before.get(key, 0), pid, path)
        for key, (pid, total, path) in now.items()
    ]
    top = sorted(
        (item for item in grown if item[0] >= MIB), key=lambda item: (-item[0], item[1])
    )[:WRITERS]
    return [
        DiskWriter(pid=pid, path=path, written_mib=size // MIB)
        for size, pid, path in top
    ]


def spawn_snapshot() -> None:
    """Start disk:snapshot in its own session and don't wait: it takes minutes, and monit times a program out."""
    quiet = subprocess.DEVNULL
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
        stderr=quiet,
        start_new_session=True,
    )


def sample(
    folder: Path,
    path: str | None = None,
    *,
    usage: Callable[[str], tuple[int, int]] = disk_usage,
    counters: Callable[[], tuple[dict[str, tuple[int, int, str]], int]] = written,
    snap: Callable[[], None] = spawn_snapshot,
) -> DiskSample:
    """Append one DiskSample to folder/samples.jsonl and keep each process's counter in folder/written.json.
    The log moves to samples.jsonl.1 past LOG_BYTES (about two weeks of lines)."""
    path = path or data_path()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    log, kept = folder / "samples.jsonl", folder / "written.json"
    previous = None
    with contextlib.suppress(OSError, IndexError, ValueError):
        previous = DiskSample.model_validate_json(log.read_bytes().splitlines()[-1])
    before: dict[str, int] = {}
    with contextlib.suppress(OSError, ValueError, AttributeError):
        before = {
            str(key): int(value) for key, value in json.loads(kept.read_text()).items()
        }
    now, refused = counters()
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
        writers=writers(before, now),
        unreadable_pids=refused,
        snapshot=drop is not None and drop >= DROP_BYTES,
    )
    if record.snapshot:
        snap()
    if log.exists() and log.stat().st_size > LOG_BYTES:
        log.replace(folder / "samples.jsonl.1")
    with log.open("a") as out:
        out.write(record.model_dump_json() + "\n")
    write_atomic(kept, json.dumps({key: total for key, (_, total, _) in now.items()}))
    return record


# ------------------------------------------------------------------ disk:snapshot


def roots(home: Path | None = None) -> list[Path]:
    """Where space went on this Mac before: temporary folders first, then caches, tool installs, VMs, ~/dev."""
    home = home or Path.home()
    mine = [
        ".cache",
        "Library/Caches",
        ".local/share",
        ".local/state",
        "Library/Containers",
        ".tart",
        ".codex",
        ".agentsview",
        "dev",
    ]
    temporary = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
    return [temporary, Path("/private/tmp")] + [home / name for name in mine]


def bounded(argv: Sequence[str], seconds: float) -> tuple[str, bool]:
    """argv's stdout, or what it printed before its time limit, and whether the limit stopped it."""
    with subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        errors="replace",
    ) as proc:
        try:
            out, _ = proc.communicate(timeout=seconds)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
            return out, True
    return out, False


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
    try:
        out, stopped = bounded(["du", "-x", "-k", "-d", "2", str(root)], seconds)
    except OSError as failed:
        return f"== {root}: du failed ({type(failed).__name__})\n", False
    if stopped:
        return f"== {root} (stopped at its time limit: partial)\n" + "".join(
            f"{line}\n" for line in ranked_du(out)
        ), True
    return f"== {root}\n" + "".join(f"{line}\n" for line in ranked_du(out)), False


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
        free, percent = disk_usage(data)
        (folder / "free.txt").write_text(
            f"{data}: {free / GIB:.1f} GiB free, {percent}% used\n"
        )
        with ThreadPoolExecutor(max_workers=4) as pool:
            sizes = pool.submit(lambda: [biggest(root, seconds) for root in where])
            ps = pool.submit(
                bounded, ["ps", "-Ao", "pid,ppid,etime,%cpu,rss,command", "-r"], seconds
            )
            files = pool.submit(bounded, ["lsof", "-nP", "-F", "pcnst", data], seconds)
            unlinked = pool.submit(bounded, ["lsof", "-nP", "+L1"], seconds)
            measured = sizes.result()
            (folder / "folders.txt").write_text("".join(text for text, _ in measured))
            (folder / "ps.txt").write_text(
                "".join(f"{ln}\n" for ln in ps.result()[0].splitlines()[:PS_LINES])
            )
            big = big_open(files.result()[0])[:LSOF_LINES]
            gone = unlinked.result()[0].splitlines()[:LSOF_LINES]
            (folder / "lsof.txt").write_text(
                f"== open regular files of {BIG // GIB} GiB or more\n"
                + "".join(f"{ln}\n" for ln in big)
                + "== deleted while still open (lsof +L1)\n"
                + "".join(f"{ln}\n" for ln in gone)
            )
        late = [
            str(root)
            for root, (_, stopped) in zip(where, measured, strict=True)
            if stopped
        ]
        return DiskSnapshot(folder=str(folder), timed_out=late)
