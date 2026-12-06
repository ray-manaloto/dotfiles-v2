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

The target is held by directory fds, never re-resolved by pathname (G25, #533 F1). The walk
from the allowed root (`$HOME`, `/tmp` or `/var/tmp`) opens each component with
`O_DIRECTORY|O_NOFOLLOW`, and every later stat, rename, read and unlink uses `dir_fd=`, so an
ancestor swapped for a symlink after validation cannot redirect the move. The (device, inode)
of every ancestor and of the target is recorded at validation and re-checked immediately before
the rename and before the source is removed after a cross-device copy; a mismatch aborts with
IdentityChanged. A swap that still lands inside the final rename window is caught by comparing
what arrived in the Trash with the pinned identity, and that entry is moved back. The copy
and verify walk the tree with `os.fwalk` and the removal recurses with `os.scandir(fd)`, all by
directory fd. Known limit: ancestors need read permission (execute-only ones are refused). A
cross-device copy keeps mode, times and extended attributes.
"""

from __future__ import annotations

import ctypes
import errno
import functools
import hashlib
import os
import secrets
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


# Off Linux (a developer laptop running the tests) there is no atomic no-replace rename, so a
# last-moment existence check stands in. On Linux, the only real target, it fails closed.
_RACY_FALLBACK_OK = not sys.platform.startswith("linux")


def _renameat2():
    """libc `renameat2`, or None where the platform has none (only Linux does)."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        return ctypes.CDLL(None, use_errno=True).renameat2
    except OSError, AttributeError:
        return None


def _lstat(name: str, dir_fd: int) -> os.stat_result:
    """`lstat` of *name* inside the directory *dir_fd*; a symlink is described, never followed."""
    return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)


def move_noreplace(src_fd: int, src_name: str, dst_fd: int, dst_name: str) -> None:
    """Rename *src_name* (in *src_fd*) to *dst_name* (in *dst_fd*), never overwriting."""
    renameat2 = _renameat2()
    if renameat2 is not None:
        rename_noreplace = 1
        if (
            renameat2(
                src_fd,
                os.fsencode(src_name),
                dst_fd,
                os.fsencode(dst_name),
                rename_noreplace,
            )
            == 0
        ):
            return
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            raise FileExistsError(code, os.strerror(code), dst_name)
        if code not in (errno.ENOSYS, errno.EINVAL):
            raise OSError(code, os.strerror(code), src_name)
        # The filesystem or kernel lacks RENAME_NOREPLACE.
    if not _RACY_FALLBACK_OK:
        raise OSError(
            errno.ENOTSUP,
            "no atomic no-replace rename on this system; refusing to risk an overwrite",
            src_name,
        )
    try:
        _lstat(dst_name, dst_fd)
    except FileNotFoundError:
        pass
    else:
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst_name)
    os.rename(src_name, dst_name, src_dir_fd=src_fd, dst_dir_fd=dst_fd)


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


Identity = tuple[int, int]  # (st_dev, st_ino)
Snapshot = dict[str, tuple[int, int, int, int, int]]
Manifest = dict[str, tuple[str | int, ...]]
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_CHUNK = 1 << 20


class KeptSource(ValueError):
    """The verified copy is in the Trash (its `.trashinfo` stays), but the source was not removed."""


class IdentityChanged(ValueError):
    """The path now leads to another object than the one that was validated; nothing was moved."""


class StrandedInTrash(IdentityChanged):
    """A swapped-in object reached the Trash and could not be moved back; its `.trashinfo` stays."""


def _open_dir(name: str, dir_fd: int | None) -> int:
    """Open the directory *name* (relative to *dir_fd*) without following a symlink."""
    return os.open(name, _DIR_FLAGS, dir_fd=dir_fd)


def _identity(info: os.stat_result) -> Identity:
    return (info.st_dev, info.st_ino)


