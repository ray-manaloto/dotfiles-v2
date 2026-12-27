"""Owner command, separate from the scheduled task. Never log subprocess output."""

import binascii
import io
import json
import os
import re
import subprocess
import sys
import tarfile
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
    count = 0
    if selection:
        Path(selection[1]).mkdir(mode=0o700)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r|zst") as tar:
        for item in tar:
            name = Path(item.name)
            if not item.isfile() or name.is_absolute() or ".." in name.parts:
                raise ValueError
            if selection and not name.is_relative_to(selection[0]):
                continue
            stream = tar.extractfile(item)
            if stream is None:
                raise ValueError
            contents = stream.read()
            if mode == "list":
                sys.stdout.write(json.dumps(item.name) + "\n")
            if selection:
                out = Path(selection[1]) / name
                out.parent.mkdir(parents=True, exist_ok=True)
                with out.open("xb") as file:
                    file.write(contents)
            count += 1
    if not count:
        raise ValueError
    sys.stdout.write(f"{count} files OK\n")


if __name__ == "__main__":
    try:
        restore(*sys.argv[1:])
    except Exception:
        sys.exit("Restore failed")
