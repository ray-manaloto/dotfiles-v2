"""Drive the pitchfork opencode password helper and daemon snippet: the shared server credential stays private.

The daemon snippet in `unix/home/.config/pitchfork/config.toml` is declarative shell, so the
credential check lives in `opencode-password.sh` next to it and is exercised here through the same
`sh -c` path pitchfork uses (`PITCHFORK_SHELL`, default `sh -c`).
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PITCHFORK_DIR = REPO_ROOT / "unix/home/.config/pitchfork"
HELPER = PITCHFORK_DIR / "opencode-password.sh"
CONFIG = PITCHFORK_DIR / "config.toml"
SECRET = "not" + "-a-real-secret"

SHELLS = ["sh", "bash"]


def base_env(tmp_path: Path, *, path_prefix: tuple[Path, ...] = ()) -> dict[str, str]:
    env = os.environ.copy()
    env["HOME"] = str(tmp_path / "home")
    env["XDG_CONFIG_HOME"] = str(tmp_path / "home" / ".config")
    env.pop("XDG_STATE_HOME", None)
    env.pop("OPENCODE_PASSWORD", None)
    env["PATH"] = os.pathsep.join(
        [*(str(prefix) for prefix in path_prefix), env.get("PATH", "/usr/bin:/bin")]
    )
    return env


def run_helper(
    tmp_path: Path,
    pw: Path,
    *,
    shell: str = "sh",
    path_prefix: tuple[Path, ...] = (),
) -> subprocess.CompletedProcess[str]:
    script = (
        '. "$1" || exit 90\n'
        'opencode_daemon_password "$2"\n'
        "rc=$?\n"
        'printf "rc=%s pw=%s\\n" "$rc" "${OPENCODE_PASSWORD:+set}"\n'
        'exit "$rc"\n'
    )
    return subprocess.run(
        [shell, "-c", script, "sh", str(HELPER), str(pw)],
        capture_output=True,
        text=True,
        env=base_env(tmp_path, path_prefix=path_prefix),
        timeout=30,
    )


def stub_tool(bin_dir: Path, name: str, body: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    tool = bin_dir / name
    tool.write_text("#!/bin/sh\n" + body)
    tool.chmod(0o755)
    return tool


@pytest.fixture
def pw(tmp_path: Path) -> Path:
    path = tmp_path / "state" / "server-password"
    path.parent.mkdir()
    path.write_text(SECRET + "\n")
    path.chmod(0o600)
    return path


@pytest.mark.parametrize("shell", SHELLS)
def test_private_regular_file_is_used(tmp_path: Path, pw: Path, shell: str) -> None:
    proc = run_helper(tmp_path, pw, shell=shell)
    assert proc.returncode == 0, proc.stderr
    assert "pw=set" in proc.stdout
    assert SECRET not in proc.stdout + proc.stderr
    assert pw.read_text() == SECRET + "\n"


@pytest.mark.parametrize("mode", [0o640, 0o644, 0o660, 0o604, 0o000])
def test_loose_permissions_refuse(tmp_path: Path, pw: Path, mode: int) -> None:
    pw.chmod(mode)
    proc = run_helper(tmp_path, pw)
    assert proc.returncode != 0
    assert "pw=set" not in proc.stdout
    assert str(pw) in proc.stderr
    assert "0600" in proc.stderr
    assert SECRET not in proc.stdout + proc.stderr


def test_symlink_refuses(tmp_path: Path, pw: Path) -> None:
    link = tmp_path / "linked-password"
    link.symlink_to(pw)
    proc = run_helper(tmp_path, link)
    assert proc.returncode != 0
    assert "regular file" in proc.stderr
    assert SECRET not in proc.stdout + proc.stderr
    assert pw.read_text() == SECRET + "\n"


def test_directory_refuses(tmp_path: Path) -> None:
    directory = tmp_path / "password-dir"
    directory.mkdir()
    proc = run_helper(tmp_path, directory)
    assert proc.returncode != 0
    assert "regular file" in proc.stderr


def test_wrong_owner_refuses(tmp_path: Path, pw: Path) -> None:
    bin_dir = tmp_path / "bin"
    real_stat = shutil.which("stat") or "/usr/bin/stat"
    stub_tool(
        bin_dir,
        "stat",
        'case "$1:$2" in\n'
        "-c:%u) echo 4242 ;;\n"
        "-c:%a) echo 600 ;;\n"
        f'*) exec {real_stat} "$@" ;;\n'
        "esac\n",
    )
    proc = run_helper(tmp_path, pw, path_prefix=(bin_dir,))
    assert proc.returncode != 0
    assert "4242" in proc.stderr
    assert SECRET not in proc.stdout + proc.stderr


def test_missing_file_is_created_0600(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    stub_tool(bin_dir, "openssl", "printf 'generated-secret\\n'\n")
    pw = tmp_path / "state" / "server-password"
    proc = run_helper(tmp_path, pw, path_prefix=(bin_dir,))
    assert proc.returncode == 0, proc.stderr
    assert pw.read_text() == "generated-secret\n"
    assert stat.S_IMODE(pw.stat().st_mode) == 0o600
    assert stat.S_IMODE(pw.parent.stat().st_mode) == 0o700
    assert not list(pw.parent.glob(".server-password.*"))
    assert "pw=set" in proc.stdout


def test_empty_private_file_is_regenerated_0600(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    stub_tool(bin_dir, "openssl", "printf 'generated-secret\\n'\n")
    pw = tmp_path / "state" / "server-password"
    pw.parent.mkdir()
    pw.write_text("")
    pw.chmod(0o600)
    proc = run_helper(tmp_path, pw, path_prefix=(bin_dir,))
    assert proc.returncode == 0, proc.stderr
    assert pw.read_text() == "generated-secret\n"
    assert stat.S_IMODE(pw.stat().st_mode) == 0o600


def test_empty_file_with_loose_permissions_refuses(tmp_path: Path) -> None:
    pw = tmp_path / "state" / "server-password"
    pw.parent.mkdir()
    pw.write_text("")
    pw.chmod(0o644)
    proc = run_helper(tmp_path, pw)
    assert proc.returncode != 0
    assert "0600" in proc.stderr


def test_creation_failure_refuses(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    state.chmod(0o500)
    try:
        proc = run_helper(tmp_path, state / "server-password")
        assert proc.returncode != 0
        assert "cannot create" in proc.stderr
    finally:
        state.chmod(0o700)


def test_group_writable_directory_refuses(tmp_path: Path, pw: Path) -> None:
    pw.parent.chmod(0o770)
    try:
        proc = run_helper(tmp_path, pw)
        assert proc.returncode != 0
        assert str(pw.parent) in proc.stderr
        assert SECRET not in proc.stdout + proc.stderr
    finally:
        pw.parent.chmod(0o700)


def daemon_run_snippet() -> str:
    with CONFIG.open("rb") as fh:
        return tomllib.load(fh)["daemons"]["opencode"]["run"]


def daemon_fixture(
    tmp_path: Path,
    *,
    password_mode: int = 0o600,
    create_password: bool = True,
    helper: bool = True,
    symlink_password: bool = False,
) -> tuple[Path, Path, Path, dict[str, str]]:
    home = tmp_path / "home"
    helper_path = home / ".config/pitchfork/opencode-password.sh"
    helper_path.parent.mkdir(parents=True)
    if helper:
        shutil.copy(HELPER, helper_path)
    pw_dir = home / ".local/state/dotfiles-v2/opencode-launch"
    pw_dir.mkdir(parents=True)
    pw = pw_dir / "server-password"
    if create_password:
        pw.write_text(SECRET + "\n")
        pw.chmod(password_mode)
    if symlink_password:
        target = pw_dir / "real-password"
        target.write_text(SECRET + "\n")
        target.chmod(0o600)
        pw.unlink()
        pw.symlink_to(target)
    bin_dir = home / ".opencode/bin"
    calls = tmp_path / "calls"
    stub_tool(
        bin_dir,
        "fnox",
        'printf "args=%s\\n" "$*" >>"$CALLS"\n'
        'printf "password=%s\\n" "${OPENCODE_PASSWORD:+set}" >>"$CALLS"\n',
    )
    stub_tool(bin_dir, "openssl", "printf 'generated-secret\\n'\n")
    env = base_env(tmp_path)
    env["HOME"] = str(home)
    env["CALLS"] = str(calls)
    return home, pw, calls, env


def run_daemon(
    env: dict[str, str], shell: str = "sh"
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [shell, "-c", daemon_run_snippet()],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


@pytest.mark.parametrize("shell", SHELLS)
def test_daemon_uses_private_password(tmp_path: Path, shell: str) -> None:
    _home, _pw, calls, env = daemon_fixture(tmp_path)
    proc = run_daemon(env, shell=shell)
    assert proc.returncode == 0, proc.stderr
    recorded = calls.read_text()
    assert "password=set" in recorded
    assert "serve" in recorded
    assert SECRET not in proc.stdout + proc.stderr


@pytest.mark.parametrize("mode", [0o640, 0o644])
def test_daemon_refuses_loose_password_permissions(tmp_path: Path, mode: int) -> None:
    _home, pw, calls, env = daemon_fixture(tmp_path, password_mode=mode)
    proc = run_daemon(env)
    assert proc.returncode != 0
    assert not calls.exists()
    assert str(pw) in proc.stderr
    assert "0600" in proc.stderr
    assert SECRET not in proc.stdout + proc.stderr


def test_daemon_refuses_symlink_password(tmp_path: Path) -> None:
    _home, pw, calls, env = daemon_fixture(tmp_path, symlink_password=True)
    proc = run_daemon(env)
    assert proc.returncode != 0
    assert not calls.exists()
    assert str(pw) in proc.stderr
    assert SECRET not in proc.stdout + proc.stderr


def test_daemon_refuses_missing_helper(tmp_path: Path) -> None:
    _home, _pw, calls, env = daemon_fixture(tmp_path, helper=False)
    proc = run_daemon(env)
    assert proc.returncode != 0
    assert not calls.exists()
    assert "opencode-password.sh" in proc.stderr


def test_daemon_creates_missing_password(tmp_path: Path) -> None:
    _home, pw, calls, env = daemon_fixture(tmp_path, create_password=False)
    proc = run_daemon(env)
    assert proc.returncode == 0, proc.stderr
    assert pw.read_text() == "generated-secret\n"
    assert stat.S_IMODE(pw.stat().st_mode) == 0o600
    assert "password=set" in calls.read_text()
