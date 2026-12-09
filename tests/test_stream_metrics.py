"""stream-metrics: event record, schema round-trip, land emission, and report math.

Hermetic: every test writes only under `tmp_path` event logs; no gh, no network.
"""

from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from tasks_py_loader import load_module

sr = load_module("stream_record")
ROOT = Path(__file__).resolve().parents[1]
BASE_NS = sr.parse_ns_timestamp("20260101T120000.000000000Z")
SHA = "a" * 40


def lines(path: Path) -> list[dict]:
    return [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]


def test_timestamp_round_trip_and_offsets():
    assert sr.parse_ns_timestamp("20260101T120000.123456789Z") == (
        sr.parse_ns_timestamp("20260101T120000.000000000Z") + 123_456_789
    )
    plus = sr.format_ns_timestamp(BASE_NS)
    assert sr.parse_ns_timestamp(plus) == BASE_NS
    assert sr.parse_ns_timestamp("20260101T173000.000000000+0530") == BASE_NS
    assert sr.parse_ns_timestamp("20260101T063000.000000000-0530") == BASE_NS
    with pytest.raises(sr.StreamRecordError):
        sr.parse_ns_timestamp("2026-01-01T12:00:00Z")
    with pytest.raises(sr.StreamRecordError):
        sr.format_ns_timestamp(-1)


def test_schema_file_matches_record_constants():
    schema = json.loads((ROOT / "schemas/stream_event.schema.json").read_text())
    defs = schema["$defs"]
    assert defs["StreamEventKind"]["enum"] == list(sr.EVENTS)
    assert defs["StreamStage"]["enum"] == list(sr.STAGES)
    assert defs["StreamEventSource"]["enum"] == list(sr.SOURCES)
    event = defs["StreamEvent"]
    assert event["additionalProperties"] is False
    assert set(event["required"]) == {
        "schema_version",
        "ts",
        "seq",
        "event",
        "stage",
        "subject",
        "source",
    }
    subject = defs["StreamEventSubject"]
    assert set(subject["properties"]) == set(sr.SUBJECT_KEYS)


def test_append_assigns_monotonic_seq_and_validates(tmp_path):
    state = tmp_path / "state"
    first = sr.append_event(
        "land.start", subject={"pr": 42, "sha": SHA}, state_dir=state, now_ns=BASE_NS
    )
    second = sr.append_event(
        "land.end",
        subject={"pr": 42, "sha": SHA},
        duration_s=12,
        state_dir=state,
        now_ns=BASE_NS + 12_000_000_000,
    )
    assert (first["seq"], second["seq"]) == (1, 2)
    assert second["duration_s"] == 12.0
    path = sr.event_log_path(BASE_NS, state)
    assert path.name == "stream-20260101.jsonl" or path.name == "stream-20251231.jsonl"
    rows = lines(path)
    assert rows == [first, second]
    # Schema round-trip through the generated model, straight off disk.
    from dotfiles_py.generated.stream_event_schema import StreamEvent

    for row in rows:
        assert (
            StreamEvent.model_validate(row).model_dump(mode="json", exclude_none=True)
            == row
        )
        assert sr.validate_event(row) == row
        assert sr.validate_event_manual(row) == row


