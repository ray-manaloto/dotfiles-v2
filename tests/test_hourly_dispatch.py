"""Exercise the pc timer and start monitor with no real leases, HTTP calls or waits."""

import json
import subprocess
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from tasks_py_loader import load_module

hourly = load_module("hourly_dispatch")
NOW = datetime(2026, 2, 1, 0, 31, tzinfo=UTC)
TARGET = {"repository": "ray-manaloto/demo", "workflow": "build.yml", "ref": "main"}
FAKE = "test" + "-lease"


def run(minutes, **overrides):
    return {
        "id": 1,
        "run_attempt": 1,
        "event": "schedule",
        "status": "completed",
        "conclusion": "success",
        "created_at": (NOW - timedelta(minutes=minutes)).isoformat(),
        "run_started_at": (NOW - timedelta(minutes=minutes)).isoformat(),
        **overrides,
    }


def dispatched(**overrides):
    return run(
        0, event="repository_dispatch", actor={"id": hourly.AGENTS_ID}, **overrides
    )


@pytest.fixture
def api(tmp_path, monkeypatch):
    state = SimpleNamespace(
        rows=[],
        active=[],
        jobs={"jobs": [], "total_count": 0},
        after=[dispatched(id=2)],
        branch="main",
        leases=[],
        posts=[],
        calls=[],
    )
    config = tmp_path / "targets.json"
    config.write_text(json.dumps({"$schema": "test", "workflows": [TARGET]}))
    monkeypatch.setattr(hourly, "TARGETS", config)
    monkeypatch.setattr(
        hourly,
        "time",
        SimpleNamespace(sleep=lambda seconds: None, monotonic=lambda: 0.0),
    )
    monkeypatch.setattr(
        hourly,
        "datetime",
        SimpleNamespace(now=lambda tz: NOW, fromisoformat=datetime.fromisoformat),
    )
    monkeypatch.setattr(
        hourly.ref_publish, "_resolve_tool", lambda name, **_: f"/fake/{name}"
    )
    monkeypatch.setenv("GH_DEBUG", "api")

    def fake(cmd, **kwargs):
        env = kwargs["env"]
        assert "GH_DEBUG" not in env and FAKE not in " ".join(cmd)
        if cmd[0] == "/fake/fnox":
            state.leases.append(cmd[cmd.index("create") + 1])
            return subprocess.CompletedProcess(cmd, 0, f"GH_TOKEN={FAKE}")
        assert cmd[:4] == ["/fake/gh", "api", "--hostname", "github.com"]
        assert env["GH_TOKEN"] == FAKE
        path = cmd[4]
        state.calls.append(path)
        if path.endswith("/dispatches"):
            state.posts.append(cmd[4:])
            return subprocess.CompletedProcess(cmd, 0, "")
        if cmd[5:] == ["--jq", ".default_branch"]:
            return subprocess.CompletedProcess(cmd, 0, state.branch)
        if "/attempts/" in path:
            assert (
                path
                == "repos/ray-manaloto/demo/actions/runs/42/attempts/3/jobs?per_page=100"
            )
            return subprocess.CompletedProcess(cmd, 0, json.dumps(state.jobs))
        assert "/actions/workflows/build.yml/runs?branch=main&" in path
        if "status=in_progress" in path:
            rows = state.active
        elif "event=repository_dispatch" in path:
            rows = state.after
        else:
            rows = state.rows
        params = parse_qs(urlsplit(path).query)
        if "created" in params:
            query = params["created"][0]
            low, _, high = query.removeprefix(">=").partition("..")
            rows = [r for r in rows if low <= r["created_at"][:10] <= (high or "9999")]
        size = int(params["per_page"][0])
        start = (int(params.get("page", ["1"])[0]) - 1) * size
        response = {
            "total_count": len(rows),
            "workflow_runs": rows[start : start + size],
        }
        return subprocess.CompletedProcess(cmd, 0, json.dumps(response))

    monkeypatch.setattr(hourly.ref_publish.subprocess, "run", fake)
    return state


def test_rejected_events_cannot_hide_a_start_on_the_next_page(api):
    rejected = [
        run(0, id=i, event="repository_dispatch", actor={"id": 42})
        for i in range(100, 200)
    ]
    api.rows = [*rejected, run(15)]
    assert hourly.process(**TARGET, check=True, now=NOW)[0]
    assert hourly.process(**TARGET, check=False, now=NOW)[0]
    assert not api.posts
    api.rows = [run(80)]
    api.after = [*rejected, dispatched(id=2)]
    assert hourly.process(**TARGET, check=False, now=NOW)[0]
    assert len(api.posts) == 1


def test_no_post_when_rejected_events_reach_the_github_search_limit(api):
    api.rows = [run(0, event="repository_dispatch", actor={"id": 42})] * 1000
    assert not hourly.process(**TARGET, check=False, now=NOW)[0]
    assert not api.posts


