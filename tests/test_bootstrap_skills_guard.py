"""bootstrap:skills leaves ~/.agents/skills alone for a data dir that does not own it."""

from __future__ import annotations

import os
import subprocess
import tomllib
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


def test_agentsview_wrapper_works_before_mise_has_made_the_global_link(
    tmp_path: Path,
) -> None:
    """bootstrap:skills runs in mise's postinstall hook; on a first install the link comes only after it (#1606)."""
    wrapper = TASK.parents[2] / "assets/agentsview/agentsview-wrapper.sh"
    tool = tmp_path / "data/installs/github-kenn-io-agentsview"
    found = tmp_path / "which"  # what the stand-in mise answers
    for path, body in (
        (tmp_path / "bin/mise", f"cat '{found}'"),
        (tool / "1/agentsview", "echo installed"),
        (tmp_path / "command-wrappers/bin/agentsview", "echo loop"),
    ):
        path.parent.mkdir(parents=True)
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def run(answer: Path, wrapper: Path = wrapper) -> tuple[int, str]:
        found.write_text(f"{answer}\n")
        proc = subprocess.run(
            ["bash", str(wrapper), "--version"],
            env={
                "HOME": str(tmp_path),
                "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin",
                "VB_ROUTE": "direct",
                "MISE_DATA_DIR": str(tmp_path / "data"),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode, proc.stdout

    assert run(tool / "1/agentsview") == (0, "installed\n")
    # Never the wrapper that calls this script again.
    assert run(tmp_path / "command-wrappers/bin/agentsview") == (127, "")
    assert run(tmp_path / "missing") == (127, "")

    # The selected version is not installed (its download failed): mise has dropped `global`, `latest` is still there.
    (tool / "latest").symlink_to("1")
    assert run(tmp_path / "missing") == (0, "installed\n")
    board = tmp_path / "data/installs/npm-vercel-board"
    vb = tmp_path / "bin/vb"
    vb.symlink_to(TASK.parents[2] / "assets/board/vb-proxy-wrapper.sh")
    assert run(tmp_path / "missing", vb) == (127, "")
    for version in ("1", "2"):
        program = board / version / "node_modules/.bin/vb"
        program.parent.mkdir(parents=True)
        program.write_text(f"#!/bin/sh\necho board {version}\n")
        program.chmod(0o755)
    (board / "latest").symlink_to("2")
    assert run(tmp_path / "missing", vb) == (0, "board 2\n")
    (board / "global").symlink_to(
        "1"
    )  # the selected version wins as soon as it is there
    assert run(tmp_path / "missing", vb) == (0, "board 1\n")


def test_buildx_postinstall_keeps_a_private_docker_config_private(
    tmp_path: Path,
) -> None:
    """The hook rewrites ~/.docker/config.json, which can hold registry logins."""
    config = tomllib.loads(
        (TASK.parents[2] / "config.toml").read_text(encoding="utf-8")
    )
    script = config["tools"]["aqua:docker/buildx"]["postinstall"]["run"]
    docker = tmp_path / ".docker/config.json"
    docker.parent.mkdir()
    docker.write_text("{}\n", encoding="utf-8")
    docker.chmod(0o600)
    subprocess.run(
        ["/bin/sh", "-c", script],
        env={
            "HOME": str(tmp_path),
            "PATH": os.environ["PATH"],
            "MISE_TOOL_INSTALL_PATH": str(
                tmp_path / ".local/share/mise/installs/buildx/1"
            ),
        },
        check=True,
    )

    assert "cliPluginsExtraDirs" in docker.read_text(encoding="utf-8")
    assert docker.stat().st_mode & 0o777 == 0o600
