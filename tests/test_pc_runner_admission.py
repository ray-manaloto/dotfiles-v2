"""Exercise the host-installed GitHub job hook with runner contexts and webhook payloads."""

import json
import os
import subprocess
from pathlib import Path

import pytest

HOOK = (
    Path(__file__).resolve().parents[1]
    / "unix/home/.config/mise/assets/pc/dotfiles-v2-admit.sh"
)
REPO = 1467938345
OWNER = {"login": "sortakool", "id": 1428022}
RENOVATE = {"login": "renovate[bot]", "id": 29139614}
OUTSIDER = {"login": "external", "id": 999}


def admitted(
    tmp_path: Path,
    event: str = "pull_request",
    *,
    actor: dict = OWNER,
    trigger: str = "sortakool",
    author: dict = OWNER,
    head: int | None = REPO,
    base: int = REPO,
    sender: dict | None = None,
    repo: int = REPO,
    ref: str = "refs/heads/main",
    raw: str | None = None,
) -> bool:
    path = tmp_path / "event.json"
    payload = {
        "repository": {"id": repo},
        "sender": actor if sender is None else sender,
        "ref": ref,
        "deleted": False,
        "pull_request": {
            "head": {"repo": {"id": head} if head else None},
            "base": {"repo": {"id": base}},
            "user": author,
        },
    }
    path.write_text(json.dumps(payload) if raw is None else raw)
    result = subprocess.run(
        ["bash", str(HOOK)],
        env={
            "PATH": os.environ["PATH"],
            "GITHUB_REPOSITORY": "ray-manaloto/dotfiles-v2",
            "GITHUB_REPOSITORY_ID": str(REPO),
            "GITHUB_ACTOR": actor["login"],
            "GITHUB_ACTOR_ID": str(actor["id"]),
            "GITHUB_TRIGGERING_ACTOR": trigger,
            "GITHUB_EVENT_NAME": event,
            "GITHUB_REF": ref,
            "GITHUB_EVENT_PATH": str(path),
        },
        check=False,
    )
    return result.returncode == 0


@pytest.mark.parametrize("event", ["push", "pull_request", "workflow_dispatch"])
def test_owner_event_is_admitted(tmp_path: Path, event: str) -> None:
    assert admitted(tmp_path, event)


def test_same_repo_renovate_is_admitted(tmp_path: Path) -> None:
    assert admitted(tmp_path, actor=RENOVATE, trigger="renovate[bot]", author=RENOVATE)


@pytest.mark.parametrize(
    "overrides",
    [
        {"actor": OUTSIDER},
        {"trigger": "external"},
        {"trigger": ""},
        {"actor": {**OWNER, "id": OUTSIDER["id"]}},
        {"author": OUTSIDER},
        {"sender": RENOVATE},
        {"head": 1},
        {"head": None},
        {"base": 1},
        {"repo": 1},
        {"event": "pull_request_target"},
        {"event": "merge_group"},
        {"event": "workflow_run"},
        {"event": "push", "ref": "refs/heads/topic"},
        {"event": "workflow_dispatch", "ref": "refs/tags/v1"},
        {"raw": ""},
        {"raw": "{"},
        {"raw": "{}"},
    ],
)
def test_job_refused(tmp_path: Path, overrides: dict) -> None:
    assert not admitted(tmp_path, **overrides)