@pytest.mark.parametrize(
    "row",
    [
        run(44.99),
        run(180, status="in_progress", conclusion=None),
        run(180, status="queued", conclusion=None, run_started_at=None),
        run(180, status="waiting", conclusion=None, run_started_at=None),
    ],
)
def test_recent_or_active_run_anywhere_on_page_suppresses_post(api, row):
    api.rows = [run(200, id=3), row]
    assert hourly.process(**TARGET, check=False, now=NOW)[0]
    assert api.posts == []


def test_older_in_progress_rerun_suppresses_post(api):
    api.rows = [run(80)]
    api.active = [run(180, status="in_progress", conclusion=None)]
    assert hourly.process(**TARGET, check=False, now=NOW)[0]
    assert api.posts == []


@pytest.mark.parametrize("queued", [True, False])
@pytest.mark.parametrize("days", [2, 29])
def test_rerun_created_before_the_first_page_still_counts(api, queued, days):
    earlier = run(5, id=42, run_attempt=3, created_at=run(days * 1440)["created_at"])
    if queued:
        earlier.update(status="queued", conclusion=None)
    api.rows = [run(200 + i, id=100 + i) for i in range(100)] + [earlier]
    assert hourly.process(**TARGET, check=True, now=NOW)[0] is not queued
    assert hourly.process(**TARGET, check=False, now=NOW)[0]
    assert not api.posts


@pytest.mark.parametrize(
    "conclusion", ["startup_failure", "cancelled", "failure", "timed_out"]
)
def test_a_timestamp_without_a_job_is_not_a_start(api, conclusion):
    api.rows = [run(5, id=42, run_attempt=3, conclusion=conclusion), run(190)]
    assert not hourly.process(**TARGET, check=True, now=NOW)[0]
    assert hourly.process(**TARGET, check=False, now=NOW)[0]
    assert len(api.posts) == 1


def test_waiting_run_blocks_duplicates_but_needs_a_started_job_for_doctor(api):
    api.rows = [run(5, id=42, run_attempt=3, status="waiting", conclusion=None)]
    assert hourly.process(**TARGET, check=False, now=NOW)[0]
    assert not any("/attempts/" in path for path in api.calls)
    assert not hourly.process(**TARGET, check=True, now=NOW)[0]
    job = {"started_at": None, "conclusion": None, "runner_id": 17}
    api.jobs = {"jobs": [job], "total_count": 1}
    assert not hourly.process(**TARGET, check=True, now=NOW)[0]
    job["started_at"] = NOW.isoformat()
    assert hourly.process(**TARGET, check=True, now=NOW)[0]
    assert not api.posts


@pytest.mark.parametrize("conclusion", ["cancelled", "failure"])
def test_unsuccessful_attempt_needs_a_runner_and_complete_job_evidence(api, conclusion):
    api.rows = [run(5, id=42, run_attempt=3, conclusion=conclusion)]
    job = {"started_at": NOW.isoformat(), "conclusion": conclusion, "runner_id": 17}
    api.jobs = {"jobs": [job], "total_count": 1}
    assert hourly.process(**TARGET, check=True, now=NOW)[0]
    assert hourly.process(**TARGET, check=False, now=NOW)[0]
    api.jobs["total_count"] = 2
    assert not hourly.process(**TARGET, check=False, now=NOW)[0]
    assert not api.posts
    api.jobs["total_count"] = 1
    job["runner_id"] = None
    assert hourly.process(**TARGET, check=False, now=NOW)[0]
    assert len(api.posts) == 1


@pytest.mark.parametrize("rows", [[], [run(45)], [run(1, conclusion="skipped")]])
def test_only_the_fixed_event_is_sent_then_the_run_is_confirmed(api, rows):
    api.rows = rows
    assert hourly.process(**TARGET, check=False, now=NOW)[0]
    assert api.leases == ["gh-demo"]
    assert api.posts == [
        [
            "repos/ray-manaloto/demo/dispatches",
            "--method",
            "POST",
            "-f",
            "event_type=hourly-build",
        ]
    ]


def test_no_write_if_branch_changed_or_history_unreadable(api):
    api.branch = "other"
    assert not hourly.process(**TARGET, check=False, now=NOW)[0]
    api.branch = "main"
    for bad in (run(50, run_started_at="invalid"), run(5, status="unknown"), {}):
        api.rows = [bad]
        assert not hourly.process(**TARGET, check=False, now=NOW)[0]
    assert not api.posts


def test_accepted_event_without_a_new_start_fails_without_resending(api):
    other = run(0, event="repository_dispatch", actor={"id": 42})
    api.rows = [
        other,
        run(61, event="repository_dispatch", actor={"id": hourly.AGENTS_ID}),
    ]
    api.after = [
        other,
        dispatched(id=1),
        dispatched(id=2, status="queued", conclusion=None),
    ]
    assert not hourly.process(**TARGET, check=False, now=NOW)[0]
    assert len(api.posts) == 1


