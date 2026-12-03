"""Capture a small runner resource trace and summarize an image build."""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any


def _parse_cpu_counters(raw: str) -> tuple[int, int] | None:
    fields = raw.split()
    if not fields or fields[0] != "cpu":
        return None
    try:
        values = [int(value) for value in fields[1:]]
    except ValueError:
        return None
    if len(values) < 5 or any(value < 0 for value in values):
        return None
    # Linux reports guest ticks as a subset of user/nice. The first eight
    # counters are sufficient for total time and avoid counting guest twice.
    idle = values[3] + values[4]
    return sum(values[:8]), idle


def _cpu_counters(path: Path = Path("/proc/stat")) -> tuple[int, int] | None:
    try:
        with path.open(encoding="ascii") as stream:
            return _parse_cpu_counters(stream.readline())
    except OSError:
        return None


def _memory(path: Path = Path("/proc/meminfo")) -> tuple[int, int] | None:
    required = {"MemTotal", "MemAvailable"}
    values: dict[str, int] = {}
    try:
        with path.open(encoding="ascii") as stream:
            for line in stream:
                if ":" not in line:
                    continue
                key, raw_value = line.split(":", 1)
                if key not in required:
                    continue
                fields = raw_value.split()
                if (
                    key in values
                    or len(fields) != 2
                    or fields[1] != "kB"
                    or not fields[0].isascii()
                    or not fields[0].isdigit()
                ):
                    return None
                values[key] = int(fields[0]) * 1024
    except (OSError, ValueError):
        return None
    if required - values.keys():
        return None
    total = values["MemTotal"]
    available = values["MemAvailable"]
    if total <= 0 or available > total:
        return None
    return total, available


def _disk_counters(
    root: Path = Path("/sys/block"),
) -> dict[str, tuple[int, int]] | None:
    """Read cumulative bytes for leaf block devices, excluding stacked devices.

    Linux sysfs reports both stacked devices (such as device mapper) and their
    backing devices. Counting only devices without slaves avoids counting the
    same logical I/O at both layers. Sector counters in ``stat`` are 512 bytes.
    """
    try:
        stats = sorted(root.glob("*/stat"))
        devices: dict[str, tuple[int, int]] = {}
        for stat_path in stats:
            if re.fullmatch(r"(?:loop|ram|zram)\d+", stat_path.parent.name):
                continue
            slaves = stat_path.parent / "slaves"
            if slaves.is_dir() and any(slaves.iterdir()):
                continue
            counters = [
                int(value) for value in stat_path.read_text(encoding="ascii").split()
            ]
            if len(counters) < 7 or any(value < 0 for value in counters):
                return None
            devices[stat_path.parent.name] = (counters[2] * 512, counters[6] * 512)
    except (OSError, ValueError):
        return None
    return devices or None


CounterState = tuple[
    tuple[int, int] | None,
    dict[str, tuple[int, int]] | None,
    int,
]


def _disk_status(
    previous: dict[str, tuple[int, int]] | None,
    current: dict[str, tuple[int, int]] | None,
) -> str:
    if current is None:
        return "unavailable"
    if previous is None:
        return "baseline"
    if previous.keys() != current.keys():
        return "device_set_changed"
    if any(
        current[name][index] < previous[name][index]
        for name in current
        for index in (0, 1)
    ):
        return "counter_reset"
    return "available"


def sample(
    previous: CounterState | None,
) -> tuple[dict[str, Any], CounterState]:
    cpu = _cpu_counters()
    memory = _memory()
    memory_status = "available" if memory is not None else "unavailable"
    if memory is None:
        memory_total = None
        memory_used = None
    else:
        memory_total, memory_available = memory
        memory_used = memory_total - memory_available
    disk = _disk_counters()
    sampled_monotonic_ns = time.monotonic_ns()
    cpu_busy_pct = None
    cpu_interval_ns = None
    if cpu is None:
        cpu_status = "unavailable"
    elif previous is None or previous[0] is None:
        cpu_status = "baseline"
    else:
        total_delta = cpu[0] - previous[0][0]
        idle_delta = cpu[1] - previous[0][1]
        elapsed_ns = sampled_monotonic_ns - previous[2]
        if elapsed_ns <= 0:
            cpu_status = "invalid_interval"
        elif total_delta <= 0 or idle_delta < 0 or idle_delta > total_delta:
            cpu_status = "counter_reset_or_inconsistent"
        else:
            cpu_status = "available"
            cpu_interval_ns = elapsed_ns
            cpu_busy_pct = round(100 * (total_delta - idle_delta) / total_delta, 2)
    previous_disk = previous[1] if previous is not None else None
    disk_status = _disk_status(previous_disk, disk)
    disk_read = sum(value[0] for value in disk.values()) if disk is not None else None
    disk_written = (
        sum(value[1] for value in disk.values()) if disk is not None else None
    )
    current: CounterState = (cpu, disk, sampled_monotonic_ns)
    load_1m = os.getloadavg()[0]
    return (
        {
            "sampled_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "sampled_monotonic_ns": sampled_monotonic_ns,
            "cpu_busy_pct": cpu_busy_pct,
            "cpu_interval_ns": cpu_interval_ns,
            "cpu_counter_status": cpu_status,
            "memory_counter_status": memory_status,
            "memory_total_bytes": memory_total,
            "memory_used_bytes": memory_used,
            "disk_counter_status": disk_status,
            "disk_read_bytes": disk_read,
            "disk_written_bytes": disk_written,
            "load_1m": round(load_1m, 2),
        },
        current,
    )


