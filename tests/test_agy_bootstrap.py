"""bootstrap:agy decides install / keep / upgrade from ~/.local/bin/agy without touching the network."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "unix/home/.config/mise/tasks/bootstrap/agy"


def _run(home: Path, **flags: str) -> subprocess.CompletedProcess[str]:
    env = {"HOME": str(home), "PATH": os.environ["PATH"], **flags}
    return subprocess.run(
        ["bash", str(TASK)], env=env, capture_output=True, text=True, check=False
    )


def _fake_agy(home: Path) -> Path:
    agy = home / ".local" / "bin" / "agy"
    agy.parent.mkdir(parents=True)
    agy.write_text("#!/bin/sh\necho 1.5.19\n", encoding="utf-8")
    agy.chmod(0o755)
    return agy


def test_bootstrap_agy_dry_run_reports_install_when_missing(tmp_path: Path) -> None:
    res = _run(tmp_path, usage_dry_run="true")
    assert res.returncode == 0
    assert (
        res.stdout.strip() == f"bootstrap:agy: would install {tmp_path}/.local/bin/agy"
    )


def test_bootstrap_agy_keeps_an_existing_binary(tmp_path: Path) -> None:
    _fake_agy(tmp_path)
    assert (
        _run(tmp_path, usage_dry_run="true")
        .stdout.strip()
        .endswith("would keep " + f"{tmp_path}/.local/bin/agy")
    )
    res = _run(tmp_path)
    assert (res.returncode, res.stdout.strip()) == (0, "1.5.19")


def test_bootstrap_agy_upgrade_runs_agy_update(tmp_path: Path) -> None:
    agy = _fake_agy(tmp_path)
    log = tmp_path / "calls"
    agy.write_text(f'#!/bin/sh\necho "$@" >> {log}\necho 1.5.20\n', encoding="utf-8")
    assert (
        _run(tmp_path, usage_dry_run="true", usage_upgrade="true")
        .stdout.strip()
        .startswith("bootstrap:agy: would upgrade")
    )
    res = _run(tmp_path, usage_upgrade="true")
    assert res.returncode == 0
    assert log.read_text(encoding="utf-8").splitlines() == ["update", "--version"]


def _rc_with_block(home: Path) -> tuple[Path, str]:
    rc = home / ".bashrc"
    original = "# user line\nexport FOO=1\n\n# keep this blank-separated tail\n"
    rc.write_text(
        original
        + "\n\n# Added by Antigravity CLI installer\n"
        + f'export PATH="{home}/.local/bin:$PATH"\n',
        encoding="utf-8",
    )
    return rc, original


def test_bootstrap_agy_strips_installer_path_block_in_guests(tmp_path: Path) -> None:
    _fake_agy(tmp_path)
    rc, original = _rc_with_block(tmp_path)
    res = _run(tmp_path, container="docker")
    assert res.returncode == 0, res.stderr
    assert rc.read_text(encoding="utf-8") == original
    # Idempotent: a second run leaves the cleaned file alone and says nothing about it.
    again = _run(tmp_path, container="docker")
    assert rc.read_text(encoding="utf-8") == original
    assert "removed" not in again.stdout


def test_bootstrap_agy_keeps_installer_block_on_the_host(tmp_path: Path) -> None:
    _fake_agy(tmp_path)
    rc, _ = _rc_with_block(tmp_path)
    before = rc.read_text(encoding="utf-8")
    assert _run(tmp_path).returncode == 0
    assert rc.read_text(encoding="utf-8") == before
