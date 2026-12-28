"""Check the ownership and writability of every component used to reach system mise."""

import os
import shutil
import stat
import sys
from pathlib import Path


def inspect_path(path: Path) -> None:
    """Follow each link before interpreting '..'. resolve() would hide intervening directories."""
    pending = list(reversed(path.absolute().parts))
    current = Path("/")
    links = 0
    while pending:
        part = pending.pop()
        current = current.parent if part == ".." else current / part
        info = current.lstat()
        link = stat.S_ISLNK(info.st_mode)
        if not link and os.access(current, os.W_OK):
            raise ValueError(f"writable by this account: {current}")
        if info.st_uid != 0:
            raise ValueError(f"{current} is owned by uid {info.st_uid}, not root")
        if link:
            links += 1
            if links > 40:
                raise ValueError(f"too many symbolic links at {current}")
            pending.extend(reversed(current.readlink().parts))
            current = current.parent
        elif pending and not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"not a directory: {current}")
    if not stat.S_ISREG(info.st_mode) or not os.access(current, os.X_OK):
        raise ValueError(f"not an executable file: {current}")


def main() -> int:
    canary = os.environ.get("DOTFILES_DOCTOR_CANARY") == "1"
    if os.environ.get("CI") and not canary:
        sys.stdout.write(
            "SKIP mise-sanctioned-path: CI runs the mise jdx/mise-action installs\n"
        )
        return 0
    want = Path("/usr/local/bin/mise")
    home = Path.cwd() / "home" if canary else Path.home()
    got = shutil.which("mise", path=str(Path.cwd() / "bin") if canary else None)
    errors = []
    if got != str(want):
        errors.append(
            f"mise resolves to {got or 'nothing'}, not {want}. Install with host:mise-install "
            "(pc:up and vm:up send the same task; images copy the same mise)."
        )
    try:
        inspect_path(Path.cwd() / "bin/mise" if canary else want)
    except (OSError, ValueError) as exc:
        errors.append(str(exc))
    if os.path.lexists(home / ".local/bin/mise"):
        errors.append(
            "a user-scope ~/.local/bin/mise is left over; remove it and its packslip user state"
        )
    for error in errors:
        sys.stderr.write(f"mise-sanctioned-path: {error}\n")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