def _weighted_cpu_busy(rows: list[dict[str, Any]]) -> float | None:
    weighted_busy = 0.0
    total_interval_ns = 0
    for row in rows:
        busy = row.get("cpu_busy_pct")
        interval_ns = row.get("cpu_interval_ns")
        if (
            isinstance(busy, bool)
            or not isinstance(busy, (int, float))
            or not 0 <= busy <= 100
            or isinstance(interval_ns, bool)
            or not isinstance(interval_ns, int)
            or interval_ns <= 0
        ):
            continue
        weighted_busy += busy * interval_ns
        total_interval_ns += interval_ns
    if not total_interval_ns:
        return None
    return weighted_busy / total_interval_ns


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True, separators=(",", ":"))
        stream.write("\n")
    temporary.replace(path)


def _write_sample_frame(sequence: int, record: dict[str, Any]) -> None:
    cpu_busy = record.get("cpu_busy_pct")
    cpu_busy_bp = round(cpu_busy * 100) if isinstance(cpu_busy, (int, float)) else -1
    memory_used = record.get("memory_used_bytes")
    disk_read = record.get("disk_read_bytes")
    disk_written = record.get("disk_written_bytes")
    sys.stdout.write(
        "RESOURCE_SAMPLE "
        f"sequence={sequence} epoch_s={int(time.time())} "
        f"cpu_busy_bp={cpu_busy_bp} "
        f"memory_used_bytes={memory_used if isinstance(memory_used, int) and not isinstance(memory_used, bool) else -1} "
        f"disk_read_bytes={disk_read if isinstance(disk_read, int) else -1} "
        f"disk_written_bytes={disk_written if isinstance(disk_written, int) else -1} "
        f"load_milli={round(record.get('load_1m', 0) * 1000)}\n",
    )
    sys.stdout.flush()


def _is_positive_finite(value: float) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def collect(
    output: Path,
    interval: float,
    *,
    status_output: Path | None = None,
    console_interval: float = 60,
    max_console_frames: int = 62,
) -> None:
    if (
        not _is_positive_finite(interval)
        or not _is_positive_finite(console_interval)
        or max_console_frames < 0
    ):
        raise ValueError(
            "sampling intervals must be finite and positive; frame cap must be nonnegative"
        )
    output.parent.mkdir(parents=True, exist_ok=True)
    stopping = False
    sequence = 0
    console_frames = 0
    started_monotonic_ns = time.monotonic_ns()
    next_console_frame = 0.0

    def stop(_signum: int, _frame: Any) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    previous = None
    try:
        with output.open("w", encoding="utf-8") as stream:
            while not stopping:
                record, previous = sample(previous)
                sequence += 1
                record["sequence"] = sequence
                stream.write(json.dumps(record, separators=(",", ":")) + "\n")
                stream.flush()
                if status_output is not None and sequence == 1:
                    _write_json(
                        status_output,
                        {
                            "state": "ready",
                            "sequence": sequence,
                            "started_monotonic_ns": started_monotonic_ns,
                            "interval_ns": round(interval * 1_000_000_000),
                        },
                    )
                now = time.monotonic()
                if now >= next_console_frame and console_frames < max_console_frames:
                    _write_sample_frame(sequence, record)
                    console_frames += 1
                    next_console_frame = now + console_interval
                deadline = now + interval
                while not stopping:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(0.25, remaining))
    except Exception:
        if status_output is not None:
            with contextlib.suppress(OSError):
                _write_json(
                    status_output, {"state": "failed", "reason": "sample-failed"}
                )
        raise
    if status_output is not None:
        _write_json(
            status_output,
            {
                "state": "stopped",
                "sample_count": sequence,
                "started_monotonic_ns": started_monotonic_ns,
                "stopped_monotonic_ns": time.monotonic_ns(),
                "interval_ns": round(interval * 1_000_000_000),
                "console_frames": console_frames,
            },
        )


