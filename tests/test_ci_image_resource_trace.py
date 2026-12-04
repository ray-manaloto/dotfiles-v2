"""Image build telemetry emits a stable, bounded JSON report and job summary."""

from __future__ import annotations

import argparse
import io
import json
import os
import signal
import subprocess
from pathlib import Path

import yaml
from tasks_py_loader import load_module

telemetry = load_module("ci_image_resource_trace")


def test_trace_retains_valid_row_after_invalid_time_or_memory(tmp_path: Path) -> None:
    path = tmp_path / "samples.jsonl"
    row = {"sampled_at": "2026-12-02T12:00:00Z", "sequence": 1, "memory_used_bytes": 3}
    path.write_text(
        "\n".join(
            json.dumps(value)
            for value in (
                row | {"sampled_at": "invalid"},
                row | {"memory_used_bytes": "invalid"},
                row,
            )
        )
    )
    rows, integrity = telemetry._read_trace(path)
    assert rows == [row]
    assert integrity["invalid_row_count"] == 2
    assert integrity["duplicate_sequence_count"] == 0


def test_report_includes_resource_samples_and_build_metadata(
    tmp_path: Path,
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
    summary_copy = tmp_path / "telemetry-summary.md"
    summary_path.touch()
    raw_metadata = (
        '{"containerimage.digest":"sha256:'
        + "a" * 64
        + '","buildx.build.ref":"builder0/node0/abcdefgh1234",'
        + '"buildx.build.provenance":{"private":"omit"}}'
    )
    safe_metadata = telemetry._parse_metadata(raw_metadata)
    assert safe_metadata["containerimage.digest"] == "sha256:" + "a" * 64
    assert safe_metadata["buildx.build.ref"] == "builder0/node0/abcdefgh1234"
    assert "buildx.build.provenance" not in safe_metadata
    args = argparse.Namespace(
        run_id="123",
        run_attempt="1",
        platform="linux/amd64",
        runner="ubuntu-24.04",
        outcome="success",
        resource_trace=trace,
        metadata_output=metadata_path,
        image_digest="sha256:" + "a" * 64,
        build_ref="builder0/node0/abcdefgh1234",
        summary=summary_path,
        summary_output=summary_copy,
    )
    result = telemetry.report(args)

    assert result["resource_samples"][0]["cpu_busy_pct"] == 45.0
    assert result["build_metadata"]["containerimage.digest"] == "sha256:" + "a" * 64
    assert json.loads(metadata_path.read_text(encoding="utf-8")) == result
    summary = summary_path.read_text(encoding="utf-8")
    assert summary_copy.read_text(encoding="utf-8") == summary
    assert "Platform: `linux/amd64`" in summary
    assert "Peak sampled memory used: 4.00 GiB" in summary
    assert "BuildKit history: unavailable (`history-not-collected`)" in summary
    assert (
        "Raw resource trace file present locally at report time: yes; upload status: see artifact upload step"
        in summary
    )
    assert result["resource_trace_file"] == {"present_locally": True}
    assert result["buildkit"] == {
        "available": False,
        "reason": "history-not-collected",
    }
    assert "buildx.build.provenance" not in json.dumps(result)


def test_missing_build_metadata_is_recorded_as_unavailable(
    tmp_path: Path,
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
    result = telemetry.report(args)

    assert result["resource_samples"] == []
    assert result["build_metadata"] == {}
    assert result["outcome"] == "failure"
    assert result["buildkit"]["reason"] == "build-ref-unavailable"
    assert (
        "BuildKit history: unavailable (`build-ref-unavailable`)"
        in args.summary.read_text(encoding="utf-8")
    )
    assert result["resource_trace_file"] == {"present_locally": False}


def test_history_report_keeps_attempt_and_configuration_evidence(
    tmp_path: Path, monkeypatch
) -> None:
    args = argparse.Namespace(
        build_ref="builder0/node0/abcdefgh1234",
        history_timeout_seconds=35,
        history_output=tmp_path / "history.json",
        summary=tmp_path / "summary.md",
        summary_output=tmp_path / "history-summary.md",
        run_id="123",
        run_attempt="2",
        platform="linux/arm64",
        runner="ubuntu-24.04-arm",
        image_export_configured="false",
        cache_export_configured="true",
        cache_import_configured="true",
    )
    args.summary.touch()
    observed: dict[str, object] = {}

    def fake_history(build_ref: str, timeout: float, **configuration: bool | None):
        observed.update(build_ref=build_ref, timeout=timeout, **configuration)
        return {"available": False, "reason": "history-logs-empty"}

    monkeypatch.setattr(telemetry, "_buildkit_history", fake_history)

    result = telemetry.history_report(args)

    assert observed == {
        "build_ref": "builder0/node0/abcdefgh1234",
        "timeout": 35,
        "image_export_configured": False,
        "cache_export_configured": True,
        "cache_import_configured": True,
    }
    assert result["run_attempt"] == "2"
    assert result["platform"] == "linux/arm64"
    markdown = args.summary_output.read_text(encoding="utf-8")
    assert markdown == args.summary.read_text(encoding="utf-8")
    assert "history-logs-empty" in markdown
    assert "BuildKit history: unavailable (`history-logs-empty`)" in markdown


def test_history_summary_reports_exporter_state_and_duration(
    tmp_path: Path, monkeypatch
) -> None:
    args = argparse.Namespace(
        build_ref="builder0/node0/abcdefgh1234",
        history_timeout_seconds=35,
        history_output=tmp_path / "history.json",
        summary=tmp_path / "summary.md",
        summary_output=tmp_path / "history-summary.md",
        run_id="123",
        run_attempt="1",
        platform="linux/amd64",
        runner="ubuntu-24.04",
        image_export_configured="false",
        cache_export_configured="true",
        cache_import_configured="true",
    )
    args.summary.touch()
    monkeypatch.setattr(
        telemetry,
        "_buildkit_history",
        lambda *_args, **_kwargs: {
            "available": True,
            "vertex_count": 3,
            "completed_vertex_count": 3,
            "cached_vertex_count": 2,
            "cache_eligible_vertex_count": 2,
            "cache_export": {
                "state": "completed",
                "duration_sum_ns": 1_500_000_000,
            },
            "cache_import": {"state": "not-observed", "duration_sum_ns": None},
        },
    )

    telemetry.history_report(args)

    markdown = args.summary_output.read_text(encoding="utf-8")
    assert "BuildKit history: available" in markdown
    assert "GHA cache export: completed (1.50s)" in markdown
    assert "GHA cache import: not-observed (unavailable)" in markdown


def test_hosted_cached_error_vertices_survive_history_report_rollups(
    tmp_path: Path, monkeypatch
) -> None:
    records = []
    for number in range(1, 16):
        record: dict[str, object] = {
            "digest": "sha256:" + format(number, "x") * 64,
            "name": f"[tools {number}/15] COPY layer-{number}",
            "started": "2026-12-02T12:00:00Z",
            "completed": "2026-12-02T12:00:02Z",
            "cached": number in {1, 2} or number >= 13,
        }
        if number >= 13:
            record["error"] = "private hosted worker diagnostic"
        records.append(record)

    class Process:
        stderr = io.StringIO(json.dumps({"vertexes": records}) + "\n")
        returncode = 0

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr(
        telemetry.subprocess, "Popen", lambda *_args, **_kwargs: Process()
    )
    args = argparse.Namespace(
        build_ref="builder/node/abcdefgh1234",
        history_timeout_seconds=35,
        history_output=tmp_path / "history.json",
        summary=tmp_path / "summary.md",
        summary_output=tmp_path / "history-summary.md",
        run_id="47000280158",
        run_attempt="1",
        platform="linux/amd64",
        runner="ubuntu-24.04",
        image_export_configured="true",
        cache_export_configured="true",
        cache_import_configured="true",
    )
    args.summary.touch()

    result = telemetry.history_report(args)

    buildkit = result["buildkit"]
    assert buildkit["available"] is True
    assert buildkit["failed_vertex_count"] == 3
    assert buildkit["completed_vertex_count"] == 12
    assert buildkit["cache_eligible_vertex_count"] == 12
    assert buildkit["cached_vertex_count"] == 2
    assert buildkit["cache_hit_pct"] == 16.67
    assert buildkit["cached_with_error_vertex_count"] == 3
    assert buildkit["stages"]["tools"]["cached_with_error_vertex_count"] == 3
    assert (
        buildkit["stages"]["tools"]["steps"]["13"]["cached_with_error_vertex_count"]
        == 1
    )
    assert "private hosted worker diagnostic" not in args.history_output.read_text(
        encoding="utf-8"
    )
    markdown = args.summary_output.read_text(encoding="utf-8")
    assert "2/12 completed eligible RUN/COPY/ADD vertices" in markdown
    assert "Cached RUN/COPY/ADD vertices with errors: 3" in markdown


def test_parse_buildkit_solve_status_wire_format_sanitizes_vertex_data() -> None:
    stage_digest = "sha256:" + "1" * 64
    cached_digest = "sha256:" + "2" * 64
    export_digest = "sha256:" + "3" * 64
    cache_export_digest = "sha256:" + "4" * 64
    lines = [
        json.dumps(
            {
                "vertexes": [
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
                "vertexes": [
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


def test_history_success_with_no_vertices_has_explicit_empty_reason(
    monkeypatch,
) -> None:
    class Process:
        stderr = io.StringIO('{"vertexes":[]}\n')
        returncode = 0

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr(
        telemetry.subprocess, "Popen", lambda *_args, **_kwargs: Process()
    )

    result = telemetry._buildkit_history("builder/node/abcdefgh1234")

    assert result["available"] is False
    assert result["reason"] == "history-logs-empty"
    assert result["vertex_count"] == 0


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


def test_success_report_records_missing_resource_trace_without_failing(
    tmp_path: Path,
) -> None:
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

    result = telemetry.report(args)

    assert result["outcome"] == "success"
    assert result["resource_samples"] == []
    assert result["resource_trace"]["state"] == "unavailable"
    assert "resource-trace-missing" in result["resource_trace"]["reasons"]


def test_image_telemetry_steps_do_not_change_image_build_result() -> None:
    workflow_path = Path(__file__).parents[1] / ".github/workflows/ci.yml"
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["image-build"]["steps"]
    by_name = {step["name"]: step for step in steps if "name" in step}

    for name in (
        "Record pre-build resource checkpoint",
        "Upload pre-build checkpoint",
        "Start runner resource sampling",
        "Assemble fallback image telemetry",
        "Upload fallback image telemetry artifact",
        "Collect optional bounded BuildKit history",
        "Upload optional BuildKit history artifact",
    ):
        assert by_name[name]["continue-on-error"] is True

    assert "continue-on-error" not in by_name["Build docker/ubuntu/Dockerfile"]
    assert by_name["Start runner resource sampling"]["background"] is True
    assert (
        "exec python3 -I -B tasks/py/ci_image_resource_trace.py"
        in by_name["Start runner resource sampling"]["run"]
    )
    assert by_name["Upload pre-build checkpoint"]["background"] is True
    assert by_name["Upload pre-build checkpoint"]["if"] == (
        "${{ steps.checkpoint-report.outputs.valid == 'true' }}"
    )
    assert by_name["Stop sampling"]["cancel"] == "sampler"
    assert by_name["Wait for checkpoint artifact upload"]["wait"] == "checkpoint-upload"
    assert "DOCKER_BUILD_RECORD_UPLOAD: 'false'" in workflow_path.read_text(
        encoding="utf-8"
    )
    assert "DOCKER_BUILD_SUMMARY: 'false'" in workflow_path.read_text(encoding="utf-8")
    assert "sampler.stderr.log" not in workflow_path.read_text(encoding="utf-8")
    assert "BUILD_METADATA:" not in workflow_path.read_text(encoding="utf-8")
    fallback_upload_index = steps.index(
        by_name["Upload fallback image telemetry artifact"]
    )
    history_index = steps.index(by_name["Collect optional bounded BuildKit history"])
    assert fallback_upload_index < history_index
    assert (
        "telemetry-summary.md"
        in by_name["Upload fallback image telemetry artifact"]["with"]["path"]
    )
    assert workflow["jobs"]["image-build"]["timeout-minutes"] == 60
    assert "timeout-minutes" not in by_name["Build docker/ubuntu/Dockerfile"]
    assert by_name["Assemble fallback image telemetry"]["timeout-minutes"] == 1
    assert by_name["Upload fallback image telemetry artifact"]["timeout-minutes"] == 1
    assert by_name["Collect optional bounded BuildKit history"]["timeout-minutes"] == 1
    assert by_name["Upload optional BuildKit history artifact"]["timeout-minutes"] == 1
    assert (
        "steps.telemetry-budget.outputs.fallback == 'true'"
        in by_name["Assemble fallback image telemetry"]["if"]
    )
    assert (
        "steps.fallback-report.outputs.valid == 'true'"
        in by_name["Upload fallback image telemetry artifact"]["if"]
    )
    assert (
        "steps.telemetry-budget.outputs.history == 'true'"
        in by_name["Collect optional bounded BuildKit history"]["if"]
    )
    assert (
        "steps.history-report.outputs.valid == 'true'"
        in by_name["Upload optional BuildKit history artifact"]["if"]
    )
    assert "pre-build.json" in by_name["Record pre-build resource checkpoint"]["run"]
    assert (
        "only a completed pre-build checkpoint upload is a durable artifact"
        in by_name["Record pre-build resource checkpoint"]["run"]
    )
    assert (
        "checkpoint-summary.md"
        in by_name["Record pre-build resource checkpoint"]["run"]
    )
    assert "build-metadata.json" in by_name["Assemble fallback image telemetry"]["run"]
    assert "telemetry-summary.md" in by_name["Assemble fallback image telemetry"]["run"]
    assert (
        "buildkit-history.json"
        in by_name["Collect optional bounded BuildKit history"]["run"]
    )
    assert (
        "buildkit-history-summary.md"
        in by_name["Collect optional bounded BuildKit history"]["run"]
    )
    assert "remaining >= 300" in by_name["Check post-build telemetry budget"]["run"]
    assert "remaining >= 420" in by_name["Check post-build telemetry budget"]["run"]
    assert (
        "Check the pre-build checkpoint upload step for artifact availability"
        in by_name["Check post-build telemetry budget"]["run"]
    )
    changes = workflow["jobs"]["changes"]
    assert changes["outputs"]["deadline_lower_bound"] == (
        "${{ steps.deadline-clock.outputs.deadline_lower_bound }}"
    )
    change_steps = {step.get("id"): step for step in changes["steps"]}
    deadline_clock = change_steps["deadline-clock"]
    assert deadline_clock["continue-on-error"] is True
    assert "date +%s" in deadline_clock["run"]
    assert (
        "needs.changes.outputs.deadline_lower_bound"
        in by_name["Check post-build telemetry budget"]["env"][
            "DEADLINE_START_LOWER_BOUND"
        ]
    )
    assert "Queue delay" in by_name["Check post-build telemetry budget"]["run"]
    assert "warm-host age" in by_name["Check post-build telemetry budget"]["run"]
    assert "fresh hosted VM" in by_name["Check post-build telemetry budget"]["run"]
    assert "Buildx runs" in by_name["Record pre-build resource checkpoint"]["run"]
    assert "DOCKER_BUILD_RECORD_RETENTION_DAYS" not in workflow_path.read_text(
        encoding="utf-8"
    )


def test_post_build_budget_uses_maximum_valid_clock_lower_bound(
    tmp_path: Path,
) -> None:
    workflow_path = Path(__file__).parents[1] / ".github/workflows/ci.yml"
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["image-build"]["steps"]
    budget_script = next(
        step["run"]
        for step in steps
        if step.get("name") == "Check post-build telemetry budget"
    )
    assert 'runner_boot_raw="$(awk' in budget_script
    assert "10#${raw_epoch}" in budget_script

    # Inject deterministic clock/proc data into the production shell block and
    # expose its selected lower bound only in this test copy.
    budget_script = budget_script.replace('now="$(date +%s)"', 'now="${TEST_NOW}"')
    budget_script = budget_script.replace(
        "if (( lower_bound > 0 )); then",
        'echo "selected_lower_bound=${lower_bound}" >> "${GITHUB_OUTPUT}"\n'
        "if (( lower_bound > 0 )); then",
    )
    cases = (
        ("996300", "999800", "999800", "true", "true"),  # boot is newer
        ("999800", "996000", "999800", "true", "true"),  # upstream is newer
        ("1000001", "999800", "999800", "true", "true"),  # future upstream rejected
        ("999800", "1000001", "999800", "true", "true"),  # future boot rejected
        ("invalid", "1000001", "0", "false", "false"),  # fail closed
    )
    for index, (upstream, boot, expected_bound, fallback, history) in enumerate(cases):
        proc_stat = tmp_path / f"proc-stat-{index}"
        proc_stat.write_text(f"btime {boot}\n", encoding="ascii")
        output = tmp_path / f"github-output-{index}"
        output.touch()
        script = budget_script.replace("/proc/stat", str(proc_stat))
        environment = os.environ.copy()
        environment.update(
            DEADLINE_START_LOWER_BOUND=upstream,
            GITHUB_OUTPUT=str(output),
            TEST_NOW="1000000",
        )
        subprocess.run(
            ["bash", "-c", script],
            check=True,
            capture_output=True,
            env=environment,
            text=True,
        )
        values = dict(
            line.split("=", 1)
            for line in output.read_text(encoding="utf-8").splitlines()
        )
        assert values["selected_lower_bound"] == expected_bound
        assert values["fallback"] == fallback
        assert values["history"] == history


def test_sampler_emits_bounded_numeric_frames_and_final_status(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    output = tmp_path / "trace.jsonl"
    status = tmp_path / "status.json"
    count = 0

    def fake_sample(_previous):
        nonlocal count
        count += 1
        return (
            {
                "sampled_at": f"2026-12-02T12:00:0{count}+00:00",
                "cpu_busy_pct": 50.0,
                "cpu_interval_ns": 1_000_000_000,
                "memory_total_bytes": 100,
                "memory_used_bytes": 50,
                "disk_read_bytes": 10,
                "disk_written_bytes": 20,
                "load_1m": 0.5,
            },
            None,
        )

    original_writer = telemetry._write_sample_frame

    def stop_after_frame(sequence, record):
        original_writer(sequence, record)
        os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(telemetry, "sample", fake_sample)
    monkeypatch.setattr(telemetry, "_write_sample_frame", stop_after_frame)

    previous_handlers = {
        signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        telemetry.collect(
            output,
            10,
            status_output=status,
            console_interval=60,
            max_console_frames=1,
        )
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)

    console = capsys.readouterr().out
    assert "RESOURCE_SAMPLE sequence=1" in console
    assert "cpu_busy_bp=5000" in console
    assert "memory_used_bytes=50" in console
    assert json.loads(status.read_text(encoding="utf-8"))["state"] == "stopped"


def test_trace_uses_sampler_count_instead_of_wall_clock_estimate(
    tmp_path: Path,
) -> None:
    trace = tmp_path / "trace.jsonl"
    rows = [
        {
            "sequence": index,
            "sampled_at": f"2026-12-02T12:00:0{index}+00:00",
            "sampled_monotonic_ns": 1_000_000_000 * index,
        }
        for index in range(1, 5)
    ]
    trace.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    status = tmp_path / "status.json"
    status.write_text(
        json.dumps(
            {
                "state": "stopped",
                "sample_count": 4,
                "started_monotonic_ns": 0,
                "stopped_monotonic_ns": 4_250_000_000,
                "interval_ns": 1_000_000_000,
            }
        ),
        encoding="utf-8",
    )

    records, integrity = telemetry._read_trace(trace, status)

    assert len(records) == 4
    assert integrity["expected_sample_count"] == 4
    assert integrity["coverage_pct"] == 100.0
    assert integrity["state"] == "complete"


def test_status_bearing_trace_requires_monotonic_sample_times(tmp_path: Path) -> None:
    trace = tmp_path / "trace.jsonl"
    trace.write_text(
        json.dumps({"sequence": 1, "sampled_at": "2026-12-02T12:00:00Z"}) + "\n",
        encoding="utf-8",
    )
    status = tmp_path / "status.json"
    status.write_text(
        json.dumps(
            {
                "state": "stopped",
                "sample_count": 1,
                "interval_ns": 1_000_000_000,
            }
        ),
        encoding="utf-8",
    )

    _records, integrity = telemetry._read_trace(trace, status)

    assert integrity["missing_monotonic_timestamp_count"] == 1
    assert integrity["state"] == "partial"
