"""bootstrap:skills leaves ~/.agents/skills alone for a data dir that does not own it."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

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


@pytest.mark.parametrize("name", ["MISE_DATA_DIR", "XDG_DATA_HOME"])
def test_bootstrap_skills_skips_a_sandbox_data_dir(tmp_path: Path, name: str) -> None:
    home = tmp_path / "home"
    skills = home / ".agents" / "skills"
    skills.mkdir(parents=True)
    target = tmp_path / "real-installs" / "fnox" / "skills" / "fnox"
    target.mkdir(parents=True)
    (skills / "fnox").symlink_to(target)
    (skills / ".mise-skills.json").write_text("{}", encoding="utf-8")

    managed = home / ".config" / "mise"
    managed.mkdir(parents=True)
    (managed / "config.toml").write_text("", encoding="utf-8")

    # A sandbox under the home folder, not a temp dir, is skipped too.
    sandbox = home / "dev" / "tmp" / "x-mise"
    proc = subprocess.run(
        ["bash", str(TASK)],
        env={
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            name: str(sandbox),
        },
        capture_output=True,
        text=True,
        check=True,
        stdin=subprocess.DEVNULL,
    )
    assert "skipped; mise data dir" in proc.stderr
    assert (skills / "fnox").readlink() == target
    assert (skills / ".mise-skills.json").is_file()
    assert not sandbox.exists()


def test_bootstrap_skills_skips_a_foreign_global_config(tmp_path: Path) -> None:
    # The test suite's git env sets XDG_CONFIG_HOME=/dev/null with a real HOME; the sync then sees
    # no skill tools and prunes the real manifest. The default data dir alone must not be enough.
    home = tmp_path / "home"
    skills = home / ".agents" / "skills"
    skills.mkdir(parents=True)
    (skills / ".mise-skills.json").write_text("{}", encoding="utf-8")
    managed = home / ".config" / "mise"
    managed.mkdir(parents=True)
    (managed / "config.toml").write_text("", encoding="utf-8")
    for override in (
        {"XDG_CONFIG_HOME": "/dev/null"},
        {"MISE_CONFIG_DIR": str(tmp_path / "sandbox-config")},
        {"MISE_GLOBAL_CONFIG_FILE": str(tmp_path / "other.toml")},
        {"MISE_CONFIG_FILE": str(tmp_path / "other.toml")},
    ):
        proc = subprocess.run(
            ["bash", str(TASK)],
            env={"HOME": str(home), "PATH": "/usr/bin:/bin", **override},
            capture_output=True,
            text=True,
            check=True,
            stdin=subprocess.DEVNULL,
        )
        assert "global mise config" in proc.stderr, override
        assert (skills / ".mise-skills.json").is_file(), override


def test_bootstrap_skills_accepts_the_managed_config_by_identity(
    tmp_path: Path,
) -> None:
    # ~/.config/mise is a symlink into the checkout on the Mac, and Option A syncs pass the
    # checkout path; both spellings name the managed file and must not skip.
    home = tmp_path / "home"
    checkout = tmp_path / "checkout" / "mise"
    checkout.mkdir(parents=True)
    (checkout / "config.toml").write_text("", encoding="utf-8")
    (home / ".config").mkdir(parents=True)
    (home / ".config" / "mise").symlink_to(checkout)
    for override in (
        {"MISE_CONFIG_DIR": str(checkout)},
        {"MISE_CONFIG_DIR": f"{home}/.config/./mise"},
        {"MISE_GLOBAL_CONFIG_FILE": str(checkout / "config.toml")},
    ):
        proc = subprocess.run(
            ["bash", str(TASK)],
            env={"HOME": str(home), "PATH": "/usr/bin:/bin", **override},
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        assert "global mise config" not in proc.stderr, (override, proc.stderr)
