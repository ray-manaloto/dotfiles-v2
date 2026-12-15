"""The mise-fallback-dir doctor check: red for each bad container state, skipped off-container."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from mise_config_files import global_config

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "unix/home/.config/mise/config.toml"
RUN = global_config(CONFIG.parent)["doctor"]["checks"]["mise-fallback-dir"]["run"]
CONTAINER = {"container": "docker", "MISE_DATA_DIR": "/opt/mise"}


def _check(home: Path, **env: str) -> int:
    # Use a disposable tool directory, including on hosts without /opt/mise.
    run = RUN.replace("/opt/mise", "$HOME/tools")
    if env.get("MISE_DATA_DIR") == "/opt/mise":
        env["MISE_DATA_DIR"] = str(home / "tools")
    return subprocess.run(
        ["sh", "-c", run], env={"HOME": str(home), **env}, check=False
    ).returncode


def test_only_link_to_managed_toolset_passes(tmp_path: Path) -> None:
    target = tmp_path / "tools"
    target.mkdir()
    fallback = tmp_path / ".local/share/mise"
    fallback.parent.mkdir(parents=True)
    fallback.mkdir(mode=0o555)
    assert _check(tmp_path, **CONTAINER) == 1
    fallback.chmod(0o755)
    fallback.rename(tmp_path / "other")
    fallback.symlink_to(tmp_path / "other")
    assert _check(tmp_path, **CONTAINER) == 1
    fallback.unlink()
    fallback.symlink_to(target)
    assert _check(tmp_path, **CONTAINER) == 0


@pytest.mark.parametrize(
    "env", [{}, {"container": "docker"}, {"MISE_DATA_DIR": "/opt/mise"}]
)
def test_skipped_outside_the_opt_mise_container(tmp_path: Path, env: dict) -> None:
    assert _check(tmp_path, **env) == 0
