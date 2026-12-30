"""host:compose: when it updates, goes back to the old image and leaves a bad version alone. Docker is a stand-in."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

TASK = Path(__file__).resolve().parents[1] / "unix/home/.config/mise/tasks/host/compose"
OLD, NEW = (
    "proxy oldhash running/healthy repo:1",
    "proxy newhash running/healthy repo:2",
)
# `now` is what runs. `up` moves it to the declared version, or fails when FAIL names it; an override on stdin is the way back.
DOCKER = """#!/usr/bin/env bash
echo "$*" >>"${HOME}/calls"
case " $* " in
*" config "*) echo "proxy newhash" ;;
*" ps "*) cat "${HOME}/now" ;;
*" pull "*) [[ ${FAIL} != *pull* ]] ;;
*" -f - up "*)
	cat >"${HOME}/override"
	[[ ${FAIL} != *back* ]] && echo "proxy mixed running/healthy repo:1" >"${HOME}/now"
	;;
*" up "*)
	if [[ ${FAIL} == *up* ]]; then
		echo "proxy newhash exited/ repo:2" >"${HOME}/now"
		exit 1
	fi
	echo "proxy newhash running/healthy repo:2" >"${HOME}/now"
	;;
esac
"""


@pytest.fixture
def home(tmp_path: Path) -> Path:
    (tmp_path / "bin").mkdir()
    for name, body in {
        "docker": DOCKER,
        "uname": "#!/bin/sh\necho Darwin\n",
        "lockf": "#!/bin/sh\n",
    }.items():
        (tmp_path / "bin" / name).write_text(body)
        (tmp_path / "bin" / name).chmod(0o755)
    return tmp_path


def _run(home: Path, now: str | None, *, apply: bool = True, fail: str = "") -> int:
    if now is not None:
        (home / "now").write_text(now + "\n" if now else "")
    (home / "calls").write_text("")
    return subprocess.run(
        ["bash", str(TASK)],
        env={
            "HOME": str(home),
            "PATH": f"{home}/bin:{os.environ['PATH']}",
            "usage_apply": str(apply).lower(),
            "usage_file": "/x/compose.yaml",
            "FAIL": fail,
        },
        capture_output=True,
        check=False,
    ).returncode


def _ups(home: Path) -> int:
    return (home / "calls").read_text().count(" up -d --wait")


@pytest.mark.parametrize(
    ("now", "rc"),
    [
        (NEW, 0),
        (OLD, 1),
        ("proxy newhash running/unhealthy repo:2", 1),
        ("proxy newhash exited/ repo:2", 1),
        ("other newhash running/healthy repo:2", 1),
        ("", 1),
    ],
)
def test_compare_is_green_only_for_the_declared_and_healthy_service(
    home: Path, now: str, rc: int
) -> None:
    assert _run(home, now, apply=False) == rc
    assert _ups(home) == 0


def test_apply_updates(home: Path) -> None:
    assert _run(home, OLD) == 0
    assert _ups(home) == 1


def test_a_failed_download_touches_nothing_and_is_tried_again(home: Path) -> None:
    assert _run(home, OLD, fail="pull") == 1
    assert _ups(home) == 0
    assert _run(home, None) == 0
    assert _ups(home) == 1


def test_a_bad_version_goes_back_and_is_left_alone_until_the_file_changes(
    home: Path,
) -> None:
    assert _run(home, OLD, fail="up") == 1
    assert 'image: "repo:1"' in (home / "override").read_text()
    assert _run(home, None, fail="up") == 0  # the old one is healthy: wait
    assert _ups(home) == 0
    assert _run(home, None, apply=False) == 1  # and the doctor check stays red
    docker = home / "bin/docker"
    docker.write_text(docker.read_text().replace("newhash", "nexthash"))
    assert _run(home, None) == 0
    assert _ups(home) == 1
    assert not (home / ".local/state/dotfiles-v2/host-compose/bad").exists()


def test_a_bad_version_is_tried_again_when_the_old_one_is_not_healthy(
    home: Path,
) -> None:
    assert _run(home, OLD, fail="up") == 1
    assert _run(home, "proxy mixed running/unhealthy repo:1") == 0
    assert _ups(home) == 1


@pytest.mark.parametrize(("now", "ups"), [(OLD, 2), ("", 1)])
def test_a_version_is_not_blamed_when_nothing_starts(
    home: Path, now: str, ups: int
) -> None:
    assert _run(home, now, fail="up back") == 1
    assert _ups(home) == ups
    assert not (home / ".local/state/dotfiles-v2/host-compose/bad").exists()
