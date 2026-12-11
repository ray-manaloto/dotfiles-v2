"""Append one stream-metrics event to the per-day JSONL log (single flock writer).

The log lives at `${XDG_STATE_HOME:-~/.local/state}/dotfiles-v2/events/stream-YYYYmmdd.jsonl`.
Every line validates against `schemas/stream_event.schema.json`: when pydantic and the
generated model are importable (the project venv) they are the authority; the stdlib
mirror below enforces the same closed field/enum/pattern contract so `pr:finish`
(stdlib-only under `python3 -I -B`) can record through this module without a venv.
`DOTFILES_STREAM_NO_GENERATED=1` forces the stdlib mirror (test hook).

`seq` is monotonic per day file: the writer flocks the file, scans its valid lines for
the maximum `seq`, and appends `max + 1`. Corrupt lines never block an append; the
report counts them as anomalies.

Usage: stream_record.py --event land.start --stage land [--pr N --sha SHA]
       [--duration-s SECONDS] [--source gh|hook|task] [--state-dir DIR] [--json]
Runs under the mise-managed python3: stdlib only (generated model optional).
"""

from __future__ import annotations

import argparse
import calendar
import fcntl
import json
import math
import os
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

SCHEMA_VERSION = 1
EVENTS = ("land.start", "land.end")
STAGES = ("land",)
SOURCES = ("gh", "hook", "task")
SUBJECT_KEYS = ("pr", "sha", "stream", "lane", "gate", "runner")
_TEXT_SUBJECT_KEYS = ("stream", "lane", "gate", "runner")
TS_RE = re.compile(r"^([0-9]{8})T([0-9]{6})\.([0-9]{9})(Z|[+-][0-9]{4})$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_FIELDS = frozenset(
    {"schema_version", "ts", "seq", "event", "stage", "subject", "source", "duration_s"}
)
_REQUIRED = ("schema_version", "ts", "seq", "event", "stage", "subject", "source")
EX_USAGE = 64
_GENERATED_LIB = Path(__file__).resolve().parents[2] / "unix/home/.config/mise/lib"


class StreamRecordError(Exception):
    """An event that the schema rejects, or a log that cannot be written."""


def format_ns_timestamp(epoch_ns: int) -> str:
    """Format epoch nanoseconds as `YYYYmmddTHHMMSS.NNNNNNNNN±HHMM` in local time."""
    if epoch_ns < 0:
        raise StreamRecordError(
            f"epoch nanoseconds must be non-negative, got {epoch_ns}"
        )
    sec, rem_ns = divmod(int(epoch_ns), 1_000_000_000)
    moment = datetime.fromtimestamp(sec, tz=UTC).astimezone()
    return f"{moment:%Y%m%dT%H%M%S}.{rem_ns:09d}{moment:%z}"


def parse_ns_timestamp(ts: str) -> int:
    """Parse a 9-digit nanosecond timestamp back to epoch nanoseconds (exact)."""
    match = TS_RE.match(ts) if isinstance(ts, str) else None
    if not match:
        raise StreamRecordError(f"bad nanosecond timestamp: {ts!r}")
    date_part, time_part, frac, offset = match.groups()
    try:
        naive = datetime.strptime(f"{date_part}T{time_part}", "%Y%m%dT%H%M%S")
    except ValueError as exc:
        raise StreamRecordError(f"bad nanosecond timestamp: {ts!r}") from exc
    epoch_s = calendar.timegm(naive.timetuple())
    if offset != "Z":
        sign = 1 if offset[0] == "+" else -1
        epoch_s -= sign * (int(offset[1:3]) * 3600 + int(offset[3:5]) * 60)
    return epoch_s * 1_000_000_000 + int(frac)


def events_dir(state_dir: str | Path | None = None) -> Path:
    """The events directory under the XDG state root (or an explicit state root)."""
    if state_dir:
        root = Path(state_dir).expanduser()
    else:
        xdg = os.environ.get("XDG_STATE_HOME", "").strip()
        root = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return root / "dotfiles-v2" / "events"


