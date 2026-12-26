"""The startup harness-auth preflight is backgrounded, bounded and recorded."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "docker/ubuntu/harness-auth-receipt"


def _fake_mise(tmp_path: Path, body: str) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    mise = bin_dir / "mise"
    mise.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    mise.chmod(0o755)
    return bin_dir


def _env(home: Path, bin_dir: Path) -> dict[str, str]:
    return dict(os.environ, HOME=str(home), PATH=f"{bin_dir}:{os.environ['PATH']}")


@pytest.mark.parametrize("empty_log", [False, True])
def test_records_the_receipt_and_the_log(tmp_path: Path, empty_log: bool) -> None:
    home = tmp_path / "home"
    home.mkdir()
    workspace = tmp_path / "workspace"
    (workspace / "tasks").mkdir(parents=True)
    bin_dir = _fake_mise(tmp_path, 'echo "  [OK] claude"\necho "  [OK] codex"\n')
    state = home / ".local/state/dotfiles-v2"
    log = state / "harness-auth.log"
    if empty_log:  # opened but not yet written: existing is not enough (#1430)
        state.mkdir(parents=True)
        log.touch()
    subprocess.run(
        [str(SCRIPT), str(workspace)], env=_env(home, bin_dir), check=True, timeout=30
    )
    deadline = time.time() + 10
    while time.time() < deadline and not (log.exists() and log.read_text()):
        time.sleep(0.05)
    assert "[OK] claude" in (state / "harness-auth-receipt.txt").read_text()
    assert "preflight ok=2" in log.read_text()


def test_skips_without_a_workspace(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = _fake_mise(tmp_path, "")
    subprocess.run(
        [str(SCRIPT), str(tmp_path / "empty")],
        env=_env(home, bin_dir),
        check=True,
        timeout=30,
    )
    assert not (home / ".local/state/dotfiles-v2").exists()
