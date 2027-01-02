"""Owner command, separate from the scheduled task. Never log subprocess output."""

import binascii
import ctypes
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from contextlib import suppress
from pathlib import Path


def read(*args, key=b""):
    return subprocess.run(args, input=key, capture_output=True, check=True).stdout


def identity(raw):
    for decode in (bytes.strip, binascii.unhexlify, binascii.a2b_base64):
        with suppress(ValueError):
            if match := re.search(rb"AGE-SECRET-KEY-[A-Z0-9-]+", decode(raw.strip())):
                return match[0] + b"\n"
    raise ValueError


def publish(stage, destination):
    # Plain rename may silently replace an existing empty directory.
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(stage), os.fsencode(destination)
    if sys.platform == "darwin":
        result = libc.renamex_np(src, dst, 4)  # RENAME_EXCL
    else:
        result = libc.renameat2(-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
    if result:
        raise OSError(ctypes.get_errno(), "cannot publish restore")


def restore(mode, archive, *selection):
    if (mode, len(selection)) not in {("check", 0), ("list", 0), ("restore", 2)}:
        raise ValueError
    policy = Path(__file__).resolve().parents[2] / "assets/offload-policy.json"
    recipient = json.loads(policy.read_bytes())["age_recipient"]
    if sys.stdin.isatty():
        if sys.platform != "darwin" or "SSH_CONNECTION" in os.environ:
            raise ValueError
        command = "/usr/bin/security find-generic-password -s dotfiles-fnox"
        key = identity(read(*command.split(), "-a", "AGE_PRIVATE_KEY", "-w"))
    else:
        key = identity(sys.stdin.buffer.read())
    if read("age-keygen", "-y", key=key).strip() != recipient.encode():
        raise ValueError
    data = read("age", "-d", "-i", "-", "--", archive, key=key)
    if selection:
        destination = Path(selection[1])
        with tempfile.TemporaryDirectory(
            dir=destination.parent, prefix=".restore-"
        ) as stage:
            count = extract(data, mode, selection[0], stage)
            publish(stage, destination)
    else:
        count = extract(data, mode)
    sys.stdout.write(f"{count} files OK\n")


def extract(data, mode, member=None, stage=None):
    count = 0
    with tarfile.open(None, "r:zst", io.BytesIO(data), errorlevel=2) as tar:
        for item in tar:
            name = Path(item.name)
            if not item.isfile() or name.is_absolute() or ".." in name.parts:
                raise ValueError
            if member is not None and not name.is_relative_to(member):
                continue
            if stage is not None:
                tar.extract(item, stage, filter="data")
            elif mode == "list":
                sys.stdout.write(json.dumps(item.name) + "\n")
            else:
                stream = tar.extractfile(item)
                assert stream is not None  # Only regular files reach this branch.
                stream.read()
            count += 1
        # tarfile takes a damaged later header for the end. Only zeros may follow.
        raw = tar.fileobj
        assert raw is not None  # Open for reading.
        raw.seek(tar.offset)
        if raw.read(1024) != bytes(1024):
            raise ValueError
        if any(map(any, iter(lambda: raw.read(1 << 20), b""))):
            raise ValueError
    if not count:
        raise ValueError
    return count


if __name__ == "__main__":
    try:
        restore(*sys.argv[1:])
    except Exception:
        sys.exit("Restore failed")
