"""Linux runner counter parsing and aggregation fixtures."""

from __future__ import annotations

import ast
import json
import signal
from pathlib import Path

import pytest
from tasks_py_loader import load_module

telemetry = load_module("ci_image_resource_trace")


def test_collector_parses_on_the_hosted_ubuntu_python() -> None:
    assert telemetry.__file__ is not None
    path = Path(telemetry.__file__)
    ast.parse(path.read_text(encoding="utf-8"), str(path), feature_version=(3, 12))


def test_cpu_counters_exclude_guest_ticks_and_include_iowait(tmp_path: Path) -> None:
    proc_stat = tmp_path / "stat"
    proc_stat.write_text("cpu 100 10 20 50 5 2 3 7 11 13\n", encoding="ascii")

    assert telemetry._cpu_counters(proc_stat) == (197, 55)

    proc_stat.write_text("cpu 100 10 invalid 50 5\n", encoding="ascii")
    assert telemetry._cpu_counters(proc_stat) is None


def test_memory_counters_fail_closed_for_unreadable_or_invalid_meminfo(
    tmp_path: Path,
) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal: 100 kB\nMemAvailable: 25 kB\n",
        encoding="ascii",
    )
    assert telemetry._memory(meminfo) == (102_400, 25_600)

    meminfo.write_text("MemTotal: 100 kB\n", encoding="ascii")
    assert telemetry._memory(meminfo) is None

    meminfo.write_text(
        "MemTotal: invalid kB\nMemAvailable: 25 kB\n",
        encoding="ascii",
    )
    assert telemetry._memory(meminfo) is None
    assert telemetry._memory(tmp_path / "missing") is None


def test_sample_marks_unavailable_memory_without_dropping_other_counters(
    monkeypatch,
) -> None:
    monkeypatch.setattr(telemetry, "_cpu_counters", lambda: (100, 50))
    monkeypatch.setattr(telemetry, "_memory", lambda: None)
    monkeypatch.setattr(telemetry, "_disk_counters", lambda: {"sda": (512, 1024)})
    monkeypatch.setattr(telemetry.time, "monotonic_ns", lambda: 1_000_000_000)
    monkeypatch.setattr(telemetry.os, "getloadavg", lambda: (0.5, 0.4, 0.3))

    row, _state = telemetry.sample(None)

    assert row["memory_counter_status"] == "unavailable"
    assert row["memory_total_bytes"] is None
    assert row["memory_used_bytes"] is None
    assert row["cpu_counter_status"] == "baseline"
    assert row["disk_counter_status"] == "baseline"
    assert row["disk_read_bytes"] == 512


def test_disk_counters_count_only_leaf_devices_and_512_byte_sectors(
    tmp_path: Path,
) -> None:
    root = tmp_path / "block"
    physical = root / "nvme0n1"
    physical.mkdir(parents=True)
    (physical / "stat").write_text("1 0 10 5 2 0 4 3\n", encoding="ascii")
    # A partition is nested below the whole disk and is not selected by */stat.
    partition = physical / "nvme0n1p1"
    partition.mkdir()
    (partition / "stat").write_text("1 0 100 5 2 0 40 3\n", encoding="ascii")

    for name in ("loop0", "ram0", "zram0"):
        device = root / name
        device.mkdir()
        (device / "stat").write_text("1 0 20 5 2 0 8 3\n", encoding="ascii")

    mapper = root / "dm-0"
    (mapper / "slaves").mkdir(parents=True)
    (mapper / "slaves" / "nvme0n1").touch()
    (mapper / "stat").write_text("1 0 110 5 2 0 44 3\n", encoding="ascii")

    assert telemetry._disk_counters(root) == {"nvme0n1": (5120, 2048)}
    assert telemetry._disk_counters(tmp_path / "missing") is None


def test_cpu_sample_rejects_inconsistent_idle_delta_and_marks_disk_reset(
    monkeypatch,
) -> None:
    monkeypatch.setattr(telemetry, "_cpu_counters", lambda: (100, 80))
    monkeypatch.setattr(telemetry, "_memory", lambda: (4096, 2048))
    monkeypatch.setattr(telemetry, "_disk_counters", lambda: {"sda": (1000, 2000)})
    monkeypatch.setattr(telemetry.time, "monotonic_ns", lambda: 1_000_000_000)
    monkeypatch.setattr(telemetry.os, "getloadavg", lambda: (0.5, 0.4, 0.3))
    _first, previous = telemetry.sample(None)

    monkeypatch.setattr(telemetry, "_cpu_counters", lambda: (200, 70))
    monkeypatch.setattr(telemetry, "_disk_counters", lambda: {"sda": (10, 20)})
    monkeypatch.setattr(telemetry.time, "monotonic_ns", lambda: 2_000_000_000)
    row, current = telemetry.sample(previous)

    assert row["cpu_busy_pct"] is None
    assert row["cpu_interval_ns"] is None
    assert row["cpu_counter_status"] == "counter_reset_or_inconsistent"
    assert row["disk_counter_status"] == "counter_reset"
    assert row["disk_read_bytes"] == 10
    assert current[0] == (200, 70)