def _read_sampler_status(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {"state": "unconfirmed", "reason": "sampler-status-missing"}
    try:
        with path.open(encoding="utf-8") as stream:
            status = json.load(stream)
    except (OSError, json.JSONDecodeError):
        return {"state": "unconfirmed", "reason": "sampler-status-invalid"}
    if not isinstance(status, dict):
        return {"state": "unconfirmed", "reason": "sampler-status-invalid"}
    return status


def _read_trace(
    path: Path, sampler_status_path: Path | None = None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    records: list[dict[str, Any]] = []
    integrity: dict[str, Any] = {
        "state": "unavailable",
        "sample_count": 0,
        "malformed_line_count": 0,
        "invalid_row_count": 0,
        "duplicate_sequence_count": 0,
        "missing_sequence_count": 0,
        "sequence_gap_count": 0,
        "cadence_violation_count": 0,
        "missing_monotonic_timestamp_count": 0,
        "invalid_monotonic_timestamp_count": 0,
        "expected_sample_count": None,
        "interval_ns": None,
        "coverage_pct": None,
        "reasons": [],
    }
    if not path.is_file():
        integrity["reasons"].append("resource-trace-missing")
    else:
        seen_sequences: set[int] = set()
        require_sequence = sampler_status_path is not None
        try:
            with path.open(encoding="utf-8") as stream:
                for line in stream:
                    if not line.strip():
                        continue
                    try:
                        parsed = json.loads(line)
                    except json.JSONDecodeError:
                        integrity["malformed_line_count"] += 1
                        continue
                    if (
                        not isinstance(parsed, dict)
                        or _timestamp_ns(parsed.get("sampled_at")) is None
                    ):
                        integrity["invalid_row_count"] += 1
                        continue
                    if any(
                        value is not None and (type(value) is not int or value < 0)
                        for value in (
                            parsed.get("memory_used_bytes"),
                            parsed.get("memory_total_bytes"),
                        )
                    ):
                        integrity["invalid_row_count"] += 1
                        continue
                    sequence = parsed.get("sequence")
                    if (
                        isinstance(sequence, bool)
                        or not isinstance(sequence, int)
                        or sequence <= 0
                    ):
                        integrity["missing_sequence_count"] += 1
                        if require_sequence:
                            continue
                    elif sequence in seen_sequences:
                        integrity["duplicate_sequence_count"] += 1
                        continue
                    else:
                        seen_sequences.add(sequence)
                    records.append(parsed)
        except OSError:
            integrity["reasons"].append("resource-trace-unreadable")

    def sequence_for_sort(row: dict[str, Any]) -> int:
        sequence = row.get("sequence")
        return (
            sequence
            if isinstance(sequence, int) and not isinstance(sequence, bool)
            else 0
        )

    records.sort(key=sequence_for_sort)
    sequences = [
        row["sequence"]
        for row in records
        if isinstance(row.get("sequence"), int)
        and not isinstance(row.get("sequence"), bool)
        and row["sequence"] > 0
    ]
    if sequences:
        integrity["sequence_gap_count"] = sum(
            max(0, current - previous - 1) for previous, current in pairwise(sequences)
        )
        integrity["sequence_gap_count"] += max(0, sequences[0] - 1)
    integrity["sample_count"] = len(records)

    status = _read_sampler_status(sampler_status_path)
    integrity["sampler_state"] = status.get("state", "unconfirmed")
    reported_sample_count = status.get("sample_count")
    start_ns = status.get("started_monotonic_ns")
    stop_ns = status.get("stopped_monotonic_ns")
    interval_ns = status.get("interval_ns")
    if (
        isinstance(interval_ns, int)
        and not isinstance(interval_ns, bool)
        and interval_ns > 0
    ):
        integrity["interval_ns"] = interval_ns
    expected: int | None = None
    valid_window_timestamps: list[int] = []
    valid_status_count = (
        isinstance(reported_sample_count, int)
        and not isinstance(reported_sample_count, bool)
        and reported_sample_count >= 0
    )
    if valid_status_count and len(records) != reported_sample_count:
        integrity["reasons"].append("sample-count-mismatch")
    elif status.get("state") == "stopped" and not valid_status_count:
        integrity["reasons"].append("sampler-sample-count-unavailable")
    if (
        isinstance(start_ns, int)
        and not isinstance(start_ns, bool)
        and isinstance(stop_ns, int)
        and not isinstance(stop_ns, bool)
        and isinstance(interval_ns, int)
        and not isinstance(interval_ns, bool)
        and interval_ns > 0
        and stop_ns >= start_ns
    ):
        elapsed_ns = stop_ns - start_ns
        # Each endpoint may fall within one interval of the sampling window.
        # The floor is therefore the minimum expected sample count for the
        # elapsed window, with one sample retained for short runs.
        expected = max(1, elapsed_ns // interval_ns)
        integrity["expected_sample_count"] = expected
    monotonic_values = [row.get("sampled_monotonic_ns") for row in records]
    if any(value is not None for value in monotonic_values) or (
        records and sampler_status_path is not None
    ):
        valid_monotonic_values: list[int] = []
        for value in monotonic_values:
            if isinstance(value, bool) or not isinstance(value, int):
                integrity["missing_monotonic_timestamp_count"] += 1
            elif value < 0:
                integrity["invalid_monotonic_timestamp_count"] += 1
            else:
                valid_monotonic_values.append(value)
        if (
            isinstance(interval_ns, int)
            and not isinstance(interval_ns, bool)
            and interval_ns > 0
        ):
            valid = valid_monotonic_values
            integrity["cadence_violation_count"] = sum(
                current - previous < interval_ns * 0.9
                or current - previous >= interval_ns * 2
                for previous, current in pairwise(valid)
            )
            if (
                valid
                and isinstance(start_ns, int)
                and not isinstance(start_ns, bool)
                and isinstance(stop_ns, int)
                and not isinstance(stop_ns, bool)
            ):
                valid_window_timestamps = [
                    value for value in valid if start_ns <= value <= stop_ns
                ]
                integrity["cadence_violation_count"] += len(valid) - len(
                    valid_window_timestamps
                )
                if valid_window_timestamps and (
                    valid_window_timestamps[0] - start_ns > interval_ns
                    or stop_ns - valid_window_timestamps[-1] > interval_ns
                ):
                    integrity["cadence_violation_count"] += 1
    if expected is not None:
        coverage_count = (
            len(valid_window_timestamps)
            if sampler_status_path is not None
            else len(records)
        )
        integrity["coverage_pct"] = round(
            min(100.0, 100 * coverage_count / expected), 2
        )
        if coverage_count < expected:
            integrity["reasons"].append("time-window-undercoverage")
    if status.get("state") != "stopped":
        integrity["reasons"].append(
            status.get("reason", "sampler-shutdown-unconfirmed")
        )
    elif sampler_status_path is not None and expected is None:
        integrity["reasons"].append("sampling-window-unavailable")
    for key, reason in (
        ("malformed_line_count", "malformed-trace-lines"),
        ("invalid_row_count", "invalid-trace-rows"),
        ("duplicate_sequence_count", "duplicate-sample-sequences"),
        ("missing_sequence_count", "missing-sample-sequences"),
        ("sequence_gap_count", "sample-sequence-gaps"),
        ("cadence_violation_count", "sample-cadence-violations"),
        ("missing_monotonic_timestamp_count", "missing-sample-monotonic-timestamps"),
        (
            "invalid_monotonic_timestamp_count",
            "invalid-sample-monotonic-timestamps",
        ),
    ):
        if integrity[key]:
            integrity["reasons"].append(reason)
    integrity["state"] = "complete" if not integrity["reasons"] else "partial"
    if not records:
        integrity["state"] = "unavailable"
    return records, integrity


def _parse_metadata(raw: str) -> Any:
    if not raw:
        return {}
    try:
        metadata = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(metadata, dict):
        return {}
    allowed = {"containerimage.digest", "containerimage.config.digest"}
    safe = {
        key: value
        for key, value in metadata.items()
        if key in allowed
        and isinstance(value, str)
        and re.fullmatch(r"sha256:[0-9a-f]{64}", value)
    }
    build_ref = metadata.get("buildx.build.ref")
    if isinstance(build_ref, str) and re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_-]{8,128}", build_ref
    ):
        safe["buildx.build.ref"] = build_ref
    return safe


def _valid_digest(value: str) -> bool:
    return bool(re.fullmatch(r"sha256:[0-9a-f]{64}", value))


def _valid_build_ref(value: str) -> bool:
    return bool(
        re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_-]{8,128}", value)
    )