class Pinned:
    """A target held by directory fds, walked from an allowed root without following symlinks.

    Every later stat, rename, read and unlink goes through `parent_fd`, so swapping an
    ancestor for a symlink after validation cannot redirect it. `verify()` re-walks the
    path from the root and raises IdentityChanged unless each ancestor and the target are
    still the objects recorded here.
    """

    def __init__(self, path: Path, root: Path) -> None:
        *dirs, self.name = path.relative_to(root).parts
        self.path, self.dirs = path, tuple(dirs)
        self.root_fd = self.parent_fd = -1
        walked: list[int] = []
        try:
            self.root_fd = cur = os.open(root, _DIR_FLAGS)
            chain = [_identity(os.fstat(cur))]
            for part in self.dirs:
                try:
                    cur = _open_dir(part, cur)
                except OSError as exc:
                    raise ValueError(
                        f"{path}: {part} is not a plain directory ({exc.strerror})"
                    ) from exc
                walked.append(cur)
                chain.append(_identity(os.fstat(cur)))
            self.parent_fd = os.dup(cur)
            self.chain = tuple(chain)
            try:
                self.leaf = _identity(_lstat(self.name, self.parent_fd))
            except FileNotFoundError as exc:
                raise ValueError(f"{path}: no such file or directory") from exc
        except BaseException:
            self.close()
            raise
        finally:
            for fd in walked:
                os.close(fd)

    def close(self) -> None:
        for fd in (self.root_fd, self.parent_fd):
            if fd >= 0:
                os.close(fd)
        self.root_fd = self.parent_fd = -1

    def verify(self) -> None:
        """Raise IdentityChanged unless the path still leads to the pinned objects."""
        walked: list[int] = []
        try:
            cur = self.root_fd
            for part, want in zip(self.dirs, self.chain[1:], strict=True):
                try:
                    cur = _open_dir(part, cur)
                except OSError as exc:
                    raise IdentityChanged(
                        f"{self.path}: identity changed ({part} is {exc.strerror})"
                    ) from exc
                walked.append(cur)
                if _identity(os.fstat(cur)) != want:
                    raise IdentityChanged(
                        f"{self.path}: identity changed (ancestor {part} was replaced)"
                    )
            try:
                leaf = _identity(_lstat(self.name, cur))
            except OSError as exc:
                raise IdentityChanged(
                    f"{self.path}: identity changed ({exc.strerror})"
                ) from exc
            if leaf != self.leaf:
                raise IdentityChanged(
                    f"{self.path}: identity changed (target replaced)"
                )
        finally:
            for fd in walked:
                os.close(fd)


def _raise(exc: OSError) -> None:
    raise exc


def _walk(top_fd: int):
    """`os.fwalk` over the directory *top_fd*, yielding (relative dir, names, dir fd); it never skips an error."""
    for dirpath, dirs, files, dirfd in os.fwalk(".", dir_fd=top_fd, onerror=_raise):
        rel = os.path.normpath(dirpath)
        yield ("" if rel == "." else rel), [*dirs, *files], dirfd


def _record(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        stat.S_IFMT(info.st_mode),
        info.st_dev,
        info.st_ino,
        info.st_mtime_ns,
        info.st_size,
    )


def _vet(path: Path, info: os.stat_result, uid: int, device: int, scope: Path) -> None:
    """Raise unless the entry is the user's own regular file, dir or symlink that stays in scope."""
    if info.st_uid != uid:
        raise ValueError(f"{path}: not owned by the invoking user (uid {uid})")
    if stat.S_ISLNK(info.st_mode):
        # Only a policy check on where a link points; nothing is moved or read through this path.
        roots = tuple(root.resolve() for root in TMP_ROOTS)
        target = Path(os.path.realpath(path))
        if not any(target.is_relative_to(root) for root in roots):
            raise ValueError(f"{path}: symlink escapes /tmp and /var/tmp")
    elif stat.S_ISDIR(info.st_mode):
        if info.st_dev != device:
            raise ValueError(f"{path}: on another filesystem than {scope}")
    elif not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{path}: not a regular file, directory or symlink")


def _open_leaf_dir(target: Pinned) -> int:
    """Open the pinned target directory, refusing if it is no longer the pinned object."""
    fd = _open_dir(target.name, target.parent_fd)
    if _identity(os.fstat(fd)) != target.leaf:
        os.close(fd)
        raise IdentityChanged(f"{target.path}: identity changed (target replaced)")
    return fd


