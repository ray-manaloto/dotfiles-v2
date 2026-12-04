"""The pre-dotfiles hook's agy MCP seed never truncates a file agy wrote first (G23b)."""

from __future__ import annotations

import shutil
import stat
import subprocess
import tomllib
from pathlib import Path

import pytest

CONFIG = Path(__file__).resolve().parents[1] / "unix/home/.config/mise/config.toml"

# The check-then-truncate seed the hook used before G23b; kept to prove the race harness can fail.
LEGACY_SEED = (
    "if [ ! -e ~/.gemini/config/mcp_config.json ] && [ ! -L ~/.gemini/config/mcp_config.json ]; "
    "then ( umask 077; : > ~/.gemini/config/mcp_config.json ); fi"
)

# Disable the `[` builtin so a stub `[` on PATH (always exit 0) makes every existence check observe "absent",
# the state a concurrent writer leaves between the check and the truncate.
RACE_STUB = "enable -n '['\n"


def _seed_line() -> str:
    hook = tomllib.loads(CONFIG.read_text(encoding="utf-8"))["bootstrap"]["hooks"][
        "pre-dotfiles"
    ]["run"]
    lines = [
        ln
        for ln in hook.splitlines()
        if "mcp_config.json" in ln and ": >" in ln and not ln.lstrip().startswith("#")
    ]
    assert len(lines) == 1, lines
    return lines[0]


def _run(shell: str, home: Path, snippet: str, *, race: bool = False) -> None:
    script = (
        (RACE_STUB if race else "") + "mkdir -p ~/.gemini/config\n" + snippet + "\n"
    )
    path = "/usr/bin:/bin"
    if race:
        stubs = home.parent / "stubs"
        stubs.mkdir(exist_ok=True)
        stub = stubs / "["
        stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        stub.chmod(0o755)
        path = f"{stubs}:{path}"
    subprocess.run(
        [shell, "-c", script],
        env={"HOME": str(home), "PATH": path},
        stdin=subprocess.DEVNULL,
        check=True,
        timeout=30,
    )


def _target(home: Path) -> Path:
    return home / ".gemini/config/mcp_config.json"


@pytest.fixture
def home(tmp_path: Path) -> Path:
    (tmp_path / "home/.gemini/config").mkdir(parents=True)
    return tmp_path / "home"


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")
def test_race_harness_shows_legacy_seed_truncating(home: Path) -> None:
    _target(home).write_text('{"mcpServers":{}}', encoding="utf-8")
    _run("bash", home, LEGACY_SEED, race=True)
    assert _target(home).read_text(encoding="utf-8") == ""


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")
@pytest.mark.parametrize("shell", ["bash", "sh"])
def test_seed_preserves_content_even_when_the_check_races(
    home: Path, shell: str
) -> None:
    if shell == "sh" and shutil.which("sh") is None:
        pytest.skip("sh not installed")
    _target(home).write_text('{"mcpServers":{}}', encoding="utf-8")
    _target(home).chmod(0o644)
    _run("bash", home, _seed_line(), race=True)
    _run(shell, home, _seed_line())
    assert _target(home).read_text(encoding="utf-8") == '{"mcpServers":{}}'
    assert stat.S_IMODE(_target(home).stat().st_mode) == 0o644


@pytest.mark.parametrize("shell", ["bash", "sh"])
def test_seed_creates_missing_file_empty_at_0600(home: Path, shell: str) -> None:
    _run(shell, home, _seed_line())
    assert _target(home).read_text(encoding="utf-8") == ""
    assert stat.S_IMODE(_target(home).stat().st_mode) == 0o600


@pytest.mark.parametrize("shell", ["bash", "sh"])
def test_seed_leaves_a_dangling_symlink_alone(home: Path, shell: str) -> None:
    missing = home / "elsewhere.json"
    _target(home).symlink_to(missing)
    _run(shell, home, _seed_line())
    assert _target(home).is_symlink()
    assert not missing.exists()
