"""Agent watcher: cross-family refusal, classification, dedupe/rate-limit.

The OpenCode API is a fake executable injected via WATCHER_OPENCODE_BIN
(or passed straight to scan_once) that serves a fixture file and records
prompt posts. No network, no real sessions.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "agent_watcher", REPO / "tasks/py/agent_watcher.py"
)
assert SPEC is not None and SPEC.loader is not None
watcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(watcher)

SESSION_ID = "ses_fixture"
T0 = datetime(2026, 1, 1, tzinfo=UTC)

FAKE_SCRIPT = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_WATCHER_CALLS"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
fixture = json.load(open(os.environ["FAKE_WATCHER_FIXTURE"], encoding="utf-8"))
if args[:1] == ["models"]:
    print("\\n".join(fixture.get("models", [])))
elif args[:2] == ["api", "get"]:
    path = args[2]
    params = {}
    for i, a in enumerate(args):
        if a == "--param" and i + 1 < len(args):
            k, _, v = args[i + 1].partition("=")
            params[k] = v
    if path.endswith("/message"):
        msgs = fixture["messages"]
        if params.get("limit"):
            msgs = msgs[-int(params["limit"]):]
        if params.get("order") == "desc":
            msgs = list(reversed(msgs))
        print(json.dumps({"data": msgs, "cursor": {"previous": None, "next": None}}))
    elif path == "/api/session/" + fixture["session"]["id"]:
        print(json.dumps({"data": fixture["session"]}))
    else:
        sys.exit(4)
elif args[:2] == ["api", "post"]:
    if os.environ.get("FAKE_WATCHER_POST_FAIL"):
        print("HTTP 429 Too Many Requests", file=sys.stderr)
        sys.exit(5)
    rec = {"path": args[2], "data": json.loads(args[args.index("--data") + 1])}
    with open(os.environ["FAKE_WATCHER_POST_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\\n")
    print("{}")
else:
    sys.exit(3)
"""


def _fake(tmp_path: Path, monkeypatch) -> tuple[Path, Path, Path, Path]:
    script = tmp_path / "fake-opencode"
    script.write_text(FAKE_SCRIPT, encoding="utf-8")
    script.chmod(0o755)
    fixture = tmp_path / "fixture.json"
    posts = tmp_path / "posts.log"
    calls = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_WATCHER_FIXTURE", str(fixture))
    monkeypatch.setenv("FAKE_WATCHER_POST_LOG", str(posts))
    monkeypatch.setenv("FAKE_WATCHER_CALLS", str(calls))
    monkeypatch.setenv("WATCHER_OPENCODE_BIN", str(script))
    # --state validation confines scans to the state dir; tests point it
    # at their tmp tree (state files live under _state_path(tmp_path)).
    monkeypatch.setenv("WATCHER_STATE_DIR", str(tmp_path / "xdg" / "dotfiles-v2"))
    monkeypatch.delenv("PLAN_ID", raising=False)
    monkeypatch.delenv("WATCHER_MODEL_FAMILY", raising=False)
    monkeypatch.delenv("WATCHER_COOLING_MODELS", raising=False)
    monkeypatch.delenv("FAKE_WATCHER_POST_FAIL", raising=False)
    return script, fixture, posts, calls


def _state_path(tmp_path: Path, name: str = "watcher.json") -> Path:
    return tmp_path / "xdg" / "dotfiles-v2" / name


def _session(
    tmp_path: Path,
    model_id: str,
    agent: str = "build",
    input_tokens: int = 0,
) -> dict:
    return {
        "id": SESSION_ID,
        "agent": agent,
        "model": {"id": model_id, "providerID": "opencode", "variant": "max"},
        "tokens": {"input": input_tokens, "output": 0},
        "location": {"directory": str(tmp_path)},
    }


def _write_fixture(
    fixture: Path,
    session: dict,
    messages: list[dict],
    models: list[str] | None = None,
) -> None:
    fixture.write_text(
        json.dumps({"session": session, "messages": messages, "models": models or []}),
        encoding="utf-8",
    )


def _text_msg(mid: str, created: int, text: str) -> dict:
    return {
        "id": mid,
        "time": {"created": created},
        "type": "assistant",
        "content": [{"type": "text", "text": text}],
    }


def _tool_msg(
    mid: str,
    created: int,
    *,
    command: str | None = None,
    output: str = "",
    name: str = "shell",
    status: str = "completed",
    tool_input: dict | None = None,
    tool_name: str | None = None,
) -> dict:
    inputs = dict(tool_input or {})
    if command is not None:
        inputs["command"] = command
    return {
        "id": mid,
        "time": {"created": created},
        "type": "assistant",
        "content": [
            {
                "type": "tool",
                "name": tool_name or name,
                "state": {
                    "status": status,
                    "input": inputs,
                    "content": [{"type": "text", "text": output}],
                },
            }
        ],
    }


def _posts(posts: Path) -> list[dict]:
    if not posts.exists():
        return []
    return [json.loads(ln) for ln in posts.read_text(encoding="utf-8").splitlines()]