def _append_summary(summary: Path, markdown: str, artifact_copy: Path | None) -> None:
    with summary.open("a", encoding="utf-8") as stream:
        stream.write(markdown)
    if artifact_copy is not None:
        artifact_copy.parent.mkdir(parents=True, exist_ok=True)
        with artifact_copy.open("w", encoding="utf-8") as stream:
            stream.write(markdown)


_STEP_LABEL = re.compile(
    r"^\[(?P<stage>[A-Za-z0-9_.-]{1,64})\s+(?P<step>\d+)/\d+\]\s+"
    r"(?P<instruction>RUN|COPY|ADD|FROM|LABEL|WORKDIR|USER|ENV|ARG|SHELL|"
    r"EXPOSE|VOLUME|ENTRYPOINT|CMD|HEALTHCHECK|STOPSIGNAL|ONBUILD)(?:\s|$)",
    re.IGNORECASE,
)
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


_RFC3339_TIMESTAMP = re.compile(
    r"^(?P<whole>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})"
    r"(?:\.(?P<fraction>\d{1,9}))?(?P<zone>Z|[+-]\d{2}:\d{2})$"
)


def _timestamp_ns(value: Any) -> int | None:
    """Parse an RFC 3339 timestamp without losing its fractional nanoseconds."""
    if not isinstance(value, str):
        return None
    match = _RFC3339_TIMESTAMP.fullmatch(value)
    if match is None or match.group("whole").startswith("0001-"):
        return None
    zone = match.group("zone")
    try:
        whole = datetime.fromisoformat(
            match.group("whole") + ("+00:00" if zone == "Z" else zone)
        )
    except ValueError:
        return None
    if whole.utcoffset() is None:
        return None
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    delta = whole.astimezone(UTC) - epoch
    whole_seconds = delta.days * 86_400 + delta.seconds
    fraction_ns = int((match.group("fraction") or "").ljust(9, "0") or "0")
    return whole_seconds * 1_000_000_000 + fraction_ns


def _vertex_state(record: dict[str, Any], completed_ns: int | None) -> str:
    error = record.get("error")
    if record.get("cancelled") is True or record.get("canceled") is True:
        return "cancelled"
    if isinstance(error, str) and error:
        if re.search(r"cancel(?:l)?ed|context canceled|context cancelled", error, re.I):
            return "cancelled"
        return "failed"
    return "completed" if completed_ns is not None else "unobserved"


def _interval_union_ns(vertices: list[dict[str, Any]]) -> int | None:
    intervals = sorted(
        (vertex["started_ns"], vertex["completed_ns"])
        for vertex in vertices
        if vertex["started_ns"] is not None
        and vertex["completed_ns"] is not None
        and vertex["completed_ns"] >= vertex["started_ns"]
    )
    if not intervals:
        return None
    total = 0
    first, last = intervals[0]
    for start, end in intervals[1:]:
        if start <= last:
            last = max(last, end)
        else:
            total += last - first
            first, last = start, end
    return total + last - first


def _reduce_vertex_group(vertices: list[dict[str, Any]]) -> dict[str, Any]:
    durations = [
        vertex["duration_ns"]
        for vertex in vertices
        if vertex["duration_ns"] is not None
    ]
    eligible = [
        vertex for vertex in vertices if vertex["instruction"] in {"RUN", "COPY", "ADD"}
    ]
    successful = [vertex for vertex in eligible if vertex["state"] == "completed"]
    cached = sum(vertex["cached"] for vertex in successful)
    cached_with_error = sum(
        vertex["cached"] and vertex["error_observed"] for vertex in eligible
    )
    return {
        "vertex_count": len(vertices),
        "completed_vertex_count": sum(
            vertex["state"] == "completed" for vertex in vertices
        ),
        "failed_vertex_count": sum(vertex["state"] == "failed" for vertex in vertices),
        "cancelled_vertex_count": sum(
            vertex["state"] == "cancelled" for vertex in vertices
        ),
        "unobserved_vertex_count": sum(
            vertex["state"] == "unobserved" for vertex in vertices
        ),
        "error_observed_vertex_count": sum(
            vertex["error_observed"] for vertex in vertices
        ),
        "cached_with_error_vertex_count": cached_with_error,
        "duration_sum_ns": sum(durations) if durations else None,
        "active_union_ns": _interval_union_ns(vertices),
        "incomplete_timing_vertex_count": sum(
            vertex["duration_ns"] is None for vertex in vertices
        ),
        "cache_eligible_vertex_count": len(successful),
        "cached_vertex_count": cached,
        "cache_hit_pct": round(100 * cached / len(successful), 2)
        if successful
        else None,
        "failed_cache_eligible_vertex_count": sum(
            vertex["state"] == "failed" for vertex in eligible
        ),
        "cancelled_cache_eligible_vertex_count": sum(
            vertex["state"] == "cancelled" for vertex in eligible
        ),
        "unobserved_cache_eligible_vertex_count": sum(
            vertex["state"] == "unobserved" for vertex in eligible
        ),
    }


