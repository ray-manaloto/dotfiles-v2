"""gh-watch-run: PR lookup and event-driven versus polling mode selection."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = (
    Path(__file__).resolve().parents[1]
    / "unix"
    / "home"
    / ".agents"
    / "skills"
    / "gh-watch-run"
    / "scripts"
)
WATCH = SCRIPTS / "watch-run.sh"


def load(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FIND_PR = load("gh_watch_run_find_pr", "find-pr.py")


def completed(stdout: str = "", stderr: str = "", returncode: int = 0):
    return subprocess.CompletedProcess(["gh"], returncode, stdout, stderr)


def run_document(job_state: str) -> dict:
    failed = job_state == "failure"
    step = {
        "number": 3,
        "name": "Export image",
        "status": "completed" if failed else "in_progress",
        "conclusion": "failure" if failed else None,
        "startedAt": "2026-07-23T01:01:00Z",
        "completedAt": "2026-07-23T01:05:00Z" if failed else None,
    }
    return {
        "status": "in_progress",
        "conclusion": None,
        "startedAt": "2026-07-23T01:00:00Z",
        "updatedAt": "2026-07-23T01:05:00Z",
        "url": "https://example.invalid/run/42",
        "jobs": [
            {
                "databaseId": 101,
                "name": "large image",
                "status": step["status"],
                "conclusion": step["conclusion"],
                "startedAt": "2026-07-23T01:00:00Z",
                "completedAt": step["completedAt"],
                "steps": [step],
            }
        ],
    }


HEAD = "a" * 40


def pull(number: int, state: str = "open", sha: str = HEAD) -> dict:
    return {
        "number": number,
        "state": state,
        "head": {"sha": sha},
        "html_url": f"https://github.com/o/r/pull/{number}",
    }


def test_select_pr_from_run_pull_requests() -> None:
    run = {"head_sha": HEAD, "event": "pull_request", "pull_requests": [{"number": 7}]}
    url, _ = FIND_PR.select_pull_request(run, lambda: [], lambda n: pull(n))
    assert url == "https://github.com/o/r/pull/7"


def test_select_pr_falls_back_to_commit_pulls() -> None:
    run = {"head_sha": HEAD, "event": "push", "pull_requests": []}
    url, _ = FIND_PR.select_pull_request(run, lambda: [pull(9)], lambda n: None)
    assert url == "https://github.com/o/r/pull/9"


@pytest.mark.parametrize(
    "candidate",
    [pull(5, state="closed"), pull(5, sha="b" * 40)],
    ids=["closed", "head-moved"],
)
def test_select_pr_rejects_closed_or_moved_head(candidate: dict) -> None:
    run = {"head_sha": HEAD, "event": "push", "pull_requests": []}
    url, reason = FIND_PR.select_pull_request(run, lambda: [candidate], lambda n: None)
    assert url is None
    assert reason


def test_select_pr_none_for_push_without_pr() -> None:
    run = {"head_sha": HEAD, "event": "workflow_dispatch", "pull_requests": []}
    url, reason = FIND_PR.select_pull_request(run, lambda: [], lambda n: None)
    assert url is None
    assert "workflow_dispatch" in reason


def test_split_repo_host() -> None:
    assert FIND_PR.split_repo("o/r") == ("github.com", "o/r")
    assert FIND_PR.split_repo("ghe.example.com/o/r") == ("ghe.example.com", "o/r")


FAKE_GH = r"""#!/usr/bin/env bash
# Fake gh for watch-run.sh tests. FAKE_DIR holds counters and fixtures.
d="${FAKE_DIR}"
case "$1 $2" in
  "event listen")
    if [[ "$3" == "--help" ]]; then exit "${FAKE_LISTEN_HELP_STATUS:-0}"; fi
    echo $$ >"${d}/listen.pid"
    if [[ "${FAKE_LISTEN_FAILS:-0}" == "1" ]]; then exit 1; fi
    printf 'ev1\tcom.github.pull_request.check_suite.status.changed.v1\n'
    printf 'ev1\tcom.github.pull_request.check_suite.status.changed.v1\n'
    printf 'ev2\tcom.github.pull_request.head.changed.v1\n'
    exec sleep 60
    ;;
  "run watch")
    sleep 3
    echo "watched"
    exit 0
    ;;
  "run view")
    n=$(($(cat "${d}/views" 2>/dev/null || echo 0) + 1))
    echo "${n}" >"${d}/views"
    if ((n >= 2)); then cat "${d}/run-failed.json"; else cat "${d}/run-active.json"; fi
    ;;
  "repo view")
    echo "o/r"
    ;;
  "api repos/o/r/actions/runs/42")
    cat "${d}/api-run.json"
    ;;
  "api repos/o/r/pulls/7")
    cat "${d}/api-pull.json"
    ;;
  "api repos/o/r/commits/"*)
    echo "[]"
    ;;
  "api -H")
    echo "2026-07-23T01:05:00Z log line"
    ;;
  *)
    echo "fake gh: unexpected: $*" >&2
    exit 97
    ;;
