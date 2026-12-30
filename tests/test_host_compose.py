"""host:compose: when it goes back to the last good version and when it leaves a bad one alone. Docker is a stand-in."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

TASK = Path(__file__).resolve().parents[1] / "unix/home/.config/mise/tasks/host/compose"
STATE = ".local/state/dotfiles-v2/host-compose"
# A compose file here holds one version. `now` is the version that runs and `id` its container. Versions in SICK start
# but never get healthy, and a version in GONE cannot be downloaded.
DOCKER = """#!/usr/bin/env bash
file=$5
case "$6" in
config) cat "${file}" ;;
ps) cat "${HOME}/id" 2>/dev/null || true ;;
up)
	want=$(<"${file}")
	echo "${want}" >>"${HOME}/ups"
	[[ " ${GONE} " != *" ${want} "* ]] || exit 1
	if [[ ${want} != "$(cat "${HOME}/now" 2>/dev/null)" ]]; then
		echo "${want}" >"${HOME}/now"
		echo "${RANDOM}${RANDOM}" >"${HOME}/id"
	fi
	[[ " ${SICK} " != *" ${want} "* ]]
	;;
esac
"""


@pytest.fixture
def home(tmp_path: Path) -> Path:
    (tmp_path / "bin").mkdir()
    (tmp_path / "docker/mac-agent").mkdir(parents=True)
    for name, body in {
        "docker": DOCKER,
        "uname": "#!/bin/sh\necho Darwin\n",
        "lockf": "#!/bin/sh\n",
    }.items():
        (tmp_path / "bin" / name).write_text(body)
        (tmp_path / "bin" / name).chmod(0o755)
    return tmp_path


def _run(home: Path, version: str, *, sick: str = "", gone: str = "") -> int:
    (home / "docker/mac-agent/compose.yaml").write_text(version + "\n")
    (home / "ups").write_text("")
    return subprocess.run(
        ["bash", str(TASK)],
        env={
            "HOME": str(home),
            "PATH": f"{home}/bin:{os.environ['PATH']}",
            "DOTFILES_V2_ROOT": str(home),
            "SICK": sick,
            "GONE": gone,
        },
        capture_output=True,
        check=False,
    ).returncode


def _now(home: Path) -> str:
    return (home / "now").read_text().strip()


def test_a_failed_download_touches_nothing_and_is_tried_again(home: Path) -> None:
    assert _run(home, "v1") == 0
    assert _run(home, "v2", gone="v2") == 1
    assert _now(home) == "v1"
    assert not (home / STATE / "bad.yaml").exists()
    assert _run(home, "v2") == 0
    assert _now(home) == "v2"


def test_a_failed_download_is_not_blamed_when_the_container_was_gone(
    home: Path,
) -> None:
    assert _run(home, "v1") == 0
    (home / "now").unlink()
    (home / "id").unlink()
    assert _run(home, "v2", gone="v2") == 1
    assert _now(home) == "v1"
    assert _run(home, "v2") == 0
    assert _now(home) == "v2"


def test_a_bad_version_goes_back_and_is_left_alone_until_the_file_changes(
    home: Path,
) -> None:
    assert _run(home, "v1") == 0
    assert _run(home, "v2", sick="v2") == 1
    assert _now(home) == "v1"
    assert _run(home, "v2", sick="v2") == 0
    assert (home / "ups").read_text().split() == ["v1"]
    assert _run(home, "v3") == 0
    assert _now(home) == "v3"
    assert not (home / STATE / "bad.yaml").exists()


def test_a_run_after_an_interrupted_one_still_goes_back(home: Path) -> None:
    assert _run(home, "v1") == 0
    (home / "now").write_text("v2\n")  # the run was killed while v2 was starting
    (home / "id").write_text("interrupted\n")
    assert _run(home, "v2", sick="v2") == 1
    assert _now(home) == "v1"


def test_a_bad_version_is_tried_again_when_the_good_one_does_not_start(
    home: Path,
) -> None:
    assert _run(home, "v1") == 0
    assert _run(home, "v2", sick="v2") == 1
    assert _run(home, "v2", sick="v1") == 0
    assert _now(home) == "v2"


@pytest.mark.parametrize("first", ["", "v1"])
def test_a_version_is_not_blamed_when_nothing_starts(home: Path, first: str) -> None:
    if first:
        assert _run(home, first) == 0
    assert _run(home, "v2", sick="v1 v2") == 1
    assert not (home / STATE / "bad.yaml").exists()
