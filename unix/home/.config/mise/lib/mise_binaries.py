"""One ELF/Mach-O walk for the mise postinstall hook and integrity check."""

from __future__ import annotations

import contextlib
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

SKIP = {"site-packages", "node_modules", ".venv", ".git", "__pycache__"}
VCPKG_SCRATCH = {"buildtrees", "packages", "downloads"}
MAGICS = {
    b"\x7fELF",
    b"\xfe\xed\xfa\xce",
    b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
}
DAY_NS = 86_400 * 10**9


def _walk(directory: Path, depth: int, since: int, harden: bool):
    with os.scandir(directory) as entries:
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name in SKIP or (
                        sys.platform == "darwin" and entry.name.endswith(".app")
                    ):
                        continue
                    if (
                        entry.name in VCPKG_SCRATCH
                        and (directory / ".vcpkg-root").is_file()
                    ):
                        continue
                    # Only installs/<tool>/<version> is a boundary. Keep loose files
                    # and all descendants of a selected version in scope.
                    if (
                        depth == 1
                        and entry.stat(follow_symlinks=False).st_ctime_ns < since
                    ):
                        continue
                    yield from _walk(Path(entry.path), depth + 1, since, harden)
                elif entry.is_file(follow_symlinks=False):
                    mode = entry.stat(follow_symlinks=False).st_mode
                    if not (mode & 0o111 and mode & 0o222):
                        continue
                    fd = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW)
                    try:
                        if os.read(fd, 4) in MAGICS:
                            if harden:
                                os.fchmod(
                                    fd, stat.S_IMODE(os.fstat(fd).st_mode) & ~0o222
                                )
                            yield entry.path
                    finally:
                        os.close(fd)
            except FileNotFoundError:
                # Concurrent prune. All other errors abort the scan and keep the old stamp.
                continue


def record_path(root: Path, kind: str) -> Path:
    """Where the start time of the last complete *kind* pass over *root* is kept."""
    identity = root.stat()
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state / "dotfiles-v2" / f"{kind}-{identity.st_dev}-{identity.st_ino}"


def cutoff(record: Path, age: int = DAY_NS) -> int:
    """The recorded start time, or 0 (look at everything) without a record younger than *age*, one day."""
    try:
        previous = record.stat().st_mtime_ns
    except FileNotFoundError:
        return 0
    # A missed nightly run or a clock rollback cannot hide drift indefinitely.
    return previous if 0 <= time.time_ns() - previous < age else 0


@contextlib.contextmanager
def recorded(record: Path):
    """Record the time this block began, and only when it ends without an exception."""
    # Use filesystem time at the start. A directory created in the same clock
    # tick or during the walk stays in scope.
    record.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=record.parent) as scratch:
        pending = Path(scratch) / "start"
        pending.touch()
        yield
        pending.replace(record)


def writable_binaries(
    root: Path, *, harden: bool = False, full: bool = False
) -> list[str]:
    """Only a completed full hardening pass can advance the shared cutoff."""
    record = record_path(root, "hardened")
    since = 0 if full else cutoff(record)
    if not harden or since:
        return list(_walk(root, 0, since, harden))
    with recorded(record):  # only after the last chmod
        return list(_walk(root, 0, 0, harden))


if __name__ == "__main__":
    root = Path(sys.argv[1])
    flags = sys.argv[2:]
    preview = "--dry-run" in flags
    try:
        changed = writable_binaries(root, harden=not preview, full="--full" in flags)
    except OSError as exc:
        sys.exit(f"host:harden-bins: {exc}")
    if preview:
        for path in changed:
            sys.stdout.write(f"DRY-RUN harden-bins: chmod a-w {path}\n")
    if preview or changed or "--quiet" not in flags:
        verb = "would harden" if preview else "hardened"
        sys.stdout.write(
            f"host:harden-bins: {verb} {len(changed)} compiled binary(ies) under {root}\n"
        )