def _operation_summary(
    vertices: list[dict[str, Any]], configured: bool | None
) -> dict[str, Any]:
    if configured is False and not vertices:
        state = "not-configured"
    elif not vertices:
        state = "not-observed"
    elif any(vertex["state"] == "failed" for vertex in vertices):
        state = "failed"
    elif any(vertex["state"] == "cancelled" for vertex in vertices):
        state = "cancelled"
    elif any(vertex["state"] == "unobserved" for vertex in vertices):
        state = "incomplete"
    else:
        state = "completed"
    reduced = _reduce_vertex_group(vertices)
    durations_available = any(vertex["duration_ns"] is not None for vertex in vertices)
    return {
        "configured": configured,
        "observed": bool(vertices),
        "completed": bool(vertices) and state == "completed",
        "state": state,
        "vertex_count": len(vertices),
        "duration_sum_ns": reduced["duration_sum_ns"] if durations_available else None,
        "active_union_ns": reduced["active_union_ns"],
        "incomplete_timing_vertex_count": reduced["incomplete_timing_vertex_count"],
    }


def parse_buildkit_progress(
    lines: Any,
    *,
    image_export_configured: bool | None = None,
    cache_export_configured: bool | None = None,
    cache_import_configured: bool | None = None,
) -> dict[str, Any]:
    """Reduce BuildKit SolveStatus JSONL to outcome-aware, privacy-safe metrics."""
    vertices: dict[str, dict[str, Any]] = {}
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        records = event.get("vertexes")
        if not isinstance(records, list):
            continue
        for record in records:
            if not isinstance(record, dict):
                continue
            digest = record.get("digest")
            if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
                continue
            previous = vertices.get(digest)
            name = record.get("name")
            if not isinstance(name, str):
                name = ""
            if not name and previous is not None:
                name = previous["_name"]
            match = _STEP_LABEL.match(name)
            if match:
                stage = match.group("stage")
                instruction = match.group("instruction").upper()
                step_index = int(match.group("step"))
            elif "exporting" in name.lower() and any(
                marker in name.lower()
                for marker in ("github actions cache", "cache to gha", "gha cache")
            ):
                stage, instruction, step_index = "cache-export", "CACHE_EXPORT", None
            elif "exporting to image" in name.lower():
                stage, instruction, step_index = "image-export", "IMAGE_EXPORT", None
            elif (
                "importing cache" in name.lower()
                or "loading cache manifest" in name.lower()
            ):
                stage, instruction, step_index = "cache-import", "CACHE_IMPORT", None
            elif name.lower().startswith("[internal]"):
                stage, instruction, step_index = "internal", "INTERNAL", None
            else:
                stage, instruction, step_index = "other", "OTHER", None
            raw_started = record.get("started")
            if _timestamp_ns(raw_started) is None and previous is not None:
                raw_started = previous["_started"]
            raw_completed = record.get("completed")
            if _timestamp_ns(raw_completed) is None and previous is not None:
                raw_completed = previous["_completed"]
            raw_error = record.get("error")
            if not isinstance(raw_error, str) or not raw_error:
                raw_error = previous.get("_error") if previous is not None else None
            is_cancelled = (
                record.get("cancelled") is True
                or record.get("canceled") is True
                or (previous is not None and previous["_cancelled"])
            )
            started_ns = _timestamp_ns(raw_started)
            completed_ns = _timestamp_ns(raw_completed)
            duration_ns = None
            timing_status = "missing-timestamp"
            if started_ns is not None and completed_ns is not None:
                if completed_ns >= started_ns:
                    duration_ns = completed_ns - started_ns
                    timing_status = "valid"
                else:
                    timing_status = "reversed-interval"
            elif raw_started is not None or raw_completed is not None:
                timing_status = "invalid-timestamp"
            state = _vertex_state(
                {"error": raw_error, "cancelled": is_cancelled}, completed_ns
            )
            vertices[digest] = {
                "_name": name,
                "_started": raw_started,
                "_completed": raw_completed,
                "_error": raw_error,
                "_cancelled": is_cancelled,
                "vertex_id": digest,
                "stage": stage,
                "instruction": instruction,
                "step_index": step_index,
                "state": state,
                "error_observed": raw_error is not None,
                "timing_status": timing_status,
                "started_ns": started_ns,
                "completed_ns": completed_ns,
                "started_at": raw_started if started_ns is not None else None,
                "completed_at": raw_completed if completed_ns is not None else None,
                "duration_ns": duration_ns,
                "cached": record.get("cached") is True
                or (previous is not None and previous["cached"]),
            }

    ordered = sorted(vertices.values(), key=lambda item: item["vertex_id"])
    stage_vertices: dict[str, list[dict[str, Any]]] = {}
    step_vertices: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for vertex in ordered:
        stage_vertices.setdefault(vertex["stage"], []).append(vertex)
        if vertex["step_index"] is not None:
            step_vertices.setdefault(
                (vertex["stage"], vertex["step_index"]), []
            ).append(vertex)
    stages: dict[str, Any] = {}
    for stage, stage_records in sorted(stage_vertices.items()):
        totals = _reduce_vertex_group(stage_records)
        # Preserve the historical key for callers; new summaries should use the
        # explicit name so this value cannot be mistaken for wall-clock time.
        totals["duration_ns"] = totals["duration_sum_ns"]
        totals["steps"] = {}
        for (step_stage, step_index), records in sorted(step_vertices.items()):
            if step_stage == stage:
                step = _reduce_vertex_group(records)
                step["instruction"] = records[0]["instruction"]
                step["duration_ns"] = step["duration_sum_ns"]
                totals["steps"][str(step_index)] = step
        stages[stage] = totals
    completed = [vertex for vertex in ordered if vertex["state"] == "completed"]
    failed = [vertex for vertex in ordered if vertex["state"] == "failed"]
    cancelled = [vertex for vertex in ordered if vertex["state"] == "cancelled"]
    unobserved = [vertex for vertex in ordered if vertex["state"] == "unobserved"]
    cache_eligible = [
        vertex for vertex in ordered if vertex["instruction"] in {"RUN", "COPY", "ADD"}
    ]
    successful_eligible = [
        vertex for vertex in cache_eligible if vertex["state"] == "completed"
    ]
    cached_count = sum(vertex["cached"] for vertex in successful_eligible)
    cached_with_error_count = sum(
        vertex["cached"] and vertex["error_observed"] for vertex in cache_eligible
    )
    image_exporters = [
        vertex for vertex in ordered if vertex["stage"] == "image-export"
    ]
    cache_exporters = [
        vertex for vertex in ordered if vertex["stage"] == "cache-export"
    ]
    cache_importers = [
        vertex for vertex in ordered if vertex["stage"] == "cache-import"
    ]
    image_export = _operation_summary(image_exporters, image_export_configured)
    cache_export = _operation_summary(cache_exporters, cache_export_configured)
    cache_import = _operation_summary(cache_importers, cache_import_configured)
    active_union_ns = _interval_union_ns(ordered)
    for vertex in ordered:
        for private_key in (
            "_name",
            "_started",
            "_completed",
            "_error",
            "_cancelled",
        ):
            vertex.pop(private_key)
        vertex.pop("started_ns")
        vertex.pop("completed_ns")
    cache_hit_pct = (
        round(100 * cached_count / len(successful_eligible), 2)
        if successful_eligible
        else None
    )
    return {
        "vertex_count": len(ordered),
        "completed_vertex_count": len(completed),
        "successful_vertex_count": len(completed),
        "failed_vertex_count": len(failed),
        "cancelled_vertex_count": len(cancelled),
        "unobserved_vertex_count": len(unobserved),
        "error_observed_vertex_count": sum(
            vertex["error_observed"] for vertex in ordered
        ),
        "cached_with_error_vertex_count": cached_with_error_count,
        "incomplete_timing_vertex_count": sum(
            vertex["duration_ns"] is None for vertex in ordered
        ),
        "duration_sum_ns": (
            sum(
                vertex["duration_ns"]
                for vertex in ordered
                if vertex["duration_ns"] is not None
            )
            if any(vertex["duration_ns"] is not None for vertex in ordered)
            else None
        ),
        "active_union_ns": active_union_ns,
        "cache_eligible_vertex_count": len(successful_eligible),
        "cached_vertex_count": cached_count,
        "cache_hit_pct": cache_hit_pct,
        "cache_hit_population": "completed-cache-eligible-run-copy-add-vertices",
        "failed_cache_eligible_vertex_count": sum(
            vertex["state"] == "failed" for vertex in cache_eligible
        ),
        "cancelled_cache_eligible_vertex_count": sum(
            vertex["state"] == "cancelled" for vertex in cache_eligible
        ),
        "unobserved_cache_eligible_vertex_count": sum(
            vertex["state"] == "unobserved" for vertex in cache_eligible
        ),
        "export_duration_ns": image_export["duration_sum_ns"],
        "cache_export_duration_ns": cache_export["duration_sum_ns"],
        "image_export": image_export,
        "cache_export": cache_export,
        "cache_import": cache_import,
        "stages": stages,
        "vertices": ordered,
    }


