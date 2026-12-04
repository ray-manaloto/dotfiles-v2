"""BuildKit SolveStatus reducer regression tests."""

from __future__ import annotations

import json
from typing import Any

from tasks_py_loader import load_module

telemetry = load_module("ci_image_resource_trace")


def _vertex(
    number: int,
    name: str,
    *,
    started: str | None = None,
    completed: str | None = None,
    cached: bool = False,
    error: str | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "digest": "sha256:" + str(number) * 64,
        "name": name,
        "cached": cached,
    }
    if started is not None:
        row["started"] = started
    if completed is not None:
        row["completed"] = completed
    if error is not None:
        row["error"] = error
    return row


def _parse(*vertices: dict[str, object], **kwargs: object) -> dict[str, Any]:
    return telemetry.parse_buildkit_progress(
        [json.dumps({"vertexes": list(vertices)})], **kwargs
    )


def test_timestamp_parser_preserves_nanoseconds_and_offsets() -> None:
    first = telemetry._timestamp_ns("2026-12-02T12:00:00.000000800Z")
    second = telemetry._timestamp_ns("2026-12-02T07:00:00.000000000-05:00")
    assert first is not None and second is not None
    assert first - second == 800
    assert telemetry._timestamp_ns("2026-12-02T12:00:00.123456789Z") is not None
    assert telemetry._timestamp_ns("2026-12-02T12:00:00.1234567891Z") is None
    assert telemetry._timestamp_ns("0001-01-01T00:00:00Z") is None
    assert telemetry._timestamp_ns("not-a-timestamp") is None


def test_stage_and_step_report_sum_and_interval_union_separately() -> None:
    result = _parse(
        _vertex(
            1,
            "[tools 2/4] RUN first",
            started="2026-12-02T12:00:00Z",
            completed="2026-12-02T12:00:10Z",
        ),
        _vertex(
            2,
            "[tools 2/4] RUN second",
            started="2026-12-02T12:00:05Z",
            completed="2026-12-02T12:00:15Z",
        ),
        _vertex(3, "[tools 2/4] RUN still-running", started="2026-12-02T12:00:16Z"),
    )

    stage = result["stages"]["tools"]
    step = stage["steps"]["2"]
    assert stage["duration_sum_ns"] == 20_000_000_000
    assert stage["active_union_ns"] == 15_000_000_000
    assert stage["incomplete_timing_vertex_count"] == 1
    assert step["duration_sum_ns"] == stage["duration_sum_ns"]
    assert step["active_union_ns"] == stage["active_union_ns"]
    assert step["incomplete_timing_vertex_count"] == 1


def test_cache_denominator_excludes_failed_cancelled_and_unobserved_vertices() -> None:
    result = _parse(
        _vertex(
            1,
            "[tools 1/4] RUN cached",
            started="2026-12-02T12:00:00Z",
            completed="2026-12-02T12:00:01Z",
            cached=True,
        ),
        _vertex(
            2,
            "[tools 2/4] COPY failed",
            started="2026-12-02T12:00:01Z",
            completed="2026-12-02T12:00:02Z",
            cached=False,
            error="private diagnostic must not be retained",
        ),
        _vertex(
            3,
            "[tools 3/4] ADD cancelled",
            started="2026-12-02T12:00:02Z",
            completed="2026-12-02T12:00:03Z",
            error="context canceled",
        ),
        _vertex(4, "[tools 4/4] RUN unfinished", started="2026-12-02T12:00:03Z"),
    )

    stage = result["stages"]["tools"]
    assert result["cache_eligible_vertex_count"] == 1
    assert result["cached_vertex_count"] == 1
    assert result["cache_hit_pct"] == 100.0
    assert result["failed_cache_eligible_vertex_count"] == 1
    assert result["cancelled_cache_eligible_vertex_count"] == 1
    assert result["unobserved_cache_eligible_vertex_count"] == 1
    assert result["error_observed_vertex_count"] == 2
    assert result["cached_with_error_vertex_count"] == 0
    assert result["cache_hit_population"] == (
        "completed-cache-eligible-run-copy-add-vertices"
    )
    assert stage["cache_eligible_vertex_count"] == 1
    assert stage["cached_vertex_count"] == 1
    assert stage["cache_hit_pct"] == result["cache_hit_pct"]
    assert stage["failed_cache_eligible_vertex_count"] == 1
    assert stage["cancelled_cache_eligible_vertex_count"] == 1
    assert stage["unobserved_cache_eligible_vertex_count"] == 1
    assert stage["error_observed_vertex_count"] == 2
    assert stage["cached_with_error_vertex_count"] == 0
    assert stage["steps"]["1"]["cache_eligible_vertex_count"] == 1
    assert stage["steps"]["1"]["cached_vertex_count"] == 1
    assert stage["steps"]["2"]["failed_cache_eligible_vertex_count"] == 1
    assert stage["steps"]["3"]["cancelled_cache_eligible_vertex_count"] == 1
    assert stage["steps"]["4"]["unobserved_cache_eligible_vertex_count"] == 1
    assert all(
        "private diagnostic" not in json.dumps(vertex) for vertex in result["vertices"]
    )


