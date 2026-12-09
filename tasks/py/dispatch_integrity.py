#!/usr/bin/env python3
"""Machine-detect dispatch-integrity failures in local OpenCode session records (stdlib only, #709).

Two failure signatures are checked:

* ``text-subagent-markup`` - an assistant text part carries a dispatch-like ``<subagent>``
  block (empty body, or a JSON payload) while the same message contains no successful
  dispatch tool call. The harness never executed such markup, so the dispatch silently did
  not happen. Mentions inside inline code or fenced blocks are ignored; they are prose
  about markup.
* ``running-after-exit`` - a record still says ``running`` although it already recorded an
  end: a tool part with ``state.time.end``/``completed`` or ``metadata.exit``, a ``shell``
  session message with an ``exit``/``time.completed``, or a ``job`` whose child session
  recorded ``idle`` (after a grace period) or was archived.

Only OpenCode's v2 tables (``session_message``, ``session_part``, ``job``, ``session_v2``) are
read, read-only, and only records newer than ``--window-hours`` (default 24) so historical
noise cannot wedge the doctor; a running ``job`` is live state and is judged regardless of
age. The check proves a *claim* mismatch, not a live process: a plain ``running`` record with
no end evidence is not flagged because it may genuinely run.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

DISPATCH_TOOLS = frozenset({"subagent", "task", "delegate_task", "call_omo_agent"})
SUBAGENT_TAG = re.compile(r"(?is)<subagent\b[^>]*>(.*?)</subagent>")
IDLE_GRACE_MS = 120_000
INFLIGHT_GRACE_MS = 15 * 60_000
MAX_WINDOW_HOURS = (2**63 - 1) // 3_600_000
BACKGROUND_ID_RE = re.compile(r"Task ID:\s*(bg_[A-Za-z0-9]+)")
LAUNCH_ID_KEYS = ("sessionID", "sessionId", "shellID", "task_id", "taskId")
DEFAULT_WINDOW_HOURS = 24.0


def _fence_run(stripped: str) -> tuple[str, int]:
    """Leading backtick/tilde run of a left-stripped line as (char, length)."""
    if not stripped or stripped[0] not in ("`", "~"):
        return "", 0
    char = stripped[0]
    length = 0
    while length < len(stripped) and stripped[length] == char:
        length += 1
    return char, length


def _strip_fenced(text: str) -> str:
    """Drop fenced code blocks (CommonMark): a closing fence needs the opener's char
    and at least its length; an unclosed fence runs to the end of the text."""
    kept: list[str] = []
    fence_char, fence_len = "", 0
    for line in text.splitlines():
        stripped = line.lstrip(" \t")
        if fence_char:
            char, length = _fence_run(stripped)
            if (
                char == fence_char
                and length >= fence_len
                and not stripped[length:].strip()
            ):
                fence_char, fence_len = "", 0
            continue
        char, length = _fence_run(stripped)
        if length >= 3 and not (char == "`" and "`" in stripped[length:]):
            fence_char, fence_len = char, length
            continue
        kept.append(line)
    return "\n".join(kept)


def _strip_inline(text: str) -> str:
    """Drop inline code spans: a span opened by a backtick run closes at the next run
    of exactly the same length, so shorter runs inside are preserved."""
    out: list[str] = []
    pos, end = 0, len(text)
    while pos < end:
        if text[pos] != "`":
            nxt = text.find("`", pos)
            if nxt == -1:
                out.append(text[pos:])
                break
            out.append(text[pos:nxt])
            pos = nxt
            continue
        close = pos
        while close < end and text[close] == "`":
            close += 1
        run = close - pos
        scan, found = close, -1
        while scan < end:
            if text[scan] != "`":
                scan += 1
                continue
            inner_end = scan
            while inner_end < end and text[inner_end] == "`":
                inner_end += 1
            if inner_end - scan == run:
                found = inner_end
                break
            scan = inner_end
        if found == -1:
            out.append(text[pos:close])
            pos = close
        else:
            out.append(" ")
            pos = found
    return "".join(out)


def strip_code(text: str) -> str:
    """Drop fenced blocks and inline code spans, where ``<subagent>`` is a mention, not a dispatch."""
    return _strip_inline(_strip_fenced(text))


def dispatch_blocks(text: str) -> list[str]:
    """Kinds (``empty`` or ``json``) of dispatch-like ``<subagent>`` blocks outside code."""
    kinds: list[str] = []
    for match in SUBAGENT_TAG.finditer(strip_code(text)):
        body = match.group(1).strip()
        if not body:
            kinds.append("empty")
        elif body.startswith("{"):
            kinds.append("json")
    return kinds


def default_db() -> Path:
    override = os.environ.get("DISPATCH_INTEGRITY_DB")
    if override:
        return Path(override).expanduser()
    data_home = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(data_home) / "opencode" / "opencode.db"


def _stamp(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json(data: str) -> dict:
    try:
        payload = json.loads(data)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _as_dict(value: object) -> dict:
    """A nested record field as a dict; malformed shapes degrade to empty, never crash."""
    return value if isinstance(value, dict) else {}


def _tool_parts(con: sqlite3.Connection, cutoff: int) -> dict[str, list[dict]]:
    parts: dict[str, list[dict]] = {}
    rows = con.execute(
        "select message_id, type, time_created, data from session_part "
        "where time_created >= ?",
        (cutoff,),
    )
    for message_id, ptype, row_ms, data in rows:
        payload = _json(data)
        if payload:
            # The row timestamp survives shapes whose JSON carries no time field.
            parts.setdefault(message_id, []).append(
                {"part_type": ptype, **payload, "_row_ms": row_ms}
            )
    return parts


def _tool_name(part: dict) -> str:
    """Tool name from the v2 shape (``name``) or the legacy one (``tool``)."""
    for key in ("name", "tool"):
        value = part.get(key)
        if isinstance(value, str) and value:
            return value
    return "?"


def _part_output(part: dict) -> str:
    """Result text of a tool part across shapes: ``state.output`` or content blocks."""
    state = _as_dict(part.get("state"))
    output = state.get("output")
    if isinstance(output, str):
        return output
    content = state.get("content")
    if isinstance(content, list):
        return "\n".join(
            str(item.get("text", ""))
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        )
    return ""


def _part_start_ms(part: dict) -> int | None:
    """Earliest recorded start timestamp of a tool part, when it has one."""
    state = _as_dict(part.get("state"))
    for timing in (_as_dict(state.get("time")), _as_dict(part.get("time"))):
        for key in ("start", "ran", "created"):
            value = timing.get(key)
            if isinstance(value, int) and value > 0:
                return value
    row_ms = part.get("_row_ms")
    return row_ms if isinstance(row_ms, int) and row_ms > 0 else None


def _dispatch_evidence(part: dict, now_ms: int) -> bool:
    """True when a dispatch tool part evidences a launch, not just a rendered call.

    Shapes observed in live records, per dispatch name:

    * any name: a returned launch id in metadata (``sessionID`` and kin) is proof;
    * ``subagent``: success always carries ``sessionID`` here, so a completed call
      without one is the silent-drop signature and never counts;
    * ``task``/``delegate_task`` background launches: the output names ``Task ID: bg_…``;
      a launch-shaped output without that id never counts, while a synchronous
      completion's result output is its own evidence;
    * ``call_omo_agent``: synchronous, no id field exists - its result output counts;
    * running/pending: counts only inside a bounded in-flight grace window, so a
      call stuck without an id cannot hide markup for the whole scan window.
    """
    if part.get("part_type") != "tool" or _tool_name(part) not in DISPATCH_TOOLS:
        return False
    state = _as_dict(part.get("state"))
    if state.get("status") == "error":
        return False
    metadata = _as_dict(state.get("metadata"))
    if any(metadata.get(key) for key in LAUNCH_ID_KEYS):
        return True
    if state.get("status") in ("running", "pending"):
        started = _part_start_ms(part)
        return started is not None and now_ms - started <= INFLIGHT_GRACE_MS
    if state.get("status") != "completed" or _tool_name(part) == "subagent":
        return False
    output = _part_output(part)
    if "Background task launched" in output or "Task ID:" in output:
        return BACKGROUND_ID_RE.search(output) is not None
    return bool(output.strip())


def _text_markup_findings(
    con: sqlite3.Connection, cutoff: int, now_ms: int, parts: dict[str, list[dict]]
) -> list[str]:
    findings: list[str] = []
    rows = con.execute(
        "select id, session_id from session_message where type = 'assistant' and time_created >= ?",
        (cutoff,),
    )
    for message_id, session_id in rows:
        message_parts = parts.get(message_id, [])
        launched = any(_dispatch_evidence(part, now_ms) for part in message_parts)
        if launched:
            continue
        for part in message_parts:
            if part.get("part_type") != "text":
                continue
            kinds = dispatch_blocks(str(part.get("text", "")))
            if kinds:
                findings.append(
                    "text-subagent-markup: "
                    f"message {message_id} (session {session_id}) has "
                    f"{len(kinds)} dispatch-like <subagent> block(s) "
                    f"[{', '.join(kinds)}] in text and no successful dispatch"
                )
    return findings


def _running_tool_findings(con: sqlite3.Connection, cutoff: int) -> list[str]:
    findings: list[str] = []
    rows = con.execute(
        "select message_id, data from session_part "
        "where type = 'tool' and time_created >= ?",
        (cutoff,),
    )
    for message_id, data in rows:
        part = _json(data)
        state = _as_dict(part.get("state"))
        if state.get("status") != "running":
            continue
        timing = _as_dict(state.get("time"))
        metadata = _as_dict(state.get("metadata"))
        ended = timing.get("end") is not None or timing.get("completed") is not None
        if ended or metadata.get("exit") is not None:
            findings.append(
                "running-after-exit: "
                f"tool part {message_id} ({_tool_name(part)}) says running "
                "but records an end/exit"
            )
    return findings


def _running_shell_findings(con: sqlite3.Connection, cutoff: int) -> list[str]:
    findings: list[str] = []
    rows = con.execute(
        "select id, data from session_message where type = 'shell' and time_created >= ?",
        (cutoff,),
    )
    for message_id, data in rows:
        record = _json(data)
        timing = _as_dict(record.get("time"))
        if record.get("status") == "running" and (
            record.get("exit") is not None or timing.get("completed") is not None
        ):
            findings.append(
                "running-after-exit: "
                f"shell record {message_id} says running but records an exit/completion"
            )
    return findings


def _running_job_findings(con: sqlite3.Connection, now_ms: int) -> list[str]:
    """A running job is live state, not history, so it is not windowed: an old stuck job is the worst case."""
    findings: list[str] = []
    rows = con.execute(
        "select j.id, j.child_session_id, s.time_archived, "
        "  (select m.type from session_message m where m.session_id = j.child_session_id "
        "   order by m.seq desc limit 1), "
        "  (select m.time_created from session_message m where m.session_id = j.child_session_id "
        "   order by m.seq desc limit 1) "
        "from job j left join session_v2 s on s.id = j.child_session_id "
        "where j.status = 'running'"
    )
    for job_id, child_id, archived, last_type, last_ms in rows:
        if not child_id:
            continue
        if archived is not None:
            findings.append(
                "running-after-exit: "
                f"job {job_id} says running but child session {child_id} is archived"
            )
        elif (
            last_type == "idle"
            and last_ms is not None
            and now_ms - last_ms >= IDLE_GRACE_MS
        ):
            findings.append(
                "running-after-exit: "
                f"job {job_id} says running but child session {child_id} "
                f"recorded idle at {_stamp(last_ms)}"
            )
    return findings


def scan(db: Path, *, now_ms: int, window_ms: int | None) -> tuple[list[str], int]:
    """Return (findings, scanned message count) for one OpenCode database."""
    con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    try:
        con.execute("pragma query_only = 1")
        tables = {
            row[0]
            for row in con.execute(
                "select name from sqlite_master where type = 'table'"
            )
        }
        required = {"session_message", "session_part", "session_v2", "job"}
        if not required <= tables:
            return [], 0
        cutoff = 0 if window_ms is None else max(0, now_ms - window_ms)
        scanned = con.execute(
            "select count(*) from session_message where time_created >= ?", (cutoff,)
        ).fetchone()[0]
        parts = _tool_parts(con, cutoff)
        findings = [
            *_text_markup_findings(con, cutoff, now_ms, parts),
            *_running_tool_findings(con, cutoff),
            *_running_shell_findings(con, cutoff),
            *_running_job_findings(con, now_ms),
        ]
        return findings, scanned
    finally:
        con.close()


def _window_hours(value: str) -> float:
    hours = float(value)
    if not math.isfinite(hours) or hours < 0 or hours > MAX_WINDOW_HOURS:
        raise argparse.ArgumentTypeError(
            f"must be finite, >= 0, and <= {MAX_WINDOW_HOURS} (0 inspects every record)"
        )
    return hours


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="OpenCode database (default: XDG data dir)",
    )
    parser.add_argument(
        "--window-hours",
        type=_window_hours,
        default=DEFAULT_WINDOW_HOURS,
        help="only inspect records newer than this (0 = all; default: 24)",
    )
    args = parser.parse_args(argv)

    canary = os.environ.get("DOTFILES_DOCTOR_CANARY") == "1"
    if not canary and os.environ.get("CI"):
        sys.stdout.write(
            "dispatch-integrity: SKIP (CI: live session records not read)\n"
        )
        return 0
    if not canary and os.environ.get("DOTFILES_DOCTOR_SCOPE") == "repo":
        sys.stdout.write(
            "dispatch-integrity: SKIP (repo scope: live session records not read)\n"
        )
        return 0

    if canary:
        db = Path.cwd() / ".dispatch-integrity" / "opencode.db"
        window_ms = None
    else:
        db = args.db or default_db()
        window_ms = (
            None if args.window_hours == 0 else int(args.window_hours * 3_600_000)
        )

    if not db.is_file():
        sys.stdout.write(
            f"dispatch-integrity: OK (no OpenCode session database at {db})\n"
        )
        return 0

    try:
        findings, scanned = scan(
            db, now_ms=int(time.time() * 1000), window_ms=window_ms
        )
    except sqlite3.Error as exc:
        sys.stdout.write(f"dispatch-integrity: FAIL (cannot read {db}: {exc})\n")
        return 1

    if not findings:
        sys.stdout.write(
            f"dispatch-integrity: OK ({scanned} session messages inspected)\n"
        )
        return 0
    for finding in findings:
        sys.stdout.write(f"dispatch-integrity: {finding}\n")
    sys.stdout.write(
        f"dispatch-integrity: {len(findings)} finding(s) in {scanned} session messages; "
        "a dispatch counts only with a returned sessionID/background id - retry once, "
        "then use the alternate route (hc run --bg or opencode --standalone run --archived)\n"
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
