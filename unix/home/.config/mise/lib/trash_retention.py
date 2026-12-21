"""Linux Trash retention for host:prune and the read-only trash-retention doctor check.

pc:trash reserves a name with its .trashinfo before placing the payload.
Keep that reservation live while claiming the payload. A private record pins the
selected object, metadata identity and deletion time before the first rename.
"""

import argparse
import ctypes
import errno
import fcntl
import os
import re
import shutil
import stat
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack, suppress
from datetime import datetime
from io import TextIOWrapper

DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
STAGE = ".prune-staging"
MIN_EPOCH = 946684800
DAY = 86400
STAMP = re.compile(r"\.([0-9]{8}T[0-9]{6})\.[0-9]{9}([+-][0-9]{4})(?:\.[0-9]+)?\Z")
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}")
IDENTITY = r"[0-9]+:[0-9]+:-?[0-9]+"
CLAIM = re.compile(rf"v1 ({IDENTITY}) ({IDENTITY}|-) ([0-9]+)\n")


def fail(message: str) -> None:
    sys.stderr.write(f"ERROR trash-retention: {message}\n")


def lookup(dfd: int | None, name: str) -> os.stat_result | None:
    """Only a vanished entry counts as missing. Report all other inspection errors."""
    if dfd is not None:
        try:
            return os.stat(name, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            return None
    return None


def identity(st: os.stat_result | None) -> str:
    return "-" if st is None else f"{st.st_dev}:{st.st_ino}:{st.st_mtime_ns}"


def move_noreplace(src: int, dst: int, name: str) -> None:
    """Use the same Linux guarantee as pc_trash.move_noreplace, including on rollback."""
    try:
        move = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise OSError(errno.ENOTSUP, "atomic no-replace rename unavailable") from exc
    raw = os.fsencode(name)
    if move(src, raw, dst, raw, 1) != 0:  # RENAME_NOREPLACE
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), name)


class Unusable(Exception):
    """Present but unsafe metadata is never a reason to delete by suffix alone."""


def read_owned(dfd: int, name: str, before: os.stat_result) -> str:
    if not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid():
        raise Unusable("not a regular file owned by you")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    with os.fdopen(fd, "rb") as stream:
        if identity(os.fstat(fd)) != identity(before):
            raise Unusable("changed while opening")
        data = stream.read(65537)
        if len(data) > 65536:
            raise Unusable("metadata larger than 64 KiB")
        if identity(os.fstat(fd)) != identity(before):
            raise Unusable("changed during read")
    return data.decode("utf-8", errors="replace")


def deletion_epoch(name: str, info: str) -> int | None:
    """Use the later trustworthy time. A move preserves mtime, so never age a payload by it."""
    times = []
    date = re.search(r"^DeletionDate=(.*)$", info, re.MULTILINE)
    if date and DATE.fullmatch(date[1]):
        with suppress(ValueError, OverflowError, OSError):
            times.append(datetime.fromisoformat(date[1]).timestamp())
    suffix = STAMP.search(name)
    if suffix:
        with suppress(ValueError, OverflowError, OSError):
            times.append(
                datetime.strptime(suffix[1] + suffix[2], "%Y%m%dT%H%M%S%z").timestamp()
            )
    return max((int(t) for t in times if t >= MIN_EPOCH), default=None)


def mounted_at_or_under(name: str, dfd: int) -> bool:
    """True when a mount point is the entry or lies inside it (a volume or a same-filesystem bind mount: st_dev cannot see
    those). A missing or unreadable mount table counts as mounted: refuse rather than guess."""
    try:
        base = (
            os.fsencode(os.readlink(f"/proc/self/fd/{dfd}")) + b"/" + os.fsencode(name)
        )
        with open(
            "/proc/self/mountinfo", "rb"
        ) as fh:  # bytes: a non-UTF-8 mount path must still compare exactly
            for line in fh:
                point = re.sub(
                    rb"\\([0-7]{3})",
                    lambda m: bytes([int(m.group(1), 8)]),
                    line.split()[4],
                )
                if point == base or point.startswith(base + b"/"):
                    return True
    except (OSError, IndexError):
        return True  # no /proc or an unreadable table: refuse rather than guess
    return False


