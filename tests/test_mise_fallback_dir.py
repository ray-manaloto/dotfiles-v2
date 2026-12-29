"""The mise-fallback-dir doctor check, and the container:sync repair that turns it green."""

from __future__ import annotations

import os
import subprocess
import tomllib
from pathlib import Path

import pytest

from mise_config_files import global_config

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "unix/home/.config/mise/config.toml"
RUN = global_config(CONFIG.parent)["doctor"]["checks"]["mise-fallback-dir"]["run"]
REPAIR = (ROOT / "tasks/lib/link-mise-fallback.sh").read_text(encoding="utf-8")
PYTHON = "installs/python/global/bin/python3"


class Guest:
    """A throwaway container from an old image: an empty read-only fallback dir and no /etc/mise."""

    def __init__(self, tmp: Path) -> None:
        self.home, self.opt, self.etc = tmp / "home", tmp / "opt", tmp / "etc"
        self.fallback = self.home / ".local/share/mise"
        self.fallback.mkdir(parents=True)
        self.fallback.chmod(0o555)
        python = self.opt / PYTHON
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/sh\n")
        python.chmod(0o755)
        (self.home / ".claude").mkdir()
        (self.home / ".codex").mkdir()
        named = self.fallback / PYTHON
        (self.home / ".claude/settings.json").write_text(
            f'{{"env": {{"PWF_TRUSTED_PYTHON": "{named}", "TE_PYTHON": "{named}"}}}}'
        )
        (self.home / ".codex/.env").write_text(f"TE_PYTHON={named}\n")
        self.codex = self.home / ".codex/config.toml"
        self.codex.write_text(
            '[plugins."codex@repowise".mcp_servers.repowise]\nenabled = false\n'
        )

    def _run(self, script: str, **env: str) -> tuple[int, str]:
        for old, new in (
            ("/opt/mise", str(self.opt)),
            ("/etc/mise", str(self.etc)),
        ):
            script = script.replace(old, new)
        proc = subprocess.run(
            ["sh", "-c", script],
            env={
                "HOME": str(self.home),
                "PATH": os.environ["PATH"],
                "container": "docker",
                "MISE_DATA_DIR": str(self.opt),
                **env,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode, proc.stderr

    def check(self, **env: str) -> tuple[int, str]:
        return self._run(RUN, **env)

    def repair(self, **env: str) -> tuple[int, str]:
        return self._run(REPAIR, **env)

    def write_system_file(self) -> None:
        """What `mise bootstrap --only files` does before the repair."""
        declared = tomllib.loads((CONFIG.parent / "config.container.toml").read_text())
        self.etc.mkdir()
        (self.etc / "miserc.toml").write_text(
            declared["bootstrap"]["files"]["/etc/mise/miserc.toml"]["content"]
        )


@pytest.fixture
def guest(tmp_path: Path) -> Guest:
    return Guest(tmp_path)


def test_repair_turns_an_old_guest_green_and_then_does_nothing(guest: Guest) -> None:
    rc, err = guest.check()
    assert rc == 1
    assert err.count("a hook setting names no program") == 3, (
        "both names of Claude and the one of Codex"
    )
    assert "is not the link to" in err
    rc, err = guest.repair()
    assert rc == 1 and "miserc.toml is missing" in err, "a bootstrap that failed early"
    assert not guest.fallback.is_symlink()
    guest.write_system_file()
    assert guest.repair()[0] == 0
    assert guest.check() == (0, "")
    assert guest.repair() == (0, "")
    (guest.etc / "miserc.toml").unlink()
    rc, err = guest.check()
    assert rc == 1 and err.strip().endswith("does not select the container env")


def test_a_folder_with_content_is_left_alone_and_reported(guest: Guest) -> None:
    guest.write_system_file()
    guest.fallback.chmod(0o755)
    (guest.fallback / "installs").mkdir()
    rc, err = guest.repair()
    assert rc == 1 and "not an empty folder, left alone" in err
    assert (guest.fallback / "installs").is_dir() and not guest.fallback.is_symlink()
    assert "is not the link to" in guest.check()[1]


@pytest.mark.parametrize("target", ["elsewhere", "missing/dir"])
def test_a_link_to_another_place_is_left_alone_and_reported(
    guest: Guest, target: str
) -> None:
    other = guest.home / target
    if target == "elsewhere":
        other.mkdir()
    guest.fallback.rmdir()
    guest.fallback.symlink_to(other)
    rc, err = guest.repair()
    assert rc == 1 and "left alone" in err
    assert guest.fallback.readlink() == other
    assert "is not the link to" in guest.check()[1]


def test_an_enabled_repowise_server_is_red(guest: Guest) -> None:
    guest.write_system_file()
    guest.repair()
    guest.codex.write_text(guest.codex.read_text().replace("false", "true"))
    rc, err = guest.check()
    assert rc == 1 and "repowise" in err


@pytest.mark.parametrize("env", [{"container": ""}, {"MISE_DATA_DIR": ""}])
def test_a_host_is_judged_by_the_named_python_only(guest: Guest, env: dict) -> None:
    # On the VM and the host ~/.local/share/mise is the real install tree.
    rc, err = guest.check(**env)
    assert rc == 1 and "is not the link to" not in err
    python = guest.fallback / PYTHON
    guest.fallback.chmod(0o755)
    python.parent.mkdir(parents=True)
    python.symlink_to("/bin/sh")
    assert guest.check(**env) == (0, "")


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ('{"env": {"TE_PYTHON": "", "PWF_TRUSTED_PYTHON": "/bin/sh"}}', "TE_PYTHON="),
        ('{"env": {"TE_PYTHON": "/bin", "PWF_TRUSTED_PYTHON": "/bin/sh"}}', "=/bin"),
        ('{"env": ', "cannot read"),
        ("", "cannot read"),
    ],
)
def test_an_unusable_setting_is_red(guest: Guest, settings: str, message: str) -> None:
    (guest.home / ".codex/.env").write_text("TE_PYTHON=/bin/sh\n")
    good = '{"env": {"TE_PYTHON": "/bin/sh", "PWF_TRUSTED_PYTHON": "/bin/sh"}}'
    (guest.home / ".claude/settings.json").write_text(good)
    assert guest.check(container="") == (0, "")
    (guest.home / ".claude/settings.json").write_text(settings)
    rc, err = guest.check(container="")
    assert rc == 1 and message in err


