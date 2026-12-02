import pytest
from tasks_py_loader import load_module

ci_metrics = load_module("ci_metrics")


def test_summarize_tracks_amd64_build_duration_by_day_and_commit() -> None:
    history = [
        {
            "run": {
                "id": 12,
                "run_number": 12,
                "run_attempt": 2,
                "created_at": "2026-12-02T12:00:00Z",
                "run_started_at": "2026-12-02T12:02:00Z",
                "head_sha": "abc123",
                "conclusion": "success",
                "pull_requests": [{"number": 418}],
            },
            "jobs": [
                {
                    "name": "Image Build (linux/amd64)",
                    "run_attempt": 2,
                    "status": "completed",
                    "conclusion": "success",
                    "started_at": "2026-12-02T12:02:00Z",
                    "completed_at": "2026-12-02T12:42:00Z",
                    "steps": [
                        {
                            "name": "Build docker/ubuntu/Dockerfile",
                            "status": "completed",
                            "conclusion": "success",
                            "started_at": "2026-12-02T12:05:00Z",
                            "completed_at": "2026-12-02T12:40:00Z",
                        }
                    ],
                }
            ],
        }
    ]

    report = ci_metrics.summarize(history, 3600)
    output = ci_metrics.markdown(report)

    assert report["run_count"] == 1
    assert report["completed_run_count"] == 1
    assert "Workflow runs sampled: 1" in output
    assert "Workflow runs with a completed latest attempt: 1" in output
    assert "Workflow runs with a cancelled latest attempt: 0 / 1" in output
    assert "Workflow runs with a timed-out latest attempt: 0 / 1" in output
    assert report["workflow_start_latency_seconds"] == {
        "sample_count": 1,
        "median": 120.0,
        "p90": 120.0,
    }
    assert report["daily_platform_durations"] == [
        {
            "date": "2026-12-02",
            "platform": "linux/amd64",
            "count": 1,
            "median_seconds": 2400.0,
            "max_seconds": 2400.0,
        }
    ]
    assert report["amd64_runs"][0]["api_head_sha"] == "abc123"
    assert report["amd64_runs"][0]["checkout_sha"] is None
    assert report["amd64_runs"][0]["pull_requests"] == [418]
    assert report["amd64_runs"][0]["attempt"] == 2
    assert report["step_durations"][0]["median_seconds"] == 2100.0


def test_seconds_accepts_missing_or_invalid_timestamps() -> None:
    assert ci_metrics.seconds(None, "2026-12-02T12:00:00Z") is None
    assert ci_metrics.seconds("bad", "2026-12-02T12:00:00Z") is None
    assert ci_metrics.seconds("2026-12-02T12:00:00Z", "2026-12-02T12:00:01Z") == 1.0
    assert ci_metrics.seconds("2026-12-02T12:00:00", "2026-12-02T12:00:01Z") is None
    assert ci_metrics.seconds("2026-12-02T12:00:01Z", "2026-12-02T12:00:00Z") is None


def test_duration_p90_uses_nearest_rank() -> None:
    history = [
        {
            "run": {"id": index, "created_at": "2026-12-02T12:00:00Z"},
            "jobs": [
                {
                    "name": "Image Build (linux/amd64)",
                    "status": "completed",
                    "conclusion": "success",
                    "started_at": "2026-12-02T12:00:00Z",
                    "completed_at": f"2026-12-02T12:00:{index:02d}Z",
                    "steps": [],
                }
            ],
        }
        for index in range(1, 11)
    ]

    report = ci_metrics.summarize(history, 3600)

    assert report["job_durations"][0]["p90_seconds"] == 9.0