def _history_logs_command(build_ref: str | None) -> list[str] | None:
    parts = build_ref.split("/") if build_ref else []
    if (
        len(parts) != 3
        or not re.fullmatch(r"[A-Za-z0-9_.-]+", parts[0])
        or not re.fullmatch(r"[A-Za-z0-9_.-]+", parts[1])
        or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", parts[2])
    ):
        return None
    builder, _node, record_id = parts
    return [
        "docker",
        "buildx",
        "--builder",
        builder,
        "history",
        "logs",
        record_id,
        "--progress",
        "rawjson",
    ]


def _buildkit_history(
    build_ref: str | None,
    timeout_seconds: float = 45,
    *,
    image_export_configured: bool | None = None,
    cache_export_configured: bool | None = None,
    cache_import_configured: bool | None = None,
) -> dict[str, Any]:
    """Read only the current local build's BuildKit vertex status stream."""
    if timeout_seconds <= 0:
        return {"available": False, "reason": "history-skipped-deadline"}
    command = _history_logs_command(build_ref)
    if command is None:
        return {"available": False, "reason": "build-ref-unavailable"}
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
        )
        assert process.stderr is not None
        timed_out = threading.Event()

        def terminate_process_group() -> None:
            timed_out.set()
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)

        watchdog = threading.Timer(timeout_seconds, terminate_process_group)
        watchdog.daemon = True
        watchdog.start()
        try:
            with process.stderr as progress_stream:
                parsed = parse_buildkit_progress(
                    progress_stream,
                    image_export_configured=image_export_configured,
                    cache_export_configured=cache_export_configured,
                    cache_import_configured=cache_import_configured,
                )
        finally:
            watchdog.cancel()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                terminate_process_group()
                process.wait()
        if timed_out.is_set():
            return {"available": False, "reason": "history-logs-timeout"}
        if process.returncode != 0:
            return {"available": False, "reason": "history-logs-failed"}
        if parsed["vertex_count"] == 0:
            return {
                "available": False,
                "reason": "history-logs-empty",
                **parsed,
            }
        return {"available": parsed["vertex_count"] > 0, **parsed}
    except OSError:
        return {"available": False, "reason": "history-logs-unavailable"}


