"""sanctioned-pinned-mise: launcher-run code names its trusted root on every nested `mise` call (LR6, no PATH shim)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LINT = ROOT / "tasks/py/sanctioned_pinned_mise_lint.py"
MESSAGE = "unpinned nested `mise` call"


def run(*files: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(LINT), *map(str, files)],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "body",
    [
        'step(["mise", "run", "pr:land"])\n',
        "argv = [\n    'mise',\n    'run',\n    'learn:mark',\n]\n",
        'argv += ["gate:slot", "--", "mise", "run", task]\n',
        'x = ["mise", "r", "t"]\n',
        'x = ["mise", "-y", "run", "t"]\n',
        'x = ["mise", "--env", "prod", "run", "t"]\n',
        'x = ["mise", "pr:land", "--pr", "1"]\n',
        'x = ["/usr/local/bin/mise", "run", "t"]\n',
        "x = ['mise']\n",
        'x = ["mise", "tasks", "run", "t"]\n',
        'x = ["mise", "deps"]\n',
        'x = [real_mise, "run", "t"]\n',
        'x = [self.mise_bin, "pr:land"]\n',
    ],
)
def test_unpinned_python_lists_fail(tmp_path: Path, body: str) -> None:
    script = tmp_path / "t.py"
    script.write_text(body)
    proc = run(script)
    assert proc.returncode == 1
    assert proc.stderr.startswith(f"{script}:") and MESSAGE in proc.stderr


@pytest.mark.parametrize(
    "line",
    [
        "mise run pr:land --pr 1",
        "  exec mise run learn:heal",
        "out=$(mise run -q x)",
        "true && MISE_YES=1 mise run x",
        "/usr/local/bin/mise r x",
        "mise -y run x",
        "mise --env prod run x",
        "mise pr:land --pr 1",
        "command mise run x",
        "env mise run x",
        "timeout 5 mise run x",
        "nohup mise run x",
        "if mise run x; then :; fi",
        "echo a | xargs mise run x",
        '"${MISE:-mise}" run x',
        "! mise run x",
        "mise tasks run x",
        "mise deps uv",
        'eval "mise run x"',
        "bash -c 'mise run x'",
        '"$real_mise" run x',
        "$MISE run x",
        "mise",
    ],
)
def test_unpinned_shell_commands_fail(tmp_path: Path, line: str) -> None:
    script = tmp_path / "task"
    script.write_text(f"#!/usr/bin/env bash\nset -eu\n{line}\n")
    proc = run(script)
    assert proc.returncode == 1, line
    assert f"task:3: {MESSAGE}" in proc.stderr


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("t.py", 'argv = ["mise", "-C", str(TRUSTED_ROOT), "run", "pr:land"]\n'),
        (
            "t.py",
            '[real_mise, "-C", str(export), "run", "gate:slot", "--", real_mise]\n',
        ),
        (
            "t.py",
            'msg = "run `mise run pr:land` here"\nwhich = ["mise", "which", "x"]\n',
        ),
        ("t.py", 'p = subprocess.run(["mise", "doctor", "project"])\n'),
        (
            "task",
            '#!/bin/bash\n# mise run x is how a human does it\nmise -C "$root" run x\n',
        ),
        (
            "task",
            "#!/bin/bash\nprintf '%s\\n' 'then run mise run sync:all'\nmise which shipkit\n",
        ),
        (
            "task",
            '#!/bin/bash\nshipkit_config="${here}/../../unix/home/.config/mise"\n'
            'bin="$(MISE_CONFIG_DIR="${shipkit_config}" mise which shipkit </dev/null)"\n',
        ),
        ("task", '#!/usr/bin/env python3\nargv = ["mise", "-C", root, "run", "x"]\n'),
    ],
)
def test_pinned_calls_comments_and_messages_pass(
    tmp_path: Path, name: str, body: str
) -> None:
    script = tmp_path / name
    script.write_text(body)
    proc = run(script)
    assert proc.returncode == 0, proc.stderr
