"""Run with stdlib Python on the Mac or in a read-only view of pc build volumes."""

import glob
import json
import os
import re
import stat
import sys
import tarfile
from pathlib import Path


def sources(base, patterns, skip):
    for spec in patterns:
        for match in glob.iglob(os.path.expandvars(spec), root_dir=base):
            root = base / match
            if root.resolve() != root or any(skip(p) for p in root.parts[-3:]):
                continue
            for folder, dirs, files, fd in os.fwalk(
                root, onerror=lambda e: sys.exit(e.strerror)
            ):
                if ".git" in dirs or ".git" in files:
                    dirs.clear()
                    continue
                dirs[:] = [d for d in dirs if not skip(d)]
                for name in files:
                    if not skip(name):
                        yield Path(folder, name), fd


def pack(base, rules, host, output):
    skip = re.compile(rules["exclude"], re.I).search
    include = re.compile(rules["include"], re.I).search
    count = 0
    with tarfile.open(fileobj=output, mode="w|zst") as tar:
        for path, fd in sources(base, rules[host], skip):
            if not include(path.name):
                continue
            st = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            regular = stat.S_ISREG(st.st_mode) and st.st_nlink == 1
            if not regular or st.st_size > rules["max_bytes"]:
                continue
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(path.name, flags, dir_fd=fd), "rb") as f:
                if path.is_relative_to(base):
                    name = path.relative_to(base)
                else:
                    root = os.environ["DOTFILES_DEV_ROOT"]
                    name = Path("dev") / path.relative_to(root)
                item = tarfile.TarInfo(str(name))
                item.size, item.mtime = st.st_size, int(st.st_mtime)
                tar.addfile(item, f)
                end = os.fstat(f.fileno())
                if st.st_ctime_ns != end.st_ctime_ns or st.st_ino != end.st_ino:
                    sys.exit("plan changed while reading")
                count += 1
    if not count:
        sys.exit("no plan files found")


if __name__ == "__main__":
    host = sys.argv[1]
    base = Path.home() if host == "mac" else Path("/plans")
    pack(base, json.loads(sys.argv[2]), host, sys.stdout.buffer)
