"""The tracked-configs doctor check: how it judges a failed find."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from mise_config_files import global_config

CONFIG = Path(__file__).resolve().parents[1] / "unix/home/.config/mise"
RUN = global_config(CONFIG)["doctor"]["checks"]["tracked-configs"]["run"]


@pytest.mark.parametrize(
    ("message", "code", "said"),
    [
        ("find: x: Permission denied", 1, "exit 1: find: x: Permission denied"),
        ("find: x: No such file or directory", 0, ""),
        ("", 1, "exit 1: no message"),
    ],
)
def test_a_failed_find_is_red_unless_a_link_vanished(
    tmp_path: Path, message: str, code: int, said: str
) -> None:
    """A partial count must not pass as a small one (#1563)."""
    find = tmp_path / "find"
    find.write_text(
        f'#!/bin/sh\necho "$1/link"\n[ -z "{message}" ] || echo "{message}" >&2\nexit 1\n'
    )
    find.chmod(0o755)
    (tmp_path / "state/tracked-configs").mkdir(parents=True)
    done = subprocess.run(
        ["sh", "-o", "errexit", "-c", RUN],
        env={
            "HOME": str(tmp_path),
            "MISE_STATE_DIR": str(tmp_path / "state"),
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == code, done.stderr
    assert said in done.stderr
    assert bool(said) == bool(done.stderr)
