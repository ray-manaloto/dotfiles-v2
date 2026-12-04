"""Soft-delete one path on this host by moving it into the freedesktop Trash.

`mise run pc:trash <path>` streams this file to the host as `python3 -I -B - <path>` (#116).
`~/` and relative paths resolve against $HOME, and only paths at least two levels inside
$HOME are accepted. dcg sees only `mise run pc:trash ...`, so this script is the guard: it
refuses the paths `custom.mise_protect` and AGENTS.md mark critical (PROTECTED), anything
inside them, and anything that contains them.
The item lands in ~/.local/share/Trash/files/<name>.<timestamp> next to a matching
info/<name>.<timestamp>.trashinfo, so desktop trash tools can list and restore it.
A home path is moved by rename, so one on another filesystem than the Trash is refused (EXDEV).
Scratch paths under /tmp and /var/tmp are also accepted when the path and everything beneath
it belongs to the invoking user. They go to the same home Trash: the freedesktop Trash spec
(section 2, "The implementation MAY also support trashing files from the rest of the system
... into the home trash directory") allows that failsafe, and section 8 expects a copy there
across filesystems. The copy is verified entry by entry before the source is removed, so a
failed copy never costs the original; /tmp is usually tmpfs, where a per-volume trash would
vanish on reboot.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import filecmp
import functools
import os
import secrets
import shutil
import stat
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

NS = 1_000_000_000
# Relative to $HOME: credentials, the mise toolchain, the dcg policy and the dotfiles checkout.
PROTECTED = (
    ".ssh",
    ".gnupg",
    ".config/fnox",
    ".config/mise",
    ".config/dcg",
    ".local/bin",
    ".local/share/mise",
    ".local/share/Trash",
    "dev/dotfiles-v2",
)
# Shared scratch roots: a path strictly inside one is accepted when the user owns all of it.
TMP_ROOTS = (Path("/tmp"), Path("/var/tmp"))


def stamp(ns: int) -> str:
    """Return local time `YYYYmmddTHHMMSS.NNNNNNNNN±HHMM` for an epoch in nanoseconds."""
    moment = datetime.fromtimestamp(ns // NS).astimezone()
    return f"{moment:%Y%m%dT%H%M%S}.{ns % NS:09d}{moment:%z}"


def resolve(raw: str, home: Path) -> Path:
    """Absolute path for *raw*; the last component stays unresolved so a symlink is trashed itself."""
    if not raw.strip():
        raise ValueError("empty path")
    if raw == "~" or raw.startswith("~/"):
        raw = str(home) + raw[1:]
    elif raw.startswith("~"):
        raise ValueError(f"{raw}: ~user paths are not supported")
    path = Path(os.path.normpath(home / raw))
    if path == Path(path.anchor):
        raise ValueError(f"{path}: refusing to trash the filesystem root")
    return path.parent.resolve(strict=True) / path.name


def reserve(files: Path, info: Path, base: str) -> tuple[str, int]:
    """Claim a free Trash name by creating its `.trashinfo` exclusively (freedesktop Trash spec)."""
    for n in range(100):
        name = base if n == 0 else f"{base}.{n}"
        if os.path.lexists(files / name):
            continue
        try:
            fd = os.open(
                info / f"{name}.trashinfo", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
            )
        except FileExistsError:
            continue
        return name, fd
    raise ValueError(f"no free Trash name for {base}")


def _renameat2():
    """libc `renameat2`, or None where the platform has none (only Linux does)."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        return ctypes.CDLL(None, use_errno=True).renameat2
    except OSError, AttributeError:
        return None


def move_noreplace(src: Path, dest: Path) -> None:
    """Rename *src* to *dest*, raising FileExistsError instead of overwriting *dest*."""
    renameat2 = _renameat2()
    if renameat2 is not None:
        at_fdcwd, rename_noreplace = -100, 1
        if (
            renameat2(
                at_fdcwd,
                os.fsencode(src),
                at_fdcwd,
                os.fsencode(dest),
                rename_noreplace,
            )
            == 0
        ):
            return
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            raise FileExistsError(code, os.strerror(code), str(dest))
        if code not in (errno.ENOSYS, errno.EINVAL):
            raise OSError(code, os.strerror(code), str(src))
        # The filesystem or kernel lacks RENAME_NOREPLACE: fall back to a last-moment check.
    if os.path.lexists(dest):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(dest))
    os.rename(src, dest)