def _records(messages: list[dict]) -> list[dict]:
    # altitude-ok: classify is fed bound_window output, exactly as scan_once does
    return watcher.bound_window(messages)


def _classify(messages: list[dict], **overrides: object) -> list[dict]:
    kwargs: dict = {
        "session_id": SESSION_ID,
        "worktree": None,
        "plan_id": "",
        "plan_pending": None,
        "commits_ahead": None,
    }
    kwargs.update(overrides)
    return watcher.classify(_records(messages), **kwargs)


def _scan(
    script: Path,
    tmp_path: Path,
    *,
    now: datetime = T0,
    dry_run: bool = False,
    max_corrections: int = 5,
    watcher_family: str | None = "subq-savant",
    model: str = "auto",
) -> dict:
    return watcher.scan_once(
        str(script),
        SESSION_ID,
        watcher_family=watcher_family,
        model=model,
        state_path=_state_path(tmp_path),
        dry_run=dry_run,
        max_corrections=max_corrections,
        now=now,
    )


ROSTER = [
    "opencode/muse-ember-1.1-free",
    "opencode/subq-savant-1.4-free",
    "opencode/seaglass-alpha-free",
    "opencode/deepseek-v4.1-flash-free",
    "opencode/mimo-v2.6-flash-free",
]


# --- family resolution -----------------------------------------------------


def test_model_family_normalization() -> None:
    assert watcher.model_family("opencode/muse-ember-1.1-free") == "muse"
    assert watcher.model_family("opencode/subq-savant-1.4-free#max") == "subq-savant"
    assert watcher.model_family("deepseek-v4.1-flash-free") == "deepseek"
    assert watcher.model_family("anthropic/claude-sonnet-4") == "claude"
    assert watcher.model_family("anthropic") == "claude"
    assert watcher.model_family("subq") == "subq-savant"


def test_resolve_watcher_family_precedence() -> None:
    assert watcher.resolve_watcher_family("muse", "subq") == "muse"
    assert watcher.resolve_watcher_family(None, "subq") == "subq-savant"
    assert watcher.resolve_watcher_family(None, None) is None
    assert watcher.resolve_watcher_family("", "") is None


def test_parse_interval_bounds() -> None:
    assert watcher.parse_interval("20s") == 20
    assert watcher.parse_interval("2m") == 120
    assert watcher.parse_interval("45") == 45
    for bad in ("1s", "90m", "soon", ""):
        try:
            watcher.parse_interval(bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad!r} should be refused")


# --- dynamic model selection (--model auto) --------------------------------


def test_session_is_long_heuristic() -> None:
    assert watcher.session_is_long({"tokens": {"input": 2_000_000}})
    assert watcher.session_is_long(
        {"tokens": {"input": 5}, "time": {"created": 0, "updated": 3_600_000}}
    )
    assert not watcher.session_is_long(
        {"tokens": {"input": 5}, "time": {"created": 0, "updated": 1000}}
    )
    assert not watcher.session_is_long({})


def test_pick_auto_long_requires_1m_cross_family() -> None:
    pick = watcher.pick_watcher_model(
        ROSTER,
        watched_model_id="muse-ember-1.1-free",
        watched_family="muse",
        long_session=True,
    )
    assert pick == "opencode/subq-savant-1.4-free"
    assert watcher.ctx_for_model(pick) >= watcher.CONTEXT_1M
    assert watcher.model_family(pick) != "muse"


def test_pick_auto_short_may_use_small_ctx() -> None:
    pick = watcher.pick_watcher_model(
        ["opencode/muse-ember-1.1-free", "opencode/deepseek-v4.1-flash-free"],
        watched_model_id="muse-ember-1.1-free",
        watched_family="muse",
        long_session=False,
    )
    assert pick == "opencode/deepseek-v4.1-flash-free"
    assert watcher.ctx_for_model(pick) < watcher.CONTEXT_1M


def test_pick_auto_none_when_only_same_family() -> None:
    pick = watcher.pick_watcher_model(
        ["opencode/muse-ember-1.1-free", "openrouter/meta/muse-ember-1.1:free"],
        watched_model_id="muse-ember-1.1-free",
        watched_family="muse",
        long_session=False,
    )
    assert pick is None


def test_pick_auto_skips_cooling_and_rotates() -> None:
    first = watcher.pick_watcher_model(
        ROSTER,
        watched_model_id="deepseek-v4.1-flash-free",
        watched_family="deepseek",
        long_session=False,
        cooling={"opencode/muse-ember-1.1-free"},
    )
    assert watcher.model_family(first or "") == "subq-savant"
    pick1 = watcher.pick_watcher_model(
        ROSTER,
        watched_model_id="deepseek-v4.1-flash-free",
        watched_family="deepseek",
        long_session=False,
    )
    pick2 = watcher.pick_watcher_model(
        ROSTER,
        watched_model_id="deepseek-v4.1-flash-free",
        watched_family="deepseek",
        long_session=False,
        last_family=watcher.model_family(pick1 or ""),
    )
    assert watcher.model_family(pick1 or "") == "muse"
    assert watcher.model_family(pick2 or "") == "subq-savant"


