"""gh-watch-run: PR lookup and event-driven versus polling mode selection."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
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


@pytest.mark.parametrize("scenario", ["native", "job", "enterprise", "github", "setup"])
def test_advisory_regressions(tmp_path, monkeypatch, capsys, scenario):
    if scenario in {"native", "job"}:
        log = (
            "2026-99-02T03:04:05Z malformed\n"
            "2026-05-02T03:04:05Z \x1b]title;hidden\x07visible"
            "\x1b]hidden\x1b\\ end\n"
        )
        if scenario == "job":
            progress = load("gh_watch_progress", "run-progress.py")
            (tmp_path / "log").write_text(log)
            fake = tmp_path / "gh"
            fake.write_text('#!/bin/sh\ncat "$LOG_FIXTURE"\n')
            fake.chmod(0o755)
            monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
            monkeypatch.setenv("LOG_FIXTURE", str(tmp_path / "log"))
            progress.print_log_tail(
                {"databaseId": 1, "name": "test"}, 42, None, None, 5, 300
            )
            output = capsys.readouterr().out
            assert "newest captured line 2026-05-02" in output
        else:
            transcript = tmp_path / "log"
            transcript.write_text(log)
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(SCRIPTS / "bounded-tail.py"),
                    "--file",
                    str(transcript),
                    "--lines",
                    "5",
                    "--label",
                    "fixture",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            output = result.stdout
        assert (
            "visible end" in output and "hidden" not in output and "\x1b" not in output
        )
    elif scenario in {"enterprise", "github"}:
        host = "ghe.example.com" if scenario == "enterprise" else "github.com"
        calls = []

        def fake_gh(*args):
            calls.append(args)
            return completed(f"https://{host}/o/r" if args[0] == "repo" else "{}")

        monkeypatch.setattr(FIND_PR, "gh", fake_gh)
        monkeypatch.setattr(sys, "argv", ["find-pr.py", "--run-id", "42"])
        assert FIND_PR.main() == 0
        expected = [("repo", "view", "--json", "url", "--jq", ".url")]
        if scenario == "github":
            expected.append(("api", "--hostname", host, "repos/o/r/actions/runs/42"))
        assert calls == expected
    else:
        env = build_env(tmp_path, pull_requests=[])
        allocator = tmp_path / "bin" / "mktemp"
        allocator.write_text("#!/bin/sh\nexit 1\n")
        allocator.chmod(0o755)
        result = run_watch(tmp_path, env, "--mode", "poll")
        assert result.returncode == 73
        assert "local setup failed" in result.stderr
        assert not (tmp_path / "fake" / "views").exists()


def completed(stdout: str = "", stderr: str = "", returncode: int = 0):
    return subprocess.CompletedProcess(["gh"], returncode, stdout, stderr)


@pytest.mark.parametrize(
    "scenario", ["active", "explicit", "bel", "reason", "limit", "tail"]
)
def test_final_advisory_regressions(tmp_path, monkeypatch, capsys, scenario):
    progress = load("gh_watch_progress", "run-progress.py")
    if scenario in {"active", "explicit"}:
        monkeypatch.setattr(
            progress,
            "gh",
            lambda *args: completed(
                json.dumps(run_document("failure")) if args[0] == "run" else "o/r"
            ),
        )
        selected = []
        monkeypatch.setattr(
            progress,
            "print_log_tail",
            lambda job, *args: selected.append(job["databaseId"]),
        )
        args = ["run-progress", "--run-id", "42", "--active-only"]
        if scenario == "explicit":
            args.extend(["--job-id", "101"])
        monkeypatch.setattr(sys, "argv", args)
        assert progress.main() == 0
        assert selected == ([101] if scenario == "explicit" else [])
        return
    if scenario == "bel":
        controls = load("watch_controls", "log_text.py")
        for prefix in [
            "\x1bP",
            "\x1bX",
            "\x1b^",
            "\x1b_",
            "\x90",
            "\x98",
            "\x9e",
            "\x9f",
        ]:
            assert list(
                controls.plain_lines([prefix + "before\aafter", "hidden\x1b\\shown"])
            ) == ["", "shown"]
        return
    source = tmp_path / "log"
    fake = tmp_path / "gh"
    if scenario == "reason":
        fake.write_text('#!/bin/sh\nprintf "access denied %s\\n" "$1" >&2\nexit 1\n')
    else:
        source.write_text(
            "z" * (1024 * 1024 + 1)
            if scenario == "limit"
            else "2026-05-02T03:04:05Z out of memory\n" + "discard\n" * 9000 + "last\n"
        )
        fake.write_text('#!/bin/sh\ncat "$LOG_FIXTURE"\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    monkeypatch.setenv("LOG_FIXTURE", str(source))
    progress.print_log_tail({"databaseId": 1, "name": "test"}, 42, None, "o/r", 1, 300)
    output = capsys.readouterr().out
    if scenario == "reason":
        assert "access denied api" in output and "access denied run" in output
    elif scenario == "limit":
        assert "read limit" in output
    else:
        assert "diagnostic resource signal:" in output and "out of memory" in output
        assert "newest captured line 2026-05-02" in output
        assert "last" in output and "discard" not in output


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


def pull(
    number: int,
    state: str = "open",
    sha: str = HEAD,
    head_repo: str = "o/r",
    base_repo: str = "o/r",
) -> dict:
    return {
        "number": number,
        "state": state,
        "head": {"sha": sha, "repo": {"full_name": head_repo}},
        "base": {"repo": {"full_name": base_repo}},
        "html_url": f"https://github.com/o/r/pull/{number}",
    }


def lookup(run: dict, commit_pulls=(), fetch=None, commit_error="", fetch_error=""):
    """Run select_pull_request against canned REST answers."""
    return FIND_PR.select_pull_request(
        run,
        lambda: (list(commit_pulls), commit_error),
        lambda n: (fetch(n) if fetch else None, fetch_error),
        "o/r",
    )


STUB_RUN = {"head_sha": HEAD, "event": "pull_request", "pull_requests": [{"number": 7}]}
NO_STUB_RUN = {"head_sha": HEAD, "event": "push", "pull_requests": []}
SEVEN = "https://github.com/o/r/pull/7"
NINE = "https://github.com/o/r/pull/9"


@pytest.mark.parametrize(
    ("run", "kwargs", "url", "reason_has"),
    [
        (STUB_RUN, {"fetch": pull}, SEVEN, "#7"),
        (NO_STUB_RUN, {"commit_pulls": [pull(9)]}, NINE, "#9"),
        # A stale stub (closed) must not hide the open PR that owns the commit.
        (
            STUB_RUN,
            {"fetch": lambda n: pull(n, state="closed"), "commit_pulls": [pull(9)]},
            NINE,
            "#9",
        ),
        # Fork pull requests are skipped (head repo differs from the base repo).
        (
            NO_STUB_RUN,
            {"commit_pulls": [pull(9, head_repo="fork/r")]},
            None,
            "same-repository",
        ),
        (NO_STUB_RUN, {"commit_pulls": [pull(9, state="closed")]}, None, "same-repo"),
        (NO_STUB_RUN, {"commit_pulls": [pull(9, sha="b" * 40)]}, None, "same-repo"),
        (
            {**NO_STUB_RUN, "event": "workflow_dispatch"},
            {},
            None,
            "workflow_dispatch",
        ),
        # Read failures are named in the reason with their HTTP status.
        (
            STUB_RUN,
            {"fetch_error": "repos/o/r/pulls/7: gh: Not Found (HTTP 404)"},
            None,
            "HTTP 404",
        ),
        (
            NO_STUB_RUN,
            {"commit_error": "repos/o/r/commits/x/pulls: gh: Forbidden (HTTP 403)"},
            None,
            "HTTP 403",
        ),
    ],
    ids=[
        "run-stub",
        "commit-pulls",
        "stale-stub",
        "fork",
        "closed",
        "head-moved",
        "dispatch",
        "stub-read-failure",
        "commit-read-failure",
    ],
)
def test_select_pull_request(run, kwargs, url, reason_has) -> None:
    got_url, reason = lookup(run, **kwargs)
    assert got_url == url
    assert reason_has in reason


@pytest.mark.parametrize(
    ("repo", "hosts_called"), [("o/r", {"github.com"}), ("ghe.example.com/o/r", set())]
)
def test_find_pr_main_pins_hostname_on_every_api_call(
    monkeypatch: pytest.MonkeyPatch, repo: str, hosts_called: set[str]
) -> None:
    calls: list[list[str]] = []

    def fake_gh(*arguments: str):
        calls.append(list(arguments))
        return subprocess.CompletedProcess(arguments, 1, "", "gh: Not Found (HTTP 404)")

    monkeypatch.setattr(FIND_PR, "gh", fake_gh)
    monkeypatch.setattr(sys, "argv", ["find-pr.py", "--run-id", "42", "--repo", repo])
    assert FIND_PR.main() == 0
    assert {c[c.index("--hostname") + 1] for c in calls} == hosts_called
    assert all(c[:2] == ["api", "--hostname"] for c in calls)


FAKE_GH = r"""#!/usr/bin/env bash
# Fake gh for watch-run.sh tests. FAKE_DIR holds counters and fixtures.
d="${FAKE_DIR}"
if [[ "$1 $2" == "api --hostname" ]]; then
  # REST reads made by find-pr.py: gh api --hostname HOST ENDPOINT
  case "$4" in
    repos/o/r/actions/runs/42) cat "${d}/api-run.json" ;;
    repos/o/r/pulls/7) cat "${d}/api-pull.json" ;;
    repos/o/r/commits/*) echo "[]" ;;
    *) echo "gh: Not Found (HTTP 404)" >&2; exit 1 ;;
  esac
  exit 0
fi
case "$1 $2" in
  "event listen")
    if [[ "$3" == "--help" ]]; then exit "${FAKE_LISTEN_HELP_STATUS:-0}"; fi
    echo $$ >"${d}/listen.pid"
    if [[ "${FAKE_LISTEN_FAILS:-0}" == "1" ]]; then exit 1; fi
    printf 'ev1\tcom.github.pull_request.check_suite.status.changed.v1\n'
    printf 'ev1\tcom.github.pull_request.check_suite.status.changed.v1\n'
    printf 'ev2\tcom.github.pull_request.head.changed.v1\n'
    # Handled after ev2, so its state read shows that ev2 is done.
    printf 'ev3\tcom.github.pull_request.last.v1\n'
    exec sleep 60
    ;;
  "run watch")
    # Ends once the watcher slept or read the state FAKE_VIEWS times. The limit stays below 5 s: then the watcher
    # reads the state on its own, which would hide a missing read after an event.
    while ((SECONDS < 4)); do
      [[ -s "${d}/delay" || $(cat "${d}/views" 2>/dev/null || echo 0) -ge ${FAKE_VIEWS:-99} ]] && break
      sleep 0.05
    done
    sleep "${FAKE_GRACE:-0}"
    echo "watched"
    exit 0
    ;;
  "run view")
    n=$(($(cat "${d}/views" 2>/dev/null || echo 0) + 1))
    echo "${n}" >"${d}/views"
    if ((n >= 2)); then cat "${d}/run-failed.json"; else cat "${d}/run-active.json"; fi
    ;;
  "repo view")
    echo "https://github.com/o/r"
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


def record_long_sleeps(tmp_path: Path, env: dict[str, str]) -> None:
    """Put a `sleep` first on PATH that notes the watcher's own waits (over 3 s) in fake/delay."""
    real_sleep = shutil.which("sleep")
    assert real_sleep is not None
    env["REAL_SLEEP"] = real_sleep
    sleep = tmp_path / "bin" / "sleep"
    sleep.write_text(
        '#!/bin/sh\nif [ "${1%.*}" -gt 3 ]; then echo "$1" > "$FAKE_DIR/delay"; fi\n'
        'exec "$REAL_SLEEP" "$1"\n'
    )
    sleep.chmod(0o755)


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
    # The first look at the run, then one for each of ev1, ev2 and ev3. The repeated ev1 gets none.
    env = build_env(tmp_path, pull_requests=[{"number": 7}], FAKE_VIEWS="4")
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


@pytest.mark.parametrize(
    ("pull_requests", "extra_env", "extra_args", "expected"),
    [
        ([], {}, [], "watch mode: polling (no pull request found"),
        (
            [{"number": 7}],
            {"FAKE_LISTEN_HELP_STATUS": "1"},
            [],
            "watch mode: polling (gh event listen is not available",
        ),
        (
            [{"number": 7}],
            {},
            ["--mode", "poll"],
            "watch mode: polling (--mode poll)",
        ),
        (
            [{"number": 7}],
            {},
            ["--no-progress"],
            "watch mode: native only (--no-progress)",
        ),
    ],
    ids=["no-pr", "no-event-listen", "forced-poll", "no-progress"],
)
def test_mode_reason(tmp_path: Path, pull_requests, extra_env, extra_args, expected):
    # Half a second more than the first look, so a listener that must not start has time to show up.
    views = "0" if "--no-progress" in extra_args else "1"
    env = build_env(tmp_path, pull_requests=pull_requests, **extra_env)
    env.update(FAKE_VIEWS=views, FAKE_GRACE="0.5")
    args = extra_args or ["--progress-every", "60"]
    result = run_watch(tmp_path, env, *args)
    assert result.returncode == 0, result.stderr
    assert expected in result.stdout
    assert not any(line.startswith("event ") for line in result.stdout.splitlines())
    assert not (tmp_path / "fake" / "listen.pid").exists()


def test_events_required_but_impossible_exits_69(tmp_path: Path) -> None:
    env = build_env(tmp_path, pull_requests=[])
    result = run_watch(tmp_path, env, "--progress-every", "60", "--mode", "events")
    assert result.returncode == 69
    assert "--mode events is not possible" in result.stderr


@pytest.mark.parametrize("conclusion", ["timed_out", "cancelled", "action_required"])
def test_poll_heartbeat_and_terminal_logs(tmp_path: Path, conclusion: str) -> None:
    env = build_env(tmp_path, pull_requests=[])
    record_long_sleeps(tmp_path, env)
    job = run_document("failure")
    job["jobs"][0]["conclusion"] = conclusion
    (tmp_path / "fake" / "run-failed.json").write_text(json.dumps(job))
    result = run_watch(
        tmp_path,
        env,
        "--mode",
        "poll",
        "--probe-every",
        "300",
        "--progress-every",
        "60",
    )
    assert result.returncode == 0, result.stderr
    assert 0 < int((tmp_path / "fake" / "delay").read_text()) <= 60
    assert (
        "latest log lines for job 101" in result.stdout.split("progress snapshot")[-1]
    )


def test_dead_event_stream_falls_back_to_polling(tmp_path: Path) -> None:
    env = build_env(tmp_path, pull_requests=[{"number": 7}], FAKE_LISTEN_FAILS="1")
    record_long_sleeps(tmp_path, env)
    result = run_watch(tmp_path, env, "--progress-every", "60")
    assert result.returncode == 0, result.stderr
    assert "watch mode: events" in result.stdout
    assert "event stream ended; polling for transitions" in result.stdout
