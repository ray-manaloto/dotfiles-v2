"""Soft-delete, and later purge, scratch paths inside a guest container (`mise run container:trash`).

Runs inside the guest as `python3 -I -B - trash <path>` or `... purge --keep-days N`, with
`pc_trash.py` (minus its `__main__` block) and this file streamed in on stdin, so the fd-pinned
move, the identity checks and the recursive removal are the ones `pc:trash` uses.

Where it differs from pc:trash, on purpose:

* Roots. Only a path strictly inside /tmp, /var/tmp or /build is accepted (the scratch and
  build dirs). `/`, the home, /project, /workspace, any mount point (and anything that
  contains one) and the roots themselves are refused.
* Trash location. The item is renamed into `<root>/.Trash-<uid>/files/` (the freedesktop
  per-volume Trash, with a matching `info/*.trashinfo`), on the same filesystem as the item.
  A move never copies: a cross-filesystem path is refused, so 17 GB is never duplicated.
* Reclaim. Trashing frees nothing, because it is a rename. Space comes back only when
  `purge` really deletes an entry whose `DeletionDate` is at least `--keep-days` old (7 by
  default; `--keep-days 0` empties the Trash now). pc:trash has no purge step at all.
"""

import contextlib
import math
import os
import re
import shutil
import stat
import sys
import time
from datetime import datetime
from pathlib import Path

# Streamed bundle: pc_trash's names are already in this namespace. Imported from the repo
# (tests): bring the shared helpers in.
if "Pinned" not in globals():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from pc_trash import (  # type: ignore[no-redef]
        NS,
        Pinned,
        _lstat,
        _move_same_fs,
        _rm_tree_at,
        _trash_pinned,
        _walk,
        resolve,
    )

SCRATCH_ROOTS = (Path("/tmp"), Path("/var/tmp"), Path("/build"))
NEVER_TRASH = (Path("/project"), Path("/workspace"))
TRASH_PREFIX = ".Trash-"
DEFAULT_KEEP_DAYS = 7
DAY_S = 86_400


def mount_points(mountinfo: str | None = None) -> frozenset[Path]:
    """Mount points from /proc/self/mountinfo (field 5, octal-escaped)."""
    if mountinfo is None:
        mountinfo = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
    points = set()
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) > 4:
            raw = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
            points.add(Path(raw))
    return frozenset(points)


def _fs_of(path: Path, mounts: frozenset[Path]) -> Path:
    """The deepest mount point that contains *path* (the filesystem it lives on)."""
    best = Path("/")
    for mount in mounts:
        if path.is_relative_to(mount) and len(mount.parts) > len(best.parts):
            best = mount
    return best


def refuse(
    src: Path,
    roots: tuple[Path, ...],
    mounts: frozenset[Path],
    home: Path,
) -> Path:
    """Return the scratch root that holds *src*, or raise ValueError saying why it is refused."""
    if src == Path(src.anchor):
        raise ValueError(f"{src}: refusing to trash the filesystem root")
    for never in (home, *NEVER_TRASH, *(n.resolve() for n in NEVER_TRASH)):
        if src == never or src.is_relative_to(never) or never.is_relative_to(src):
            raise ValueError(
                f"{src}: protected path {never} (home, /project, /workspace)"
            )
    for root in roots:
        if src == root:
            raise ValueError(f"{src}: refusing to trash the scratch root itself")
    holder = next((r for r in roots if src.is_relative_to(r)), None)
    if holder is None:
        names = ", ".join(str(r) for r in roots)
        raise ValueError(f"{src}: outside the scratch roots ({names})")
    for mount in mounts:
        if mount != Path("/") and mount.is_relative_to(src):
            raise ValueError(f"{src}: is or contains the mount point {mount}")
    if _fs_of(src, mounts) != _fs_of(holder, mounts):
        raise ValueError(f"{src}: on another filesystem than {holder}")
    if any(part.startswith(TRASH_PREFIX) for part in src.relative_to(holder).parts):
        raise ValueError(f"{src}: inside a {TRASH_PREFIX}<uid> Trash")
    return holder


