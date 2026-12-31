"""One acknowledged line per finding to the lead's foreground Monitor."""

from __future__ import annotations

import re
import select
import socket
import sys
from contextlib import contextmanager, suppress
from pathlib import Path

from filelock import FileLock

_SOCKET = "lead.sock"
_LINE = re.compile(rb"[ -~]{1,512}")
_TIMEOUT = 2


def send(directory: Path, line: str) -> bool:
    """Return true only after the listener flushed this line to its stdout."""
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


def forward(server: socket.socket) -> None:
    with server.accept()[0] as client:
        client.settimeout(_TIMEOUT)
        try:
            with client.makefile("rb") as stream:
                data = stream.read(513)
        except OSError:
            return
        if not data.strip() or not _LINE.fullmatch(data):
            return
        # A closed output pipe stops the listener, without acknowledging the line.
        sys.stdout.write(data.decode("ascii") + "\n")
        sys.stdout.flush()
        with suppress(OSError):
            client.sendall(b"+")


def listen(directory: Path) -> None:
    """Run in the lead's session until nobody reads the output any more.

    A Monitor on another host ends only its ssh. The listener there gets no signal, and
    would keep the lock from the next one.
    """
    with receiver(directory) as server:
        events = select.poll()
        events.register(server, select.POLLIN)
        events.register(sys.stdout, select.POLLHUP)
        while {fd for fd, _ in events.poll()} == {server.fileno()}:
            forward(server)
