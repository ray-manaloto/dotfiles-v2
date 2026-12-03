"""Behavioural probes for `native-status-coverage`: each probe task must really run its kind's native status argv."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOST_SERVICES = ROOT / "unix/home/.config/mise/tasks/host/services"


def _fake_bin(tmp_path: Path, system: str) -> tuple[Path, Path]:
    """A PATH dir whose `mise` logs its argv and whose `uname` reports `system`."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "argv.log"
    for name, body in (
        ("mise", f'printf "%s\\n" "$*" >> "{log}"'),
        ("uname", f"echo {system}"),
    ):
        exe = bindir / name
        exe.write_text(f"#!/bin/sh\n{body}\n")
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return bindir, log


@pytest.mark.parametrize(
    ("system", "kind_status"),
    [
        ("Darwin", "bootstrap macos launchd-agents status"),
        ("Linux", "bootstrap linux systemd-units status"),
    ],
)
@pytest.mark.parametrize("check", [False, True])
def test_host_services_runs_the_native_status_call(
    tmp_path: Path, system: str, kind_status: str, check: bool
) -> None:
    """The `launchd-agent` probe: host:services invokes `mise bootstrap <part> status` in apply and check mode."""
    bindir, log = _fake_bin(tmp_path, system)
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "usage_check": "true" if check else "false",
    }
    result = subprocess.run(
        ["bash", str(HOST_SERVICES)], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    calls = log.read_text().splitlines()
    wanted = f"-C {tmp_path} {kind_status}"
    assert any(c == wanted or c.startswith(wanted + " ") for c in calls), calls
    assert os.access(HOST_SERVICES, os.R_OK)


@pytest.mark.parametrize("check", [False, True])
def test_host_services_applies_files_and_packages_on_darwin(
    tmp_path: Path, check: bool
) -> None:
    """The monit disk watch needs its monitrc ([bootstrap.files]) and brew:monit before its LaunchAgent."""
    bindir, log = _fake_bin(tmp_path, "Darwin")
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "usage_check": "true" if check else "false",
    }
    result = subprocess.run(
        ["bash", str(HOST_SERVICES)], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    calls = log.read_text().splitlines()
    verb = "status --missing" if check else "apply --yes"
    for part in ("files", "packages"):
        assert f"-C {tmp_path} bootstrap {part} {verb}" in calls, calls
    # files and packages come before the launchd agents that need them
    first = next(i for i, c in enumerate(calls) if " bootstrap files " in c)
    agents = next(i for i, c in enumerate(calls) if "launchd-agents" in c)
    assert first < agents
