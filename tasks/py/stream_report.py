"""Report land-stage queueing metrics from the stream event logs.

Reads `${XDG_STATE_HOME:-~/.local/state}/dotfiles-v2/events/stream-*.jsonl`, pairs
each `land.start` with the next `land.end` for the same subject, and computes (see
docs/stream-metrics.md for the full definitions): rho = service/window for the land
stage, p50/p95 wait and service, time-weighted mean WIP (Little's law), and pair
coverage. Stages below 90% coverage are excluded with a named note instead of
reporting numbers the sample cannot support.

Anomalies are counted, never silently dropped: unpaired starts are `open`, ends
with no start are `orphan_ends`, out-of-order (ts vs seq) events are re-sorted by ts
for pairing and counted, and clock-skewed events (future timestamps, negative
durations) are excluded from pairing and counted. Event timestamps are the
recorder's local clock; GitHub's timestamps are authoritative for land operations.

Usage: stream_report.py [--days N] [--state-dir DIR] [--json]
Runs under the mise-managed python3: stdlib only (generated model optional).
`--json` output validates against `schemas/stream_report.schema.json` when the
generated model is importable.
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import os
import re
import sys
import time
from collections import deque
from pathlib import Path

_TASKS_PY = Path(__file__).resolve().parent
if str(_TASKS_PY) not in sys.path:
    sys.path.insert(0, str(_TASKS_PY))
import stream_record as sr  # noqa: E402

DAY_FILE_RE = re.compile(r"^stream-([0-9]{8})\.jsonl$")
COVERAGE_MIN = 0.90
_NS_PER_S = 1_000_000_000
_GENERATED_LIB = Path(__file__).resolve().parents[2] / "unix/home/.config/mise/lib"


def percentile(values: list[float], pct: float) -> float | None:
    """Linear-interpolation percentile (numpy's default method); None when empty."""
    if not values:
        return None
    ordered = sorted(values)
    rank = (pct / 100) * (len(ordered) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return float(ordered[int(rank)])
    return float(ordered[low] + (ordered[high] - ordered[low]) * (rank - low))


def _subject_key(stage: str, subject: dict) -> tuple:
    return (stage, *(subject.get(k) for k in sr.SUBJECT_KEYS))


def read_events(
    state_dir: str | Path | None, window_start_ns: int, window_end_ns: int
) -> tuple[list[tuple[dict, int]], dict, dict]:
    """Read valid in-window events plus the anomaly counters and per-stage future counts.

    Returns (events, anomalies, future_by_stage) where events are `(event, ts_ns)`
    sorted by (ts_ns, seq). Files are selected by filename date within one day of
    the window; the ts filter is authoritative.
    """
    anomalies = {
        "files_read": 0,
        "events_read": 0,
        "invalid_lines": 0,
        "invalid_events": 0,
        "out_of_order": 0,
        "seq_gaps": 0,
        "future_events": 0,
        "negative_durations": 0,
        "duration_mismatches": 0,
    }
    future_by_stage: dict[str, int] = {}
    events: list[tuple[dict, int]] = []
    directory = sr.events_dir(state_dir)
    if not directory.is_dir():
        return events, anomalies, future_by_stage
    start_day = sr.format_ns_timestamp(window_start_ns)[:8]
    end_day = sr.format_ns_timestamp(window_end_ns)[:8]
    span_start = _shift_day(start_day, -1)
    span_end = _shift_day(end_day, 1)
    for path in sorted(directory.glob("stream-*.jsonl")):
        match = DAY_FILE_RE.match(path.name)
        if not match or not span_start <= match.group(1) <= span_end:
            continue
        anomalies["files_read"] += 1
        valid: list[tuple[dict, int]] = []
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            anomalies["invalid_lines"] += 1
            continue
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                anomalies["invalid_lines"] += 1
                continue
            if not isinstance(row, dict):
                anomalies["invalid_lines"] += 1
                continue
            anomalies["events_read"] += 1
            try:
                ts_ns_ok = sr.validate_event_manual(row)
            except sr.StreamRecordError:
                anomalies["invalid_events"] += 1
                continue
            valid.append((ts_ns_ok, sr.parse_ns_timestamp(ts_ns_ok["ts"])))
        anomalies["out_of_order"] += _out_of_order_count(valid)
        anomalies["seq_gaps"] += _seq_gap_count(valid)
        for event, ts_ns in valid:
            if ts_ns > window_end_ns:
                anomalies["future_events"] += 1
                future_by_stage[event["stage"]] = (
                    future_by_stage.get(event["stage"], 0) + 1
                )
            elif ts_ns >= window_start_ns:
                events.append((event, ts_ns))
    events.sort(key=lambda item: (item[1], item[0]["seq"]))
    return events, anomalies, future_by_stage


def _shift_day(day: str, delta_days: int) -> str:
    ns = sr.parse_ns_timestamp(f"{day}T000000.000000000Z")
    return sr.format_ns_timestamp(ns + delta_days * 86_400 * _NS_PER_S)[:8]


def _out_of_order_count(valid: list[tuple[dict, int]]) -> int:
    by_seq = sorted(valid, key=lambda item: item[0]["seq"])
    return sum(
        1
        for (_, prev_ts), (_, next_ts) in itertools.pairwise(by_seq)
        if next_ts < prev_ts
    )


def _seq_gap_count(valid: list[tuple[dict, int]]) -> int:
    if not valid:
        return 0
    seqs = {event["seq"] for event, _ in valid}
    return (max(seqs) - min(seqs) + 1) - len(seqs)


def summarize_stage(
    stage: str,
    events: list[tuple[dict, int]],
    anomalies: dict,
    *,
    window_start_ns: int,
    window_end_ns: int,
    future_count: int = 0,
) -> dict:
    """Pair one stage's events and compute its metrics (mutates `anomalies`)."""
    starts_count = sum(1 for e, _ in events if e["event"].endswith(".start"))
    ends_count = sum(1 for e, _ in events if e["event"].endswith(".end"))
    queues: dict[tuple, deque] = {}
    pairs: list[dict] = []
    orphans: list[tuple] = []
    negative = 0
    mismatches = 0
    for event, ts_ns in events:  # already in (ts, seq) order
        key = _subject_key(stage, event["subject"])
        queue = queues.setdefault(key, deque())
        if event["event"].endswith(".start"):
            queue.append((event, ts_ns))
        elif queue:
            _start_event, start_ns = queue.popleft()
            service_s = (ts_ns - start_ns) / _NS_PER_S
            declared = event.get("duration_s")
            if declared is not None and abs(float(declared) - service_s) > 1.0:
                mismatches += 1
            pairs.append(
                {"start_ns": start_ns, "end_ns": ts_ns, "service_s": service_s}
            )
        else:
            orphans.append((key, event, ts_ns))
    # Repair pass: an orphan end followed (in ts) by an open start for the same
    # subject is a skewed pair (the end precedes its start), not an orphan + open.
    for key, _event, end_ns in list(orphans):
        candidates = [
            (start_ns, item)
            for item in queues.get(key, ())
            if (start_ns := item[1]) > end_ns
        ]
        if not candidates:
            continue
        _start_ns, chosen = min(candidates)
        queues[key].remove(chosen)
        orphans.remove((key, _event, end_ns))
        negative += 1
    orphan_ends = len(orphans)
    open_count = sum(len(q) for q in queues.values())
    anomalies["negative_durations"] += negative
    anomalies["duration_mismatches"] += mismatches

    pairs.sort(key=lambda p: (p["start_ns"], p["end_ns"]))
    services = [p["service_s"] for p in pairs]
    waits: list[float] = []
    overlaps = 0
    for previous, current in itertools.pairwise(pairs):
        gap_s = (current["start_ns"] - previous["end_ns"]) / _NS_PER_S
        if gap_s < 0:
            overlaps += 1
            waits.append(0.0)
        else:
            waits.append(gap_s)
    window_ns = window_end_ns - window_start_ns
    wip_mean = _wip_mean(pairs, queues, window_start_ns, window_end_ns)

    expected = len(pairs) + open_count + orphan_ends + negative + future_count
    coverage = (len(pairs) / expected) if expected else 0.0
    coverage_ok = bool(expected) and coverage >= COVERAGE_MIN
    null = None
    return {
        "stage": stage,
        "starts": starts_count,
        "ends": ends_count,
        "paired": len(pairs),
        "open": open_count,
        "orphan_ends": orphan_ends,
        "skewed": negative + future_count,
        "overlaps": overlaps,
        "rho": (
            float(sum(services) * _NS_PER_S / window_ns)
            if coverage_ok and window_ns > 0
            else null
        ),
        "wait_p50_s": percentile(waits, 50) if coverage_ok else null,
        "wait_p95_s": percentile(waits, 95) if coverage_ok else null,
        "service_p50_s": percentile(services, 50) if coverage_ok else null,
        "service_p95_s": percentile(services, 95) if coverage_ok else null,
        "wip_mean": float(wip_mean) if coverage_ok else null,
        "coverage": float(coverage),
        "coverage_ok": coverage_ok,
        "aggregate_wait_s": float(sum(waits)),
    }


def _wip_mean(pairs: list[dict], queues: dict, start_ns: int, end_ns: int) -> float:
    """Time-weighted mean in-flight count: integral of open items / window (Little)."""
    changes: list[tuple[int, int]] = []
    for pair in pairs:
        changes.append((pair["start_ns"], 1))
        changes.append((pair["end_ns"], -1))
    for queue in queues.values():
        for _, open_start_ns in queue:
            changes.append((open_start_ns, 1))  # held open to the window end
    changes.sort()
    count = 0
    previous = start_ns
    area_ns = 0
    index = 0
    while index < len(changes):
        moment = changes[index][0]
        area_ns += count * (moment - previous)
        previous = moment
        while index < len(changes) and changes[index][0] == moment:
            count += changes[index][1]
            index += 1
    area_ns += count * (end_ns - previous)
    window_ns = end_ns - start_ns
    return area_ns / window_ns if window_ns > 0 else 0.0


def _generated_report_model():
    if os.environ.get("DOTFILES_STREAM_NO_GENERATED") == "1":
        return None
    if str(_GENERATED_LIB) not in sys.path:
        sys.path.insert(0, str(_GENERATED_LIB))
    try:
        from dotfiles_py.generated.stream_report_schema import StreamReport
    except Exception:  # stdlib mirror of the shape stands in
        return None
    return StreamReport


def validate_report(report: dict) -> dict:
    """Validate against the generated `StreamReport` when importable."""
    model = _generated_report_model()
    if model is None:
        return report
    return model.model_validate(report).model_dump(mode="json")


def compute_report(
    *,
    days: int = 14,
    state_dir: str | Path | None = None,
    now_ns: int | None = None,
) -> dict:
    """Build the full report dict for the trailing `days`-day window."""
    end_ns = time.time_ns() if now_ns is None else int(now_ns)
    start_ns = end_ns - days * 86_400 * _NS_PER_S
    events, anomalies, future_by_stage = read_events(state_dir, start_ns, end_ns)
    by_stage: dict[str, list[tuple[dict, int]]] = {}
    for event, ts_ns in events:
        by_stage.setdefault(event["stage"], []).append((event, ts_ns))
    stages = [
        summarize_stage(
            stage,
            by_stage[stage],
            anomalies,
            window_start_ns=start_ns,
            window_end_ns=end_ns,
            future_count=future_by_stage.get(stage, 0),
        )
        for stage in sorted(by_stage)
    ]
    bottleneck = [
        {"stage": s["stage"], "aggregate_wait_s": s["aggregate_wait_s"]}
        for s in sorted(stages, key=lambda s: (-s["aggregate_wait_s"], s["stage"]))[:3]
    ]
    notes = [
        "ts_note: event timestamps are recorder-local; GitHub timestamps are "
        "authoritative for land operations (join on subject pr/sha to validate)",
        "wait_note: wait is the inter-service gap since the previous stage end; "
        "true queue wait (READY to land.start) needs the gh join (roadmap)",
    ]
    for stage_row in stages:
        if not stage_row["coverage_ok"] and (
            stage_row["starts"] or stage_row["ends"] or stage_row["skewed"]
        ):
            notes.append(
                f"coverage_below_90pct_{stage_row['stage']}: coverage "
                f"{stage_row['coverage']:.1%} < 90%; rho/wait/service/WIP excluded "
                f"for stage {stage_row['stage']}"
            )
        if stage_row["open"]:
            notes.append(
                f"open_starts_{stage_row['stage']}: {stage_row['open']} start(s) "
                "with no end in the window (in flight or interrupted)"
            )
    if anomalies["future_events"]:
        notes.append(
            f"clock_skew_future_events: {anomalies['future_events']} event(s) "
            "timestamped after the window end were excluded from pairing"
        )
    if anomalies["negative_durations"]:
        notes.append(
            f"clock_skew_negative_durations: {anomalies['negative_durations']} "
            "pair(s) ended before they started and were excluded"
        )
    if anomalies["out_of_order"]:
        notes.append(
            f"out_of_order_events: {anomalies['out_of_order']} adjacent event(s) "
            "decrease in ts by seq; pairing used ts order"
        )
    if anomalies["invalid_lines"] or anomalies["invalid_events"]:
        notes.append(
            f"invalid_log_lines: {anomalies['invalid_lines']} non-JSON line(s) and "
            f"{anomalies['invalid_events']} schema-invalid event(s) were skipped"
        )
    if not stages:
        notes.append("no_events_in_window: no valid stage events in the window")
    report = {
        "schema_version": 1,
        "generated_at": sr.format_ns_timestamp(end_ns),
        "window": {
            "days": days,
            "start_ts": sr.format_ns_timestamp(start_ns),
            "end_ts": sr.format_ns_timestamp(end_ns),
            "start_unix_ns": start_ns,
            "end_unix_ns": end_ns,
        },
        "stages": stages,
        "bottleneck": bottleneck,
        "anomalies": anomalies,
        "notes": notes,
    }
    return validate_report(report)


def _fmt(value: float | None, spec: str) -> str:
    return "excluded" if value is None else format(value, spec)


def render_tables(report: dict) -> str:
    """Human tables for the terminal (the `--json` form is the schema contract)."""
    window = report["window"]
    lines = [
        f"stream:report window last {window['days']}d "
        f"({window['start_ts']} .. {window['end_ts']})",
        "stage starts ends paired open orphan skewed overlaps rho "
        "wait_p50_s wait_p95_s service_p50_s service_p95_s wip_mean coverage",
    ]
    for row in report["stages"]:
        lines.append(
            " ".join(
                [
                    row["stage"],
                    str(row["starts"]),
                    str(row["ends"]),
                    str(row["paired"]),
                    str(row["open"]),
                    str(row["orphan_ends"]),
                    str(row["skewed"]),
                    str(row["overlaps"]),
                    _fmt(row["rho"], ".3f"),
                    _fmt(row["wait_p50_s"], ".1f"),
                    _fmt(row["wait_p95_s"], ".1f"),
                    _fmt(row["service_p50_s"], ".1f"),
                    _fmt(row["service_p95_s"], ".1f"),
                    _fmt(row["wip_mean"], ".3f"),
                    f"{row['coverage']:.1%}",
                ]
            )
        )
    if not report["stages"]:
        lines.append("(no stage events in window)")
    lines.append("bottleneck attribution: top-3 stages by aggregate wait")
    if report["bottleneck"]:
        for rank, entry in enumerate(report["bottleneck"], 1):
            lines.append(
                f"{rank}. {entry['stage']} aggregate_wait={entry['aggregate_wait_s']:.1f}s"
            )
    else:
        lines.append("(none)")
    anomalies = report["anomalies"]
    lines.append(
        "anomalies: " + " ".join(f"{key}={value}" for key, value in anomalies.items())
    )
    lines.extend(f"note: {note}" for note in report["notes"])
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="stream:report")
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--json", action="store_true", dest="json_out")
    args = parser.parse_args(argv)
    if args.days < 1:
        sys.stderr.write("stream:report: --days must be >= 1\n")
        return 64
    report = compute_report(days=args.days, state_dir=args.state_dir)
    if args.json_out:
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
    else:
        sys.stdout.write(render_tables(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
