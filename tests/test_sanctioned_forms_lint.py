"""sanctioned-forms: agent-facing text must use the launcher, not the prompt-requiring forms (#568)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LINT = ROOT / "tasks/py/sanctioned_forms_lint.py"


def run(*files: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(LINT), *map(str, files)],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "line",
    [
        "Run `mise run pr:ship --title x`.",
        "MISE_YES=1 mise run gate:slot -- mise run pr:ship </dev/null",
        "then `mise run pr:finish --pr 1`",
        "use mise run gh:dispatch --workflow ci.yml",
        "mise run proof:publish and mise run release:tag",
    ],
)
def test_old_forms_fail(tmp_path: Path, line: str) -> None:
    doc = tmp_path / "doc.md"
    doc.write_text(line + "\n")
    proc = run(doc)
    assert proc.returncode == 1
    assert "dotfiles-sanctioned" in proc.stderr


@pytest.mark.parametrize(
    "line",
    [
        "Run `~/.local/bin/dotfiles-sanctioned pr:ship --title x`.",
        "~/.local/bin/dotfiles-sanctioned --slot pr:ship",
        "MISE_YES=1 mise run gate:slot -- mise run pr:ship-gates </dev/null",
        "mise run gate:slot --status",
        "legacy `mise run pr:ship` form once sanctioned-legacy-ok",
    ],
)
def test_launcher_and_unrelated_forms_pass(tmp_path: Path, line: str) -> None:
    doc = tmp_path / "doc.md"
    doc.write_text(line + "\n")
    assert run(doc).returncode == 0
