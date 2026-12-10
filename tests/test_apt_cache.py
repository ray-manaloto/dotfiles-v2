"""The pc apt cache helper: the tailnet address, and never an unreachable cache."""

from __future__ import annotations

import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
LIB = REPO_ROOT / "tasks/lib/apt-cache.sh"


def _run(tmp_path: Path, *, healthy: bool) -> subprocess.CompletedProcess[str]:
    tools = tmp_path / "bin"
    tools.mkdir()
    log = tmp_path / "curl.log"
    curl = tools / "curl"
    curl.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\nexit {0 if healthy else 7}\n',
        encoding="utf-8",
    )
    curl.chmod(0o755)
    return subprocess.run(
        ["bash", "-c", f'source "{LIB}"; pc_apt_cache_url'],
        capture_output=True,
        text=True,
        env={"PATH": f"{tools}:/usr/bin:/bin", "HOME": str(tmp_path)},
        check=False,
    )


def test_apt_cache_url_is_the_pc_tailnet_address(tmp_path: Path) -> None:
    done = _run(tmp_path, healthy=True)
    assert done.returncode == 0
    assert done.stdout.strip() == "http://100.123.126.7:3142"
    assert "http://100.123.126.7:3142/healthz" in (tmp_path / "curl.log").read_text()
    assert "using http://100.123.126.7:3142" in done.stderr


def test_apt_cache_url_is_empty_when_the_cache_is_unreachable(tmp_path: Path) -> None:
    done = _run(tmp_path, healthy=False)
    assert done.returncode == 0
    assert done.stdout.strip() == ""
    assert "unreachable" in done.stderr
