"""Bounded review metadata reader, also run verbatim by the guest's system Python."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from pathlib import Path

REQUEST = re.compile(r"([\w.-]+)-[a-f0-9]{8}")
REQUESTER = re.compile(r"(?:(?:mac|pc)/)?[\w.-]{1,128}")


def review_queue() -> Path:
    return Path.home() / "dev/tmp/agy-review-queue"


def requester(path: Path) -> str:
    # A D24 result has no tab. Only its matching request can identify the
    # requester. Never return a brief, a verdict, a worktree or a guessed slug.
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("Unexpected request type")
        try:
            payload = json.loads(stream.read(1024 * 1024))
        except (ValueError, RecursionError):
            return ""
    tab = payload.get("requester_tab") if isinstance(payload, dict) else None
    return tab if isinstance(tab, str) and REQUESTER.fullmatch(tab) else ""


def queue_entries(queue: Path) -> dict[str, tuple[int, int, str]]:
    files = {}
    for path in queue.iterdir():
        if not path.name.endswith(".json") or ".withdrawn" in path.name:
            continue
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or not re.fullmatch(
            r"[\w.-]+\.json", path.name
        ):
            raise OSError("Unexpected review queue entry")
        files[path.name] = (info.st_ino, info.st_mtime_ns, "")
    for name, (inode, when, _) in files.items():
        base = name[:-5].partition(".claimed-")[0]
        if REQUEST.fullmatch(base) and base + ".result.json" in files:
            files[name] = (inode, when, requester(queue / name))
    return files


if __name__ == "__main__":
    directory = review_queue()
    try:
        directory.stat()
    except FileNotFoundError:
        sys.exit(0)  # A new guest may have no queue.
    try:
        entries = queue_entries(directory)
    except FileNotFoundError:
        sys.exit(75)  # A claim renamed an entry mid-scan.
    for filename, metadata in entries.items():
        sys.stdout.write("\t".join((filename, *map(str, metadata))) + "\0")
