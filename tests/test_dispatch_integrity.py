"""dispatch-integrity: text-embedded <subagent> markup and running records that already ended (#709).

Every database is a throwaway SQLite fixture under tmp_path; the real OpenCode database is never
read. The CLI cases exercise the repo-scope skip and the canary input path.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from tasks_py_loader import load_module

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "tasks/py/dispatch_integrity.py"
NOW = 1_800_000_000_000
HOUR_MS = 3_600_000


@pytest.fixture(scope="module")
def mod():
    return load_module("dispatch_integrity")


SCHEMA = """
create table session_v2 (
  id text primary key, parent_id text, directory text,
  time_updated integer not null, time_archived integer
);
create table session_message (
  id text primary key, session_id text not null, type text not null, seq integer not null,
  time_created integer not null, time_updated integer not null, data text not null
);
create table session_part (
  message_id text not null, session_id text not null, ordinal integer not null,
  type text not null, call_id text, time_created integer not null,
  time_updated integer not null, data text not null, primary key (message_id, ordinal)
);
create table job (
  notification_id text primary key, id text not null, session_id text not null,
  child_session_id text, kind text not null, title text, status text not null,
  output text, error text, recovery text not null,
  time_created integer not null, time_updated integer not null
);
"""


def make_db(tmp_path: Path) -> tuple[Path, sqlite3.Connection]:
    db = tmp_path / "opencode.db"
    con = sqlite3.connect(db)
    con.executescript(SCHEMA)
    return db, con


def add_message(
    con: sqlite3.Connection,
    message_id: str,
    mtype: str = "assistant",
    ts: int = NOW - 1000,
) -> None:
    con.execute(
        "insert into session_message values (?, 'ses_parent', ?, 1, ?, ?, ?)",
        (message_id, mtype, ts, ts, json.dumps({"time": {"created": ts}})),
    )


def add_part(
    con: sqlite3.Connection,
    message_id: str,
    ordinal: int,
    ptype: str,
    data: dict,
    ts: int = NOW - 1000,
) -> None:
    con.execute(
        "insert into session_part values (?, 'ses_parent', ?, ?, null, ?, ?, ?)",
        (message_id, ordinal, ptype, ts, ts, json.dumps(data)),
    )


def add_text(
    con: sqlite3.Connection, message_id: str, text: str, ordinal: int = 0
) -> None:
    add_part(con, message_id, ordinal, "text", {"type": "text", "text": text})


def add_tool(
    con: sqlite3.Connection,
    message_id: str,
    name: str,
    state: dict,
    ordinal: int = 1,
    field: str = "name",
    ts: int = NOW - 1000,
) -> None:
    add_part(
        con,
        message_id,
        ordinal,
        "tool",
        {"type": "tool", field: name, "state": state},
        ts=ts,
    )


def scan(db: Path, mod, *, window_hours: float = 24) -> list[str]:
    window_ms = None if window_hours == 0 else int(window_hours * HOUR_MS)
    findings, _ = mod.scan(db, now_ms=NOW, window_ms=window_ms)
    return findings


def test_dispatch_blocks_flags_empty_and_json_but_not_prose_or_code(mod) -> None:
    assert mod.dispatch_blocks('<subagent>{"agent":"general"}</subagent>') == ["json"]
    assert mod.dispatch_blocks("<subagent> </subagent>") == ["empty"]
    assert mod.dispatch_blocks('<subagent>\n { "agent": "x" }\n</subagent>') == ["json"]
    # A mention in prose, inline code or a fenced block is not a dispatch attempt.
    assert mod.dispatch_blocks("the literal <subagent> markup never ran") == []
    assert mod.dispatch_blocks("seen: `<subagent>{}</subagent>`") == []
    assert mod.dispatch_blocks("```\n<subagent>{}</subagent>\n```") == []
    # A non-dispatch body is a quote, not a call payload.
    assert mod.dispatch_blocks("<subagent>hello there</subagent>") == []


def test_dispatch_blocks_follows_fence_and_span_rules(mod) -> None:
    # A closing fence may be longer than the opening fence.
    assert mod.dispatch_blocks("~~~\n<subagent>{}</subagent>\n~~~~") == []
    # An unclosed fence runs to the end of the text.
    assert mod.dispatch_blocks("```py\n<subagent>{}</subagent>") == []
    # A shorter fence does not close a longer opening fence ...
    assert mod.dispatch_blocks(
        "~~~~\n<subagent>{}</subagent>\n~~~\n<subagent>{}</subagent>\n~~~~"
        "\n<subagent>{}</subagent>"
    ) == ["json"]
    # ... and neither does the other fence character.
    assert mod.dispatch_blocks(
        "```\n~~~\n<subagent>{}</subagent>\n```\n<subagent>{}</subagent>"
    ) == ["json"]
    # Markup after a closed fence is a dispatch attempt again.
    assert mod.dispatch_blocks(
        "```\n<subagent>{}</subagent>\n```\n<subagent>{}</subagent>"
    ) == ["json"]
    # A code span opened with two backticks preserves single backticks inside.
    assert mod.dispatch_blocks('``<subagent>{"prompt":"`x`"}</subagent>``') == []
    assert mod.dispatch_blocks("``code`` and `<subagent>{}</subagent>`") == []
    # An unmatched backtick run is literal text, so the markup still counts.
    assert mod.dispatch_blocks("`<subagent>{}</subagent>") == ["json"]


def test_scan_flags_text_markup_without_tool_call(tmp_path: Path, mod) -> None:
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    add_text(
        con, "msg_1", '<subagent>{"agent":"general","prompt":"do work"}</subagent>'
    )
    con.commit()

    findings = scan(db, mod)

    assert len(findings) == 1
    assert findings[0].startswith("text-subagent-markup: message msg_1")
    assert "json" in findings[0]


def test_scan_accepts_text_markup_when_a_dispatch_tool_call_exists(
    tmp_path: Path, mod
) -> None:
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    add_text(con, "msg_1", "<subagent> </subagent>", ordinal=0)
    add_tool(
        con,
        "msg_1",
        "subagent",
        {"status": "completed", "metadata": {"sessionID": "ses_child"}},
        ordinal=1,
    )
    con.commit()

    assert scan(db, mod) == []


def test_scan_accepts_a_dispatch_tool_call_in_the_legacy_tool_field(
    tmp_path: Path, mod
) -> None:
    # Older part shapes carry the tool name in `tool` instead of `name`.
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    add_text(con, "msg_1", "<subagent>{}</subagent>", ordinal=0)
    add_tool(
        con,
        "msg_1",
        "subagent",
        {"status": "completed", "metadata": {"sessionID": "ses_child"}},
        ordinal=1,
        field="tool",
    )
    con.commit()

    assert scan(db, mod) == []


def test_scan_flags_markup_when_the_dispatch_call_failed(tmp_path: Path, mod) -> None:
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    add_text(con, "msg_1", "<subagent>{}</subagent>", ordinal=0)
    add_tool(con, "msg_1", "subagent", {"status": "error"}, ordinal=1)
    con.commit()

    assert len(scan(db, mod)) == 1


def test_scan_flags_markup_when_the_subagent_call_returned_no_id(
    tmp_path: Path, mod
) -> None:
    # The silent-drop signature: a completed subagent call without a sessionID.
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    add_text(con, "msg_1", "<subagent>{}</subagent>", ordinal=0)
    add_tool(con, "msg_1", "subagent", {"status": "completed"}, ordinal=1)
    con.commit()

    assert len(scan(db, mod)) == 1


def test_scan_accepts_a_completed_dispatch_with_an_unknown_id_shape(
    tmp_path: Path, mod
) -> None:
    # A synchronous `task` completion evidences itself with its result output;
    # its shape carries no launch-id field (live-record evidence).
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    add_text(con, "msg_1", "<subagent>{}</subagent>", ordinal=0)
    add_tool(
        con,
        "msg_1",
        "task",
        {"status": "completed", "output": "the synchronous result"},
        ordinal=1,
    )
    con.commit()

    assert scan(db, mod) == []


def test_scan_flags_launch_shaped_output_without_a_background_id(
    tmp_path: Path, mod
) -> None:
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    add_text(con, "msg_1", "<subagent>{}</subagent>", ordinal=0)
    add_tool(
        con,
        "msg_1",
        "delegate_task",
        {"status": "completed", "output": "Background task launched.\nStatus: pending"},
        ordinal=1,
    )
    con.commit()

    assert len(scan(db, mod)) == 1


def test_scan_accepts_launch_shaped_output_with_a_background_id(
    tmp_path: Path, mod
) -> None:
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    add_text(con, "msg_1", "<subagent>{}</subagent>", ordinal=0)
    add_tool(
        con,
        "msg_1",
        "delegate_task",
        {
            "status": "completed",
            "output": "Background task launched.\n\nTask ID: bg_6725f255\nStatus: pending",
        },
        ordinal=1,
    )
    con.commit()

    assert scan(db, mod) == []


def test_scan_flags_a_dispatch_stuck_running_without_an_id(tmp_path: Path, mod) -> None:
    # In-flight evidence expires with the grace window (OpenAI review F2 on #725).
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    add_text(con, "msg_1", "<subagent>{}</subagent>", ordinal=0)
    add_tool(
        con,
        "msg_1",
        "subagent",
        {"status": "running", "time": {"start": NOW - 2 * HOUR_MS}},
        ordinal=1,
    )
    con.commit()

    assert len(scan(db, mod)) == 1


def test_scan_accepts_a_pending_dispatch_by_its_row_timestamp(
    tmp_path: Path, mod
) -> None:
    # Pending parts carry no JSON time; the session_part row timestamp bounds them.
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    add_text(con, "msg_1", "<subagent>{}</subagent>", ordinal=0)
    add_tool(con, "msg_1", "subagent", {"status": "pending"}, ordinal=1)
    con.commit()

    assert scan(db, mod) == []


def test_scan_flags_a_pending_dispatch_with_an_old_row_timestamp(
    tmp_path: Path, mod
) -> None:
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    add_text(con, "msg_1", "<subagent>{}</subagent>", ordinal=0)
    add_tool(
        con,
        "msg_1",
        "subagent",
        {"status": "pending"},
        ordinal=1,
        ts=NOW - 2 * HOUR_MS,
    )
    con.commit()

    assert len(scan(db, mod)) == 1


def test_scan_tolerates_malformed_nested_records(tmp_path: Path, mod) -> None:
    # Valid JSON with unexpected nested shapes must degrade, never crash.
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    con.execute(
        "insert into session_part values ('msg_1', 'ses_parent', 0, 'tool', null, ?, ?, ?)",
        (
            NOW - 1000,
            NOW - 1000,
            json.dumps({"type": "tool", "name": "shell", "state": "bogus"}),
        ),
    )
    add_message(con, "msg_shell", mtype="shell")
    con.execute(
        "update session_message set data = ? where id = 'msg_shell'",
        (json.dumps({"time": "bogus", "status": "running", "exit": 0}),),
    )
    con.commit()

    findings = scan(db, mod)

    assert len(findings) == 1
    assert findings[0].startswith("running-after-exit: shell record msg_shell")


def test_scan_accepts_a_dispatch_still_in_flight(tmp_path: Path, mod) -> None:
    # A running dispatch has not failed yet; it may still return an id.
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    add_text(con, "msg_1", "<subagent>{}</subagent>", ordinal=0)
    add_tool(
        con,
        "msg_1",
        "subagent",
        {"status": "running", "time": {"start": NOW - 1000}},
        ordinal=1,
    )
    con.commit()

    assert scan(db, mod) == []


def test_scan_flags_running_tool_that_recorded_an_end(tmp_path: Path, mod) -> None:
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    add_tool(
        con,
        "msg_1",
        "shell",
        {"status": "running", "time": {"start": NOW - 2000, "end": NOW - 1000}},
    )
    con.commit()

    findings = scan(db, mod)

    assert len(findings) == 1
    assert findings[0].startswith("running-after-exit: tool part msg_1 (shell)")


def test_scan_leaves_a_genuinely_running_tool_alone(tmp_path: Path, mod) -> None:
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    add_tool(
        con, "msg_1", "shell", {"status": "running", "time": {"start": NOW - 1000}}
    )
    con.commit()

    assert scan(db, mod) == []


def test_scan_ignores_null_end_timestamps(tmp_path: Path, mod) -> None:
    # A present-but-null end is no end evidence (OpenAI review F1 on #725).
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    add_tool(
        con,
        "msg_1",
        "shell",
        {
            "status": "running",
            "time": {"start": NOW - 2000, "end": None, "completed": None},
        },
    )
    con.commit()

    assert scan(db, mod) == []


def test_scan_flags_a_running_tool_with_exit_zero(tmp_path: Path, mod) -> None:
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    add_tool(
        con,
        "msg_1",
        "shell",
        {
            "status": "running",
            "time": {"start": NOW - 2000},
            "metadata": {"exit": 0},
        },
    )
    con.commit()

    findings = scan(db, mod)

    assert len(findings) == 1
    assert findings[0].startswith("running-after-exit: tool part msg_1 (shell)")


def test_running_tool_label_uses_the_legacy_tool_field(tmp_path: Path, mod) -> None:
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    add_tool(
        con,
        "msg_1",
        "shell",
        {"status": "running", "time": {"start": NOW - 2000, "end": NOW - 1000}},
        field="tool",
    )
    con.commit()

    findings = scan(db, mod)

    assert len(findings) == 1
    assert findings[0].startswith("running-after-exit: tool part msg_1 (shell)")


def test_scan_degrades_when_a_v2_table_is_missing(tmp_path: Path, mod) -> None:
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.executescript(
        """
        create table session_message (id text, session_id text, type text, time_created integer, data text);
        create table session_part (message_id text, type text, time_created integer, data text);
        create table job (id text, child_session_id text, status text);
        """
    )
    con.commit()
    con.close()

    assert mod.scan(db, now_ms=NOW, window_ms=None) == ([], 0)


def test_scan_reads_a_database_path_with_uri_special_characters(
    tmp_path: Path, mod
) -> None:
    weird = tmp_path / "we?ird#dir"
    weird.mkdir()
    db, con = make_db(weird)
    add_message(con, "msg_1")
    add_text(con, "msg_1", "<subagent> </subagent>")
    con.commit()

    assert len(scan(db, mod)) == 1


def test_scan_flags_shell_record_running_with_exit(tmp_path: Path, mod) -> None:
    db, con = make_db(tmp_path)
    add_message(con, "msg_shell", mtype="shell")
    con.execute(
        "update session_message set data = ? where id = 'msg_shell'",
        (
            json.dumps(
                {
                    "time": {"created": NOW - 2000, "completed": NOW - 1000},
                    "status": "running",
                    "exit": 0,
                }
            ),
        ),
    )
    con.commit()

    findings = scan(db, mod)

    assert len(findings) == 1
    assert findings[0].startswith("running-after-exit: shell record msg_shell")


def test_scan_ignores_a_shell_record_with_null_completion(tmp_path: Path, mod) -> None:
    db, con = make_db(tmp_path)
    add_message(con, "msg_shell", mtype="shell")
    con.execute(
        "update session_message set data = ? where id = 'msg_shell'",
        (
            json.dumps(
                {
                    "time": {"created": NOW - 2000, "completed": None},
                    "status": "running",
                }
            ),
        ),
    )
    con.commit()

    assert scan(db, mod) == []


def test_scan_flags_job_running_after_child_idle(tmp_path: Path, mod) -> None:
    db, con = make_db(tmp_path)
    con.execute(
        "insert into session_v2 values ('ses_child', 'ses_parent', '/repo', ?, null)",
        (NOW - 500_000,),
    )
    con.execute(
        "insert into job values ('n1', 'job_1', 'ses_parent', 'ses_child', 'subagent', 't', "
        "'running', null, null, '{}', ?, ?)",
        (NOW - 500_000, NOW - 500_000),
    )
    add_message(con, "msg_idle", mtype="idle", ts=NOW - 300_000)
    con.execute(
        "update session_message set session_id = 'ses_child' where id = 'msg_idle'"
    )
    con.commit()

    findings = scan(db, mod)

    assert len(findings) == 1
    assert findings[0].startswith("running-after-exit: job job_1")
    assert "ses_child" in findings[0]


def test_scan_waits_for_the_idle_grace_period(tmp_path: Path, mod) -> None:
    db, con = make_db(tmp_path)
    con.execute(
        "insert into session_v2 values ('ses_child', 'ses_parent', '/repo', ?, null)",
        (NOW - 1000,),
    )
    con.execute(
        "insert into job values ('n1', 'job_1', 'ses_parent', 'ses_child', 'subagent', 't', "
        "'running', null, null, '{}', ?, ?)",
        (NOW - 1000, NOW - 1000),
    )
    add_message(con, "msg_idle", mtype="idle", ts=NOW - 1000)
    con.execute(
        "update session_message set session_id = 'ses_child' where id = 'msg_idle'"
    )
    con.commit()

    assert scan(db, mod) == []


def test_scan_flags_a_job_older_than_the_window_that_is_still_running(
    tmp_path: Path, mod
) -> None:
    # A running job is live state, not history: age must not hide it.
    db, con = make_db(tmp_path)
    old = NOW - 30 * HOUR_MS
    con.execute(
        "insert into session_v2 values ('ses_child', 'ses_parent', '/repo', ?, null)",
        (old,),
    )
    con.execute(
        "insert into job values ('n1', 'job_1', 'ses_parent', 'ses_child', 'subagent', 't', "
        "'running', null, null, '{}', ?, ?)",
        (old, old),
    )
    add_message(con, "msg_idle", mtype="idle", ts=old + HOUR_MS)
    con.execute(
        "update session_message set session_id = 'ses_child' where id = 'msg_idle'"
    )
    con.commit()

    assert len(scan(db, mod)) == 1


def test_scan_windows_out_old_records(tmp_path: Path, mod) -> None:
    db, con = make_db(tmp_path)
    old = NOW - 25 * HOUR_MS
    con.execute(
        "insert into session_message values ('msg_old', 'ses_parent', 'assistant', 1, ?, ?, ?)",
        (old, old, json.dumps({"time": {"created": old}})),
    )
    con.execute(
        "insert into session_part values ('msg_old', 'ses_parent', 0, 'text', null, ?, ?, ?)",
        (old, old, json.dumps({"type": "text", "text": "<subagent>{}</subagent>"})),
    )
    con.commit()

    assert scan(db, mod) == []
    assert scan(db, mod, window_hours=0) == [
        "text-subagent-markup: message msg_old (session ses_parent) "
        "has 1 dispatch-like <subagent> block(s) [json] in text and no successful dispatch"
    ]


def test_canary_database_matches_its_fixture_sql(tmp_path: Path, mod) -> None:
    # The committed binary canary must stay tied to the readable fixture.sql.
    canary = REPO_ROOT / "tests/fixtures/doctor-canaries/dispatch-integrity"
    regenerated = tmp_path / "regenerated.db"
    con = sqlite3.connect(regenerated)
    con.executescript((canary / "fixture.sql").read_text(encoding="utf-8"))
    con.commit()
    con.close()

    committed = canary / "tree/.dispatch-integrity/opencode.db"
    assert mod.scan(committed, now_ms=NOW, window_ms=None) == mod.scan(
        regenerated, now_ms=NOW, window_ms=None
    )


def run_cli(
    cwd: Path, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    merged = dict(os.environ, **(env or {}))
    for key in ("DOTFILES_DOCTOR_CANARY", "DOTFILES_DOCTOR_SCOPE", "CI"):
        merged.pop(key, None)
    merged.update(env or {})
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), *args],
        cwd=cwd,
        env=merged,
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_skips_live_records_in_repo_scope(tmp_path: Path) -> None:
    result = run_cli(tmp_path, env={"DOTFILES_DOCTOR_SCOPE": "repo"})

    assert result.returncode == 0
    assert "SKIP" in result.stdout


def test_cli_skips_live_records_in_ci(tmp_path: Path) -> None:
    result = run_cli(tmp_path, env={"CI": "true"})

    assert result.returncode == 0
    assert "SKIP (CI:" in result.stdout


def test_cli_passes_when_no_database_exists(tmp_path: Path) -> None:
    result = run_cli(tmp_path, "--db", str(tmp_path / "absent.db"))

    assert result.returncode == 0
    assert "no OpenCode session database" in result.stdout


def test_cli_reads_the_canary_tree_database(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    fixture = tree / ".dispatch-integrity"
    fixture.mkdir(parents=True)
    con = sqlite3.connect(fixture / "opencode.db")
    con.executescript(SCHEMA)
    con.execute(
        "insert into session_message values ('msg_1', 'ses_parent', 'assistant', 1, 1, 1, ?)",
        (json.dumps({"time": {"created": 1}}),),
    )
    con.execute(
        "insert into session_part values ('msg_1', 'ses_parent', 0, 'text', null, 1, 1, ?)",
        (json.dumps({"type": "text", "text": "<subagent>{}</subagent>"}),),
    )
    con.commit()
    con.close()

    result = run_cli(tree, env={"DOTFILES_DOCTOR_CANARY": "1"})

    assert result.returncode == 1, result.stdout
    assert "text-subagent-markup" in result.stdout


def test_cli_rejects_a_negative_window(tmp_path: Path) -> None:
    result = run_cli(tmp_path, "--window-hours", "-1")

    assert result.returncode == 2
    assert "must be finite" in result.stderr


def test_cli_rejects_a_non_finite_window(tmp_path: Path) -> None:
    for value in ("nan", "inf", "-inf"):
        result = run_cli(tmp_path, f"--window-hours={value}")

        assert result.returncode == 2, value
        assert "must be finite" in result.stderr


def test_cli_rejects_an_out_of_range_window(tmp_path: Path) -> None:
    # 1e308 is finite, but its millisecond conversion overflows int64.
    result = run_cli(tmp_path, "--window-hours=1e308")

    assert result.returncode == 2
    assert "must be finite" in result.stderr


def test_scan_tolerates_an_huge_window_without_overflow(tmp_path: Path, mod) -> None:
    db, con = make_db(tmp_path)
    add_message(con, "msg_1")
    add_text(con, "msg_1", "<subagent>{}</subagent>")
    con.commit()

    findings, _ = mod.scan(db, now_ms=NOW, window_ms=10**30)

    assert len(findings) == 1