def checkpoint(args: argparse.Namespace) -> dict[str, Any]:
    row, _ = sample(None)
    result = {
        "schema_version": 1,
        "kind": "pre-build-checkpoint",
        "run_id": args.run_id,
        "run_attempt": args.run_attempt,
        "platform": args.platform,
        "runner": args.runner,
        "resource_sample": row,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    markdown = (
        "\n## Image build pre-build checkpoint\n\n"
        f"- Platform: `{args.platform}` on `{args.runner}`\n"
        f"- Run attempt: `{args.run_attempt}`\n"
        "- One resource sample was saved before the image build started. It contains no build timing or cache measurements.\n"
    )
    _append_summary(args.summary, markdown, getattr(args, "summary_output", None))
    return result


def report(args: argparse.Namespace) -> dict[str, Any]:
    trace, trace_integrity = _read_trace(
        args.resource_trace, getattr(args, "sampler_status", None)
    )
    build_metadata: dict[str, str] = {}
    for arg_name, key in (
        ("image_digest", "containerimage.digest"),
        ("image_config_digest", "containerimage.config.digest"),
    ):
        value = getattr(args, arg_name, "")
        if isinstance(value, str) and _valid_digest(value):
            build_metadata[key] = value
    checkout_sha = getattr(args, "checkout_sha", "")
    if not isinstance(checkout_sha, str) or not re.fullmatch(
        r"[0-9a-f]{40,64}", checkout_sha
    ):
        checkout_sha = None
    build_ref = getattr(args, "build_ref", "")
    history_status = getattr(args, "history_status", "history-not-collected")
    buildkit: dict[str, Any] = {
        "available": False,
        "reason": history_status
        if _valid_build_ref(build_ref)
        else "build-ref-unavailable",
    }
    raw_trace_present = args.resource_trace.is_file()
    result = {
        "schema_version": 1,
        "run_id": args.run_id,
        "run_attempt": args.run_attempt,
        "platform": args.platform,
        "runner": args.runner,
        "outcome": args.outcome,
        "checkout_sha": checkout_sha,
        "resource_samples": trace,
        "resource_trace": trace_integrity,
        "resource_trace_file": {"present_locally": raw_trace_present},
        "build_metadata": build_metadata,
        "buildkit": buildkit,
    }
    args.metadata_output.parent.mkdir(parents=True, exist_ok=True)
    args.metadata_output.write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    busy = _weighted_cpu_busy(trace)
    used = [
        row["memory_used_bytes"]
        for row in trace
        if row.get("memory_used_bytes") is not None
    ]
    lines = [
        "## Image build telemetry",
        "",
        f"- Platform: `{args.platform}` on `{args.runner}`",
        f"- Build outcome: `{args.outcome}`",
        f"- Checked-out commit: `{checkout_sha}`"
        if checkout_sha
        else "- Checked-out commit: unavailable",
        f"- Resource samples: {len(trace)}"
        + (
            f" (target interval {trace_integrity['interval_ns'] / 1_000_000_000:g}s)"
            if trace_integrity["interval_ns"] is not None
            else " (target interval unavailable)"
        ),
        f"- Resource trace integrity: {trace_integrity['state']}",
        f"- Raw resource trace file present locally at report time: {'yes' if raw_trace_present else 'no'}; upload status: see artifact upload step",
    ]
    if trace_integrity["reasons"]:
        lines.append(
            "- Resource trace details: " + ", ".join(trace_integrity["reasons"])
        )
    if trace:
        lines.append(
            f"- Trace window: `{trace[0]['sampled_at']}` to `{trace[-1]['sampled_at']}`"
        )
    if busy is not None:
        lines.append(f"- Average sampled CPU busy: {busy:.1f}%")
    if used:
        lines.append(f"- Peak sampled memory used: {max(used) / (1024**3):.2f} GiB")
    if buildkit.get("available"):
        cache_pct = buildkit["cache_hit_pct"]
        lines.extend(
            [
                f"- BuildKit vertices: {buildkit['completed_vertex_count']}/{buildkit['vertex_count']} completed",
                f"- Cache hit rate among completed eligible RUN/COPY/ADD vertices: {buildkit['cached_vertex_count']}/{buildkit['cache_eligible_vertex_count']} ({cache_pct:.1f}%)"
                if cache_pct is not None
                else f"- Cache hit rate among completed eligible RUN/COPY/ADD vertices: 0/{buildkit['cache_eligible_vertex_count']} (no eligible completed steps)",
                f"- Cached RUN/COPY/ADD vertices with errors: {buildkit['cached_with_error_vertex_count']}",
            ]
        )
        for key, label in (
            ("image_export", "Image export"),
            ("cache_export", "GHA cache export"),
            ("cache_import", "GHA cache import"),
        ):
            operation = buildkit.get(key, {})
            duration_ns = operation.get("duration_sum_ns")
            duration = (
                f"{duration_ns / 1_000_000_000:.2f}s"
                if isinstance(duration_ns, (int, float))
                and not isinstance(duration_ns, bool)
                else "unavailable"
            )
            lines.append(
                f"- BuildKit {label}: {operation.get('state', 'unavailable')} ({duration})"
            )
    else:
        lines.append(
            f"- BuildKit history: unavailable (`{buildkit.get('reason', 'unknown')}`)"
        )
    lines.extend(
        [
            "",
        ]
    )
    markdown = "\n".join(lines)
    _append_summary(args.summary, markdown, getattr(args, "summary_output", None))
    return result


def history_report(args: argparse.Namespace) -> dict[str, Any]:
    """Collect bounded BuildKit details after the fallback artifact is uploaded."""
    configured = {
        "true": True,
        "false": False,
        "unknown": None,
    }
    build_ref = getattr(args, "build_ref", "")
    if not _valid_build_ref(build_ref):
        buildkit = {"available": False, "reason": "build-ref-unavailable"}
    else:
        buildkit = _buildkit_history(
            build_ref,
            args.history_timeout_seconds,
            image_export_configured=configured[args.image_export_configured],
            cache_export_configured=configured[args.cache_export_configured],
            cache_import_configured=configured[args.cache_import_configured],
        )
    result = {
        "schema_version": 1,
        "run_id": args.run_id,
        "run_attempt": args.run_attempt,
        "platform": args.platform,
        "runner": args.runner,
        "buildkit": buildkit,
    }
    args.history_output.parent.mkdir(parents=True, exist_ok=True)
    args.history_output.write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    if buildkit.get("available"):
        markdown = (
            "\n## BuildKit history details\n\n"
            "- BuildKit history: available\n"
            f"- Vertices: {buildkit.get('completed_vertex_count', 0)}/"
            f"{buildkit.get('vertex_count', 0)} completed\n"
            f"- Cache hits: {buildkit.get('cached_vertex_count', 0)}/"
            f"{buildkit.get('cache_eligible_vertex_count', 0)} completed eligible RUN/COPY/ADD vertices\n"
            f"- Cached RUN/COPY/ADD vertices with errors: "
            f"{buildkit.get('cached_with_error_vertex_count', 0)}\n"
        )
    else:
        markdown = (
            "\n## BuildKit history details\n\n"
            f"- BuildKit history: unavailable (`{buildkit.get('reason', 'history-unavailable')}`).\n"
        )
    for key, label in (
        ("image_export", "Image export"),
        ("cache_export", "GHA cache export"),
        ("cache_import", "GHA cache import"),
    ):
        operation = buildkit.get(key)
        if isinstance(operation, dict):
            duration_ns = operation.get("duration_sum_ns")
            duration = (
                f"{duration_ns / 1_000_000_000:.2f}s"
                if isinstance(duration_ns, (int, float))
                and not isinstance(duration_ns, bool)
                else "unavailable"
            )
            markdown += (
                f"- {label}: {operation.get('state', 'unavailable')} ({duration})\n"
            )
    _append_summary(args.summary, markdown, args.summary_output)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--output", type=Path, help="Write resource samples to a trace until signaled"
    )
    mode.add_argument(
        "--report", action="store_true", help="Write build JSON and job summary"
    )
    mode.add_argument(
        "--history-report",
        action="store_true",
        help="Write bounded BuildKit history detail",
    )
    parser.add_argument(
        "--checkpoint", action="store_true", help="Write a pre-build sample and summary"
    )
    parser.add_argument("--interval", type=float, default=10.0)
    parser.add_argument("--resource-trace", type=Path)
    parser.add_argument("--metadata-output", type=Path)
    parser.add_argument("--metadata", default="")
    parser.add_argument("--build-ref", default=os.environ.get("BUILD_REF", ""))
    parser.add_argument(
        "--history-status",
        choices=("history-not-collected", "history-skipped-deadline"),
        default="history-not-collected",
    )
    parser.add_argument("--image-digest", default=os.environ.get("IMAGE_DIGEST", ""))
    parser.add_argument(
        "--image-config-digest", default=os.environ.get("IMAGE_CONFIG_DIGEST", "")
    )
    parser.add_argument("--checkout-sha", default=os.environ.get("CHECKOUT_SHA", ""))
    parser.add_argument("--history-output", type=Path)
    parser.add_argument("--history-timeout-seconds", type=float, default=35)
    parser.add_argument(
        "--image-export-configured",
        choices=("true", "false", "unknown"),
        default="unknown",
    )
    parser.add_argument(
        "--cache-export-configured",
        choices=("true", "false", "unknown"),
        default="unknown",
    )
    parser.add_argument(
        "--cache-import-configured",
        choices=("true", "false", "unknown"),
        default="unknown",
    )
    parser.add_argument("--summary-output", type=Path)
    parser.add_argument("--sampler-status", type=Path)
    parser.add_argument("--console-interval", type=float, default=60)
    parser.add_argument("--max-console-frames", type=int, default=62)
    parser.add_argument("--outcome", default="unknown")
    parser.add_argument("--platform", default="unknown")
    parser.add_argument("--runner", default="unknown")
    parser.add_argument("--run-id", default="unknown")
    parser.add_argument("--run-attempt", default="unknown")
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args(argv)
    if args.checkpoint:
        if not args.output or not args.summary:
            parser.error("--checkpoint requires --output and --summary")
        checkpoint(args)
        return 0
    if args.output is not None:
        if not _is_positive_finite(args.interval):
            parser.error("--interval must be finite and positive")
        if not _is_positive_finite(args.console_interval):
            parser.error("--console-interval must be finite and positive")
        collect(
            args.output,
            args.interval,
            status_output=args.sampler_status,
            console_interval=args.console_interval,
            max_console_frames=args.max_console_frames,
        )
        return 0
    if args.history_report:
        if not args.history_output or not args.summary:
            parser.error("--history-report requires --history-output and --summary")
        history_report(args)
        return 0
    if not args.resource_trace or not args.metadata_output or not args.summary:
        parser.error(
            "--report requires --resource-trace, --metadata-output, and --summary"
        )
    report(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
