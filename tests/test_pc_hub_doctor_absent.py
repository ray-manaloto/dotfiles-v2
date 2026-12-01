"""docker_json() in tasks/hub/doctor: Docker's "no such object" stderr (any case) means absent, nothing else does.

The live probe is a python heredoc run over ssh, so the test extracts its docker_json source and runs it with a stubbed docker.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

DOCTOR = Path(__file__).resolve().parents[1] / "tasks" / "hub" / "doctor"


def _docker_json(stderr: str, returncode: int = 1, stdout: str = "") -> Any:
    src = DOCTOR.read_text()
    match = re.search(r"^def docker_json\(.*?(?=^\S)", src, re.M | re.S)
    assert match, "docker_json not found in tasks/hub/doctor"
    header = src.split("python3 - <<'PY'", 1)[1].split("\n\nerrs = []", 1)[0]
    ns: dict[str, Any] = {}
    exec(header, ns)
    fake = SimpleNamespace(
        run=lambda *a, **k: SimpleNamespace(
            returncode=returncode, stdout=stdout, stderr=stderr
        )
    )
    ns["subprocess"] = fake
    exec(match.group(0), ns)
    return ns["docker_json"]("inspect", "pc-hub-lgtm")


@pytest.mark.parametrize(
    "stderr",
    [
        "Error: No such object: pc-hub-lgtm\n",
        "error: no such object: pc-hub-lgtm\n",
        "Error response from daemon: No such container: pc-hub-lgtm\n",
    ],
)
def test_no_such_object_in_any_case_is_absent(stderr: str) -> None:
    assert _docker_json(stderr) == "absent"


@pytest.mark.parametrize(
    "stderr",
    [
        "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?\n",
        "permission denied while trying to connect to the docker API\n",
        "error: no such file or directory\n",
        "error: failed to dial: no such object: pc-hub-lgtm in registry mirror\n",
        "permission denied\nError: No such object: pc-hub-lgtm\n",
        "Error: No such network: pc-hub\n",
        "",
    ],
)
def test_every_other_failure_stays_error(stderr: str) -> None:
    assert _docker_json(stderr) == "error"


def test_success_parses_json_and_bad_json_is_error() -> None:
    assert _docker_json("", returncode=0, stdout=json.dumps([{"Id": "x"}])) == [
        {"Id": "x"}
    ]
    assert _docker_json("", returncode=0, stdout="not json") == "error"