@pytest.mark.parametrize(
    ("name", "text", "message"),
    [
        (".claude/settings.json", None, "settings.json is missing"),
        (".claude/settings.json", "{}", "settings.json does not set TE_PYTHON"),
        (
            ".claude/settings.json",
            '{"env": {"TE_PYTHON": "/bin/sh"}}',
            "settings.json does not set PWF_TRUSTED_PYTHON",
        ),
        (".codex/.env", None, ".env is missing"),
        (".codex/.env", "OTHER=1\n", ".env does not set TE_PYTHON"),
    ],
)
def test_a_missing_setting_is_red_except_in_ci(
    guest: Guest, name: str, text: str | None, message: str
) -> None:
    (guest.home / ".codex/.env").write_text("TE_PYTHON=/bin/sh\n")
    (guest.home / ".claude/settings.json").write_text(
        '{"env": {"TE_PYTHON": "/bin/sh", "PWF_TRUSTED_PYTHON": "/bin/sh"}}'
    )
    assert guest.check(container="") == (0, "")
    (guest.home / name).unlink()
    if text is not None:
        (guest.home / name).write_text(text)
    rc, err = guest.check(container="")
    assert rc == 1 and message in err
    assert guest.check(container="", CI="true") == (0, "")
    assert guest.check(container="", DOTFILES_DOCTOR_SCOPE="repo") == (0, "")


def test_the_repair_leaves_a_host_alone(guest: Guest) -> None:
    assert guest.repair(MISE_DATA_DIR="") == (0, "")
    assert guest.fallback.is_dir() and not guest.fallback.is_symlink()
