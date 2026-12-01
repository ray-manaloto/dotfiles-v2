"""Guard: every bash task script must parse under the system `/bin/bash`.

On macOS `/bin/bash` is 3.2, which still tracks an apostrophe inside a comment in a quoted
heredoc nested in `$(...)` and fails `-n` with "unexpected EOF while looking for matching".
On Linux CI `/bin/bash` is 5.x and accepts it, so this guard only bites on macOS, where the
local `hk check --all` and `pr:ship` gates run. It caught the PR #357 regression in `tasks/hub/doctor`.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASK_DIRS = ("tasks/", "unix/home/.config/mise/tasks/")


def _bash_task_scripts() -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-z", "--", *TASK_DIRS],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    found = []
    for rel in filter(None, out.split("\0")):
        path = ROOT / rel
        if not path.is_file() or path.is_symlink():
            continue
        with path.open("rb") as fh:
            first = fh.readline(200).decode("utf-8", "replace")
        if first.startswith("#!") and "bash" in first:
            found.append(rel)
    return sorted(found)


@pytest.mark.parametrize("rel", _bash_task_scripts())
def test_task_script_parses_under_system_bash(rel: str) -> None:
    res = subprocess.run(
        ["/bin/bash", "-n", str(ROOT / rel)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"/bin/bash -n {rel}: {res.stderr.strip()}"
