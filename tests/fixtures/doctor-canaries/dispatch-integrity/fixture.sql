-- Known-bad fixture for the dispatch-integrity doctor check.
-- Regenerate into a fresh temporary database, then replace the committed file with it:
--   tmp_db=$(mktemp) && sqlite3 "$tmp_db" < fixture.sql \
--     && cp "$tmp_db" tree/.dispatch-integrity/opencode.db
-- (Opening the committed database directly would fail: its tables and rows already exist.)
-- tests/test_dispatch_integrity.py::test_canary_database_matches_its_fixture_sql keeps the committed
-- binary database tied to this file.
-- An assistant text part carries dispatch-like <subagent> JSON markup while the message has no
-- dispatch tool call, exactly the silent-drop signature from #709.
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
insert into session_message values (
  'msg_canary', 'ses_canary', 'assistant', 1, 1, 1, '{"time":{"created":1}}'
);
insert into session_part values (
  'msg_canary', 'ses_canary', 0, 'text', null, 1, 1,
  '{"type":"text","text":"Dispatching: <subagent>{\"agent\":\"general\",\"prompt\":\"do work\"}</subagent>"}'
);
