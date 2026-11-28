"""bootstrap:skills leaves ~/.agents/skills alone for a data dir that does not own it."""

from __future__ import annotations

import subprocess
from pathlib import Path

TASK = (
    Path(__file__).resolve().parents[1]
    / "unix"
    / "home"
    / ".config"
    / "mise"
    / "tasks"
    / "bootstrap"
    / "skills"
)


def test_bootstrap_skills_skips_a_sandbox_data_dir(tmp_path: Path) -> None:
    home = tmp_path / "home"
    skills = home / ".agents" / "skills"
    skills.mkdir(parents=True)
    target = tmp_path / "real-installs" / "fnox" / "skills" / "fnox"
    target.mkdir(parents=True)
    (skills / "fnox").symlink_to(target)
    (skills / ".mise-skills.json").write_text("{}", encoding="utf-8")

    # A sandbox under the home folder, not a temp dir, is skipped too.
    sandbox = home / "dev" / "tmp" / "x-mise"
    proc = subprocess.run(
        ["bash", str(TASK)],
        env={
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "MISE_DATA_DIR": str(sandbox),
        },
        capture_output=True,
        text=True,
        check=True,
        stdin=subprocess.DEVNULL,
    )
    assert "skipped" in proc.stderr
    assert (skills / "fnox").readlink() == target
    assert (skills / ".mise-skills.json").is_file()
    assert not sandbox.exists()