esac
"""


def build_env(
    tmp_path: Path, *, pull_requests: list[dict], **extra: str
) -> dict[str, str]:
    fake = tmp_path / "fake"
    bin_dir = tmp_path / "bin"
    fake.mkdir()
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(FAKE_GH, encoding="utf-8")
    (bin_dir / "gh").chmod(0o755)
    (fake / "run-active.json").write_text(json.dumps(run_document("in_progress")))
    (fake / "run-failed.json").write_text(json.dumps(run_document("failure")))
    (fake / "api-run.json").write_text(
        json.dumps(
            {"head_sha": HEAD, "event": "pull_request", "pull_requests": pull_requests}
        )
    )
    (fake / "api-pull.json").write_text(json.dumps(pull(7)))
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "FAKE_DIR": str(fake),
    }
    env.update(extra)
    return env


def run_watch(
    tmp_path: Path, env: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(WATCH), "--run-id", "42", "--repo", "o/r", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        stdin=subprocess.DEVNULL,
    )


def pid_alive(pid_file: Path) -> bool:
    pid = int(pid_file.read_text().strip())
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_event_mode_rereads_state_dedupes_events_and_stops_listener(
    tmp_path: Path,
) -> None:
    env = build_env(tmp_path, pull_requests=[{"number": 7}])
    result = run_watch(tmp_path, env, "--progress-every", "60")
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "watch mode: events" in out
    assert "https://github.com/o/r/pull/7" in out
    assert out.count("event check_suite.status.changed.v1") == 1
    assert out.count("event head.changed.v1") == 1
    # The first event re-reads state and sees the failure; the head event sees no change.
    assert out.count("progress transition") == 1
    assert "watched" in out
    assert not pid_alive(tmp_path / "fake" / "listen.pid")


def test_poll_mode_when_run_has_no_pull_request(tmp_path: Path) -> None:
    env = build_env(tmp_path, pull_requests=[])
    result = run_watch(tmp_path, env, "--progress-every", "60")
    assert result.returncode == 0, result.stderr
    assert "watch mode: polling" in result.stdout
    assert "event " not in result.stdout.replace("watch mode", "")
    assert not (tmp_path / "fake" / "listen.pid").exists()


def test_poll_mode_forced(tmp_path: Path) -> None:
    env = build_env(tmp_path, pull_requests=[{"number": 7}])
    result = run_watch(tmp_path, env, "--progress-every", "60", "--mode", "poll")
    assert result.returncode == 0, result.stderr
    assert "watch mode: polling (--mode poll)" in result.stdout


def test_poll_mode_when_event_listen_unavailable(tmp_path: Path) -> None:
    env = build_env(
        tmp_path, pull_requests=[{"number": 7}], FAKE_LISTEN_HELP_STATUS="1"
    )
    result = run_watch(tmp_path, env, "--progress-every", "60")
    assert result.returncode == 0, result.stderr
    assert "watch mode: polling (gh event listen is not available" in result.stdout


def test_events_required_but_impossible_exits_69(tmp_path: Path) -> None:
    env = build_env(tmp_path, pull_requests=[])
    result = run_watch(tmp_path, env, "--progress-every", "60", "--mode", "events")
    assert result.returncode == 69
    assert "--mode events is not possible" in result.stderr


def test_dead_event_stream_falls_back_to_polling(tmp_path: Path) -> None:
    env = build_env(tmp_path, pull_requests=[{"number": 7}], FAKE_LISTEN_FAILS="1")
    result = run_watch(tmp_path, env, "--progress-every", "60")
    assert result.returncode == 0, result.stderr
    assert "watch mode: events" in result.stdout
    assert "event stream ended; polling for transitions" in result.stdout


def test_no_progress_is_native_only(tmp_path: Path) -> None:
    env = build_env(tmp_path, pull_requests=[{"number": 7}])
    result = run_watch(tmp_path, env, "--no-progress")
    assert result.returncode == 0, result.stderr
    assert "watch mode: native only (--no-progress)" in result.stdout
    assert not (tmp_path / "fake" / "listen.pid").exists()