def prepare_tree(name: str, top: os.stat_result, dfd: int) -> bool:
    """False when the tree crosses onto another filesystem (a bind mount or volume: rmtree has no mount boundary) or a
    subtree cannot be inspected (rmtree would then stop half way). Directories of ours without owner rwx (read-only
    build trees) get it so rmtree does not stop half way either."""
    unreadable = []
    for _root, _dirs, _files, child in os.fwalk(
        name, dir_fd=dfd, follow_symlinks=False, onerror=unreadable.append
    ):
        here = os.fstat(child)
        if here.st_dev != top.st_dev:
            return False
        if here.st_uid == os.getuid() and here.st_mode & 0o700 != 0o700:
            os.fchmod(child, stat.S_IMODE(here.st_mode) | 0o700)
    return not unreadable


def directory(stack: ExitStack, name: str, parent: int | None = None) -> int | None:
    """Only the user's data directory may itself be a symlink."""
    label = "data directory" if parent is None else name
    try:
        fd = os.open(
            name, DIR if parent is not None else DIR & ~os.O_NOFOLLOW, dir_fd=parent
        )
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise OSError(f"cannot open {label}: {exc.strerror}") from exc
    stack.callback(os.close, fd)
    if os.fstat(fd).st_uid != os.getuid() or not os.access(".", os.X_OK, dir_fd=fd):
        raise PermissionError(f"{label} must be an accessible directory owned by you")
    return fd


