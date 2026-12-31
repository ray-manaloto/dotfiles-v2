"""probe:hermetic keeps a probe off live state, and its canary fails for every broken state variable (#1192)."""

import os
import re
import subprocess
from pathlib import Path

import pytest

TASK = (
    Path(__file__).resolve().parents[1] / "unix/home/.config/mise/tasks/probe/hermetic"
)
STATE_VARS = [
    "HOME",
    "TMPDIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "MISE_CONFIG_DIR",
    "MISE_DATA_DIR",
    "MISE_STATE_DIR",
    "MISE_CACHE_DIR",
    "MISE_SYSTEM_CONFIG_DIR",
    "MISE_SYSTEM_DATA_DIR",
    "NPM_CONFIG_PREFIX",
]


@pytest.mark.parametrize("broken", ["moved", "dropped"])
def test_self_test_names_every_broken_state_variable(
    tmp_path: Path, broken: str
) -> None:
    live = tmp_path / "live"
    live.mkdir()
    text = TASK.read_text()
    for name in STATE_VARS:
        line = f'\t"{name}={live}"' if broken == "moved" else ""
        text, count = re.subn(rf'(?m)^\t"{name}=.*"$', lambda _, new=line: new, text)
        assert count == 1, name
    copy = tmp_path / "hermetic"
    copy.write_text(text)
    done = subprocess.run(
        ["/bin/bash", str(copy), "--self-test"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode != 0
    said = f"={live} is outside" if broken == "moved" else " is unset"
    missing = [n for n in STATE_VARS if f" {n}{said}" not in done.stderr]
    assert not missing, done.stderr
    assert not list(live.iterdir()), "the canary wrote to a live dir"


def probe(live: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    """Run the task with `live` as the caller's home."""
    keep = {k: os.environ[k] for k in ("PATH", "TMPDIR") if k in os.environ}
    return subprocess.run(
        ["/bin/bash", str(TASK), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=live,
        env={**keep, "HOME": str(live), **env},
        stdin=subprocess.DEVNULL,
    )


@pytest.mark.parametrize(
    "args",
    [
        ("--", "HOME=/live", "/usr/bin/true"),
        ("--pass", "GIT_CONFIG_GLOBAL", "--", "/usr/bin/true"),
        ("--pass", "BASH_ENV", "--", "/usr/bin/true"),
        ("--timeout", "0", "--", "/usr/bin/true"),
    ],
)
def test_refuses_what_could_reach_live_state(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    assert probe(tmp_path, *args).returncode == 2


def test_passes_a_proxy_and_a_token_through(tmp_path: Path) -> None:
    shown = 'echo "$HTTPS_PROXY $SOME_TOKEN"'
    names = ("--pass", "HTTPS_PROXY", "--pass=SOME_TOKEN")
    done = probe(
        tmp_path, *names, "--", "/bin/sh", "-c", shown, HTTPS_PROXY="p", SOME_TOKEN="t"
    )
    assert done.stdout == "p t\n", done.stderr


def test_relative_cwd_is_the_callers(tmp_path: Path) -> None:
    for name in ("caller", "other"):
        (tmp_path / name / "project").mkdir(parents=True)
    done = probe(
        tmp_path,
        "--cwd",
        "project",
        "--",
        "/bin/pwd",
        MISE_ORIGINAL_CWD=str(tmp_path / "caller"),
        CDPATH=str(tmp_path / "other"),
    )
    assert done.stdout.strip().endswith("caller/project"), done.stderr


def test_stops_a_probe_that_does_not_end(tmp_path: Path) -> None:
    done = probe(tmp_path, "--timeout", "1", "--", "/bin/sleep", "30")
    assert done.returncode == 124
    assert "stopped after 1 s" in done.stderr


@pytest.mark.parametrize(
    "change", ["mkdir -p {0}/.agents/skills/x", "echo new >{0}/.local/bin/mise"]
)
def test_names_changed_live_state_without_the_home_path(
    tmp_path: Path, change: str
) -> None:
    (tmp_path / ".local/bin").mkdir(parents=True)
    (tmp_path / ".local/bin/mise").write_text("old")
    done = probe(tmp_path, "--", "/bin/sh", "-c", change.format(tmp_path))
    assert done.returncode == 70
    assert ":~/." in done.stderr
    assert str(tmp_path) not in done.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every folder")
def test_an_unreadable_folder_is_not_unchanged(tmp_path: Path) -> None:
    locked = tmp_path / ".codex"
    locked.mkdir()
    locked.chmod(0)
    try:
        assert probe(tmp_path, "--", "/usr/bin/true").returncode == 70
    finally:
        locked.chmod(0o755)


def test_cleanup_keeps_the_mode_of_a_hard_linked_live_file(tmp_path: Path) -> None:
    live = tmp_path / "read-only"
    live.write_text("x")
    live.chmod(0o444)
    # No assertion on the link itself: /tmp can be another file system.
    probe(tmp_path, "--", "/bin/sh", "-c", f'ln "{live}" "$TMPDIR/l" || true')
    assert live.stat().st_mode & 0o777 == 0o444


@pytest.mark.parametrize("shell", ["/bin/sh -l", "/bin/bash -l"])
def test_a_login_shell_keeps_the_scratch_values(tmp_path: Path, shell: str) -> None:
    done = probe(tmp_path, "--", *shell.split(), "-c", 'echo "$CLAUDE_CONFIG_DIR"')
    assert done.stdout.startswith("/tmp/probe-hermetic."), done.stderr
