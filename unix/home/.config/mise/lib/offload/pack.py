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

LEFT_OUT = ("folder", "kind", "link", "name", "size")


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
                if "*" in pattern and skip(entry.name):
                    states["folder"] += entry.is_dir(follow_symlinks=False)
                    continue
                if entry.is_symlink():
                    states["symlink"] += 1
                elif entry.is_dir(follow_symlinks=False):
                    yield from roots(path / entry.name, tail, skip, states, fd)
    finally:
        os.close(fd)


def load(path, st, fd=None):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    name = path if fd is None else path.name
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as f:
        # Finish the bounded read before writing a streaming tar header.
        data = f.read(st.st_size)
        if len(data) != st.st_size:
            raise OSError("short plan read")
        yield path, st, io.BytesIO(data)
        end = os.fstat(f.fileno())
        if (st.st_ctime_ns, st.st_ino, st.st_dev) != (
            end.st_ctime_ns,
            end.st_ino,
            end.st_dev,
        ):
            sys.exit("plan changed while reading")


def sources(base, spec, rules, states):
    def fail(error):
        raise error

    skip_root = re.compile(rules["exclude_roots"], re.I).search
    exclude = re.compile(rules["exclude"], re.I).fullmatch
    known = {row["name"] for row in rules["known"]}
    parts = list(Path(spec).parts)
    planning = parts[-1] == ".planning"
    include = re.compile(rules["include" if planning else "notes"], re.I)
    # A plan may be called tools or src. Those names mean build trees only in scratch.
    skip = skip_root if planning else re.compile(rules["exclude_dirs"], re.I).search
    if parts[0].startswith("$"):
        base = Path(os.environ.get(parts.pop(0)[1:], ""))
        if not base.is_absolute():
            return
    try:
        if base.resolve() != base:
            states["symlink"] += 1
            return
        seen, linked = Counter(), {}
        for root, directory in roots(base, parts, skip_root, states):
            states["empty"] += 1
            for folder, dirs, files, fd in os.fwalk(dir_fd=directory, onerror=fail):
                if ".git" in dirs or ".git" in files:
                    states["git root refused" if folder == "." else "folder"] += 1
                    dirs.clear()
                    continue
                for name in dirs[:]:
                    if skip(name):
                        states["folder"] += 1
                        dirs.remove(name)
                    elif stat.S_ISLNK(os.lstat(name, dir_fd=fd).st_mode):
                        states["link"] += 1  # os.fwalk lists it but never enters it.
                for name in files:
                    path = Path(root, folder, name)
                    note = include.search(name)
                    try:
                        st = os.lstat(name, dir_fd=fd)
                    except FileNotFoundError:
                        if note:
                            raise
                        continue  # Lock and temporary files come and go.
                    inode = (st.st_dev, st.st_ino)
                    if st.st_nlink != 1 and not exclude(name):
                        seen[inode] += 1
                    if not note:
                        states["kind"] += 1
                        continue
                    regular = stat.S_ISREG(st.st_mode)
                    if exclude(name) or not regular or st.st_size > rules["max_bytes"]:
                        reason = (
                            "name" if exclude(name) else "size" if regular else "link"
                        )
                        states[reason] += 1
                        # Raw data can be huge. A hand-written note never is.
                        raw = reason == "size" and name.lower().endswith(
                            (".tsv", ".txt")
                        )
                        states[f"new-{reason}"] += not raw and name not in known
                        continue
                    if st.st_nlink != 1:
                        linked.setdefault(inode, []).append((path, st))
                        continue
                    yield from load(path, st, fd)
        for inode, notes in linked.items():
            # A name outside the source could be a foreign file. Otherwise save it once.
            path, st = notes[0]
            states["link"] += len(notes)
            if seen[inode] != st.st_nlink:
                states["new-link"] += len(notes)
                continue
            states["link"] -= 1
            yield from load(path, st)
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
            # "new": a note of an allowed kind that the policy does not declare as known.
            reasons = [*LEFT_OUT, *(f"new-{s}" for s in LEFT_OUT)]
            left = "".join(f" {s}={states[s]}" for s in reasons if states[s])
            note += f" (left out:{left})" if left else ""
            sys.stderr.write(f"plan source {spec}: {label}{state}{note}\n")
    if not count:
        sys.exit("no plan files found")
    if failed:
        sys.exit("incomplete plan sources")


if __name__ == "__main__":
    host = sys.argv[1]
    base = Path.home() if host == "mac" else Path("/plans")
    pack(base, json.loads(sys.argv[2]), host, sys.stdout.buffer)
