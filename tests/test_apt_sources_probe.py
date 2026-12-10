"""apt-sources.sh --probe-cache: the in-build reachability self-check."""

from __future__ import annotations

import socket
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "unix/home/.config/mise/assets/container/apt-sources.sh"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *args], capture_output=True, text=True, check=False
    )


def test_probe_cache_refuses_a_closed_port() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    done = _run("--probe-cache", f"http://127.0.0.1:{port}")
    assert done.returncode == 1
    assert "unreachable" in done.stderr


def test_probe_cache_accepts_an_open_port() -> None:
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        done = _run("--probe-cache", f"http://127.0.0.1:{port}")
    assert done.returncode == 0
    assert "answers" in done.stderr


def test_probe_cache_requires_one_url() -> None:
    done = _run("--probe-cache")
    assert done.returncode == 2
    assert "usage" in done.stderr


def test_probe_cache_refuses_a_malformed_url() -> None:
    done = _run("--probe-cache", "not-a-url")
    assert done.returncode == 1
    assert "unreachable" in done.stderr