def _scan(target: Pinned, uid: int | None) -> Snapshot:
    """Snapshot the target tree by directory fd; with a *uid*, also vet every entry."""
    info = _lstat(target.name, target.parent_fd)
    snapshot: Snapshot = {"": _record(info)}
    if uid is not None:
        _vet(target.path, info, uid, info.st_dev, target.path)
    if stat.S_ISDIR(info.st_mode):
        top = _open_leaf_dir(target)
        try:
            for rel, names, dirfd in _walk(top):
                for name in names:
                    entry = _lstat(name, dirfd)
                    key = os.path.join(rel, name)
                    snapshot[key] = _record(entry)
                    if uid is not None:
                        _vet(target.path / key, entry, uid, info.st_dev, target.path)
        finally:
            os.close(top)
    return snapshot


def refuse_unowned_tmp(target: Pinned, uid: int) -> Snapshot:
    """Raise unless *target* and every entry beneath it is the user's own regular file, dir or safe symlink.

    Nothing is followed: a symlink is judged by where it points, and one whose target leaves
    /tmp and /var/tmp is refused so a trashed tree never carries a link into the system. A
    directory on another filesystem (a mount inside the tree) is refused. Returns a snapshot
    (type, device, inode, mtime, size) per entry so the source can be re-checked before it is removed.
    """
    return _scan(target, uid)


def _unchanged(target: Pinned, snapshot: Snapshot) -> bool:
    """True when every snapshotted entry is as it was and nothing new appeared in a directory."""
    try:
        return _scan(target, None) == snapshot
    except OSError:
        return False


def _rm_tree_at(
    parent_fd: int,
    name: str,
    want: Identity | None,
    expected: Snapshot | None = None,
    rel: str = "",
) -> None:
    """Remove *name* inside *parent_fd* by directory fd, as `rm -r` would not stop at a read-only dir.

    Only directories inside the removed tree are made writable; the parent is never touched.
    With *expected* (the verified snapshot, keyed by path below the tree root) an entry that is
    not in it, or is a different object than it names, is never deleted: IdentityChanged.
    """
    info = _lstat(name, parent_fd)
    if want is not None and _identity(info) != want:
        raise IdentityChanged(f"{name}: identity changed (target replaced)")
    if expected is not None:
        known = expected.get(rel)
        if known is None or (known[0], known[1], known[2]) != (
            stat.S_IFMT(info.st_mode),
            info.st_dev,
            info.st_ino,
        ):
            raise IdentityChanged(
                f"{name}: not part of the verified copy (added or replaced meanwhile)"
            )
    if not stat.S_ISDIR(info.st_mode):
        os.unlink(name, dir_fd=parent_fd)
        return
    fd = _open_dir(name, parent_fd)
    try:
        now = os.fstat(fd)
        if _identity(now) != _identity(info):
            raise IdentityChanged(f"{name}: identity changed (target replaced)")
        if stat.S_IMODE(now.st_mode) & stat.S_IRWXU != stat.S_IRWXU:
            os.fchmod(fd, stat.S_IMODE(now.st_mode) | stat.S_IRWXU)
        with os.scandir(fd) as it:
            children = [entry.name for entry in it]
        for child in children:
            _rm_tree_at(fd, child, None, expected, os.path.join(rel, child))
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=parent_fd)


def _copy_xattrs(src_fd: int, dst_fd: int) -> None:
    """Copy extended attributes between open fds, as `cp -a` does (no-op where unsupported).

    A name that cannot be set is an error for `user.*` (the user's own data); other namespaces
    (security., system., trusted.) are skipped when the kernel or privileges refuse them.
    """
    listxattr = getattr(os, "listxattr", None)
    getxattr = getattr(os, "getxattr", None)
    setxattr = getattr(os, "setxattr", None)
    if listxattr is None or getxattr is None or setxattr is None:
        return
    try:
        names = listxattr(src_fd)
    except OSError as exc:
        if exc.errno in (errno.ENOTSUP, errno.ENOSYS, errno.EPERM):
            return
        raise
    for attr in names:
        try:
            setxattr(dst_fd, attr, getxattr(src_fd, attr))
        except OSError as exc:
            if attr.startswith("user.") or exc.errno not in (
                errno.ENOTSUP,
                errno.EPERM,
                errno.EACCES,
            ):
                raise