def test_unresolved_image_matrix_placeholder_is_excluded_from_platform_metrics() -> (
    None
):
    history = [
        {
            "run": {"id": 13, "run_number": 13, "created_at": "2026-12-02T12:00:00Z"},
            "jobs": [
                {
                    "name": "Image Build (linux/amd64)",
                    "status": "completed",
                    "conclusion": "success",
                    "started_at": "2026-12-02T12:00:00Z",
                    "completed_at": "2026-12-02T12:00:10Z",
                    "steps": [],
                },
                {
                    "name": "Image Build (unknown)",
                    "status": "completed",
                    "conclusion": "failure",
                    "started_at": "2026-12-02T12:00:00Z",
                    "completed_at": "2026-12-02T12:59:00Z",
                    "steps": [
                        {
                            "name": "Placeholder",
                            "started_at": "2026-12-02T12:00:00Z",
                            "completed_at": "2026-12-02T12:59:00Z",
                        }
                    ],
                },
            ],
        }
    ]

    report = ci_metrics.summarize(history, 3600)
    output = ci_metrics.markdown(report)

    assert report["raw_job_record_count"] == 2
    assert report["excluded_placeholder_count"] == 1
    assert report["job_attempt_count"] == 1
    assert "Raw job records returned: 2" in output
    assert "Excluded unresolved image matrix placeholders: 1" in output
    assert "Job attempts in metrics denominator: 1" in output
    assert report["platform_durations"] == [
        {
            "name": "linux/amd64",
            "count": 1,
            "median_seconds": 10.0,
            "p90_seconds": 10.0,
            "max_seconds": 10.0,
        }
    ]
    assert report["daily_platform_durations"] == [
        {
            "date": "2026-12-02",
            "platform": "linux/amd64",
            "count": 1,
            "median_seconds": 10.0,
            "max_seconds": 10.0,
        }
    ]
    assert report["image_threshold_exceeded_count"] == 0
    assert all(row["job"] != "Image Build (unknown)" for row in report["job_outcomes"])
    assert all(
        row["name"] != "Image Build (unknown)" for row in report["job_durations"]
    )


def test_outcomes_include_skipped_and_incomplete_jobs_but_only_terminal_jobs_have_durations() -> (
    None
):
    history = [
        {
            "run": {
                "id": 14,
                "run_number": 14,
                "created_at": "2026-12-02T12:00:00Z",
                "run_started_at": "2026-12-02T12:00:01Z",
            },
            "jobs": [
                {
                    "name": "Compose",
                    "status": "in_progress",
                    "started_at": "2026-12-02T12:00:02Z",
                    "completed_at": "2026-12-02T12:05:02Z",
                    "steps": [
                        {
                            "name": "Still running",
                            "status": "in_progress",
                            "started_at": "2026-12-02T12:00:02Z",
                            "completed_at": "2026-12-02T12:05:02Z",
                        }
                    ],
                },
                {
                    "name": "Image Build (linux/amd64)",
                    "status": "completed",
                    "conclusion": "cancelled",
                    "started_at": "2026-12-02T12:00:02Z",
                    "completed_at": "2026-12-02T12:04:02Z",
                    "steps": [],
                },
                {
                    "name": "Image Build (unknown)",
                    "status": "completed",
                    "conclusion": "cancelled",
                    "started_at": "2026-12-02T12:00:02Z",
                    "completed_at": "2026-12-02T12:59:02Z",
                    "steps": [],
                },
                {
                    "name": "Skipped check",
                    "status": "completed",
                    "conclusion": "skipped",
                    "started_at": "2026-12-02T12:00:02Z",
                    "completed_at": "2026-12-02T12:59:02Z",
                    "steps": [
                        {
                            "name": "Skipped step",
                            "status": "completed",
                            "conclusion": "skipped",
                            "started_at": "2026-12-02T12:00:02Z",
                            "completed_at": "2026-12-02T12:59:02Z",
                        }
                    ],
                },
            ],
        }
    ]

    report = ci_metrics.summarize(history, 3600)
    outcomes = {
        (row["job"], row["outcome"]): row["attempts"] for row in report["job_outcomes"]
    }

    assert report["job_attempt_count"] == 3
    assert report["raw_job_record_count"] == 4
    assert report["excluded_placeholder_count"] == 1
    assert report["completed_jobs"] == 1
    assert report["incomplete_jobs"] == 1
    assert report["skipped_jobs"] == 1
    assert report["cancelled_jobs"] == 1
    assert ("Compose", "in_progress") in outcomes
    assert ("Skipped check", "skipped") in outcomes
    assert all(row["name"] != "Compose" for row in report["job_durations"])
    assert report["interrupted_job_elapsed"][0]["name"] == "Image Build (linux/amd64)"
    assert report["interrupted_job_elapsed"][0]["max_seconds"] == 240.0
    assert report["step_durations"] == []