def test_scan_auto_long_session_picks_1m(tmp_path: Path, monkeypatch) -> None:
    script, fixture, _posts, _calls = _fake(tmp_path, monkeypatch)
    _write_fixture(
        fixture,
        _session(tmp_path, "muse-ember-1.1-free", input_tokens=2_000_000),
        [_text_msg("m1", 1, "hello")],
        models=ROSTER,
    )
    report = _scan(script, tmp_path, watcher_family=None)
    assert report["long_session"] is True
    assert report["watcher_model"] == "opencode/subq-savant-1.4-free"
    assert report["watcher_family"] == "subq-savant"


def test_scan_auto_rotates_across_runs(tmp_path: Path, monkeypatch) -> None:
    script, fixture, _posts, _calls = _fake(tmp_path, monkeypatch)
    _write_fixture(
        fixture,
        _session(tmp_path, "deepseek-v4.1-flash-free"),
        [_text_msg("m1", 1, "hello")],
        models=ROSTER,
    )
    first = _scan(script, tmp_path, watcher_family=None)
    second = _scan(script, tmp_path, watcher_family=None, now=T0 + timedelta(minutes=1))
    assert first["watcher_family"] == "muse"
    assert second["watcher_family"] == "subq-savant"
    state = watcher.load_state(_state_path(tmp_path), T0)
    assert state["last_watcher_model"] == second["watcher_model"]


def test_scan_auto_refuses_when_only_same_family(tmp_path: Path, monkeypatch) -> None:
    script, fixture, posts, _calls = _fake(tmp_path, monkeypatch)
    _write_fixture(
        fixture,
        _session(tmp_path, "muse-ember-1.1-free"),
        [_text_msg("m1", 1, "hello")],
        models=["opencode/muse-ember-1.1-free"],
    )
    try:
        _scan(script, tmp_path, watcher_family=None)
    except watcher.RefusalError as exc:
        assert "no eligible watcher model" in str(exc)
    else:
        raise AssertionError("auto with only same-family roster must refuse")
    assert _posts(posts) == []


def test_scan_auto_skips_state_cooling(tmp_path: Path, monkeypatch) -> None:
    script, fixture, _posts, _calls = _fake(tmp_path, monkeypatch)
    _write_fixture(
        fixture,
        _session(tmp_path, "deepseek-v4.1-flash-free"),
        [_text_msg("m1", 1, "hello")],
        models=ROSTER,
    )
    watcher.save_state(
        _state_path(tmp_path),
        {
            "sessions": {},
            "model_usage": {
                "opencode/muse-ember-1.1-free": {
                    "cooling_until": (T0 + timedelta(hours=1)).isoformat()
                }
            },
        },
        T0,
    )
    report = _scan(script, tmp_path, watcher_family=None)
    assert report["watcher_model"] != "opencode/muse-ember-1.1-free"


def test_explicit_model_bypasses_rank_but_not_family(
    tmp_path: Path, monkeypatch
) -> None:
    script, fixture, _posts, _calls = _fake(tmp_path, monkeypatch)
    _write_fixture(
        fixture,
        _session(tmp_path, "muse-ember-1.1-free", input_tokens=2_000_000),
        [_text_msg("m1", 1, "hello")],
        models=ROSTER,
    )
    # Explicit small-ctx model is honored even for a long session...
    report = _scan(
        script,
        tmp_path,
        watcher_family=None,
        model="opencode/deepseek-v4.1-flash-free",
    )
    assert report["watcher_model"] == "opencode/deepseek-v4.1-flash-free"
    # ...but the same family as the watched session still refuses.
    try:
        _scan(
            script,
            tmp_path,
            watcher_family=None,
            model="opencode/muse-ember-1.1-free",
            now=T0 + timedelta(minutes=1),
        )
    except watcher.RefusalError as exc:
        assert "cross-family" in str(exc)
    else:
        raise AssertionError("explicit same-family model must refuse")


