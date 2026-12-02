"""Publish one finalized Workflow result under the owner's research scratch directory."""

import argparse
import hashlib
import json
import os
import secrets
import sys
from contextlib import ExitStack, suppress
from pathlib import Path

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def publish(result, destination):
    home = Path.home()
    relative = destination.relative_to(home / "dev/tmp/research")
    if not relative.parts or ".." in relative.parts or destination.suffix != ".md":
        raise ValueError("choose a new .md file under the research scratch directory")
    if (
        result.get("reportPath") != str(destination)
        or result.get("publication") != "pending-caller"
    ):
        raise ValueError(
            "requested destination does not match the workflow publication"
        )
    report = result.get("report")
    footer = result.get("researchChecked")
    if not isinstance(footer, str) or not footer.startswith("Research checked: "):
        raise ValueError("missing research footer")
    if (
        not isinstance(report, str)
        or report.split("\n")[-1] != footer
        or report.split("\n").count(footer) != 1
    ):
        raise ValueError("report must end with its unique research footer")
    if "unreconciled" in result.get("statuses", []):
        raise ValueError("adjudicated corrections are still pending")
    data = report.encode("utf-8")
    with ExitStack() as stack:

        def directory(name, parent=None):
            fd = os.open(name, DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        # Open each directory once without following a symlink. Use those same descriptors
        # for creation and publication; a caller cannot redirect a checked pathname.
        parent = directory(home)
        for name in ("dev", "tmp"):
            parent = directory(name, parent)
        for name in ("research", *relative.parts[:-1]):
            with suppress(FileExistsError):
                os.mkdir(name, 0o700, dir_fd=parent)
            parent = directory(name, parent)
        temp = ".publish-" + secrets.token_hex(16)
        fd = os.open(
            temp,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent,
        )
        stack.callback(os.unlink, temp, dir_fd=parent)
        with os.fdopen(fd, "w+b") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            output.seek(0)
            if output.read() != data:
                raise OSError("written report differs from the final workflow result")
            # Atomic create-only publication, including when an existing destination is a symlink.
            os.link(
                temp,
                relative.name,
                src_dir_fd=parent,
                dst_dir_fd=parent,
                follow_symlinks=False,
            )
        return {
            "publication": "saved",
            "path": str(destination),
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    try:
        json.dump(
            publish(json.load(sys.stdin), parser.parse_args().destination), sys.stdout
        )
        sys.stdout.write("\n")
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        sys.exit(f"report publication failed: {exc}")
