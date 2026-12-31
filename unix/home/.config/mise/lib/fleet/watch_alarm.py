"""One acknowledged line per finding to the lead's foreground Monitor."""

from __future__ import annotations

import os
import re
import select
import socket
import subprocess
import sys
from contextlib import contextmanager, suppress
from pathlib import Path

from filelock import FileLock

_SOCKET = "lead.sock"
_LINE = re.compile(rb"[ -~]{1,512}")
_TIMEOUT = 2
_CONFIRM = 10
# Without keepalives the Mac would wait for a pc that is gone.
_SSH = (
    *("ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"),
    *("-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", "pc"),
    'cd "$(git -C "$(dirname "$(realpath "$HOME/.local/bin/dotfiles-sanctioned")")"'
    ' rev-parse --show-toplevel)"'
    " && exec /usr/local/bin/mise run -q fleet:watch --listen-confirmed",
)


def send(directory: Path, line: str) -> bool:
    """Return true only after the listener handed this line to the lead's Monitor."""
    if (
        not line.strip()
        or not line.isascii()
        or not _LINE.fullmatch(line.encode("ascii"))
    ):
        return False
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(_TIMEOUT)
            client.connect(str(directory / _SOCKET))
            client.sendall(line.encode("ascii"))
            client.shutdown(socket.SHUT_WR)
            client.settimeout(_CONFIRM + _TIMEOUT)
            return client.recv(1) == b"+"
    except OSError:
        return False


@contextmanager
def receiver(directory: Path):
    """Only the lead can hold the listener lock. A killed Monitor may leave a socket."""
    path = directory / _SOCKET
    with (
        FileLock(directory / "lead.lock", timeout=0),
        socket.socket(socket.AF_UNIX) as server,
    ):
        if path.is_socket():
            path.unlink()
        server.bind(str(path))
        try:
            path.chmod(0o600)
            server.listen()
            yield server
        finally:
            path.unlink(missing_ok=True)


def confirmed() -> bool:
    ready = select.select([sys.stdin], [], [], _CONFIRM)[0]
    return bool(ready) and os.read(sys.stdin.fileno(), 1) == b"+"


def forward(server: socket.socket, confirm: bool = False) -> bool:
    """Return false when the Mac did not confirm the line."""
    with server.accept()[0] as client:
        client.settimeout(_TIMEOUT)
        try:
            with client.makefile("rb") as stream:
                data = stream.read(513)
        except OSError:
            return True
        if not data.strip() or not _LINE.fullmatch(data):
            return True
        # A closed output pipe stops the listener, without acknowledging the line.
        sys.stdout.write(data.decode("ascii") + "\n")
        sys.stdout.flush()
        if confirm and not confirmed():
            return False
        with suppress(OSError):
            client.sendall(b"+")
    return True


def listen(directory: Path, confirm: bool = False) -> bool:
    """Run in the lead's session until nobody reads the output any more.

    A Monitor on another host ends only its ssh. The listener there gets no signal, and
    would keep the lock from the next one.

    ssh also takes a line when the Mac is gone. With *confirm* a line counts only after a
    `+` on stdin. Without it the listener ends and returns false, so that a late `+` cannot
    confirm the next line. The next scan sends the line again.
    """
    with receiver(directory) as server:
        events = select.poll()
        events.register(server, select.POLLIN)
        events.register(sys.stdout, select.POLLHUP)
        if confirm:
            events.register(sys.stdin, select.POLLIN)
        while {fd for fd, _ in events.poll()} == {server.fileno()}:
            if not forward(server, confirm):
                return False
    return True


def listen_pc() -> int:
    """Run in the lead's session on the Mac. Confirm each line of pc after printing it."""
    pipe = subprocess.PIPE
    with subprocess.Popen(_SSH, stdin=pipe, stdout=pipe, bufsize=0) as pc:
        assert pc.stdin and pc.stdout
        events = select.poll()
        events.register(pc.stdout, select.POLLIN)
        events.register(sys.stdout, select.POLLHUP)
        while {fd for fd, _ in events.poll()} == {pc.stdout.fileno()}:
            if not (line := pc.stdout.readline()):
                break
            sys.stdout.write(line.decode("ascii", "replace"))
            sys.stdout.flush()
            with suppress(BrokenPipeError):  # The loop ends when pc's listener is gone.
                os.write(pc.stdin.fileno(), b"+")
    # The Monitor shows this line, so an unreachable pc never looks like a quiet one.
    sys.stdout.write(f"ERROR the listener on pc ended with exit code {pc.returncode}\n")
    return 1
