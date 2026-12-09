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