def test_cached_vertex_error_keeps_timing_cache_and_error_evidence_separate() -> None:
    digest = "sha256:" + "5" * 64
    result = telemetry.parse_buildkit_progress(
        [
            json.dumps(
                {
                    "vertexes": [
                        {
                            "digest": digest,
                            "name": "[tools 2/4] COPY cached-layer",
                            "started": "2026-12-02T12:00:00Z",
                            "completed": "2026-12-02T12:00:02Z",
                            "cached": True,
                        }
                    ]
                }
            ),
            json.dumps(
                {
                    "vertexes": [
                        {
                            "digest": digest,
                            "error": "private runner diagnostic",
                        }
                    ]
                }
            ),
        ]
    )

    vertex = result["vertices"][0]
    stage = result["stages"]["tools"]
    step = stage["steps"]["2"]
    assert vertex["state"] == "failed"
    assert vertex["timing_status"] == "valid"
    assert vertex["duration_ns"] == 2_000_000_000
    assert vertex["cached"] is True
    assert vertex["error_observed"] is True
    assert result["completed_vertex_count"] == 0
    assert result["cache_eligible_vertex_count"] == 0
    assert result["cached_vertex_count"] == 0
    assert result["cached_with_error_vertex_count"] == 1
    assert stage["cached_with_error_vertex_count"] == 1
    assert step["cached_with_error_vertex_count"] == 1
    assert "private runner diagnostic" not in json.dumps(result)


def test_exporter_presence_and_cache_import_are_not_reported_as_zero() -> None:
    result = _parse(
        _vertex(
            1,
            "exporting cache to GitHub Actions Cache",
            started="2026-12-02T12:00:00Z",
        ),
        _vertex(
            2,
            "importing cache manifest from gha",
            started="2026-12-02T11:59:00Z",
            completed="2026-12-02T11:59:03Z",
        ),
        image_export_configured=False,
        cache_export_configured=True,
        cache_import_configured=True,
    )

    assert result["image_export"] == {
        "configured": False,
        "observed": False,
        "completed": False,
        "state": "not-configured",
        "vertex_count": 0,
        "duration_sum_ns": None,
        "active_union_ns": None,
        "incomplete_timing_vertex_count": 0,
    }
    assert result["cache_export"]["configured"] is True
    assert result["cache_export"]["observed"] is True
    assert result["cache_export"]["completed"] is False
    assert result["cache_export"]["state"] == "incomplete"
    assert result["cache_export"]["duration_sum_ns"] is None
    assert result["cache_export_duration_ns"] is None
    assert result["cache_import"]["observed"] is True
    assert result["cache_import"]["configured"] is True
    assert result["cache_import"]["completed"] is True
    assert result["cache_import"]["duration_sum_ns"] == 3_000_000_000


def test_unknown_configuration_is_not_reported_as_not_configured() -> None:
    result = _parse()

    for operation in ("image_export", "cache_export", "cache_import"):
        summary = result[operation]
        assert summary["configured"] is None
        assert summary["observed"] is False
        assert summary["state"] == "not-observed"


def test_reversed_or_invalid_intervals_are_unavailable_not_zero() -> None:
    result = _parse(
        _vertex(
            1,
            "[tools 1/1] RUN reversed",
            started="2026-12-02T12:00:02Z",
            completed="2026-12-02T12:00:01Z",
        ),
        _vertex(
            2,
            "[tools 1/1] RUN invalid",
            started="bad",
            completed="2026-12-02T12:00:01Z",
        ),
    )

    assert result["duration_sum_ns"] is None
    assert result["active_union_ns"] is None
    assert result["incomplete_timing_vertex_count"] == 2
    assert {vertex["timing_status"] for vertex in result["vertices"]} == {
        "reversed-interval",
        "invalid-timestamp",
    }
    assert all(vertex["duration_ns"] is None for vertex in result["vertices"])


def test_unfinished_run_has_null_duration_sums_at_each_level() -> None:
    result = _parse(
        _vertex(
            1,
            "[tools 1/1] RUN still-running",
            started="2026-12-02T12:00:00Z",
        )
    )

    stage = result["stages"]["tools"]
    step = stage["steps"]["1"]
    assert result["duration_sum_ns"] is None
    assert result["active_union_ns"] is None
    assert result["incomplete_timing_vertex_count"] == 1
    assert stage["duration_sum_ns"] is None
    assert stage["duration_ns"] is None
    assert stage["active_union_ns"] is None
    assert stage["incomplete_timing_vertex_count"] == 1
    assert step["duration_sum_ns"] is None
    assert step["duration_ns"] is None
    assert step["active_union_ns"] is None
    assert step["incomplete_timing_vertex_count"] == 1


def test_measured_zero_duration_remains_zero() -> None:
    result = _parse(
        _vertex(
            1,
            "[tools 1/1] RUN instant",
            started="2026-12-02T12:00:00Z",
            completed="2026-12-02T12:00:00Z",
        )
    )

    stage = result["stages"]["tools"]
    step = stage["steps"]["1"]
    assert result["duration_sum_ns"] == 0
    assert stage["duration_sum_ns"] == 0
    assert stage["duration_ns"] == 0
    assert step["duration_sum_ns"] == 0
    assert step["duration_ns"] == 0