def _copy_file(
    src_fd: int, src_name: str, dst_fd: int, dst_name: str, create: bool
) -> tuple[str | int, ...]:
    """Copy one regular file between directory fds; returns its ("reg", size, sha256) manifest entry."""
    sfd = os.open(src_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=src_fd)
    try:
        info = os.fstat(sfd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EIO, "not a regular file", src_name)
        flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC
        flags |= os.O_CREAT | os.O_EXCL if create else os.O_TRUNC
        dfd = os.open(dst_name, flags, 0o600, dir_fd=dst_fd)
        try:
            digest, size = hashlib.sha256(), 0
            while chunk := os.read(sfd, _CHUNK):
                digest.update(chunk)
                size += len(chunk)
                view = memoryview(chunk)
                while view:
                    view = view[os.write(dfd, view) :]
            _copy_xattrs(sfd, dfd)
            os.fchmod(dfd, stat.S_IMODE(info.st_mode))
            os.utime(dfd, ns=(info.st_atime_ns, info.st_mtime_ns))
        finally:
            os.close(dfd)
        return ("reg", size, digest.hexdigest())
    finally:
        os.close(sfd)


def _hash_file(dir_fd: int, name: str) -> tuple[str | int, ...]:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EIO, "not a regular file", name)
        digest, size = hashlib.sha256(), 0
        while chunk := os.read(fd, _CHUNK):
            digest.update(chunk)
            size += len(chunk)
        return ("reg", size, digest.hexdigest())
    finally:
        os.close(fd)


def _manifest_of(parent_fd: int, name: str) -> Manifest:
    """Describe the tree at *name* (type, symlink target, file size and sha256) by directory fd."""
    info = _lstat(name, parent_fd)
    if stat.S_ISLNK(info.st_mode):
        return {"": ("lnk", os.readlink(name, dir_fd=parent_fd))}
    if stat.S_ISREG(info.st_mode):
        return {"": _hash_file(parent_fd, name)}
    if not stat.S_ISDIR(info.st_mode):
        return {"": ("other", stat.S_IFMT(info.st_mode))}
    manifest: Manifest = {"": ("dir",)}
    top = _open_dir(name, parent_fd)
    try:
        for rel, names, dirfd in _walk(top):
            for child in names:
                entry = _lstat(child, dirfd)
                key = os.path.join(rel, child)
                if stat.S_ISLNK(entry.st_mode):
                    manifest[key] = ("lnk", os.readlink(child, dir_fd=dirfd))
                elif stat.S_ISREG(entry.st_mode):
                    manifest[key] = _hash_file(dirfd, child)
                elif stat.S_ISDIR(entry.st_mode):
                    manifest[key] = ("dir",)
                else:
                    manifest[key] = ("other", stat.S_IFMT(entry.st_mode))
    finally:
        os.close(top)
    return manifest


def _verify_copy(manifest: Manifest, dst_fd: int, dst_name: str) -> bool:
    """True when the copy on disk matches what was read from the source."""
    return _manifest_of(dst_fd, dst_name) == manifest