def refuse_protected(src: Path, home: Path) -> None:
    """Raise unless *src* is a scratch path: deep inside *home* and clear of PROTECTED."""
    if src == home or not src.is_relative_to(home):
        raise ValueError(f"{src}: only paths inside {home} can be trashed")
    if src.parent == home:
        raise ValueError(f"{src}: top-level entries of {home} cannot be trashed")
    for rel in PROTECTED:
        lexical = home / rel
        # Also the target, so trashing the checkout behind a ~/.config/mise symlink is refused.
        for guarded in dict.fromkeys((lexical, lexical.resolve())):
            if src.is_relative_to(guarded):
                raise ValueError(f"{src}: inside protected ~/{rel}")
            if guarded.is_relative_to(src):
                raise ValueError(f"{src}: contains protected ~/{rel}")


def _tmp_root(src: Path) -> Path | None:
    """The shared scratch root that strictly contains *src*, if any (the root itself is no match)."""
    for root in TMP_ROOTS:
        guarded = root.resolve()
        if src != guarded and src.is_relative_to(guarded):
            return guarded
    return None


Snapshot = dict[Path, tuple[int, int, int, int]]


class KeptSource(ValueError):
    """The verified copy is in the Trash (its `.trashinfo` stays), but the source was not removed."""


def refuse_unowned_tmp(src: Path, uid: int) -> Snapshot:
    """Raise unless *src* and every entry beneath it is the user's own regular file, dir or safe symlink.

    Nothing is followed: a symlink is judged by where it points, and one whose target leaves
    /tmp and /var/tmp is refused so a trashed tree never carries a link into the system. A
    directory on another filesystem (a mount inside the tree) is refused. Returns a snapshot
    (device, inode, mtime, size) per entry so the source can be re-checked before it is removed.
    """
    roots = tuple(root.resolve() for root in TMP_ROOTS)
    snapshot: Snapshot = {}
    entries = [src]
    device = os.lstat(src).st_dev
    while entries:
        entry = entries.pop()
        info = os.lstat(entry)
        if info.st_uid != uid:
            raise ValueError(f"{entry}: not owned by the invoking user (uid {uid})")
        snapshot[entry] = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
        if stat.S_ISLNK(info.st_mode):
            target = Path(os.path.realpath(entry))
            if not any(target.is_relative_to(root) for root in roots):
                raise ValueError(f"{entry}: symlink escapes /tmp and /var/tmp")
        elif stat.S_ISDIR(info.st_mode):
            if info.st_dev != device:
                raise ValueError(f"{entry}: on another filesystem than {src}")
            with os.scandir(entry) as it:
                entries.extend(Path(child.path) for child in it)
        elif not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{entry}: not a regular file, directory or symlink")
    return snapshot


def _unchanged(snapshot: Snapshot) -> bool:
    """True when every snapshotted entry is as it was and nothing new appeared in a directory."""
    for entry, seen in snapshot.items():
        try:
            info = os.lstat(entry)
        except OSError:
            return False
        if (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size) != seen:
            return False
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(entry) as it:
                if any(Path(child.path) not in snapshot for child in it):
                    return False
    return True


def _force_rmtree(path: Path) -> None:
    """`rmtree` that makes a read-only directory writable and retries, as `rm -r` would not."""

    def retry(func, target, exc) -> None:
        if not isinstance(exc, PermissionError):
            raise exc
        parent = os.path.dirname(target)
        # Never widen a directory above the tree being removed.
        inside = (parent, target) if Path(parent).is_relative_to(path) else (target,)
        for fix in inside:
            with contextlib.suppress(OSError):
                os.chmod(fix, os.lstat(fix).st_mode | stat.S_IRWXU)
        func(target)

    shutil.rmtree(path, onexc=retry)


def _same_tree(src: Path, dest: Path) -> bool:
    """True when *dest* mirrors *src*: same entries, types, symlink targets and file bytes."""
    a, b = os.lstat(src), os.lstat(dest)
    if stat.S_IFMT(a.st_mode) != stat.S_IFMT(b.st_mode):
        return False
    if stat.S_ISLNK(a.st_mode):
        return os.readlink(src) == os.readlink(dest)
    if stat.S_ISREG(a.st_mode):
        return a.st_size == b.st_size and filecmp.cmp(src, dest, shallow=False)
    if not stat.S_ISDIR(a.st_mode):
        return False
    names = sorted(os.listdir(src))
    return names == sorted(os.listdir(dest)) and all(
        _same_tree(src / n, dest / n) for n in names
    )


