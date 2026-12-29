"""Run with stdlib Python on the Mac or in a read-only view of pc build volumes."""

import io
import json
import os
import re
import stat
import sys
import tarfile
from collections import Counter
from fnmatch import fnmatchcase
from pathlib import Path


def roots(path, parts, skip, states, parent=None):
    # glob silently treats permission errors as no matches, even mid-pattern.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(path if parent is None else path.name, flags, dir_fd=parent)
    except FileNotFoundError:
        if parent is None:
            return
        raise
    try:
        if not parts:
            yield path, fd
            return
        pattern, *tail = parts
        with os.scandir(fd) as entries:
            for entry in entries:
                if not fnmatchcase(entry.name, pattern):
                    continue
                if "*" in pattern and (entry.name.startswith(".") or skip(entry.name)):
                    continue
                if entry.is_symlink():
                    states["symlink"] += 1
                elif entry.is_dir(follow_symlinks=False):
                    yield from roots(path / entry.name, tail, skip, states, fd)
    finally:
        os.close(fd)


def sources(base, spec, rules, states):
    def fail(error):
        raise error

    skip_root = re.compile(rules["exclude_roots"], re.I).search
    skip = re.compile(rules["exclude_dirs"], re.I).search
    exclude = re.compile(rules["exclude"], re.I).fullmatch
    parts = list(Path(spec).parts)
    include = re.compile(
        rules["include" if parts[-1] == ".planning" else "notes"], re.I
    )
    if parts[0].startswith("$"):
        base = Path(os.environ.get(parts.pop(0)[1:], ""))
        if not base.is_absolute():
            return
    try:
        if base.resolve() != base:
            states["symlink"] += 1
            return
        for root, directory in roots(base, parts, skip_root, states):
            states["empty"] += 1
            for folder, dirs, files, fd in os.fwalk(dir_fd=directory, onerror=fail):
                if ".git" in dirs or ".git" in files:
                    if folder == ".":
                        states["git root refused"] += 1
                    dirs.clear()
                    continue
                dirs[:] = [d for d in dirs if not skip(d)]
                for name in files:
                    if not include.search(name) or exclude(name):
                        continue
                    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    if st.st_nlink != 1 or st.st_size > rules["max_bytes"]:
                        states["filtered"] += 1
                        continue
                    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as f:
                        # Finish the bounded read before writing a streaming tar header.
                        data = f.read(st.st_size)
                        if len(data) != st.st_size:
                            raise OSError("short plan read")
                        yield Path(root, folder, name), st, io.BytesIO(data)
                        end = os.fstat(f.fileno())
                        if st.st_ctime_ns != end.st_ctime_ns or st.st_ino != end.st_ino:
                            sys.exit("plan changed while reading")
    except OSError:
        states["unreadable"] += 1


def pack(base, rules, host, output):
    optional = rules.get(f"{host}_optional", [])
    failed = False
    count = 0
    with tarfile.open(fileobj=output, mode="w|zst") as tar:
        for spec in dict.fromkeys(rules[host] + optional):
            required = spec in rules[host]
            states = Counter()
            for path, st, f in sources(base, spec, rules, states):
                if path.is_relative_to(base):
                    name = path.relative_to(base)
                else:
                    root = os.environ["DOTFILES_DEV_ROOT"]
                    name = Path("dev") / path.relative_to(root)
                item = tarfile.TarInfo(str(name))
                item.size, item.mtime = st.st_size, int(st.st_mtime)
                tar.addfile(item, f)
                count += 1
                states["present"] += 1
            state = next(
                (
                    s
                    for s in ("unreadable", "git root refused", "present", "empty")
                    if s in states
                ),
                "missing",
            )
            if required and state not in ("present", "empty"):
                failed = True
            label = "" if required else "optional "
            note = " (symlink refused)" if "symlink" in states else ""
            if states["filtered"]:
                note += f" (size or link exclusions={states['filtered']})"
            sys.stderr.write(f"plan source {spec}: {label}{state}{note}\n")
    if not count:
        sys.exit("no plan files found")
    if failed:
        sys.exit("incomplete plan sources")


if __name__ == "__main__":
    host = sys.argv[1]
    base = Path.home() if host == "mac" else Path("/plans")
    pack(base, json.loads(sys.argv[2]), host, sys.stdout.buffer)