def test_cpu_busy_summary_weights_samples_by_measured_interval() -> None:
    rows = [
        {"cpu_busy_pct": 90.0, "cpu_interval_ns": 1_000_000_000},
        {"cpu_busy_pct": 10.0, "cpu_interval_ns": 9_000_000_000},
        {"cpu_busy_pct": 99.0, "cpu_interval_ns": None},
        {"cpu_busy_pct": 101.0, "cpu_interval_ns": 1_000_000_000},
    ]

    assert telemetry._weighted_cpu_busy(rows) == 18.0
    assert telemetry._weighted_cpu_busy([{"cpu_busy_pct": 50.0}]) is None


def test_sample_frame_uses_numeric_sentinel_for_unavailable_memory(capsys) -> None:
    telemetry._write_sample_frame(
        1,
        {
            "cpu_busy_pct": None,
            "memory_used_bytes": None,
            "disk_read_bytes": None,
            "disk_written_bytes": None,
            "load_1m": 0.0,
        },
    )

    frame = capsys.readouterr().out.strip()
    assert "memory_used_bytes=-1" in frame
    assert "memory_used_bytes=None" not in frame


def test_disk_status_distinguishes_device_changes_and_unavailable_readings() -> None:
    assert telemetry._disk_status(None, None) == "unavailable"
    assert telemetry._disk_status(None, {"sda": (1, 2)}) == "baseline"
    assert (
        telemetry._disk_status({"sda": (1, 2)}, {"sdb": (1, 2)}) == "device_set_changed"
    )
    assert telemetry._disk_status({"sda": (1, 2)}, {"sda": (2, 3)}) == "available"