def event_log_path(epoch_ns: int, state_dir: str | Path | None = None) -> Path:
    """`${events}/stream-YYYYmmdd.jsonl` for the local date of `epoch_ns`."""
    day = datetime.fromtimestamp(epoch_ns / 1_000_000_000, tz=UTC).astimezone()
    return events_dir(state_dir) / f"stream-{day:%Y%m%d}.jsonl"


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_event_manual(obj) -> dict:
    """Stdlib mirror of `schemas/stream_event.schema.json`; returns a normalized copy."""
    if not isinstance(obj, dict):
        raise StreamRecordError("event must be a JSON object")
    unknown = sorted(set(obj) - _FIELDS)
    if unknown:
        raise StreamRecordError(f"unknown event fields: {unknown}")
    for field in _REQUIRED:
        if field not in obj:
            raise StreamRecordError(f"event is missing required field `{field}`")
    if obj["schema_version"] != SCHEMA_VERSION or isinstance(
        obj["schema_version"], bool
    ):
        raise StreamRecordError(f"schema_version must be {SCHEMA_VERSION}")
    if not isinstance(obj["ts"], str) or not TS_RE.match(obj["ts"]):
        raise StreamRecordError(
            f"ts must be a 9-digit nanosecond timestamp: {obj['ts']!r}"
        )
    parse_ns_timestamp(obj["ts"])  # rejects impossible calendar values too
    if not _is_int(obj["seq"]) or obj["seq"] < 1:
        raise StreamRecordError(f"seq must be an integer >= 1: {obj['seq']!r}")
    if obj["event"] not in EVENTS:
        raise StreamRecordError(
            f"event must be one of {list(EVENTS)}: {obj['event']!r}"
        )
    if obj["stage"] not in STAGES:
        raise StreamRecordError(
            f"stage must be one of {list(STAGES)}: {obj['stage']!r}"
        )
    if obj["source"] not in SOURCES:
        raise StreamRecordError(
            f"source must be one of {list(SOURCES)}: {obj['source']!r}"
        )
    subject = obj["subject"]
    if not isinstance(subject, dict):
        raise StreamRecordError("subject must be an object")
    unknown_subject = sorted(set(subject) - set(SUBJECT_KEYS))
    if unknown_subject:
        raise StreamRecordError(f"unknown subject fields: {unknown_subject}")
    normalized_subject = {}
    for key in SUBJECT_KEYS:
        if key not in subject or subject[key] is None:
            continue
        value = subject[key]
        if key == "pr":
            if not _is_int(value) or value < 1:
                raise StreamRecordError(
                    f"subject.pr must be an integer >= 1: {value!r}"
                )
        elif key == "sha":
            if not isinstance(value, str) or not SHA_RE.match(value):
                raise StreamRecordError(
                    f"subject.sha must be a full 40-char lowercase sha: {value!r}"
                )
        elif key in _TEXT_SUBJECT_KEYS and (not isinstance(value, str) or not value):
            raise StreamRecordError(f"subject.{key} must be a non-empty string")
        normalized_subject[key] = value
    normalized = {
        "schema_version": SCHEMA_VERSION,
        "ts": obj["ts"],
        "seq": obj["seq"],
        "event": obj["event"],
        "stage": obj["stage"],
        "subject": normalized_subject,
        "source": obj["source"],
    }
    if "duration_s" in obj and obj["duration_s"] is not None:
        duration = obj["duration_s"]
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            raise StreamRecordError(f"duration_s must be a number: {duration!r}")
        if not math.isfinite(float(duration)) or duration < 0:
            raise StreamRecordError(f"duration_s must be finite and >= 0: {duration!r}")
        normalized["duration_s"] = float(duration)
    return normalized


def _generated_model():
    """The generated `StreamEvent` model when importable, else None (stdlib mirror)."""
    if os.environ.get("DOTFILES_STREAM_NO_GENERATED") == "1":
        return None
    if str(_GENERATED_LIB) not in sys.path:
        sys.path.insert(0, str(_GENERATED_LIB))
    try:
        from dotfiles_py.generated.stream_event_schema import StreamEvent
    except Exception:
        return None
    return StreamEvent


def validate_event(obj, *, require_generated: bool = False) -> dict:
    """Validate one event dict against the schema; return the normalized event to write."""
    normalized = validate_event_manual(obj)
    model = _generated_model()
    if model is None:
        if require_generated:
            raise StreamRecordError(
                "generated StreamEvent model is unavailable (install the project venv)"
            )
        return normalized
    try:
        parsed = model.model_validate(normalized)
    except Exception as exc:  # pydantic ValidationError, kept dependency-free here
        raise StreamRecordError(
            f"generated StreamEvent model rejected the event: {exc}"
        ) from exc
    return parsed.model_dump(mode="json", exclude_none=True)