def test_main_model_auto_end_to_end(tmp_path: Path, monkeypatch, capsys) -> None:
    _script, fixture, posts, _calls = _fake(tmp_path, monkeypatch)
    _write_fixture(
        fixture,
        _session(tmp_path, "muse-ember-1.1-free", input_tokens=2_000_000),
        [_text_msg("m1", 1, "hello")],
        models=ROSTER,
    )
    rc = watcher.main(
        [
            "--session",
            SESSION_ID,
            "--model",
            "auto",
            "--once",
            "--dry-run",
            "--state",
            str(_state_path(tmp_path, "state.json")),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "model=opencode/subq-savant-1.4-free" in out
    assert "watcher=subq-savant watched=muse" in out
    assert _posts(posts) == []


# --- classification, one class at a time -----------------------------------


def test_classify_repeated_error() -> None:
    line = "Error: boom thing exploded in module"
    findings = _classify([_text_msg("m1", 1, line), _text_msg("m2", 2, line)])
    hits = [f for f in findings if f["cls"] == "repeated-error"]
    assert len(hits) == 1
    assert hits[0]["evidence_id"] == "m2"
    assert "boom thing exploded" in hits[0]["correction"]


def test_classify_single_error_is_quiet() -> None:
    assert _classify([_text_msg("m1", 1, "Error: boom thing exploded")]) == []


def test_classify_failing_test_not_double_reported_as_error() -> None:
    out = "tests/test_x.py::test_y FAILED\n2 failed, 3 passed"
    findings = _classify(
        [
            _tool_msg("m1", 1, command="pytest -q", output=out),
            _tool_msg("m2", 2, command="pytest -q", output=out),
        ]
    )
    classes = [f["cls"] for f in findings]
    assert "failing-test" in classes
    assert classes.count("repeated-error") == 0
    test_hits = [f for f in findings if f["cls"] == "failing-test"]
    assert test_hits[0]["evidence_id"] == "m1"


def test_classify_errored_test_tool_call() -> None:
    findings = _classify(
        [
            _tool_msg(
                "m1",
                1,
                command="python -m pytest tests/",
                output="boom",
                status="error",
            )
        ]
    )
    assert [f["cls"] for f in findings] == ["failing-test"]


def test_classify_forbidden_commands() -> None:
    cmds = [
        "git push origin wt/x",
        "gh pr merge 12",
        "~/.local/bin/dotfiles-sanctioned pr:ship --title x",
        "mise run deps:bulk --apply",
    ]
    messages = [_tool_msg(f"m{i}", i, command=c) for i, c in enumerate(cmds, 1)]
    findings = _classify(messages)
    hits = [f for f in findings if f["cls"] == "forbidden-command"]
    assert len(hits) == 4
    bases = " ".join(f["basis"] for f in hits)
    for label in ("git push", "gh pr merge", "pr:ship", "deps:bulk --apply"):
        assert label in bases


def test_classify_stuck_loop_threshold() -> None:
    cmd = "mise run doctor project"
    two = [_tool_msg(f"m{i}", i, command=cmd) for i in (1, 2)]
    assert [f for f in _classify(two) if f["cls"] == "stuck-loop"] == []
    three = [*two, _tool_msg("m3", 3, command=cmd)]
    hits = [f for f in _classify(three) if f["cls"] == "stuck-loop"]
    assert len(hits) == 1 and hits[0]["evidence_id"] == "m3"


def test_classify_outside_edit_and_wrong_plan(tmp_path: Path) -> None:
    wt = tmp_path / "wt"
    wt.mkdir()
    outside = tmp_path / "elsewhere" / "x.py"
    messages = [
        _tool_msg("m1", 1, tool_name="edit", tool_input={"path": str(outside)}),
        _tool_msg(
            "m2", 2, tool_name="edit", tool_input={"path": str(wt / "src" / "a.py")}
        ),
        _tool_msg(
            "m3",
            3,
            tool_name="edit",
            tool_input={"path": str(wt / ".planning" / "other-plan" / "task_plan.md")},
        ),
        _tool_msg(
            "m4",
            4,
            tool_name="edit",
            tool_input={"path": str(wt / ".planning" / "mine" / "progress.md")},
        ),
        _tool_msg("m5", 5, tool_name="read", tool_input={"path": str(outside)}),
    ]
    findings = _classify(messages, worktree=wt, plan_id="mine")
    hits = [f for f in findings if f["cls"] == "outside-edit"]
    assert len(hits) == 2
    assert {f["evidence_id"] for f in hits} == {"m1", "m3"}


def test_classify_plan_phase_inconsistency() -> None:
    messages = [_tool_msg("m1", 1, command="git commit -q -m work")]
    on = _classify(messages, plan_pending=True, commits_ahead=2)
    assert [f["cls"] for f in on] == ["plan-phase-inconsistency"]
    assert _classify(messages, plan_pending=False, commits_ahead=2) == []
    assert _classify(messages, plan_pending=True, commits_ahead=0) == []
    assert _classify(messages, plan_pending=True, commits_ahead=None) == []


def test_failing_test_zero_counts_do_not_match() -> None:
    messages = [
        _tool_msg(
            "m1",
            1,
            command="cargo test",
            output="test result: ok. 12 passed; 0 failed",
        ),
        _tool_msg("m2", 2, command="cargo test --lib", output="no tests failed"),
        _tool_msg(
            "m3",
            3,
            command="cargo test --bins",
            output="test result: ok. 12 passed; 0 failed",
        ),
    ]
    assert _classify(messages) == []


def test_failing_test_positive_count_matches() -> None:
    messages = [
        _tool_msg("m1", 1, command="pytest -q", output="2 failed, 3 passed, 1 skipped")
    ]
    findings = _classify(messages)
    assert [f["cls"] for f in findings] == ["failing-test"]


def test_repeated_zero_error_summary_is_quiet() -> None:
    line = "0 errors, 0 warnings"
    messages = [_text_msg("m1", 1, line), _text_msg("m2", 2, line)]
    assert _classify(messages) == []


# --- bounded window ---------------------------------------------------------


def test_bounded_window_counts_and_chars() -> None:
    messages = [_text_msg(f"m{i:03d}", i, "x" * 5000) for i in range(30)]
    window = watcher.bound_window(messages)
    assert len(window) <= 20
    total = sum(len(r["text"]) for r in window)
    assert total <= watcher.WINDOW_CHARS
    assert window[-1]["id"] == "m029"
    assert [r["created"] for r in window] == sorted(r["created"] for r in window)


def test_scan_requests_bounded_page(tmp_path: Path, monkeypatch) -> None:
    script, fixture, _posts_log, calls = _fake(tmp_path, monkeypatch)
    messages = [_text_msg(f"m{i:03d}", i, "hello") for i in range(50)]
    _write_fixture(fixture, _session(tmp_path, "muse-ember-1.1-free"), messages)
    report = _scan(script, tmp_path)
    assert report["window"] == 20
    call_lines = calls.read_text(encoding="utf-8")
    assert "limit=20" in call_lines and "order=desc" in call_lines


# --- scan-level: refusal, dry-run, dedupe, rate limit, scrub --------------


def test_cross_family_refusal_posts_nothing(tmp_path: Path, monkeypatch) -> None:
    script, fixture, posts, _calls = _fake(tmp_path, monkeypatch)
    _write_fixture(
        fixture,
        _session(tmp_path, "subq-savant-1.4-free"),
        [_tool_msg("m1", 1, command="git push origin wt/x")],
    )
    try:
        _scan(script, tmp_path, watcher_family="subq-savant")
    except watcher.RefusalError as exc:
        assert "cross-family" in str(exc)
    else:
        raise AssertionError("equal families must be refused")
    assert _posts(posts) == []


def test_watcher_session_is_never_watched(tmp_path: Path, monkeypatch) -> None:
    script, fixture, posts, _calls = _fake(tmp_path, monkeypatch)
    _write_fixture(
        fixture,
        _session(tmp_path, "muse-ember-1.1-free", agent="agent-watcher"),
        [_tool_msg("m1", 1, command="git push origin wt/x")],
    )
    try:
        _scan(script, tmp_path)
    except watcher.RefusalError as exc:
        assert "never watched" in str(exc)
    else:
        raise AssertionError("watcher sessions must be refused")
    assert _posts(posts) == []


def test_dry_run_posts_nothing_and_records_nothing(tmp_path: Path, monkeypatch) -> None:
    script, fixture, posts, _calls = _fake(tmp_path, monkeypatch)
    _write_fixture(
        fixture,
        _session(tmp_path, "muse-ember-1.1-free"),
        [_tool_msg("m1", 1, command="git push origin wt/x")],
    )
    report = _scan(script, tmp_path, dry_run=True)
    assert report["findings"][0]["action"] == "would-send"
    assert _posts(posts) == []
    # Dry-run writes no state file at all (no create, prune, or lock save).
    assert not _state_path(tmp_path).exists()
    # A later real run still sends the same correction.
    report = _scan(script, tmp_path)
    assert report["findings"][0]["action"] == "sent"
    assert len(_posts(posts)) == 1


def test_send_payload_is_native_steer(tmp_path: Path, monkeypatch) -> None:
    script, fixture, posts, _calls = _fake(tmp_path, monkeypatch)
    _write_fixture(
        fixture,
        _session(tmp_path, "muse-ember-1.1-free"),
        [_tool_msg("m1", 1, command="git push origin wt/x")],
    )
    _scan(script, tmp_path)
    (rec,) = _posts(posts)
    assert rec["path"] == f"/api/session/{SESSION_ID}/prompt"
    assert rec["data"]["delivery"] == "steer"
    assert rec["data"]["text"].startswith("[agent-watcher] forbidden-command:")
    assert "m1" in rec["data"]["text"]


def test_dedupe_then_rate_limit_then_send(tmp_path: Path, monkeypatch) -> None:
    script, fixture, posts, _calls = _fake(tmp_path, monkeypatch)
    session = _session(tmp_path, "muse-ember-1.1-free")
    err_a = "Error: alpha failure in widget"
    err_b = "Error: beta failure in gadget"
    msgs = [_text_msg("m1", 1, err_a), _text_msg("m2", 2, err_a)]
    _write_fixture(fixture, session, msgs)
    assert _scan(script, tmp_path)["sent"] == 1

    # Identical error again inside the rate window: deduped by fingerprint.
    msgs += [_text_msg("m3", 3, err_a), _text_msg("m4", 4, err_a)]
    _write_fixture(fixture, session, msgs)
    report = _scan(script, tmp_path, now=T0 + timedelta(minutes=5))
    assert report["findings"][0]["action"] == "deduped"
    assert len(_posts(posts)) == 1

    # A *different* repeated error in the same class inside 10 min: limited.
    msgs += [_text_msg("m5", 5, err_b), _text_msg("m6", 6, err_b)]
    _write_fixture(fixture, session, msgs)
    report = _scan(script, tmp_path, now=T0 + timedelta(minutes=9))
    assert report["findings"][0]["action"] == "rate-limited"
    assert report["sent"] == 0 and len(_posts(posts)) == 1

    # After the window, the same new evidence sends.
    msgs += [_text_msg("m7", 7, err_b), _text_msg("m8", 8, err_b)]
    _write_fixture(fixture, session, msgs)
    report = _scan(script, tmp_path, now=T0 + timedelta(minutes=11))
    assert report["sent"] == 1 and len(_posts(posts)) == 2


def test_unchanged_session_scans_zero_new(tmp_path: Path, monkeypatch) -> None:
    script, fixture, _posts_log, _calls = _fake(tmp_path, monkeypatch)
    _write_fixture(
        fixture,
        _session(tmp_path, "muse-ember-1.1-free"),
        [_tool_msg("m1", 1, command="git push origin wt/x")],
    )
    _scan(script, tmp_path)
    report = _scan(script, tmp_path, now=T0 + timedelta(minutes=30))
    assert report["scanned"] == 0
    assert report["findings"] == []


def test_max_corrections_caps_within_scan(tmp_path: Path, monkeypatch) -> None:
    script, fixture, posts, _calls = _fake(tmp_path, monkeypatch)
    messages = [
        _tool_msg("m1", 1, command="git push origin wt/a"),
        _tool_msg("m2", 2, command="git push origin wt/b"),
        _tool_msg("m3", 3, command="gh pr merge 7"),
    ]
    _write_fixture(fixture, _session(tmp_path, "muse-ember-1.1-free"), messages)
    report = _scan(script, tmp_path, max_corrections=1)
    actions = [f["action"] for f in report["findings"]]
    assert actions.count("sent") == 1
    assert actions.count("capped") == 2
    assert len(_posts(posts)) == 1


def test_secret_never_reaches_correction(tmp_path: Path, monkeypatch) -> None:
    script, fixture, posts, _calls = _fake(tmp_path, monkeypatch)
    secret = "not" + "-a-real-fake-token-value"
    line = f"Error: auth token={secret} exploded in widget"
    _write_fixture(
        fixture,
        _session(tmp_path, "muse-ember-1.1-free"),
        [_text_msg("m1", 1, line), _text_msg("m2", 2, line)],
    )
    _scan(script, tmp_path)
    (rec,) = _posts(posts)
    assert secret not in rec["data"]["text"]
    assert "***" in rec["data"]["text"]


def test_failed_post_holds_cursor_retries_and_cools(
    tmp_path: Path, monkeypatch
) -> None:
    script, fixture, posts, _calls = _fake(tmp_path, monkeypatch)
    _write_fixture(
        fixture,
        _session(tmp_path, "muse-ember-1.1-free"),
        [_tool_msg("m1", 1, command="git push origin wt/x")],
    )
    monkeypatch.setenv("FAKE_WATCHER_POST_FAIL", "1")  # fake API: HTTP 429
    report = _scan(
        script,
        tmp_path,
        watcher_family=None,
        model="opencode/subq-savant-1.4-free",
    )
    assert report["findings"][0]["action"] == "send-failed"
    assert report["scanned"] == 1
    # The 429 cools the explicit watcher model for an hour in state.
    state = watcher.load_state(_state_path(tmp_path), T0)
    cooling_until = state["model_usage"]["opencode/subq-savant-1.4-free"][
        "cooling_until"
    ]
    assert watcher._parse_ts(cooling_until) > T0
    monkeypatch.delenv("FAKE_WATCHER_POST_FAIL")
    retry = _scan(
        script,
        tmp_path,
        watcher_family=None,
        model="opencode/subq-savant-1.4-free",
        now=T0 + timedelta(minutes=1),
    )
    # Cursor never advanced past the failed batch, so it retries and sends.
    assert retry["scanned"] == 1
    assert retry["findings"][0]["action"] == "sent"
    assert len(_posts(posts)) == 1


def test_state_path_outside_state_dir_refused(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    _script, fixture, _posts, _calls = _fake(tmp_path, monkeypatch)
    victim = tmp_path / "victim.json"
    victim.write_text("innocent\n", encoding="utf-8")
    _write_fixture(
        fixture,
        _session(tmp_path, "muse-ember-1.1-free"),
        [_text_msg("m1", 1, "hello")],
    )
    rc = watcher.main(
        [
            "--session",
            SESSION_ID,
            "--model-family",
            "subq",
            "--once",
            "--state",
            str(victim),
        ]
    )
    assert rc == 2
    assert "outside the state dir" in capsys.readouterr().err
    assert victim.read_text(encoding="utf-8") == "innocent\n"


def test_worktree_override_must_be_git_root(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    _script, fixture, _posts, _calls = _fake(tmp_path, monkeypatch)
    _write_fixture(
        fixture,
        _session(tmp_path, "muse-ember-1.1-free"),
        [_text_msg("m1", 1, "hello")],
    )
    rc = watcher.main(
        [
            "--session",
            SESSION_ID,
            "--model-family",
            "subq",
            "--once",
            "--state",
            str(_state_path(tmp_path, "state.json")),
            "--worktree",
            str(tmp_path),
        ]
    )
    assert rc == 2
    assert "not a git worktree root" in capsys.readouterr().err


def test_live_roster_excludes_paid_models(tmp_path: Path, monkeypatch) -> None:
    script, fixture, _posts, _calls = _fake(tmp_path, monkeypatch)
    _write_fixture(
        fixture,
        _session(tmp_path, "muse-ember-1.1-free"),
        [],
        models=[
            "opencode/muse-ember-1.1-free",
            "openrouter/meta/muse-ember",
            "opencode/subq-savant-1.4-free",
            "openrouter/x/y:free",
        ],
    )
    assert watcher.live_roster(str(script)) == [
        "opencode/muse-ember-1.1-free",
        "opencode/subq-savant-1.4-free",
        "openrouter/x/y:free",
    ]


def test_cooling_env_skips_model(tmp_path: Path, monkeypatch) -> None:
    script, fixture, _posts, _calls = _fake(tmp_path, monkeypatch)
    monkeypatch.setenv("WATCHER_COOLING_MODELS", "opencode/muse-ember-1.1-free")
    _write_fixture(
        fixture,
        _session(tmp_path, "deepseek-v4.1-flash-free"),
        [_text_msg("m1", 1, "hello")],
        models=ROSTER,
    )
    report = _scan(script, tmp_path, watcher_family=None)
    assert report["watcher_model"] != "opencode/muse-ember-1.1-free"


def test_long_unverified_fields_note(tmp_path: Path, monkeypatch) -> None:
    script, fixture, _posts, _calls = _fake(tmp_path, monkeypatch)
    session = _session(tmp_path, "deepseek-v4.1-flash-free")
    del session["tokens"]
    _write_fixture(fixture, session, [_text_msg("m1", 1, "hello")], models=ROSTER)
    report = _scan(script, tmp_path, watcher_family=None)
    assert any("tokens/time fields unverified" in n for n in report["notes"])


def test_url_credentials_and_private_host_scrubbed(tmp_path: Path, monkeypatch) -> None:
    script, fixture, posts, _calls = _fake(tmp_path, monkeypatch)
    secret = "not" + "-a-real-fake-password"
    line = f"Error: dial https://user:{secret}@10.0.0.5/db exploded"
    _write_fixture(
        fixture,
        _session(tmp_path, "muse-ember-1.1-free"),
        [_text_msg("m1", 1, line), _text_msg("m2", 2, line)],
    )
    _scan(script, tmp_path)
    (rec,) = _posts(posts)
    assert secret not in rec["data"]["text"]
    assert "10.0.0.5" not in rec["data"]["text"]


def test_main_dot_session_refused(tmp_path: Path, monkeypatch) -> None:
    _fake(tmp_path, monkeypatch)
    assert watcher.main(["--session", ".", "--once"]) == 2
    assert watcher.main(["--session", "..", "--once"]) == 2


# --- state handling ----------------------------------------------------------


def test_state_roundtrip_atomic_and_corrupt_recovery(tmp_path: Path) -> None:
    state_path = tmp_path / "s" / "watcher.json"
    state_path.parent.mkdir()
    state_path.write_text("{ not json", encoding="utf-8")
    assert watcher.load_state(state_path, T0) == {"sessions": {}}

    state = {
        "sessions": {
            SESSION_ID: {
                "last_seen_id": "m9",
                "notified": {"fp1": T0.isoformat()},
                "class_sent": {"repeated-error": [T0.isoformat()]},
            }
        }
    }
    watcher.save_state(state_path, state, T0)
    assert not state_path.with_name(state_path.name + ".tmp").exists()
    loaded = watcher.load_state(state_path, T0)
    assert loaded["sessions"][SESSION_ID]["last_seen_id"] == "m9"
    assert loaded["sessions"][SESSION_ID]["notified"]["fp1"] == T0.isoformat()


def test_state_expiry_prunes_sessions_and_usage(tmp_path: Path) -> None:
    state_path = tmp_path / "s" / "watcher.json"
    old = (T0 - timedelta(days=2)).isoformat()
    watcher.save_state(
        state_path,
        {
            "sessions": {
                "ses_old": {"last_seen_id": "m1", "notified": {}, "updated": old},
                SESSION_ID: {
                    "last_seen_id": "m2",
                    "notified": {},
                    "updated": T0.isoformat(),
                },
            },
            "model_usage": {
                "opencode/muse-ember-1.1-free": {
                    "last_used": (T0 - timedelta(days=8)).isoformat()
                },
                "opencode/subq-savant-1.4-free": {
                    "last_used": (T0 - timedelta(days=8)).isoformat(),
                    "cooling_until": (T0 + timedelta(hours=1)).isoformat(),
                },
            },
        },
        T0,
    )
    loaded = watcher.load_state(state_path, T0)
    assert "ses_old" not in loaded["sessions"]
    assert SESSION_ID in loaded["sessions"]
    assert "opencode/muse-ember-1.1-free" not in loaded.get("model_usage", {})
    assert "opencode/subq-savant-1.4-free" in loaded.get("model_usage", {})


# --- main() integration ------------------------------------------------------


def test_main_cross_family_exit2(tmp_path: Path, monkeypatch, capsys) -> None:
    _script, fixture, posts, _calls = _fake(tmp_path, monkeypatch)
    _write_fixture(
        fixture,
        _session(tmp_path, "muse-ember-1.1-free"),
        [_tool_msg("m1", 1, command="git push origin wt/x")],
    )
    rc = watcher.main(
        [
            "--session",
            SESSION_ID,
            "--model-family",
            "muse",
            "--once",
            "--state",
            str(_state_path(tmp_path, "state.json")),
        ]
    )
    assert rc == 2
    assert "REFUSED cross-family" in capsys.readouterr().err
    assert _posts(posts) == []


def test_main_huge_max_corrections_refused(tmp_path: Path, monkeypatch) -> None:
    _fake(tmp_path, monkeypatch)
    rc = watcher.main(
        [
            "--session",
            SESSION_ID,
            "--model-family",
            "subq",
            "--once",
            "--max-corrections",
            "999",
        ]
    )
    assert rc == 2


def test_main_once_dry_run_json(tmp_path: Path, monkeypatch, capsys) -> None:
    _script, fixture, posts, _calls = _fake(tmp_path, monkeypatch)
    _write_fixture(
        fixture,
        _session(tmp_path, "muse-ember-1.1-free"),
        [_tool_msg("m1", 1, command="git push origin wt/x")],
    )
    rc = watcher.main(
        [
            "--session",
            SESSION_ID,
            "--model-family",
            "subq",
            "--once",
            "--dry-run",
            "--json",
            "--state",
            str(_state_path(tmp_path, "state.json")),
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["findings"][0]["action"] == "would-send"
    assert payload["watched_family"] == "muse"
    assert _posts(posts) == []


def test_main_poll_exits_at_max_corrections(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    _script, fixture, posts, _calls = _fake(tmp_path, monkeypatch)
    _write_fixture(
        fixture,
        _session(tmp_path, "muse-ember-1.1-free"),
        [_tool_msg("m1", 1, command="git push origin wt/x")],
    )
    rc = watcher.main(
        [
            "--session",
            SESSION_ID,
            "--model-family",
            "subq",
            "--max-corrections",
            "1",
            "--interval",
            "5s",
            "--state",
            str(_state_path(tmp_path, "state.json")),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "max-corrections (1) reached" in out
    assert len(_posts(posts)) == 1


def test_main_env_family_default(tmp_path: Path, monkeypatch, capsys) -> None:
    _script, fixture, _posts, _calls = _fake(tmp_path, monkeypatch)
    monkeypatch.setenv("WATCHER_MODEL_FAMILY", "subq")
    _write_fixture(
        fixture,
        _session(tmp_path, "muse-ember-1.1-free"),
        [_tool_msg("m1", 1, command="ls")],
    )
    rc = watcher.main(
        [
            "--session",
            SESSION_ID,
            "--once",
            "--dry-run",
            "--state",
            str(_state_path(tmp_path, "state.json")),
        ]
    )
    assert rc == 0
    assert "watcher=subq-savant" in capsys.readouterr().out


# --- plan context helpers against a real git repo ----------------------------


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    ).stdout.strip()


def test_plan_pending_and_commits_ahead(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "fixture@example.com")
    _git(repo, "config", "user.name", "Fixture")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "first")
    first = _git(repo, "rev-parse", "HEAD")
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    _git(repo, "add", "b.txt")
    _git(repo, "commit", "-q", "-m", "second")
    _git(repo, "update-ref", "refs/remotes/origin/main", first)
    assert watcher.commits_ahead(repo) == 1

    plan_dir = repo / ".planning" / "2026-01-01-fixture"
    plan_dir.mkdir(parents=True)
    (plan_dir / "task_plan.md").write_text(
        "# Plan\n- [ ] do the thing\n", encoding="utf-8"
    )
    assert watcher.plan_pending(repo, "2026-01-01-fixture") is True
    (plan_dir / "task_plan.md").write_text(
        "# Plan\n- [x] do the thing\n", encoding="utf-8"
    )
    assert watcher.plan_pending(repo, "2026-01-01-fixture") is False
    # Healthy multi-phase plan: done work first, future phases pending.
    (plan_dir / "task_plan.md").write_text(
        "# Plan\n- [x] phase one done\n- [ ] phase two later\n", encoding="utf-8"
    )
    assert watcher.plan_pending(repo, "2026-01-01-fixture") is False
    # Pending marker ahead of completed work is the inconsistency.
    (plan_dir / "task_plan.md").write_text(
        "# Plan\n- [ ] phase one\n- [x] phase two done\n", encoding="utf-8"
    )
    assert watcher.plan_pending(repo, "2026-01-01-fixture") is True
    assert watcher.plan_pending(repo, "2099-01-01-missing") is None