def move_or_copy(src: Path, dest: Path, snapshot: Snapshot | None = None) -> None:
    """Rename *src* to *dest*; across filesystems copy, verify, and only then remove *src*.

    The copy is built under a hidden staging name and renamed into place, so a killed run never
    leaves a truncated tree under a real Trash name. Raises KeptSource when the verified copy is
    in place but the source could not be removed or changed after the snapshot.
    """
    try:
        move_noreplace(src, dest)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    staging = dest.with_name(f".partial.{secrets.token_hex(6)}.{dest.name}")
    is_dir = src.is_dir() and not src.is_symlink()
    # Claim the staging name exclusively: a FileExistsError means it is not ours to clean up.
    if is_dir:
        staging.mkdir()
    elif src.is_symlink():
        staging.symlink_to(os.readlink(src))
    else:
        os.close(os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    try:
        if is_dir:
            shutil.copytree(src, staging, symlinks=True, dirs_exist_ok=True)
        elif not src.is_symlink():
            shutil.copy2(src, staging)
        if not _same_tree(src, staging):
            raise OSError(errno.EIO, "copy does not match the source", str(src))
        move_noreplace(staging, dest)
    except BaseException:
        # Only our own half-written copy goes; the source is untouched.
        if staging.is_symlink() or not staging.is_dir():
            staging.unlink(missing_ok=True)
        else:
            _force_rmtree(staging)
        raise
    try:
        if snapshot is not None and not _unchanged(snapshot):
            raise OSError(errno.ESTALE, "source changed while it was copied", str(src))
        if is_dir:
            _force_rmtree(src)
        else:
            src.unlink()
    except OSError as exc:
        raise KeptSource(
            f"{src}: copied to {dest} but the source was not fully removed ({exc.strerror});"
            " the Trash copy may be stale, so re-run on what remains"
        ) from exc


def trash(raw: str, home: Path, now_ns: int) -> Path:
    """Move *raw* into the home Trash and return its new location."""
    home = home.resolve(strict=True)
    src = resolve(raw, home)
    if not os.path.lexists(src):
        raise ValueError(f"{src}: no such file or directory")
    mover: Callable[[Path, Path], None] = move_noreplace
    if src.is_relative_to(home):
        refuse_protected(src, home)
    elif _tmp_root(src) is not None:
        if home.is_relative_to(src):
            raise ValueError(f"{src}: contains the home directory {home}")
        mover = functools.partial(
            move_or_copy, snapshot=refuse_unowned_tmp(src, os.geteuid())
        )
    else:
        raise ValueError(
            f"{src}: only paths inside {home}, /tmp or /var/tmp can be trashed"
        )
    trash_dir = home / ".local/share/Trash"
    files, info = trash_dir / "files", trash_dir / "info"
    for folder in (files, info):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    deleted = datetime.fromtimestamp(now_ns // NS).strftime("%Y-%m-%dT%H:%M:%S")
    body = f"[Trash Info]\nPath={quote(str(src))}\nDeletionDate={deleted}\n"
    for _ in range(10):
        name, fd = reserve(files, info, f"{src.name}.{stamp(now_ns)}")
        record = info / f"{name}.trashinfo"
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(body)
        except OSError:
            record.unlink(missing_ok=True)
            raise
        dest = files / name
        try:
            mover(src, dest)
        except FileExistsError:
            # Someone took the name after reserve() looked; never overwrite, pick another.
            record.unlink(missing_ok=True)
            continue
        except OSError as exc:
            record.unlink(missing_ok=True)
            if exc.errno == errno.EXDEV:
                raise ValueError(
                    f"{src}: on another filesystem than {trash_dir}"
                ) from exc
            raise
        return dest
    raise ValueError(f"no free Trash name for {src.name}")


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        sys.stderr.write("usage: python3 -I -B - <path> <pc_trash.py\n")
        return 2
    try:
        dest = trash(argv[0], Path.home(), time.time_ns())
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"pc:trash: {exc}\n")
        return 1
    sys.stdout.write(f"pc:trash: moved {argv[0]} to {dest}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