def build_event(
    event: str,
    *,
    stage: str = "land",
    subject: dict | None = None,
    source: str = "task",
    duration_s: float | None = None,
    seq: int = 1,
    epoch_ns: int | None = None,
) -> dict:
    """Assemble and validate one event (seq is provisional until `append_event`)."""
    candidate = {
        "schema_version": SCHEMA_VERSION,
        "ts": format_ns_timestamp(time.time_ns() if epoch_ns is None else epoch_ns),
        "seq": seq,
        "event": event,
        "stage": stage,
        "subject": dict(subject or {}),
        "source": source,
    }
    if duration_s is not None:
        candidate["duration_s"] = duration_s
    return validate_event(candidate)


def _max_seq(handle) -> int:
    handle.seek(0)
    highest = 0
    for line in handle:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and _is_int(row.get("seq")):
            highest = max(highest, row["seq"])
    return highest


def append_event(
    event: str,
    *,
    stage: str = "land",
    subject: dict | None = None,
    source: str = "task",
    duration_s: float | None = None,
    state_dir: str | Path | None = None,
    now_ns: int | None = None,
) -> dict:
    """Validate and append one event under flock; return the written event dict.

    The provisional event is validated before the file is touched so a rejected
    event never creates or modifies the log.
    """
    epoch_ns = time.time_ns() if now_ns is None else int(now_ns)
    build_event(
        event,
        stage=stage,
        subject=subject,
        source=source,
        duration_s=duration_s,
        seq=1,
        epoch_ns=epoch_ns,
    )
    path = event_log_path(epoch_ns, state_dir)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        raise StreamRecordError(f"cannot create {path.parent}: {exc}") from exc
    try:
        with path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                seq = _max_seq(handle) + 1
                final = build_event(
                    event,
                    stage=stage,
                    subject=subject,
                    source=source,
                    duration_s=duration_s,
                    seq=seq,
                    epoch_ns=epoch_ns,
                )
                handle.seek(0, os.SEEK_END)
                handle.write(json.dumps(final) + "\n")
                handle.flush()
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError as exc:
        raise StreamRecordError(f"cannot append to {path}: {exc}") from exc
    return final


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="stream:record")
    parser.add_argument("--event", required=True, choices=list(EVENTS))
    parser.add_argument("--stage", default="land", choices=list(STAGES))
    parser.add_argument("--pr", type=int, default=None)
    parser.add_argument("--sha", default=None)
    parser.add_argument("--duration-s", type=float, default=None)
    parser.add_argument("--source", default="task", choices=list(SOURCES))
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--json", action="store_true", dest="json_out")
    args = parser.parse_args(argv)
    if args.pr is not None and args.pr < 1:
        sys.stderr.write("stream:record: --pr must be >= 1\n")
        return EX_USAGE
    if args.sha is not None and not SHA_RE.match(args.sha):
        sys.stderr.write("stream:record: --sha must be a full 40-char lowercase sha\n")
        return EX_USAGE
    if args.duration_s is not None and (
        not math.isfinite(args.duration_s) or args.duration_s < 0
    ):
        sys.stderr.write("stream:record: --duration-s must be finite and >= 0\n")
        return EX_USAGE
    subject = {}
    if args.pr is not None:
        subject["pr"] = args.pr
    if args.sha is not None:
        subject["sha"] = args.sha
    try:
        final = append_event(
            args.event,
            stage=args.stage,
            subject=subject,
            source=args.source,
            duration_s=args.duration_s,
            state_dir=args.state_dir,
        )
    except StreamRecordError as exc:
        sys.stderr.write(f"stream:record: {exc}\n")
        return 1
    if args.json_out:
        sys.stdout.write(json.dumps(final) + "\n")
    else:
        path = event_log_path(parse_ns_timestamp(final["ts"]), args.state_dir)
        sys.stdout.write(
            f"stream:record: appended {final['event']} seq={final['seq']} "
            f"stage={final['stage']} path={path}\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
