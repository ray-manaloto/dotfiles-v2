"""`project_helper_image` keeps container:sync off a vanished image (the "No such image" death).

The function is real shell from tasks/lib/project-workspace.sh run against a fake `docker` that only
knows the images listed in KNOWN.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1] / "tasks/lib/project-workspace.sh"
GONE = "sha256:" + "a" * 64


def _run(known: list[str], preferred: str) -> subprocess.CompletedProcess[str]:
    script = f"""
    source '{LIB}'
    name=proj-demo project_repo=ray-manaloto/demo
    fake_docker() {{
        [[ $1 == image && $2 == inspect ]] || return 99
        case " $KNOWN " in *" ${{@: -1}} "*) echo ok ;; *) echo "Error: No such image: ${{@: -1}}" >&2; return 1 ;; esac
    }}
    project_helper_image '{preferred}' fake_docker
    """
    return subprocess.run(
        ["bash", "-c", script],
        env={"KNOWN": " ".join(known), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )


def test_uses_the_guest_image_when_it_exists() -> None:
    res = _run([GONE], GONE)
    assert (res.returncode, res.stdout, res.stderr) == (0, GONE, "")


@pytest.mark.parametrize(
    ("known", "want"),
    [
        (["dotfiles-v2:proj-demo", "dotfiles-v2:dev"], "dotfiles-v2:proj-demo"),
        (["dotfiles-v2:dev"], "dotfiles-v2:dev"),
    ],
)
def test_falls_back_to_an_existing_tag_with_a_note(known: list[str], want: str) -> None:
    res = _run(known, GONE)
    assert res.returncode == 0
    assert res.stdout == want
    assert "is gone from the daemon" in res.stderr
    assert "No such image" not in res.stderr


def test_fails_early_with_the_reason_when_nothing_exists() -> None:
    res = _run([], GONE)
    assert res.returncode == 1
    assert res.stdout == ""
    assert "no helper image" in res.stderr
    assert "container:up --project ray-manaloto/demo" in res.stderr