def _copy_dir(target: Pinned, files_fd: int, staging: str) -> Manifest:
    """Copy the pinned directory into the already created *staging* by directory fd."""
    manifest: Manifest = {"": ("dir",)}
    metas: list[tuple[str, os.stat_result]] = [
        ("", _lstat(target.name, target.parent_fd))
    ]
    top = _open_leaf_dir(target)
    try:
        root = _open_dir(staging, files_fd)
    except BaseException:
        os.close(top)
        raise
    try:
        for rel, names, dirfd in _walk(top):
            out = _open_dir(rel, root) if rel else os.dup(root)
            try:
                _copy_xattrs(dirfd, out)
                for name in names:
                    entry = _lstat(name, dirfd)
                    key = os.path.join(rel, name)
                    if stat.S_ISDIR(entry.st_mode):
                        os.mkdir(name, 0o700, dir_fd=out)
                        manifest[key] = ("dir",)
                        metas.append((key, entry))
                    elif stat.S_ISLNK(entry.st_mode):
                        link = os.readlink(name, dir_fd=dirfd)
                        os.symlink(link, name, dir_fd=out)
                        manifest[key] = ("lnk", link)
                    elif stat.S_ISREG(entry.st_mode):
                        manifest[key] = _copy_file(dirfd, name, out, name, True)
                    else:
                        raise OSError(errno.EIO, "not a regular file", key)
            finally:
                os.close(out)
        # Deepest first, so a read-only directory is sealed only after its contents.
        for key, info in sorted(metas, key=lambda m: m[0].count(os.sep), reverse=True):
            where = key or "."
            os.chmod(where, stat.S_IMODE(info.st_mode), dir_fd=root)
            os.utime(where, ns=(info.st_atime_ns, info.st_mtime_ns), dir_fd=root)
    finally:
        os.close(root)
        os.close(top)
    return manifest


def move_or_copy(
    target: Pinned, files_fd: int, name: str, snapshot: Snapshot | None = None
) -> None:
    """Rename the target into *files_fd*; across filesystems copy, verify, and only then remove it.

    Everything goes through the target's pinned parent fd. The copy is built under a hidden
    staging name and renamed into place, so a killed run never leaves a truncated tree under a
    real Trash name. Before the source is removed its identity is re-checked. Raises KeptSource
    when the verified copy is in place but the source was not removed, changed after the
    snapshot, or is no longer the object that was copied.
    """
    try:
        _rename_into_trash(target, files_fd, name)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    staging = f".partial.{secrets.token_hex(6)}.{name}"
    info = _lstat(target.name, target.parent_fd)
    if _identity(info) != target.leaf:
        raise IdentityChanged(f"{target.path}: identity changed (target replaced)")
    # What the removal may delete later: the entries present now, by identity.
    removal = snapshot if snapshot is not None else _scan(target, None)
    # Claim the staging name exclusively: a FileExistsError means it is not ours to clean up.
    if stat.S_ISDIR(info.st_mode):
        os.mkdir(staging, 0o700, dir_fd=files_fd)
    elif stat.S_ISLNK(info.st_mode):
        os.symlink(
            os.readlink(target.name, dir_fd=target.parent_fd), staging, dir_fd=files_fd
        )
    elif stat.S_ISREG(info.st_mode):
        os.close(
            os.open(
                staging,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=files_fd,
            )
        )
    else:
        raise ValueError(f"{target.path}: not a regular file, directory or symlink")
    try:
        manifest: Manifest
        try:
            if stat.S_ISDIR(info.st_mode):
                manifest = _copy_dir(target, files_fd, staging)
            elif stat.S_ISLNK(info.st_mode):
                manifest = {
                    "": ("lnk", os.readlink(target.name, dir_fd=target.parent_fd))
                }
            else:
                manifest = {
                    "": _copy_file(
                        target.parent_fd, target.name, files_fd, staging, False
                    )
                }
        except FileExistsError as exc:
            # Inside our private staging tree this is corruption, not a Trash-name collision.
            raise OSError(
                errno.EIO, f"unexpected entry while copying: {exc.filename}"
            ) from exc
        if not _verify_copy(manifest, files_fd, staging):
            raise OSError(errno.EIO, "copy does not match the source", str(target.path))
        move_noreplace(files_fd, staging, files_fd, name)
    except BaseException:
        # Only our own half-written copy goes; the source is untouched.
        _rm_tree_at(files_fd, staging, None)
        raise
    try:
        target.verify()
        if snapshot is not None and not _unchanged(target, snapshot):
            raise OSError(
                errno.ESTALE, "source changed while it was copied", str(target.path)
            )
        _rm_tree_at(target.parent_fd, target.name, target.leaf, removal)
    except (OSError, IdentityChanged, RecursionError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) else str(exc)
        raise KeptSource(
            f"{target.path}: copied to {name} but the source was not fully removed ({reason});"
            " the Trash copy may be stale, so re-run on what remains"
        ) from exc