def test_missing_run_and_job_attempts_remain_unknown() -> None:
    report = ci_metrics.summarize(
        [{"run": {"id": 17}, "jobs": []}],
        3600,
    )

    assert report["runs"][0]["attempt"] is None
    assert report["raw_job_record_count"] == 0
    assert report["excluded_placeholder_count"] == 0
    assert report["job_attempt_count"] == 0


def test_unscoped_job_attempt_does_not_identify_an_unmarked_sibling() -> None:
    report = ci_metrics.summarize(
        [
            {
                "run": {"id": 20},
                "jobs": [
                    {"name": "identified", "run_attempt": 2},
                    {"name": "also attempt two"},
                ],
            }
        ],
        3600,
    )

    assert report["runs"][0]["attempt"] == 2
    assert [job["attempt"] for job in report["jobs"]] == [2, None]


@pytest.mark.parametrize(
    "history",
    [
        [
            {
                "run": {"id": 18},
                "jobs": [
                    {"name": "first", "run_attempt": 1},
                    {"name": "second", "run_attempt": 2},
                ],
            }
        ],
        [
            {
                "run": {"id": 19, "run_attempt": 1},
                "jobs": [{"name": "newer than run", "run_attempt": 2}],
            }
        ],
    ],
)
def test_conflicting_attempt_identity_is_reported_as_sanitized_error(history) -> None:
    with pytest.raises(RuntimeError, match="conflicting"):
        ci_metrics.summarize(history, 3600)


def test_daily_platform_dates_and_amd64_order_use_utc_execution_time() -> None:
    history = [
        {
            "run": {
                "id": 16,
                "run_number": 16,
                "created_at": "2026-12-02T05:00:00Z",
                "head_sha": "api-head-later",
                "pull_requests": [],
            },
            "jobs": [
                {
                    "name": "Image Build (linux/amd64)",
                    "run_attempt": 2,
                    "status": "completed",
                    "conclusion": "success",
                    "started_at": "2026-12-02T00:30:00+02:00",
                    "completed_at": "2026-12-02T00:30:10+02:00",
                    "steps": [],
                }
            ],
        },
        {
            "run": {
                "id": 15,
                "run_number": 15,
                "created_at": "2026-12-01T20:00:00Z",
                "head_sha": "api-head-earlier",
                "pull_requests": [],
            },
            "jobs": [
                {
                    "name": "Image Build (linux/amd64)",
                    "run_attempt": 1,
                    "status": "completed",
                    "conclusion": "success",
                    "started_at": "2026-12-01T23:00:00Z",
                    "completed_at": "2026-12-01T23:00:10Z",
                    "steps": [],
                }
            ],
        },
    ]

    report = ci_metrics.summarize(history, 3600)
    output = ci_metrics.markdown(report)

    assert [job["api_head_sha"] for job in report["amd64_runs"]] == [
        "api-head-later",
        "api-head-earlier",
    ]
    assert [row["date"] for row in report["daily_platform_durations"]] == ["2026-12-01"]
    assert "Execution date (UTC)" in output
    assert "API head SHA" in output
    assert "Checkout SHA" in output
    assert "unavailable" in output


def test_api_rejects_non_object_json_response(monkeypatch) -> None:
    monkeypatch.setattr(ci_metrics, "_run", lambda command: "[]")

    with pytest.raises(RuntimeError, match="non-object JSON response"):
        ci_metrics.api("repos/example/repository/actions/runs")


def test_recent_runs_paginates_101_items_with_a_fixed_page_size(monkeypatch) -> None:
    requests = []

    def fake_api(endpoint, **params):
        requests.append((endpoint, params))
        start = (int(params["page"]) - 1) * int(params["per_page"])
        end = start + int(params["per_page"])
        return {
            "workflow_runs": [
                {"id": index, "created_at": "2020-01-01T00:00:00Z"}
                for index in range(start, end)
            ]
        }

    monkeypatch.setattr(ci_metrics, "api", fake_api)

    runs = ci_metrics.recent_runs("example/repository", 101)

    assert len(runs) == 101
    assert [runs[0]["id"], runs[-1]["id"]] == [0, 100]
    assert [params["per_page"] for _, params in requests] == ["100", "100"]
    assert [params["page"] for _, params in requests] == ["1", "2"]