class Trash:
    def __init__(
        self, stack: ExitStack, root: int, files: int, info: int | None, mode: str
    ):
        self.stack = stack
        self.root = root
        self.files = files
        self.info = info
        self.mode = mode
        self.failed = False
        self.stage: tuple[int, int] | None = None
        self.now = time.time()
        if self.now < 1_700_000_000:
            raise ValueError(
                "system clock before November 2023, refusing to calculate ages"
            )
        days = os.environ.get("DOTFILES_TRASH_RETENTION_DAYS", "")
        if not re.fullmatch(r"[1-9][0-9]{0,4}", days) or int(days) > 36500:
            raise ValueError(
                "DOTFILES_TRASH_RETENTION_DAYS must be an integer from 1 to 36500"
            )
        self.days = int(days) + (2 if mode == "check" else 0)
        self.cutoff = self.now - self.days * DAY

    def staging(self, *, create: bool) -> tuple[int, int] | None:
        if self.stage is not None:
            return self.stage
        if create:
            with suppress(FileExistsError):
                os.mkdir(STAGE, 0o700, dir_fd=self.root)
        folder = directory(self.stack, STAGE, self.root)
        if folder is None:
            return None
        if set(os.listdir(folder)) - {"payload", "meta"}:
            raise ValueError(
                f"unexpected content in Trash/{STAGE}, inspect it manually"
            )
        for sub in ("payload", "meta"):
            if create:
                with suppress(FileExistsError):
                    os.mkdir(sub, 0o700, dir_fd=folder)
        payload = directory(self.stack, "payload", folder)
        meta = directory(self.stack, "meta", folder)
        if payload is None or meta is None:
            if any(fd is not None and os.listdir(fd) for fd in (payload, meta)):
                raise ValueError(
                    f"incomplete Trash/{STAGE} with leftover entries, inspect it manually"
                )
            return None
        if any(
            os.fstat(fd).st_dev != os.fstat(self.files).st_dev
            for fd in (folder, payload, meta)
        ):
            raise ValueError(
                f"Trash/{STAGE} must be on the same filesystem as Trash/files"
            )
        self.stage = payload, meta
        return self.stage

    def scan(
        self, dfd: int, label: str, visit: Callable[[str, os.stat_result], None]
    ) -> None:
        for name in sorted(os.listdir(dfd)):
            try:
                item = lookup(dfd, name)
                if item is None:
                    continue
                if item.st_uid != os.getuid():
                    raise Unusable("not owned by you")
                visit(name, item)
            except Unusable as exc:
                sys.stderr.write(
                    f"WARN trash-retention: {label}/{name}: {exc}, left in place\n"
                )
            except (OSError, ValueError) as exc:
                fail(f"{label}/{name}: {exc}")
                self.failed = True

    def expired(self, where: str, epoch: int) -> bool:
        if epoch >= self.cutoff:
            return False
        if self.mode == "check":
            raise ValueError(f"older than {self.days} days")
        if self.mode == "dry-run":
            sys.stdout.write(f"WOULD REMOVE {where} (older than {self.days} days)\n")
            return False
        return True

    @staticmethod
    def read_claim(meta: int, name: str) -> tuple[str, str, int]:
        st = lookup(meta, name)
        if st is None:
            raise ValueError("no recovery record, inspect staging manually")
        match = CLAIM.fullmatch(read_owned(meta, name, st))
        if not match or int(match[3]) < MIN_EPOCH:
            raise ValueError("invalid recovery record, inspect staging manually")
        return match[1], match[2], int(match[3])

    def live(self, name: str, item: os.stat_result) -> None:
        record = name + ".trashinfo"
        before = lookup(self.info, record)
        data = (
            read_owned(self.info, record, before)
            if self.info is not None and before is not None
            else ""
        )
        epoch = deletion_epoch(name, data)
        if epoch is None:
            raise Unusable("no deletion date")
        if not self.expired(f"Trash/files/{name}", epoch):
            return
        stage = self.staging(create=True)
        if stage is None:
            raise ValueError("cannot open staging")
        payload, meta = stage
        if lookup(payload, name) is not None:
            raise ValueError("another entry with this name is already staged")
        # Keep the original .trashinfo reservation in place. Never copy paths
        # from it. A crash before the move leaves only an unused claim.
        claim = name + ".claim"
        fd = os.open(claim, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=meta)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                stream.write(f"v1 {identity(item)} {identity(before)} {epoch}\n")
                stream.flush()
                os.fsync(fd)
            os.fsync(meta)
            if identity(lookup(self.files, name)) != identity(item) or identity(
                lookup(self.info, record)
            ) != identity(before):
                raise Unusable("changed before staging")
            move_noreplace(self.files, payload, name)
        except (OSError, Unusable):
            os.unlink(claim, dir_fd=meta)
            raise
        current = lookup(payload, name)
        if current is None:
            raise ValueError("payload vanished during staging")
        if identity(current) != identity(item) or identity(
            lookup(self.info, record)
        ) != identity(before):
            # Invalidate the stale authorization before attempting rollback.
            # A competing trash operation may win the live name at any moment.
            os.unlink(claim, dir_fd=meta)
            try:
                move_noreplace(payload, self.files, name)
            except OSError as exc:
                raise ValueError(
                    f"rollback failed ({exc}), left in Trash/{STAGE}/payload/{name}"
                ) from exc
            raise ValueError(
                "entry or deletion record changed, put back in Trash/files"
            )
        self.remove(name, current, identity(before))

    def remove(self, name: str, item: os.stat_result, info_id: str) -> None:
        assert self.stage is not None
        payload, meta = self.stage
        if identity(lookup(payload, name)) != identity(item):
            raise ValueError("changed in staging, left in place")
        if stat.S_ISDIR(item.st_mode):
            if mounted_at_or_under(name, payload) or not prepare_tree(
                name, item, payload
            ):
                raise ValueError(
                    f"mount or unreadable tree, left in Trash/{STAGE}/payload/{name}"
                )
            shutil.rmtree(name, dir_fd=payload)
        else:
            os.unlink(name, dir_fd=payload)
        # A later same-name entry owns its own record. Never unlink it.
        record = name + ".trashinfo"
        if (
            self.info is not None
            and info_id != "-"
            and lookup(self.files, name) is None
            and identity(lookup(self.info, record)) == info_id
        ):
            self.retire_info(record, info_id)
        os.unlink(name + ".claim", dir_fd=meta)
        sys.stdout.write(f"REMOVED Trash entry: {name}\n")

    def retire_info(self, record: str, expected: str) -> None:
        """Never unlink a live name, even when cleaning up an orphan."""
        assert self.info is not None
        stage = self.staging(create=True)
        if stage is None:
            raise ValueError("cannot open staging")
        meta = stage[1]
        move_noreplace(self.info, meta, record)
        if identity(lookup(meta, record)) != expected:
            try:
                move_noreplace(meta, self.info, record)
            except OSError as exc:
                raise ValueError(
                    f"record rollback failed ({exc}), left in Trash/{STAGE}/meta/{record}"
                ) from exc
            raise ValueError("record changed during cleanup, put back in Trash/info")
        os.unlink(record, dir_fd=meta)

    def recover(self, name: str, item: os.stat_result) -> None:
        assert self.stage is not None
        selected, info_id, epoch = self.read_claim(self.stage[1], name + ".claim")
        if identity(item) != selected:
            raise ValueError(
                "staged identity differs from recovery record, left in place"
            )
        # Do not borrow a later entry's date. If there is no later payload,
        # a changed record could instead mean this one was freshly re-trashed.
        if (
            lookup(self.files, name) is None
            and identity(lookup(self.info, name + ".trashinfo")) != info_id
        ):
            raise ValueError("deletion record changed during staging, inspect manually")
        if self.expired(f"Trash/{STAGE}/payload/{name}", epoch):
            self.remove(name, item, info_id)

    def unused_claim(self, name: str, item: os.stat_result) -> None:
        assert self.stage is not None
        payload, meta = self.stage
        if not name.endswith(".claim") or name == ".claim":
            raise ValueError("unrecognized staging record, inspect manually")
        if lookup(payload, name.removesuffix(".claim")) is not None:
            return
        self.read_claim(meta, name)
        if self.mode == "apply" and identity(lookup(meta, name)) == identity(item):
            os.unlink(name, dir_fd=meta)

    def orphan(self, name: str, item: os.stat_result) -> None:
        assert self.info is not None
        stem = name.removesuffix(".trashinfo")
        if stem in ("", ".", "..", name) or lookup(self.files, stem) is not None:
            return
        if self.stage is not None and lookup(self.stage[0], stem) is not None:
            return
        data = read_owned(self.info, name, item)
        epoch = max(deletion_epoch(stem, data) or 0, int(item.st_mtime))
        if not self.expired(f"Trash/info/{name}", epoch):
            return
        if (
            identity(lookup(self.info, name)) == identity(item)
            and lookup(self.files, stem) is None
        ):
            self.retire_info(name, identity(item))
            sys.stdout.write(f"REMOVED orphan Trash info: {name}\n")

    def run(self) -> int:
        if self.mode == "apply":
            if not shutil.rmtree.avoids_symlink_attacks:
                raise ValueError("symlink-safe rmtree required")
            fcntl.flock(self.root, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stage = self.staging(create=False)
        if stage:
            payload, meta = stage
            if self.mode == "check":
                if os.listdir(payload) or os.listdir(meta):
                    raise ValueError(
                        f"Trash/{STAGE} contains unfinished work, inspect before retrying"
                    )
            else:
                self.scan(payload, f"Trash/{STAGE}/payload", self.recover)
                self.scan(meta, f"Trash/{STAGE}/meta", self.unused_claim)
        self.scan(self.files, "Trash/files", self.live)
        if self.info is not None and self.mode != "check":
            self.scan(self.info, "Trash/info", self.orphan)
        return int(self.failed)


def main() -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    group = parser.add_mutually_exclusive_group(required=True)
    for action in ("apply", "check", "dry-run"):
        group.add_argument(
            "--" + action, action="store_const", dest="mode", const=action
        )
    mode = parser.parse_args().mode
    if sys.platform != "linux":
        raise ValueError("only Linux freedesktop Trash is supported")
    home = os.environ.get("HOME", "")
    if not os.path.isabs(home):
        raise ValueError("an absolute HOME is required")
    with ExitStack() as stack:
        # pc:trash always writes here, regardless of XDG_DATA_HOME.
        data = directory(stack, os.path.join(home, ".local", "share"))
        root = directory(stack, "Trash", data) if data is not None else None
        if root is None:
            return 0
        info = directory(stack, "info", root)
        files = directory(stack, "files", root)
        if files is None:
            if lookup(root, STAGE) is not None:
                raise ValueError("Trash/files missing with staging present")
            return 0
        return Trash(stack, root, files, info, mode).run()


if __name__ == "__main__":
    for output in (sys.stdout, sys.stderr):
        if isinstance(output, TextIOWrapper):
            output.reconfigure(errors="backslashreplace")
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        fail(str(error))
        sys.exit(1)
