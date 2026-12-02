from tasks_py_loader import load_module

ci_metrics = load_module("ci_metrics")


def test_summarize_tracks_amd64_build_duration_by_day_and_commit() -> None:
    history = [
        {
            "run": {
                "id": 12,
                "run_number": 12,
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
                            "started_at": "2026-12-02T12:05:00Z",
                            "completed_at": "2026-12-02T12:40:00Z",
                        }
                    ],
                }
            ],
        }
    ]

    report = ci_metrics.summarize(history, 3600)

    assert report["queue_seconds"]["median"] is None
    assert report["daily_platform_durations"] == [
        {
            "date": "2026-12-02",
            "platform": "linux/amd64",
            "count": 1,
            "median_seconds": 2400.0,
            "max_seconds": 2400.0,
        }
    ]
    assert report["amd64_runs"][0]["head_sha"] == "abc123"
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


def test_recent_runs_paginates_101_items_with_a_fixed_page_size(monkeypatch) -> None:
    requests = []

    def fake_api(endpoint, **params):
        requests.append((endpoint, params))
        start = (int(params["page"]) - 1) * int(params["per_page"])
        end = start + int(params["per_page"])
        return {"workflow_runs": [{"id": index} for index in range(start, end)]}

    monkeypatch.setattr(ci_metrics, "api", fake_api)

    runs = ci_metrics.recent_runs("example/repository", 101)

    assert len(runs) == 101
    assert [runs[0]["id"], runs[-1]["id"]] == [0, 100]
    assert [params["per_page"] for _, params in requests] == ["100", "100"]
    assert [params["page"] for _, params in requests] == ["1", "2"]
