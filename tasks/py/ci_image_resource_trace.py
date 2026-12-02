"""Capture a small runner resource trace and summarize an image build."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import signal
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _cpu_counters() -> tuple[int, int]:
    with Path("/proc/stat").open(encoding="ascii") as stream:
        fields = stream.readline().split()[1:]
    values = [int(value) for value in fields]
    return sum(values[:8]), values[3] + values[4]


def _memory() -> tuple[int, int]:
    values: dict[str, int] = {}
    with Path("/proc/meminfo").open(encoding="ascii") as stream:
        for line in stream:
            key, value = line.split(":", 1)
            if key in {"MemTotal", "MemAvailable"}:
                values[key] = int(value.split()[0]) * 1024
    return values["MemTotal"], values["MemAvailable"]


def _disk_counters() -> tuple[int, int]:
    read_bytes = 0
    written_bytes = 0
    for device in Path("/sys/block").glob("*/stat"):
        counters = [int(value) for value in device.read_text(encoding="ascii").split()]
        if len(counters) >= 7:
            read_bytes += counters[2] * 512
            written_bytes += counters[6] * 512
    return read_bytes, written_bytes


def sample(
    previous: tuple[int, int, int, int] | None,
) -> tuple[dict[str, Any], tuple[int, int, int, int]]:
    cpu_total, cpu_idle = _cpu_counters()
    memory_total, memory_available = _memory()
    disk_read, disk_written = _disk_counters()
    current = (cpu_total, cpu_idle, disk_read, disk_written)
    cpu_busy_pct = None
    if previous is not None:
        total_delta = cpu_total - previous[0]
        idle_delta = cpu_idle - previous[1]
        if total_delta > 0:
            cpu_busy_pct = round(100 * (total_delta - idle_delta) / total_delta, 2)
    load_1m = os.getloadavg()[0]
    return (
        {
            "sampled_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "cpu_busy_pct": cpu_busy_pct,
            "memory_total_bytes": memory_total,
            "memory_used_bytes": memory_total - memory_available,
            "disk_read_bytes": disk_read,
            "disk_written_bytes": disk_written,
            "load_1m": round(load_1m, 2),
        },
        current,
    )


def collect(output: Path, interval: float) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    stopping = False

    def stop(_signum: int, _frame: Any) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    previous = None
    with output.open("a", encoding="utf-8") as stream:
        while not stopping:
            record, previous = sample(previous)
            stream.write(json.dumps(record, separators=(",", ":")) + "\n")
            stream.flush()
            deadline = time.monotonic() + interval
            while not stopping and time.monotonic() < deadline:
                time.sleep(min(0.25, deadline - time.monotonic()))


def _read_trace(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            parsed = json.loads(line)
            if isinstance(parsed, dict):
                records.append(parsed)
    return records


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


_STEP_LABEL = re.compile(
    r"^\[(?P<stage>[A-Za-z0-9_.-]{1,64})\s+(?P<step>\d+)/\d+\]\s+"
    r"(?P<instruction>RUN|COPY|ADD|FROM|LABEL|WORKDIR|USER|ENV|ARG|SHELL|"
    r"EXPOSE|VOLUME|ENTRYPOINT|CMD|HEALTHCHECK|STOPSIGNAL|ONBUILD)(?:\s|$)",
    re.IGNORECASE,
)
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


def _timestamp_ns(value: Any) -> int | None:
    if not isinstance(value, str) or not value or value.startswith("0001-"):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return int(parsed.timestamp() * 1_000_000_000)


def parse_buildkit_progress(lines: Any) -> dict[str, Any]:
    """Reduce BuildKit SolveStatus JSONL to safe vertex timings and cache counts."""
    vertices: dict[str, dict[str, Any]] = {}
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        records = event.get("vertices")
        if not isinstance(records, list):
            continue
        for record in records:
            if not isinstance(record, dict):
                continue
            digest = record.get("digest")
            if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
                continue
            name = record.get("name")
            if not isinstance(name, str):
                name = ""
            match = _STEP_LABEL.match(name)
            if match:
                stage = match.group("stage")
                instruction = match.group("instruction").upper()
                step_index = int(match.group("step"))
            elif "exporting to github actions cache" in name.lower():
                stage, instruction, step_index = "cache-export", "CACHE_EXPORT", None
            elif "exporting to image" in name.lower():
                stage, instruction, step_index = "image-export", "IMAGE_EXPORT", None
            elif name.lower().startswith("[internal]"):
                stage, instruction, step_index = "internal", "INTERNAL", None
            else:
                stage, instruction, step_index = "other", "OTHER", None
            started_ns = _timestamp_ns(record.get("started"))
            completed_ns = _timestamp_ns(record.get("completed"))
            duration_ns = (
                max(0, completed_ns - started_ns)
                if started_ns is not None and completed_ns is not None
                else None
            )
            vertices[digest] = {
                "vertex_id": digest,
                "stage": stage,
                "instruction": instruction,
                "step_index": step_index,
                "started_at": record.get("started") if started_ns is not None else None,
                "completed_at": record.get("completed")
                if completed_ns is not None
                else None,
                "duration_ns": duration_ns,
                "cached": record.get("cached") is True,
            }

    ordered = sorted(vertices.values(), key=lambda item: item["vertex_id"])
    stages: dict[str, Any] = {}
    for vertex in ordered:
        totals = stages.setdefault(
            vertex["stage"],
            {
                "vertex_count": 0,
                "completed_vertex_count": 0,
                "cached_vertex_count": 0,
                "duration_ns": 0,
                "steps": {},
            },
        )
        totals["vertex_count"] += 1
        if vertex["duration_ns"] is not None:
            totals["completed_vertex_count"] += 1
            totals["duration_ns"] += vertex["duration_ns"]
        if vertex["cached"]:
            totals["cached_vertex_count"] += 1
        if vertex["step_index"] is not None:
            step_key = str(vertex["step_index"])
            step = totals["steps"].setdefault(
                step_key,
                {
                    "instruction": vertex["instruction"],
                    "vertex_count": 0,
                    "completed_vertex_count": 0,
                    "cached_vertex_count": 0,
                    "duration_ns": 0,
                },
            )
            step["vertex_count"] += 1
            if vertex["duration_ns"] is not None:
                step["completed_vertex_count"] += 1
                step["duration_ns"] += vertex["duration_ns"]
            if vertex["cached"]:
                step["cached_vertex_count"] += 1
    completed = [vertex for vertex in ordered if vertex["duration_ns"] is not None]
    eligible = [
        vertex
        for vertex in ordered
        if vertex["instruction"] in {"RUN", "COPY", "ADD"}
        and vertex["completed_at"] is not None
    ]
    cached_count = sum(vertex["cached"] for vertex in eligible)
    return {
        "vertex_count": len(ordered),
        "completed_vertex_count": len(completed),
        "cache_eligible_vertex_count": len(eligible),
        "cached_vertex_count": cached_count,
        "cache_hit_pct": round(100 * cached_count / len(eligible), 2)
        if eligible
        else None,
        "export_duration_ns": sum(
            vertex["duration_ns"] or 0
            for vertex in completed
            if vertex["stage"] == "image-export"
        ),
        "cache_export_duration_ns": sum(
            vertex["duration_ns"] or 0
            for vertex in completed
            if vertex["stage"] == "cache-export"
        ),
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


def _buildkit_history(build_ref: str | None) -> dict[str, Any]:
    """Read only the current local build's BuildKit vertex status stream."""
    command = _history_logs_command(build_ref)
    if command is None:
        return {"available": False, "reason": "build-ref-unavailable"}
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        assert process.stderr is not None
        timed_out = threading.Event()

        def terminate_process_group() -> None:
            timed_out.set()
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)

        watchdog = threading.Timer(45, terminate_process_group)
        watchdog.daemon = True
        watchdog.start()
        try:
            parsed = parse_buildkit_progress(process.stderr)
        finally:
            watchdog.cancel()
            process.stderr.close()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            terminate_process_group()
            process.wait()
        if timed_out.is_set():
            return {"available": False, "reason": "history-logs-timeout"}
        if process.returncode != 0:
            return {"available": False, "reason": "history-logs-failed"}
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
    args.summary.open("a", encoding="utf-8").write(
        "\n## Image build pre-build checkpoint\n\n"
        f"- Platform: `{args.platform}` on `{args.runner}`\n"
        f"- Run attempt: `{args.run_attempt}`\n"
        "- One resource sample was saved before the image build started. It contains no build timing or cache measurements.\n"
    )
    return result


