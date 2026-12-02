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


@pytest.fixture
def hook_environment() -> dict[str, str]:
    # conftest resolves pinned tools before isolating each test's HOME.
    env = {
        key: os.environ[key] for key in ("PATH", "HOME", "USER") if key in os.environ
    }
    try:
        subprocess.run(
            ["jq", "-ne", "true"], env=env, check=True, stdout=subprocess.DEVNULL
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        pytest.fail(f"Admission-hook tests require a working jq: {exc}", pytrace=False)
    return env


def admitted(
    tmp_path: Path,
    hook_environment: dict[str, str],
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
            **hook_environment,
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
def test_owner_event_is_admitted(
    tmp_path: Path, hook_environment: dict[str, str], event: str
) -> None:
    assert admitted(tmp_path, hook_environment, event)


def test_same_repo_renovate_is_admitted(
    tmp_path: Path, hook_environment: dict[str, str]
) -> None:
    assert admitted(
        tmp_path,
        hook_environment,
        actor=RENOVATE,
        trigger="renovate[bot]",
        author=RENOVATE,
    )


def test_retiring_runner_refuses_a_new_job(
    tmp_path: Path, hook_environment: dict[str, str]
) -> None:
    # The host claimed this disposable runner when its idle deadline expired.
    (Path(hook_environment["HOME"]) / ".pc-gate-admission").mkdir()
    assert not admitted(tmp_path, hook_environment)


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
def test_job_refused(
    tmp_path: Path, hook_environment: dict[str, str], overrides: dict
) -> None:
    assert not admitted(tmp_path, hook_environment, **overrides)
