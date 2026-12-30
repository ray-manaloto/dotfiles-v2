"""probe:hermetic --self-test must fail for every state variable its env table drops or points outside scratch (#1192)."""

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