def test_trace_marks_one_row_over_a_four_second_window_as_undercovered(
    tmp_path: Path,
) -> None:
    trace = tmp_path / "trace.jsonl"
    trace.write_text(
        json.dumps(
            {
                "sequence": 1,
                "sampled_at": "2026-12-02T12:00:01Z",
                "sampled_monotonic_ns": 1_000_000_000,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    status = tmp_path / "status.json"
    status.write_text(
        json.dumps(
            {
                "state": "stopped",
                "sample_count": 1,
                "started_monotonic_ns": 0,
                "stopped_monotonic_ns": 4_000_000_000,
                "interval_ns": 1_000_000_000,
            }
        ),
        encoding="utf-8",
    )

    records, integrity = telemetry._read_trace(trace, status)

    assert len(records) == 1
    assert integrity["expected_sample_count"] == 4
    assert integrity["coverage_pct"] == 25.0
    assert "time-window-undercoverage" in integrity["reasons"]
    assert integrity["state"] == "partial"


def test_trace_accepts_four_rows_over_a_four_second_window(tmp_path: Path) -> None:
    trace = tmp_path / "trace.jsonl"
    rows = [
        {
            "sequence": sequence,
            "sampled_at": f"2026-12-02T12:00:0{sequence}Z",
            "sampled_monotonic_ns": sequence * 1_000_000_000,
        }
        for sequence in range(1, 5)
    ]
    trace.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    status = tmp_path / "status.json"
    status.write_text(
        json.dumps(
            {
                "state": "stopped",
                "sample_count": 4,
                "started_monotonic_ns": 0,
                "stopped_monotonic_ns": 4_000_000_000,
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


def test_status_trace_drops_rows_with_boolean_sequences(tmp_path: Path) -> None:
    trace = tmp_path / "trace.jsonl"
    rows = [
        {
            "sequence": True,
            "sampled_at": "2026-12-02T12:00:00Z",
            "sampled_monotonic_ns": 0,
        },
        {
            "sequence": 1,
            "sampled_at": "2026-12-02T12:00:01Z",
            "sampled_monotonic_ns": 1_000_000_000,
        },
    ]
    trace.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    status = tmp_path / "status.json"
    status.write_text(
        json.dumps(
            {
                "state": "stopped",
                "sample_count": 2,
                "started_monotonic_ns": 0,
                "stopped_monotonic_ns": 1_000_000_000,
                "interval_ns": 1_000_000_000,
            }
        ),
        encoding="utf-8",
    )

    records, integrity = telemetry._read_trace(trace, status)

    assert [record["sequence"] for record in records] == [1]
    assert integrity["missing_sequence_count"] == 1
    assert "missing-sample-sequences" in integrity["reasons"]
    assert integrity["state"] == "partial"


def test_stopped_trace_requires_a_valid_reported_sample_count(tmp_path: Path) -> None:
    trace = tmp_path / "trace.jsonl"
    trace.write_text(
        json.dumps(
            {
                "sequence": 1,
                "sampled_at": "2026-12-02T12:00:01Z",
                "sampled_monotonic_ns": 20,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    status_path = tmp_path / "status.json"
    status = {
        "state": "stopped",
        "started_monotonic_ns": 10,
        "stopped_monotonic_ns": 20,
        "interval_ns": 10,
    }

    missing_count = object()
    for invalid_count in (missing_count, None, True, -1, "1"):
        candidate: dict[str, object] = {**status}
        if invalid_count is not missing_count:
            candidate["sample_count"] = invalid_count
        status_path.write_text(json.dumps(candidate), encoding="utf-8")

        records, integrity = telemetry._read_trace(trace, status_path)

        assert len(records) == 1
        assert integrity["coverage_pct"] == 100.0
        assert "sampler-sample-count-unavailable" in integrity["reasons"]
        assert integrity["state"] == "partial"


def test_negative_monotonic_times_do_not_count_toward_trace_coverage(
    tmp_path: Path,
) -> None:
    trace = tmp_path / "trace.jsonl"
    rows = [
        {
            "sequence": sequence,
            "sampled_at": f"2026-12-02T12:00:0{sequence}Z",
            "sampled_monotonic_ns": -5 + sequence,
            "memory_used_bytes": 100 + sequence,
        }
        for sequence in range(1, 3)
    ]
    trace.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    status = tmp_path / "status.json"
    status.write_text(
        json.dumps(
            {
                "state": "stopped",
                "sample_count": 2,
                "started_monotonic_ns": 10,
                "stopped_monotonic_ns": 30,
                "interval_ns": 10,
            }
        ),
        encoding="utf-8",
    )

    records, integrity = telemetry._read_trace(trace, status)

    assert len(records) == 2
    assert [record["memory_used_bytes"] for record in records] == [101, 102]
    assert integrity["expected_sample_count"] == 2
    assert integrity["coverage_pct"] == 0.0
    assert integrity["invalid_monotonic_timestamp_count"] == 2
    assert "invalid-sample-monotonic-timestamps" in integrity["reasons"]
    assert integrity["state"] == "partial"


def test_out_of_window_monotonic_time_is_not_covered(tmp_path: Path) -> None:
    trace = tmp_path / "trace.jsonl"
    rows = [
        {
            "sequence": 1,
            "sampled_at": "2026-12-02T12:00:01Z",
            "sampled_monotonic_ns": 20,
        },
        {
            "sequence": 2,
            "sampled_at": "2026-12-02T12:00:02Z",
            "sampled_monotonic_ns": 31,
        },
    ]
    trace.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    status = tmp_path / "status.json"
    status.write_text(
        json.dumps(
            {
                "state": "stopped",
                "sample_count": 2,
                "started_monotonic_ns": 10,
                "stopped_monotonic_ns": 30,
                "interval_ns": 10,
            }
        ),
        encoding="utf-8",
    )

    records, integrity = telemetry._read_trace(trace, status)

    assert len(records) == 2
    assert integrity["coverage_pct"] == 50.0
    assert integrity["cadence_violation_count"] == 1
    assert "sample-cadence-violations" in integrity["reasons"]
    assert integrity["state"] == "partial"


def test_collector_does_not_sleep_with_negative_delay_at_deadline_race(
    tmp_path: Path, monkeypatch
) -> None:
    output = tmp_path / "trace.jsonl"
    status = tmp_path / "status.json"
    handlers = {}
    sleep_delays = []
    monotonic_values = iter((10.0, 10.9, 11.1, 11.2))
    monotonic_reads = []
    sample_count = 0

    def register_handler(signum, handler):
        handlers[signum] = handler

    def fake_sample(_previous):
        nonlocal sample_count
        sample_count += 1
        if sample_count == 2:
            handlers[signal.SIGTERM](None, None)
        return (
            {
                "sampled_at": "2026-12-02T12:00:00Z",
                "cpu_busy_pct": 50.0,
                "memory_total_bytes": 100,
                "memory_used_bytes": 50,
                "disk_read_bytes": 10,
                "disk_written_bytes": 20,
                "load_1m": 0.5,
            },
            None,
        )

    def interrupting_sleep(delay):
        assert delay > 0
        sleep_delays.append(delay)

    def fake_monotonic():
        value = next(monotonic_values)
        monotonic_reads.append(value)
        return value

    monkeypatch.setattr(telemetry.signal, "signal", register_handler)
    monkeypatch.setattr(telemetry, "sample", fake_sample)
    monkeypatch.setattr(telemetry.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(telemetry.time, "monotonic_ns", lambda: 1_000_000_000)
    monkeypatch.setattr(telemetry.time, "sleep", interrupting_sleep)

    telemetry.collect(output, 1, status_output=status, max_console_frames=0)

    assert len(sleep_delays) == 1
    assert 0.09 < sleep_delays[0] < 0.11
    assert monotonic_reads == [10.0, 10.9, 11.1, 11.2]
    assert sample_count == 2
    final_status = json.loads(status.read_text(encoding="utf-8"))
    assert final_status["state"] == "stopped"
    assert final_status["sample_count"] == 2


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("interval", float("nan")),
        ("interval", float("inf")),
        ("console_interval", float("nan")),
        ("console_interval", float("inf")),
    ],
)
def test_collect_rejects_nonfinite_intervals_before_files_or_signals(
    tmp_path: Path, monkeypatch, field: str, value: float
) -> None:
    output = tmp_path / "not-created" / "trace.jsonl"
    status = tmp_path / "not-created" / "status.json"
    kwargs = {"interval": 1.0, "console_interval": 1.0}
    kwargs[field] = value

    def unexpected_signal_registration(*_args) -> None:
        raise AssertionError("invalid interval reached signal registration")

    monkeypatch.setattr(telemetry.signal, "signal", unexpected_signal_registration)

    with pytest.raises(ValueError, match="finite and positive"):
        telemetry.collect(
            output,
            kwargs.pop("interval"),
            status_output=status,
            **kwargs,
        )

    assert not output.parent.exists()


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("--interval", "nan"),
        ("--interval", "inf"),
        ("--console-interval", "nan"),
        ("--console-interval", "inf"),
    ],
)
def test_cli_rejects_nonfinite_intervals_before_files_or_signals(
    tmp_path: Path, monkeypatch, capsys, option: str, value: str
) -> None:
    output = tmp_path / "not-created" / "trace.jsonl"
    status = tmp_path / "not-created" / "status.json"
    argv = [
        "--output",
        str(output),
        "--sampler-status",
        str(status),
        "--interval",
        "1",
        "--console-interval",
        "1",
    ]
    argv[argv.index(option) + 1] = value

    def unexpected_signal_registration(*_args) -> None:
        raise AssertionError("invalid interval reached signal registration")

    monkeypatch.setattr(telemetry.signal, "signal", unexpected_signal_registration)

    with pytest.raises(SystemExit) as exc_info:
        telemetry.main(argv)

    assert exc_info.value.code == 2
    assert f"{option} must be finite and positive" in capsys.readouterr().err
    assert not output.parent.exists()


def test_output_help_does_not_claim_samples_are_appended(capsys) -> None:
    with pytest.raises(SystemExit) as exc_info:
        telemetry.main(["--output", "trace.jsonl", "--help"])

    assert exc_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "Write resource samples to a trace until signaled" in help_text
    assert "Append resource samples" not in help_text


def test_collect_restarts_trace_at_sequence_one(tmp_path: Path, monkeypatch) -> None:
    output = tmp_path / "trace.jsonl"
    handlers = {}
    observations = iter((10, 20))
    monkeypatch.setattr(telemetry.signal, "signal", handlers.__setitem__)

    def sample_once(_previous):
        handlers[telemetry.signal.SIGTERM](None, None)
        return {"disk_read_bytes": next(observations)}, None

    monkeypatch.setattr(telemetry, "sample", sample_once)
    telemetry.collect(output, 1, max_console_frames=0)
    telemetry.collect(output, 1, max_console_frames=0)
    assert json.loads(output.read_text()) == {"disk_read_bytes": 20, "sequence": 1}
