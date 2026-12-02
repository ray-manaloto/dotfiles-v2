"""Image build telemetry emits a stable, bounded JSON report and job summary."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest
from tasks_py_loader import load_module

telemetry = load_module("ci_image_resource_trace")


def test_report_includes_resource_samples_and_build_metadata(
    tmp_path: Path, monkeypatch
) -> None:
    trace = tmp_path / "runner-resource.jsonl"
    trace.write_text(
        json.dumps(
            {
                "sampled_at": "2026-12-02T12:00:00+00:00",
                "cpu_busy_pct": 45.0,
                "memory_total_bytes": 8 * 1024**3,
                "memory_used_bytes": 4 * 1024**3,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    metadata_path = tmp_path / "build-metadata.json"
    summary_path = tmp_path / "summary.md"
    summary_path.touch()
    args = argparse.Namespace(
        run_id="123",
        run_attempt="1",
        platform="linux/amd64",
        runner="ubuntu-24.04",
        outcome="success",
        resource_trace=trace,
        metadata_output=metadata_path,
        metadata=(
            '{"containerimage.digest":"sha256:'
            + "a" * 64
            + '","buildx.build.ref":"builder0/node0/abcdefgh1234",'
            + '"buildx.build.provenance":{"private":"omit"}}'
        ),
        summary=summary_path,
    )
    monkeypatch.setattr(
        telemetry,
        "_buildkit_history",
        lambda _build_ref: {
            "available": True,
            "vertex_count": 2,
            "completed_vertex_count": 2,
            "cache_eligible_vertex_count": 2,
            "cached_vertex_count": 1,
            "cache_hit_pct": 50.0,
            "stages": {},
            "vertices": [],
            "export_duration_ns": 10,
            "cache_export_duration_ns": 20,
        },
    )

    result = telemetry.report(args)

    assert result["resource_samples"][0]["cpu_busy_pct"] == 45.0
    assert result["build_metadata"]["containerimage.digest"] == "sha256:" + "a" * 64
    assert json.loads(metadata_path.read_text(encoding="utf-8")) == result
    summary = summary_path.read_text(encoding="utf-8")
    assert "Platform: `linux/amd64`" in summary
    assert "Peak sampled memory used: 4.00 GiB" in summary
    assert "BuildKit plain progress" in summary
    assert "Cached RUN/COPY/ADD vertices: 1/2 (50.0%)" in summary
    assert "buildx.build.provenance" not in json.dumps(result)


def test_missing_build_metadata_is_recorded_as_unavailable(
    tmp_path: Path, monkeypatch
) -> None:
    args = argparse.Namespace(
        run_id="123",
        run_attempt="1",
        platform="linux/arm64",
        runner="ubuntu-24.04-arm",
        outcome="failure",
        resource_trace=tmp_path / "missing.jsonl",
        metadata_output=tmp_path / "report.json",
        metadata="",
        summary=tmp_path / "summary.md",
    )
    args.summary.touch()
    monkeypatch.setattr(
        telemetry,
        "_buildkit_history",
        lambda _build_ref: {"available": False, "reason": "build-ref-unavailable"},
    )

    result = telemetry.report(args)

    assert result["resource_samples"] == []
    assert result["build_metadata"] == {}
    assert result["outcome"] == "failure"


def test_parse_buildkit_solve_status_wire_format_sanitizes_vertex_data() -> None:
    stage_digest = "sha256:" + "1" * 64
    cached_digest = "sha256:" + "2" * 64
    export_digest = "sha256:" + "3" * 64
    cache_export_digest = "sha256:" + "4" * 64
    lines = [
        json.dumps(
            {
                "vertices": [
                    {
                        "digest": stage_digest,
                        "name": "[mise 1/4] RUN echo secret-looking-command",
                        "started": "2026-12-02T12:00:00Z",
                        "completed": "2026-12-02T12:00:02Z",
                        "cached": False,
                    },
                    {
                        "digest": cached_digest,
                        "name": "[tools 2/4] COPY private-looking-path",
                        "started": "2026-12-02T12:00:02Z",
                        "completed": "2026-12-02T12:00:02.500Z",
                        "cached": True,
                    },
                    {
                        "digest": export_digest,
                        "name": "exporting to image",
                        "started": "2026-12-02T12:00:03Z",
                        "completed": "2026-12-02T12:00:04Z",
                    },
                    {
                        "digest": cache_export_digest,
                        "name": "exporting to GitHub Actions Cache",
                        "started": "2026-12-02T12:00:04Z",
                        "completed": "2026-12-02T12:00:05Z",
                    },
                ],
                "statuses": [{"id": "extracting", "current": 5, "total": 10}],
                "logs": [{"stream": 1, "data": "do not retain this build output"}],
                "warnings": [{"short": "do not retain this warning"}],
            }
        )
    ]

    result = telemetry.parse_buildkit_progress(lines)

    assert result["vertex_count"] == 4
    assert result["cached_vertex_count"] == 1
    assert result["cache_eligible_vertex_count"] == 2
    assert result["cache_hit_pct"] == 50.0
    assert result["export_duration_ns"] == 1_000_000_000
    assert result["cache_export_duration_ns"] == 1_000_000_000
    assert result["stages"]["mise"]["duration_ns"] == 2_000_000_000
    assert result["stages"]["mise"]["steps"]["1"]["instruction"] == "RUN"
    assert result["stages"]["tools"]["cached_vertex_count"] == 1
    encoded = json.dumps(result)
    assert "secret-looking-command" not in encoded
    assert "private-looking-path" not in encoded
    assert "do not retain this build output" not in encoded
    assert "do not retain this warning" not in encoded


def test_parse_buildkit_progress_ignores_malformed_and_untrusted_vertices() -> None:
    lines = [
        "not json",
        json.dumps(
            {
                "vertices": [
                    {
                        "digest": "untrusted-id",
                        "name": "[evil 1/1] RUN secret",
                        "cached": True,
                    }
                ]
            }
        ),
    ]

    assert telemetry.parse_buildkit_progress(lines)["vertex_count"] == 0


def test_history_command_selects_exact_builder_and_record_from_action_ref() -> None:
    ref = "ci-builder/ci-builder0/abcdefgh1234"

    assert telemetry._history_logs_command(ref) == [
        "docker",
        "buildx",
        "--builder",
        "ci-builder",
        "history",
        "logs",
        "abcdefgh1234",
        "--progress",
        "rawjson",
    ]
    assert telemetry._history_logs_command("unsafe value") is None


def test_checkpoint_cli_writes_sample_and_job_summary(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        telemetry,
        "sample",
        lambda _previous: (
            {
                "sampled_at": "2026-12-02T12:00:00+00:00",
                "cpu_busy_pct": None,
                "memory_total_bytes": 100,
                "memory_used_bytes": 50,
                "disk_read_bytes": 0,
                "disk_written_bytes": 0,
                "load_1m": 0.0,
            },
            (0, 0, 0, 0),
        ),
    )
    output = tmp_path / "pre-build.json"
    summary = tmp_path / "summary.md"
    summary.touch()

    assert (
        telemetry.main(
            [
                "--checkpoint",
                "--output",
                str(output),
                "--summary",
                str(summary),
                "--platform",
                "linux/amd64",
                "--runner",
                "ubuntu-24.04",
                "--run-id",
                "123",
                "--run-attempt",
                "2",
            ]
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["kind"] == "pre-build-checkpoint"
    assert report["run_attempt"] == "2"
    assert "no build timing or cache measurements" in summary.read_text(
        encoding="utf-8"
    )


def test_success_report_requires_a_resource_trace(tmp_path: Path) -> None:
    args = argparse.Namespace(
        run_id="123",
        run_attempt="1",
        platform="linux/amd64",
        runner="ubuntu-24.04",
        outcome="success",
        resource_trace=tmp_path / "missing.jsonl",
        metadata_output=tmp_path / "report.json",
        metadata="",
        summary=tmp_path / "summary.md",
    )

    with pytest.raises(RuntimeError, match="no runner resource samples"):
        telemetry.report(args)
