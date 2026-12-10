"""apt-sources.sh --probe-cache: the in-build reachability self-check."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "unix/home/.config/mise/assets/container/apt-sources.sh"


def _run(
    *args: str, env: dict[str, str] | None = None, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    merged = {**os.environ, **env} if env is not None else None
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
        env=merged,
        cwd=cwd,
    )


def test_probe_cache_refuses_a_closed_port() -> None:
    # Keep the port bound (but not listening) while probing: nobody else can grab
    # it in between, and a connect to a bound-but-not-listening port is refused.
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


def test_probe_cache_defaults_to_port_80_without_a_port() -> None:
    with socket.socket() as server:
        try:
            server.bind(("127.0.0.1", 80))
        except OSError:
            pytest.skip("binding port 80 needs privileges this runner does not have")
        server.listen(1)
        done = _run("--probe-cache", "http://127.0.0.1")
    assert done.returncode == 0
    assert "answers" in done.stderr


def test_probe_cache_without_timeout_still_bounds_the_connect(tmp_path: Path) -> None:
    # A PATH with bash+sleep but no timeout(1): the watchdog must bound the probe
    # instead of blocking until the kernel connect timeout.
    bash = shutil.which("bash")
    sleep = shutil.which("sleep")
    if bash is None or sleep is None:
        pytest.skip("bash/sleep not available to simulate a PATH without timeout")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "bash").symlink_to(bash)
    (bindir / "sleep").symlink_to(sleep)
    started = time.monotonic()
    done = _run("--probe-cache", "http://192.0.2.1:3142", env={"PATH": str(bindir)})
    elapsed = time.monotonic() - started
    assert done.returncode == 1
    assert "unreachable" in done.stderr
    assert elapsed < 20


def test_probe_cache_never_interpolates_the_host_into_a_shell_string(
    tmp_path: Path,
) -> None:
    # A host carrying shell syntax must be treated as a (nonsense) hostname for
    # /dev/tcp, never executed: host/port reach bash -c as arguments only.
    marker = "pwned_probe"
    done = _run(
        "--probe-cache",
        f"http://$(touch${{IFS}}{marker})",
        cwd=tmp_path,
    )
    assert done.returncode == 1
    assert not (tmp_path / marker).exists()


def test_probe_cache_never_prints_url_userinfo() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        done = _run("--probe-cache", f"http://user:s3cr3t-value@127.0.0.1:{port}")
    assert done.returncode == 1
    assert "unreachable" in done.stderr
    assert "s3cr3t-value" not in done.stderr
    assert "user:" not in done.stderr


def test_probe_cache_requires_one_url() -> None:
    done = _run("--probe-cache")
    assert done.returncode == 2
    assert "usage" in done.stderr


def test_probe_cache_refuses_a_malformed_url() -> None:
    done = _run("--probe-cache", "not-a-url")
    assert done.returncode == 1
    assert "unreachable" in done.stderr
