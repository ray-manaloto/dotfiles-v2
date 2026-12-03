"""The mise-fallback-dir doctor check: red for each bad container state, skipped off-container."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from mise_config_files import global_config

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "unix/home/.config/mise/config.toml"
RUN = global_config(CONFIG.parent)["doctor"]["checks"]["mise-fallback-dir"]["run"]
TABLE = '[plugins."codex@repowise".mcp_servers.repowise]\n'

GNU_STAT = (
    subprocess.run(["stat", "-c", "%a", "/"], capture_output=True).returncode == 0
)


def _home(
    tmp_path: Path, *, mode: int = 0o555, entry: bool = False, enabled: str = "false"
) -> Path:
    home = tmp_path / "home"
    fallback = home / ".local/share/mise"
    fallback.mkdir(parents=True)
    if entry:
        (fallback / "installs").mkdir()
    fallback.chmod(mode)
    (home / ".codex").mkdir()
    (home / ".codex/config.toml").write_text(
        TABLE + f"enabled = {enabled}\n", encoding="utf-8"
    )
    return home


def _check(home: Path, **env: str) -> int:
    path = os.environ["PATH"]
    if not GNU_STAT:
        # The check runs in Linux containers (GNU stat). On a macOS dev host, map
        # `stat -c %a <p>` to BSD `stat -f %Lp <p>` so the same string is exercised.
        shim = home.parent / "stat-shim"
        shim.mkdir(exist_ok=True)
        (shim / "stat").write_text(
            '#!/bin/sh\n[ "$1" = -c ] && [ "$2" = %a ] && exec /usr/bin/stat -f %Lp "$3"\n'
            'exec /usr/bin/stat "$@"\n',
            encoding="utf-8",
        )
        (shim / "stat").chmod(0o755)
        path = f"{shim}:{path}"
    full = {"HOME": str(home), "PATH": path, **env}
    try:
        return subprocess.run(["sh", "-c", RUN], env=full, check=False).returncode
    finally:
        for p in (home / ".local/share/mise",):
            if p.exists():
                p.chmod(0o755)


CONTAINER = {"container": "docker", "MISE_DATA_DIR": "/opt/mise"}


def test_green_in_a_correct_container(tmp_path: Path) -> None:
    assert _check(_home(tmp_path), **CONTAINER) == 0


@pytest.mark.parametrize(
    "state",
    [{"mode": 0o755}, {"entry": True}, {"enabled": "true"}],
    ids=["writable", "non-empty", "mcp-enabled"],
)
def test_red_for_each_bad_state(tmp_path: Path, state: dict) -> None:
    assert _check(_home(tmp_path, **state), **CONTAINER) == 1


@pytest.mark.parametrize(
    "env",
    [{}, {"container": "docker"}, {"MISE_DATA_DIR": "/opt/mise"}],
    ids=["host-or-vm", "container-without-opt-mise", "not-a-container"],
)
def test_skipped_outside_the_opt_mise_container(tmp_path: Path, env: dict) -> None:
    # On the VM and the host ~/.local/share/mise is the real install tree: never judged.
    home = _home(tmp_path, mode=0o755, entry=True, enabled="true")
    assert _check(home, **env) == 0
    shutil.rmtree(home)