def test_append_is_monotonic_under_concurrent_writers(tmp_path):
    state = tmp_path / "state"

    def write(i):
        return sr.append_event(
            "land.start",
            subject={"pr": i + 1},
            state_dir=state,
            now_ns=BASE_NS + i * 1_000_000_000,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        written = list(pool.map(write, range(8)))
    assert sorted(w["seq"] for w in written) == list(range(1, 9))


def test_stdlib_mirror_records_without_the_generated_model(tmp_path, monkeypatch):
    monkeypatch.setenv("DOTFILES_STREAM_NO_GENERATED", "1")
    state = tmp_path / "state"
    row = sr.append_event(
        "land.start", subject={"pr": 7}, state_dir=state, now_ns=BASE_NS
    )
    assert row["seq"] == 1
    from dotfiles_py.generated.stream_event_schema import StreamEvent

    assert StreamEvent.model_validate(row)


@pytest.mark.parametrize(
    "candidate",
    [
        {"event": "gate.start"},
        {"event": "land.start", "stage": "gate"},
        {"event": "land.start", "source": "cron"},
        {"event": "land.start", "subject": {"pr": 0}},
        {"event": "land.start", "subject": {"pr": True}},
        {"event": "land.start", "subject": {"sha": "abc123"}},
        {"event": "land.start", "subject": {"sha": "A" * 40}},
        {"event": "land.start", "subject": {"stream": ""}},
        {"event": "land.start", "subject": {"bogus": 1}},
        {"event": "land.start", "duration_s": -1},
        {"event": "land.start", "duration_s": float("inf")},
    ],
)
def test_validate_rejects_schema_violations(candidate, tmp_path):
    kwargs = {
        "stage": candidate.pop("stage", "land"),
        "subject": candidate.pop("subject", {"pr": 1}),
        "source": candidate.pop("source", "task"),
        "duration_s": candidate.pop("duration_s", None),
    }
    with pytest.raises(sr.StreamRecordError):
        sr.append_event(
            candidate["event"], **kwargs, state_dir=tmp_path / "s", now_ns=BASE_NS
        )
    assert not list((tmp_path / "s").rglob("stream-*.jsonl"))


def test_validate_rejects_unknown_and_missing_fields():
    good = sr.build_event("land.start", subject={"pr": 1}, seq=3, epoch_ns=BASE_NS)
    for mutated in (
        {**good, "extra": 1},
        {k: v for k, v in good.items() if k != "seq"},
        {**good, "seq": 0},
        {**good, "schema_version": 2},
        {**good, "ts": "20260101T120000.000000Z"},
        {**good, "subject": {"pr": 1, "runner": None, "lane": 5}},
    ):
        with pytest.raises(sr.StreamRecordError):
            sr.validate_event_manual(mutated)


def test_record_cli_json_and_usage_errors(tmp_path, capsys):
    state = str(tmp_path / "state")
    rc = sr.main(
        [
            "--event",
            "land.start",
            "--stage",
            "land",
            "--pr",
            "9",
            "--sha",
            SHA,
            "--state-dir",
            state,
            "--json",
        ]
    )
    assert rc == 0
    row = json.loads(capsys.readouterr().out)
    assert row["seq"] == 1 and row["subject"] == {"pr": 9, "sha": SHA}
    rc = sr.main(["--event", "land.end", "--state-dir", state])
    assert rc == 0
    assert "seq=2" in capsys.readouterr().out
    assert sr.main(["--event", "land.start", "--pr", "0", "--state-dir", state]) == 64
    assert (
        sr.main(["--event", "land.start", "--sha", "short", "--state-dir", state]) == 64
    )
    assert (
        sr.main(["--event", "land.end", "--duration-s=-2", "--state-dir", state]) == 64
    )
    assert "stream:record:" in capsys.readouterr().err


def test_record_task_wrapper(tmp_path):
    # Direct script invocation with usage_* vars is the house pattern (see
    # test_pr_finish.py's wrapper test); a bare `mise run` under a fake HOME
    # would try to reinstall the whole toolset.
    import os

    env = {
        **os.environ,
        "usage_event": "land.start",
        "usage_stage": "land",
        "usage_pr": "5",
        "usage_sha": SHA,
        "usage_duration_s": "",
        "usage_source": "",
        "usage_state_dir": str(tmp_path / "state"),
        "usage_json": "true",
    }
    proc = subprocess.run(
        ["bash", str(ROOT / "tasks/stream/record")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    row = json.loads(proc.stdout.strip().splitlines()[-1])
    assert row["subject"] == {"pr": 5, "sha": SHA}


# --------------------------------------------------------------- land emission


def test_pr_finish_emit_stream_event_records_pair(tmp_path, monkeypatch):
    pf = load_module("pr_finish")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert pf.emit_stream_event("land.start", 42, SHA) is True
    assert pf.emit_stream_event("land.end", 42, SHA, duration_s=2.5) is True
    logs = sorted((tmp_path / "state").rglob("stream-*.jsonl"))
    assert len(logs) == 1
    rows = lines(logs[0])
    assert [r["event"] for r in rows] == ["land.start", "land.end"]
    assert [r["seq"] for r in rows] == [1, 2]
    assert all(r["subject"] == {"pr": 42, "sha": SHA} for r in rows)
    assert rows[1]["duration_s"] == 2.5
    assert all(r["source"] == "task" and r["stage"] == "land" for r in rows)
    from dotfiles_py.generated.stream_event_schema import StreamEvent

    for row in rows:
        StreamEvent.model_validate(row)


def test_pr_finish_emit_stream_event_dry_run_writes_nothing(tmp_path, monkeypatch):
    pf = load_module("pr_finish")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert pf.emit_stream_event("land.start", 42, SHA, dry_run=True) is True
    assert (
        pf.emit_stream_event("land.end", 42, SHA, duration_s=1.0, dry_run=True) is True
    )
    assert not list((tmp_path / "state").rglob("stream-*.jsonl"))


def test_pr_finish_emit_stream_event_never_fails_the_land(
    tmp_path, monkeypatch, capsys
):
    pf = load_module("pr_finish")

    def boom():
        raise RuntimeError("recorder exploded")

    monkeypatch.setattr(pf, "_load_stream_record", boom)
    assert pf.emit_stream_event("land.start", 42, SHA) is False
    out = capsys.readouterr().out
    assert "WARNING: stream metrics emission failed" in out
    assert "recorder exploded" in out


def _event_rows(state: Path) -> list[dict]:
    logs = sorted((state / "dotfiles-v2" / "events").glob("stream-*.jsonl"))
    return [row for log in logs for row in lines(log)]


def test_pr_finish_real_run_emits_land_pair(tmp_path):
    from test_pr_finish import NO_NEW, finish, make_fx

    f = make_fx(tmp_path)
    result = finish(f, *NO_NEW)
    assert result.returncode == 0, result.stderr
    rows = _event_rows(f.state)
    assert [r["event"] for r in rows] == ["land.start", "land.end"]
    assert [r["seq"] for r in rows] == [1, 2]
    assert all(r["subject"] == {"pr": 9, "sha": f.sha} for r in rows)
    assert rows[1]["duration_s"] >= 0


def test_pr_finish_dry_run_emits_no_events(tmp_path):
    from test_pr_finish import NO_NEW, finish, make_fx

    f = make_fx(tmp_path)
    result = finish(f, *NO_NEW, "--dry-run")
    assert result.returncode == 0, result.stderr
    assert "would record stream event land.start" in result.stdout
    assert _event_rows(f.state) == []


# --------------------------------------------------------------------- report

srep = load_module("stream_report")
RBASE = sr.parse_ns_timestamp("20260101T000000.000000000Z")
RDAY_NS = 86_400 * 1_000_000_000


def write_log(state: Path, rows: list, raw_lines: list[str] | None = None) -> None:
    """Write fixture events grouped by day file; seq follows the given row order.

    Rows are (offset_seconds_from_RBASE, event, pr, duration_s_or_None).
    """
    by_path: dict[Path, list] = {}
    for row in rows:
        offset_s, _event, _pr, _duration = row
        epoch_ns = RBASE + int(offset_s * 1_000_000_000)
        by_path.setdefault(sr.event_log_path(epoch_ns, state), []).append(row)
    for path, path_rows in by_path.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        out = []
        for seq, (offset_s, event, pr, duration) in enumerate(path_rows, 1):
            built = sr.build_event(
                event,
                subject={"pr": pr} if pr else {},
                duration_s=duration,
                seq=seq,
                epoch_ns=RBASE + int(offset_s * 1_000_000_000),
            )
            out.append(json.dumps(built))
        path.write_text("\n".join(out) + "\n")
    if raw_lines:
        first = sorted(by_path)[0]
        with first.open("a") as handle:
            for raw in raw_lines:
                handle.write(raw + "\n")


def report_for(state: Path) -> dict:
    return srep.compute_report(days=1, state_dir=state, now_ns=RBASE + RDAY_NS)


def stage(report: dict) -> dict:
    assert len(report["stages"]) == 1
    return report["stages"][0]


def test_percentile_linear_interpolation():
    assert srep.percentile([], 50) is None
    assert srep.percentile([7.0], 95) == 7.0
    assert srep.percentile([30.0, 60.0, 60.0, 150.0], 50) == pytest.approx(60.0)
    assert srep.percentile([30.0, 60.0, 60.0, 150.0], 95) == pytest.approx(136.5)
    assert srep.percentile([30.0, 40.0, 50.0], 95) == pytest.approx(49.0)


def test_report_paired_math(tmp_path):
    state = tmp_path / "state"
    write_log(
        state,
        [
            (10, "land.start", 1, None),
            (70, "land.end", 1, None),
            (100, "land.start", 2, None),
            (160, "land.end", 2, None),
            (200, "land.start", 3, None),
            (350, "land.end", 3, None),
            (400, "land.start", 4, None),
            (430, "land.end", 4, None),
        ],
    )
    report = report_for(state)
    row = stage(report)
    assert (row["starts"], row["ends"], row["paired"]) == (4, 4, 4)
    assert row["open"] == row["orphan_ends"] == row["skewed"] == 0
    assert row["coverage"] == 1.0 and row["coverage_ok"] is True
    assert row["rho"] == pytest.approx(300 / 86400)
    assert row["service_p50_s"] == pytest.approx(60.0)
    assert row["service_p95_s"] == pytest.approx(136.5)
    assert row["wait_p50_s"] == pytest.approx(40.0)
    assert row["wait_p95_s"] == pytest.approx(49.0)
    assert row["wip_mean"] == pytest.approx(300 / 86400)
    assert row["aggregate_wait_s"] == pytest.approx(120.0)
    assert report["bottleneck"] == [{"stage": "land", "aggregate_wait_s": 120.0}]
    assert report["anomalies"]["invalid_lines"] == 0
    assert report["anomalies"]["out_of_order"] == 0
    from dotfiles_py.generated.stream_report_schema import StreamReport

    StreamReport.model_validate(json.loads(json.dumps(report)))
    tables = srep.render_tables(report)
    assert "bottleneck attribution: top-3 stages by aggregate wait" in tables
    assert "1. land aggregate_wait=120.0s" in tables


def test_report_open_start_wip_and_ninety_percent_boundary(tmp_path):
    state = tmp_path / "state"
    rows = []
    for i in range(9):
        rows.append((10 + i * 20, "land.start", i + 1, None))
        rows.append((20 + i * 20, "land.end", i + 1, None))
    rows.append((80_000, "land.start", 99, None))  # open: held to the window end
    write_log(state, rows)
    report = report_for(state)
    row = stage(report)
    assert (row["paired"], row["open"]) == (9, 1)
    assert row["coverage"] == pytest.approx(0.9)
    assert row["coverage_ok"] is True
    assert row["rho"] == pytest.approx(90 / 86400)
    # Little's-law integral: 90s of paired service + (86400-80000)s held open.
    assert row["wip_mean"] == pytest.approx((90 + 6400) / 86400)
    assert row["wait_p50_s"] == pytest.approx(10.0)
    assert any(n.startswith("open_starts_land") for n in report["notes"])


def test_report_unpaired_excluded_below_ninety_percent(tmp_path):
    state = tmp_path / "state"
    write_log(
        state,
        [
            (10, "land.start", 1, None),
            (70, "land.end", 1, None),
            (100, "land.start", 2, None),  # open
            (200, "land.end", 3, None),  # orphan end
        ],
    )
    report = report_for(state)
    row = stage(report)
    assert (row["paired"], row["open"], row["orphan_ends"]) == (1, 1, 1)
    assert row["coverage"] == pytest.approx(1 / 3)
    assert row["coverage_ok"] is False
    assert row["rho"] is None and row["wip_mean"] is None
    assert row["wait_p50_s"] is None and row["service_p50_s"] is None
    assert any(n.startswith("coverage_below_90pct_land") for n in report["notes"])


def test_report_out_of_order_events_pair_by_ts(tmp_path):
    state = tmp_path / "state"
    write_log(
        state,
        [
            (200, "land.end", 1, None),  # written first, timestamped second
            (100, "land.start", 1, None),
            (300, "land.start", 2, None),
            (360, "land.end", 2, None),
        ],
    )
    report = report_for(state)
    row = stage(report)
    assert row["paired"] == 2 and row["coverage_ok"] is True
    assert report["anomalies"]["out_of_order"] == 1
    assert row["service_p50_s"] == pytest.approx(80.0)  # services 100 and 60
    assert row["wait_p50_s"] == pytest.approx(100.0)  # 300 - 200


def test_report_skewed_future_and_negative_durations(tmp_path):
    state = tmp_path / "state"
    rows = [(100, "land.start", 1, None), (50, "land.end", 1, None)]  # negative
    for i in range(9):
        rows.append((1000 + i * 100, "land.start", 10 + i, None))
        rows.append((1030 + i * 100, "land.end", 10 + i, None))
    rows.append((90_000, "land.start", 77, None))  # after the window end: future
    write_log(state, rows)
    report = report_for(state)
    row = stage(report)
    anomalies = report["anomalies"]
    assert anomalies["future_events"] == 1
    assert anomalies["negative_durations"] == 1
    assert row["skewed"] == 2
    assert (row["paired"], row["open"], row["orphan_ends"]) == (9, 0, 0)
    assert row["coverage"] == pytest.approx(9 / 11)
    assert row["coverage_ok"] is False and row["rho"] is None
    assert any(n.startswith("clock_skew_") for n in report["notes"])


def test_report_invalid_lines_and_duration_mismatch(tmp_path):
    state = tmp_path / "state"
    bogus = {
        "schema_version": 2,
        "ts": "20260101T000010.000000000Z",
        "seq": 9,
        "event": "gate.start",
        "stage": "gate",
        "subject": {},
        "source": "task",
    }
    write_log(
        state,
        [(10, "land.start", 1, None), (70, "land.end", 1, 999.0)],
        raw_lines=["not json", "[1, 2]", json.dumps(bogus)],
    )
    report = report_for(state)
    row = stage(report)
    anomalies = report["anomalies"]
    assert anomalies["invalid_lines"] == 2
    assert anomalies["invalid_events"] == 1
    assert anomalies["duration_mismatches"] == 1
    assert row["paired"] == 1
    assert any(n.startswith("invalid_log_lines") for n in report["notes"])


def test_report_empty_window(tmp_path):
    report = report_for(tmp_path / "missing")
    assert report["stages"] == [] and report["bottleneck"] == []
    assert any(n.startswith("no_events_in_window") for n in report["notes"])
    from dotfiles_py.generated.stream_report_schema import StreamReport

    StreamReport.model_validate(json.loads(json.dumps(report)))
    tables = srep.render_tables(report)
    assert "(no stage events in window)" in tables
    assert "bottleneck attribution: top-3 stages by aggregate wait" in tables


def _live_state(tmp_path: Path) -> Path:
    import time as _time

    state = tmp_path / "state"
    base = _time.time_ns() - 60_000_000_000  # both events safely inside --days 1
    sr.append_event("land.start", subject={"pr": 3}, state_dir=state, now_ns=base)
    sr.append_event(
        "land.end",
        subject={"pr": 3},
        duration_s=5.0,
        state_dir=state,
        now_ns=base + 5_000_000_000,
    )
    return state


def test_report_cli_tables_and_json(tmp_path, capsys):
    state = _live_state(tmp_path)
    assert srep.main(["--days", "1", "--state-dir", str(state)]) == 0
    tables = capsys.readouterr().out
    assert "land" in tables and "paired" in tables
    assert srep.main(["--days", "0", "--state-dir", str(state)]) == 64
    capsys.readouterr()
    assert srep.main(["--days", "1", "--state-dir", str(state), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["stages"][0]["paired"] == 1
    from dotfiles_py.generated.stream_report_schema import StreamReport

    StreamReport.model_validate(report)


def test_report_task_wrapper(tmp_path):
    import os

    state = _live_state(tmp_path)
    env = {
        **os.environ,
        "usage_days": "1",
        "usage_state_dir": str(state),
        "usage_json": "true",
    }
    proc = subprocess.run(
        ["bash", str(ROOT / "tasks/stream/report")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["stages"][0]["stage"] == "land"
    assert report["stages"][0]["paired"] == 1