def secure_trash_dir(root: Path, uid: int) -> Path:
    """Create `<root>/.Trash-<uid>` (0700, ours, not a symlink) as the freedesktop spec asks."""
    path = root / f"{TRASH_PREFIX}{uid}"
    with contextlib.suppress(FileExistsError):
        path.mkdir(mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        raise ValueError(
            f"{path}: not a private directory owned by uid {uid}; refusing to use it"
        )
    return path


def trash(
    raw: str,
    now_ns: int,
    *,
    roots: tuple[Path, ...] = SCRATCH_ROOTS,
    mounts: frozenset[Path] | None = None,
    home: Path | None = None,
    uid: int | None = None,
) -> Path:
    """Move *raw* into its scratch root's `.Trash-<uid>/files/` and return the new path."""
    home = (home or Path.home()).resolve()
    uid = os.geteuid() if uid is None else uid
    if not raw.startswith("/"):
        raise ValueError(f"{raw}: give an absolute path inside the guest")
    src = resolve(raw, home)
    if not os.path.lexists(src):
        raise ValueError(f"{src}: no such file or directory")
    mounts = mount_points() if mounts is None else mounts
    roots = tuple(r.resolve() for r in roots)
    root = refuse(src, roots, mounts, home)
    trash_dir = secure_trash_dir(root, uid)
    target = Pinned(src, root)
    try:
        return _trash_pinned(target, src, home, now_ns, _move_same_fs, trash_dir)
    finally:
        target.close()


def _bytes_at(parent_fd: int, name: str) -> int:
    """Allocated bytes of the entry *name* (a tree is summed by directory fd)."""
    info = _lstat(name, parent_fd)
    total = info.st_blocks * 512
    if stat.S_ISDIR(info.st_mode):
        fd = os.open(
            name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
        )
        try:
            for _rel, names, dirfd in _walk(fd):
                for child in names:
                    total += _lstat(child, dirfd).st_blocks * 512
        finally:
            os.close(fd)
    return total


def _deleted_at(text: str) -> float | None:
    for line in text.splitlines():
        if line.startswith("DeletionDate="):
            try:
                return datetime.fromisoformat(
                    line.partition("=")[2].strip()
                ).timestamp()
            except ValueError:
                return None
    return None


def _open_private_dir(name: str, dir_fd: int | None) -> int:
    """Open a directory without following a symlink (it must be a real directory)."""
    return os.open(
        name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd
    )


def _purge_root(
    root: Path,
    uid: int,
    now_ns: int,
    keep_days: float,
    dry_run: bool,
    done: list[tuple[Path, int]],
    problems: list[str],
) -> None:
    trash_dir = root / f"{TRASH_PREFIX}{uid}"
    if not os.path.lexists(trash_dir):
        return
    secure_trash_dir(root, uid)
    top_fd = _open_private_dir(str(trash_dir), None)
    opened = [top_fd]
    try:
        files_fd = _open_private_dir("files", top_fd)
        opened.append(files_fd)
        info_fd = _open_private_dir("info", top_fd)
        opened.append(info_fd)
    except FileNotFoundError:
        for fd in opened:
            os.close(fd)
        return
    except OSError:
        for fd in opened:
            os.close(fd)
        raise
    try:
        for entry in sorted(os.listdir(info_fd)):
            if not entry.endswith(".trashinfo"):
                continue
            name = entry.removesuffix(".trashinfo")
            if "/" in name or name in {"", ".", ".."}:
                continue
            where = trash_dir / "files" / name
            try:
                record = os.open(entry, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=info_fd)
                with os.fdopen(record, encoding="utf-8") as fh:
                    when = _deleted_at(fh.read())
                if when is None:
                    problems.append(f"{where}: no readable DeletionDate, kept")
                    continue
                if now_ns / NS - when < keep_days * DAY_S:
                    continue
                try:
                    size = _bytes_at(files_fd, name)
                except FileNotFoundError:
                    size = -1
                if not dry_run:
                    if size >= 0:
                        _rm_tree_at(files_fd, name, None)
                    os.unlink(entry, dir_fd=info_fd)
                done.append((where, max(size, 0)))
            except FileNotFoundError:
                continue  # another purge removed it first
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                problems.append(f"{where}: {exc}, kept")
    finally:
        for fd in (files_fd, info_fd, top_fd):
            os.close(fd)


def purge(
    now_ns: int,
    keep_days: float,
    *,
    roots: tuple[Path, ...] = SCRATCH_ROOTS,
    uid: int | None = None,
    dry_run: bool = False,
) -> tuple[list[tuple[Path, int]], list[str]]:
    """Really delete Trash entries at least *keep_days* old.

    Returns ((entry, bytes) per deleted entry, problems). One bad entry or root never stops
    the others: it is listed in the problems and the entry is kept.
    """
    uid = os.geteuid() if uid is None else uid
    done: list[tuple[Path, int]] = []
    problems: list[str] = []
    for root in roots:
        try:
            _purge_root(root, uid, now_ns, keep_days, dry_run, done, problems)
        except (OSError, ValueError) as exc:
            problems.append(f"{root}: {exc}, root skipped")
    return done, problems


def _human(count: int) -> str:
    value = float(count)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024:
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def _free(roots: tuple[Path, ...]) -> dict[Path, int]:
    return {r: shutil.disk_usage(r).free for r in roots if r.is_dir()}


def main(argv: list[str]) -> int:
    usage = (
        "usage: python3 -I -B - trash <abs-path> | purge [--keep-days N] [--dry-run]\n"
    )
    if len(argv) == 2 and argv[0] == "trash":
        try:
            dest = trash(argv[1], time.time_ns())
        except (OSError, ValueError) as exc:
            sys.stderr.write(f"container:trash: {exc}\n")
            return 1
        sys.stdout.write(
            f"container:trash: moved {argv[1]} to {dest}\n"
            f"container:trash: nothing is freed yet; `container:trash --purge` deletes it for real"
            f" after {DEFAULT_KEEP_DAYS} days (--keep-days 0 deletes it now)\n"
        )
        return 0
    if argv and argv[0] == "purge":
        keep, dry, rest = float(DEFAULT_KEEP_DAYS), False, argv[1:]
        try:
            while rest:
                if rest[0] == "--dry-run":
                    dry, rest = True, rest[1:]
                elif rest[0] == "--keep-days" and len(rest) > 1:
                    keep, rest = float(rest[1]), rest[2:]
                else:
                    raise ValueError(rest[0])
            if not math.isfinite(keep) or keep < 0:
                raise ValueError("--keep-days")
        except ValueError:
            sys.stderr.write(usage)
            return 2
        before = _free(SCRATCH_ROOTS)
        done, problems = purge(time.time_ns(), keep, dry_run=dry)
        verb = "would delete" if dry else "deleted"
        for entry, size in done:
            sys.stdout.write(f"container:trash: {verb} {entry} ({_human(size)})\n")
        total = sum(size for _, size in done)
        sys.stdout.write(
            f"container:trash: {verb} {len(done)} entries, {_human(total)} (older than {keep:g} days)\n"
        )
        if not dry:
            for root, free in _free(SCRATCH_ROOTS).items():
                was = _human(before[root]) if root in before else "n/a"
                sys.stdout.write(
                    f"container:trash: free on {root}: {was} -> {_human(free)}\n"
                )
        for problem in problems:
            sys.stderr.write(f"container:trash: purge problem: {problem}\n")
        return 1 if problems else 0
    sys.stderr.write(usage)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