def _rename_into_trash(target: Pinned, files_fd: int, name: str) -> None:
    """Rename the pinned target into the Trash, then confirm the arrival is that object.

    verify() and the by-name rename are two steps; whoever can write the pinned parent could
    swap the entry in between. If what arrived is not the pinned object, move it back (never
    over anything) and raise IdentityChanged.
    """
    move_noreplace(target.parent_fd, target.name, files_fd, name)
    if _identity(_lstat(name, files_fd)) == target.leaf:
        return
    try:
        move_noreplace(files_fd, name, target.parent_fd, target.name)
    except OSError as exc:
        raise StrandedInTrash(
            f"{target.path}: identity changed (a different object reached the Trash as {name}"
            f" and could not be moved back: {exc.strerror})"
        ) from exc
    raise IdentityChanged(
        f"{target.path}: identity changed (target replaced during the rename; moved back)"
    )


def _move_same_fs(target: Pinned, files_fd: int, name: str) -> None:
    _rename_into_trash(target, files_fd, name)


def trash(raw: str, home: Path, now_ns: int) -> Path:
    """Move *raw* into the home Trash and return its new location."""
    home = home.resolve(strict=True)
    src = resolve(raw, home)
    if not os.path.lexists(src):
        raise ValueError(f"{src}: no such file or directory")
    if src.is_relative_to(home):
        refuse_protected(src, home)
        root = home
    elif (root := _tmp_root(src)) is not None:
        if home.is_relative_to(src):
            raise ValueError(f"{src}: contains the home directory {home}")
    else:
        raise ValueError(
            f"{src}: only paths inside {home}, /tmp or /var/tmp can be trashed"
        )
    # From here the target is held by directory fds: a swapped ancestor cannot redirect it.
    target = Pinned(src, root)
    try:
        mover: Callable[[Pinned, int, str], None] = _move_same_fs
        if root != home:
            mover = functools.partial(
                move_or_copy, snapshot=refuse_unowned_tmp(target, os.geteuid())
            )
        return _trash_pinned(target, src, home, now_ns, mover)
    finally:
        target.close()


def _trash_pinned(
    target: Pinned,
    src: Path,
    home: Path,
    now_ns: int,
    mover: Callable[[Pinned, int, str], None],
    trash_dir: Path | None = None,
) -> Path:
    # container:trash (guest_trash.py) passes a per-volume `.Trash-<uid>` next to the item.
    trash_dir = trash_dir or home / ".local/share/Trash"
    files, info = trash_dir / "files", trash_dir / "info"
    for folder in (files, info):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    deleted = datetime.fromtimestamp(now_ns // NS).strftime("%Y-%m-%dT%H:%M:%S")
    body = f"[Trash Info]\nPath={quote(str(src))}\nDeletionDate={deleted}\n"
    files_fd = os.open(files, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for _ in range(10):
            name, fd = reserve(files, info, f"{src.name}.{stamp(now_ns)}")
            record = info / f"{name}.trashinfo"
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(body)
            except OSError:
                record.unlink(missing_ok=True)
                raise
            try:
                # Immediately before the rename: still the object that was validated?
                target.verify()
                mover(target, files_fd, name)
            except FileExistsError:
                # Someone took the name after reserve() looked; never overwrite, pick another.
                record.unlink(missing_ok=True)
                continue
            except StrandedInTrash:
                # The object is in Trash/files under this name; keep its record so it stays restorable.
                raise
            except IdentityChanged:
                record.unlink(missing_ok=True)
                raise
            except OSError as exc:
                record.unlink(missing_ok=True)
                if exc.errno == errno.EXDEV:
                    raise ValueError(
                        f"{src}: on another filesystem than {trash_dir}"
                    ) from exc
                raise
            return files / name
        raise ValueError(f"no free Trash name for {src.name}")
    finally:
        os.close(files_fd)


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