def report(args: argparse.Namespace) -> dict[str, Any]:
    trace = _read_trace(args.resource_trace)
    if args.outcome == "success" and not trace:
        raise RuntimeError("successful image build has no runner resource samples")
    build_metadata = _parse_metadata(args.metadata)
    buildkit = _buildkit_history(build_metadata.get("buildx.build.ref"))
    result = {
        "schema_version": 1,
        "run_id": args.run_id,
        "run_attempt": args.run_attempt,
        "platform": args.platform,
        "runner": args.runner,
        "outcome": args.outcome,
        "resource_samples": trace,
        "build_metadata": build_metadata,
        "buildkit": buildkit,
    }
    args.metadata_output.parent.mkdir(parents=True, exist_ok=True)
    args.metadata_output.write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    busy = [row["cpu_busy_pct"] for row in trace if row.get("cpu_busy_pct") is not None]
    used = [row["memory_used_bytes"] for row in trace if "memory_used_bytes" in row]
    lines = [
        "## Image build telemetry",
        "",
        f"- Platform: `{args.platform}` on `{args.runner}`",
        f"- Build outcome: `{args.outcome}`",
        f"- Resource samples: {len(trace)} at approximately 10-second intervals",
    ]
    if trace:
        lines.append(
            f"- Trace window: `{trace[0]['sampled_at']}` to `{trace[-1]['sampled_at']}`"
        )
    if busy:
        lines.append(f"- Average sampled CPU busy: {sum(busy) / len(busy):.1f}%")
    if used:
        lines.append(f"- Peak sampled memory used: {max(used) / (1024**3):.2f} GiB")
    if buildkit.get("available"):
        lines.extend(
            [
                f"- BuildKit vertices: {buildkit['completed_vertex_count']}/{buildkit['vertex_count']} completed",
                f"- Cached RUN/COPY/ADD vertices: {buildkit['cached_vertex_count']}/{buildkit['cache_eligible_vertex_count']} ({buildkit['cache_hit_pct']:.1f}%)"
                if buildkit["cache_hit_pct"] is not None
                else f"- Cached RUN/COPY/ADD vertices: 0/{buildkit['cache_eligible_vertex_count']} (no eligible completed steps)",
                f"- BuildKit image export: {buildkit['export_duration_ns'] / 1_000_000_000:.2f}s",
                f"- BuildKit GHA cache export: {buildkit['cache_export_duration_ns'] / 1_000_000_000:.2f}s",
            ]
        )
    else:
        lines.append(
            f"- BuildKit vertex detail: unavailable (`{buildkit.get('reason', 'unknown')}`)"
        )
    lines.extend(
        [
            "- Docker build record and its build summary are attached by `docker/build-push-action`.",
            "- BuildKit plain progress logs show stage labels and live cache status while the build runs.",
            "",
        ]
    )
    args.summary.open("a", encoding="utf-8").write("\n".join(lines))
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--output", type=Path, help="Append resource samples until signaled"
    )
    mode.add_argument(
        "--report", action="store_true", help="Write build JSON and job summary"
    )
    parser.add_argument(
        "--checkpoint", action="store_true", help="Write a pre-build sample and summary"
    )
    parser.add_argument("--interval", type=float, default=10.0)
    parser.add_argument("--resource-trace", type=Path)
    parser.add_argument("--metadata-output", type=Path)
    parser.add_argument("--metadata", default=os.environ.get("BUILD_METADATA", ""))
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
        if args.interval <= 0:
            parser.error("--interval must be positive")
        collect(args.output, args.interval)
        return 0
    if not args.resource_trace or not args.metadata_output or not args.summary:
        parser.error(
            "--report requires --resource-trace, --metadata-output, and --summary"
        )
    report(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
