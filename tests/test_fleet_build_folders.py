"""host:reclaim cleans build folders only at the disk limit, here and in project containers (D526)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "unix/home/.config/mise/lib")
)

from fleet import reclaim

PROJECT = "io.dotfiles-v2.project=x"
LISTING = "".join(
    json.dumps({"Names": name, "State": state, "Labels": labels}) + "\n"
    for name, state, labels in (
        ("dotfiles-v2", "running", ""),
        ("proj-lib", "running", PROJECT),
        ("proj-lib-candidate-1", "running", PROJECT),
        ("proj-stopped", "exited", PROJECT),
        ("proj-unlabelled", "running", ""),
        ("other", "running", PROJECT),
    )
)


@pytest.mark.parametrize(
    ("used", "names"), [(84, []), (85, [None, "dotfiles-v2", "proj-lib"])]
)
def test_build_folders_are_reclaimed_at_the_disk_limit(used: int, names: list) -> None:
    target: Any = SimpleNamespace(docker=lambda: ["docker"], argv=lambda argv: argv)
    registry: Any = SimpleNamespace(retention=SimpleNamespace(disk_warn_percent=85))
    actions = reclaim._build_folder_actions(
        registry,
        target,
        lambda argv, timeout: (0, LISTING, ""),
        SimpleNamespace(used_percent=used),
        docker=True,
    )
    assert len(actions) == len(names)
    for action, name in zip(actions, names, strict=True):
        assert action.argv[-3:] == ["--builds", "unused", "--apply"]
        # Its own time limit sits inside the runner's, so the step itself is stopped, in a container too.
        head = ["docker", "exec", name] if name else []
        limit = ["timeout", "1700", "python3", "-I", "-B"]
        assert action.argv[: len(head) + len(limit)] == head + limit


def test_a_failed_listing_keeps_the_local_step_and_says_so() -> None:
    target: Any = SimpleNamespace(
        docker=lambda: ["docker"],
        argv=lambda argv: argv,
        host=SimpleNamespace(value="pc"),
    )
    registry: Any = SimpleNamespace(retention=SimpleNamespace(disk_warn_percent=85))
    actions = reclaim._build_folder_actions(
        registry,
        target,
        lambda argv, timeout: (1, "", "cannot connect"),
        SimpleNamespace(used_percent=90),
        docker=True,
    )
    assert [a.status.value for a in actions] == ["planned", "skipped"]
    assert "cannot connect" in (actions[1].note or "")


@pytest.mark.parametrize(
    ("rc", "err", "status"),
    [
        (1, "ERROR trash-retention: build folder /x: denied", "failed"),
        (2, "error: unrecognized arguments: --builds unused", "skipped"),
    ],
)
def test_what_a_build_step_printed_is_recorded_whatever_it_returned(
    rc: int, err: str, status: str, capsys: pytest.CaptureFixture[str]
) -> None:
    action = reclaim._action(reclaim.ReclaimSource.BUILD_FOLDERS, ["step"])
    lines = "".join(f"CLEAN build/{n}\n" for n in range(40))

    (done,) = reclaim.apply_actions([action], lambda argv, timeout: (rc, lines, err))

    assert done.status.value == status
    printed = capsys.readouterr()
    assert printed.out == ""
    assert "CLEAN build/0\n" in printed.err and err in printed.err