def test_manual_start_is_refused_and_an_immediate_failure_is_reported(
    api, monkeypatch, capsys, tmp_path
):
    monkeypatch.setattr(hourly, "CGROUP", tmp_path / "cgroup")
    hourly.CGROUP.write_text("0::/other.service")
    assert hourly.main(["--scheduled"]) == 2
    assert not api.leases
    hourly.CGROUP.write_text("0::/app.slice/dev.mise.hourly-dispatch.service")
    api.after = [dispatched(id=2, conclusion="failure")]
    assert hourly.main(["--scheduled"]) == 1
    assert "did not succeed" in capsys.readouterr().err


def test_doctor_is_read_only_and_only_counts_actual_starts(api, capsys):
    api.rows = [run(120)]
    assert hourly.process(**TARGET, check=True, now=NOW)[0]
    api.rows.append(run(1, status="pending", conclusion=None))
    assert not hourly.process(**TARGET, check=True, now=NOW + timedelta(seconds=1))[0]
    api.rows = []
    assert hourly.main(["--check"]) == 1
    error = capsys.readouterr().err
    assert hourly.TIMER in error and "ray-manaloto/demo/build.yml" in error
    assert not api.posts


def test_one_failed_post_stays_red_and_does_not_stop_the_other_target(
    api, monkeypatch, capsys
):
    second = {**TARGET, "repository": "ray-manaloto/second"}
    monkeypatch.setattr(hourly, "targets", lambda: [TARGET, second])
    fake = hourly.ref_publish.subprocess.run

    def reject_first(cmd, **kwargs):
        if "repos/ray-manaloto/demo/dispatches" in cmd:
            return subprocess.CompletedProcess(cmd, 1, FAKE, FAKE)
        return fake(cmd, **kwargs)

    monkeypatch.setattr(hourly.ref_publish.subprocess, "run", reject_first)
    assert hourly.run(check=False) == 1
    out, err = capsys.readouterr()
    assert FAKE not in out + err
    assert (
        "demo/build.yml: could not send" in err and "second/build.yml: started" in out
    )
    assert api.leases == ["gh-demo", "gh-second"]


def test_refuse_inputs_bad_declarations_and_caller_supplied_targets(api):
    for change in (
        {"inputs": {}},
        {"ref": "dev"},
        {"workflow": "../a.yml"},
        {"repository": "other/demo"},
    ):
        hourly.TARGETS.write_text(
            json.dumps({"$schema": "test", "workflows": [TARGET, {**TARGET, **change}]})
        )
        assert hourly.run(check=False) == 1
    assert hourly.main(["--scheduled", "other.yml"]) == 2
    assert not api.leases


def test_a_stalled_call_fails_its_repository_and_the_next_one_is_still_tried(
    api, monkeypatch, capsys
):
    second = {**TARGET, "repository": "ray-manaloto/second"}
    monkeypatch.setattr(hourly, "targets", lambda: [TARGET, second])
    fake = hourly.ref_publish.subprocess.run

    def stall_first(cmd, **kwargs):
        if cmd[0] == "/fake/gh" and cmd[4].startswith("repos/ray-manaloto/demo/"):
            limit = kwargs.get("timeout")
            assert limit, "a call without a time limit hangs until the unit is killed"
            raise subprocess.TimeoutExpired(cmd, limit)
        return fake(cmd, **kwargs)

    monkeypatch.setattr(hourly.ref_publish.subprocess, "run", stall_first)
    assert hourly.run(check=False) == 1
    out, err = capsys.readouterr()
    assert "demo/build.yml: could not read workflow starts" in err
    assert "/fake/" not in out + err
    assert "second/build.yml: started" in out


@pytest.mark.parametrize(("check", "allowed"), [(False, 270), (True, 80)])
def test_every_call_gets_what_is_left_of_its_repository_share(
    api, monkeypatch, check, allowed
):
    second = {**TARGET, "repository": "ray-manaloto/second"}
    monkeypatch.setattr(hourly, "targets", lambda: [TARGET, second])
    clock = SimpleNamespace(now=1000.0)

    def sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(
        hourly, "time", SimpleNamespace(sleep=sleep, monotonic=lambda: clock.now)
    )
    fake = hourly.ref_publish.subprocess.run
    limits = []

    def slow(cmd, **kwargs):
        limit = kwargs.get("timeout")
        assert limit and 0 < limit <= 30
        limits.append(limit)
        clock.now += min(limit, 29)
        if limit < 29:
            raise subprocess.TimeoutExpired(cmd, limit)
        return fake(cmd, **kwargs)

    monkeypatch.setattr(hourly.ref_publish.subprocess, "run", slow)
    api.after = []
    assert hourly.run(check=check) == 1
    assert clock.now - 1000 <= allowed
    assert api.leases == ["gh-demo", "gh-second"]
    assert min(limits) < 30
