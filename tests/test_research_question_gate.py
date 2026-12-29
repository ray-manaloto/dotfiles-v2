"""Unit tests for the cross-harness research-before-questions PreToolUse hook (#1706)."""

from __future__ import annotations

import concurrent.futures
import importlib.util
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / "unix/home/.gemini/config/hooks/research-question-gate.py"
CLAUDE_DCG_HOOKS = REPO / "unix/home/.config/mise/assets/claude/dcg-hooks.json"
CODEX_DCG_HOOKS = REPO / "unix/home/.config/mise/assets/codex/dcg-hooks.json"

ALL_ROUTES = (
    "decisions",
    "local",
    "history",
    "openwiki",
    "ctx7",
    "exa",
    "firecrawl",
    "last30days",
    "github",
)


def _valid_research(
    *,
    overrides: dict[str, dict[str, Any]] | None = None,
    drop: tuple[str, ...] = (),
    extras: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    overrides = overrides or {}
    entries: list[dict[str, Any]] = []
    for route in ALL_ROUTES:
        if route in drop:
            continue
        base: dict[str, Any] = {
            "route": route,
            "query": f"query for {route} hook",
            "result": "used" if route in {"decisions", "local"} else "no-hit",
            "note": "",
        }
        base.update(overrides.get(route, {}))
        entries.append(base)
    if extras:
        entries.extend(extras)
    return entries


def _env(state_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "HOME": str(state_dir / "fake-home"),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "RESEARCH_GATE_STATE_DIR": str(state_dir),
    }
    if extra:
        env.update(extra)
    return env


def _run_cli(
    args: list[str],
    state_dir: Path,
    *,
    stdin_text: str = "",
    hook_path: Path = HOOK,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/usr/bin/python3", "-I", "-B", str(hook_path), *args],
        input=stdin_text,
        text=True,
        capture_output=True,
        env=_env(state_dir, extra_env),
        timeout=20,
        check=False,
    )


def _record_research(
    state_dir: Path,
    *,
    harness: str,
    session: str,
    topic: str,
    research: list[dict[str, Any]],
    question_sha256: str | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [
        "--record",
        "--harness",
        harness,
        "--session",
        session,
        "--topic",
        topic,
        "--file",
        "-",
    ]
    if question_sha256 is not None:
        cmd.extend(["--question-sha256", question_sha256])
    return _run_cli(cmd, state_dir, stdin_text=json.dumps({"research": research}))


def _question_payload(
    harness: str,
    session: str,
    question: str,
    *,
    header: str = "Cache",
    options: list[str] | None = None,
    tool_name: str | None = None,
) -> str:
    opts = options or ["Option A (Recommended)", "Option B"]
    if harness == "claude":
        return json.dumps(
            {
                "session_id": session,
                "hook_event_name": "PreToolUse",
                "tool_name": tool_name or "AskUserQuestion",
                "tool_input": {
                    "questions": [
                        {
                            "question": question,
                            "header": header,
                            "options": [
                                {"label": o, "description": "tradeoff"} for o in opts
                            ],
                            "multiSelect": False,
                        }
                    ]
                },
            }
        )
    if harness == "codex":
        return json.dumps(
            {
                "session_id": session,
                "turn_id": "turn-1",
                "hook_event_name": "PreToolUse",
                "tool_name": tool_name or "request_user_input",
                "tool_input": {
                    "questions": [
                        {
                            "id": "q1",
                            "header": header,
                            "question": question,
                            "options": [
                                {"label": o, "description": "tradeoff"} for o in opts
                            ],
                        }
                    ]
                },
            }
        )
    return json.dumps(
        {
            "conversationId": session,
            "toolCall": {
                "name": tool_name or "ask_question",
                "args": {
                    "questions": [
                        {
                            "question": question,
                            "options": [f"{o} — Pros: fast | Cons: cost" for o in opts],
                        }
                    ]
                },
            },
        }
    )


def _is_denied(harness: str, stdout: str) -> tuple[bool, str]:
    data = json.loads(stdout)
    if harness == "agy":
        return data.get("decision") == "deny", str(data.get("reason", ""))
    out = data.get("hookSpecificOutput")
    if isinstance(out, dict):
        # Must NEVER emit permissionDecision == "allow" (would bypass approval prompts).
        assert out.get("permissionDecision") != "allow"
        if out.get("permissionDecision") == "deny":
            return True, str(out.get("permissionDecisionReason", ""))
    return False, ""


def _is_allowed(harness: str, stdout: str) -> bool:
    data = json.loads(stdout)
    if harness == "agy":
        return data == {"decision": "allow"}
    return data == {}


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("research_question_gate", HOOK)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _stats(state_dir: Path, days: int = 7) -> dict[str, Any]:
    proc = _run_cli(["--stats", "--days", str(days), "--json"], state_dir)
    assert proc.returncode == 0, proc.stderr
    return dict(json.loads(proc.stdout))


@pytest.mark.parametrize(
    ("harness", "tool_name"),
    [
        ("claude", "AskUserQuestion"),
        ("codex", "request_user_input"),
        ("codex", "request_user_input_async"),
        ("agy", "ask_question"),
    ],
)
def test_missing_receipt_refused_with_fix_instructions(
    tmp_path: Path, harness: str, tool_name: str
) -> None:
    payload = _question_payload(
        harness,
        "sess-missing-1",
        "Which cache eviction policy should the daemon use?",
        tool_name=tool_name,
    )
    proc = _run_cli(["--harness", harness], tmp_path, stdin_text=payload)
    assert proc.returncode == 0, proc.stderr
    denied, reason = _is_denied(harness, proc.stdout)
    assert denied, proc.stdout
    assert "--record" in reason
    assert "--exception" in reason
    assert f"--harness {harness}" in reason
    assert "--session sess-missing-1" in reason
    assert str(tmp_path) not in reason
    assert "/home/" not in reason
    assert "/Users/" not in reason

    stats = _stats(tmp_path)
    assert stats["refusals"] == 1
    assert stats["by_harness"][harness] == 1


@pytest.mark.parametrize("harness", ["claude", "codex", "agy"])
def test_receipt_for_other_topic_is_refused(tmp_path: Path, harness: str) -> None:
    rec = _record_research(
        tmp_path,
        harness=harness,
        session="sess-topic-1",
        topic="docker buildkit cache prune",
        research=_valid_research(),
    )
    assert rec.returncode == 0, rec.stderr

    payload = _question_payload(
        harness,
        "sess-topic-1",
        "Which TLS cipher suite should the SSH bastion accept?",
        header="TLS",
    )
    proc = _run_cli(["--harness", harness], tmp_path, stdin_text=payload)
    assert proc.returncode == 0, proc.stderr
    denied, reason = _is_denied(harness, proc.stdout)
    assert denied, proc.stdout
    assert "topic" in reason.lower()


@pytest.mark.parametrize("harness", ["claude", "codex", "agy"])
def test_matching_receipt_allows_without_approving_and_is_single_use(
    tmp_path: Path, harness: str
) -> None:
    q1 = "Which cache eviction policy should the daemon use?"
    q2 = "Should the daemon purge cache entries during shutdown?"
    rec = _record_research(
        tmp_path,
        harness=harness,
        session="sess-use-1",
        topic="daemon cache eviction policy",
        research=_valid_research(),
    )
    assert rec.returncode == 0, rec.stderr

    # First call passes.
    p1 = _run_cli(
        ["--harness", harness],
        tmp_path,
        stdin_text=_question_payload(harness, "sess-use-1", q1),
    )
    assert p1.returncode == 0, p1.stderr
    assert _is_allowed(harness, p1.stdout), p1.stdout

    # Formatting-only retry of the exact same question text is still allowed (up to 2 retries).
    retry_payload = _question_payload(
        harness,
        "sess-use-1",
        q1,
        options=["Keep LRU (Recommended)", "Use LFU"],
    )
    p_retry = _run_cli(["--harness", harness], tmp_path, stdin_text=retry_payload)
    assert p_retry.returncode == 0, p_retry.stderr
    assert _is_allowed(harness, p_retry.stdout), p_retry.stdout

    # Third retry exceeds MAX_SAME_QUESTION_RETRIES (2) and is refused.
    p_retry2 = _run_cli(["--harness", harness], tmp_path, stdin_text=retry_payload)
    assert _is_allowed(harness, p_retry2.stdout), p_retry2.stdout
    p_retry3 = _run_cli(["--harness", harness], tmp_path, stdin_text=retry_payload)
    denied_retry, reason_retry = _is_denied(harness, p_retry3.stdout)
    assert denied_retry and "consumed" in reason_retry.lower()

    # Different question on similar topic is refused as already consumed.
    p2 = _run_cli(
        ["--harness", harness],
        tmp_path,
        stdin_text=_question_payload(harness, "sess-use-1", q2),
    )
    assert p2.returncode == 0, p2.stderr
    denied, reason = _is_denied(harness, p2.stdout)
    assert denied and "consumed" in reason.lower()


def test_question_sha256_binding_enforces_exact_question(tmp_path: Path) -> None:
    mod = _load_module()
    q_match = "Should we enable strict TLS verification for proxy probes?"
    q_other = "Should we relax TLS verification for proxy probes?"
    digest = mod.question_text_sha256(q_match)

    rec = _record_research(
        tmp_path,
        harness="claude",
        session="sess-sha-1",
        topic="strict TLS verification proxy",
        research=_valid_research(),
        question_sha256=digest,
    )
    assert rec.returncode == 0, rec.stderr

    wrong = _run_cli(
        ["--harness", "claude"],
        tmp_path,
        stdin_text=_question_payload("claude", "sess-sha-1", q_other),
    )
    denied, reason = _is_denied("claude", wrong.stdout)
    assert denied and "sha256" in reason.lower()

    right = _run_cli(
        ["--harness", "claude"],
        tmp_path,
        stdin_text=_question_payload("claude", "sess-sha-1", q_match),
    )
    assert _is_allowed("claude", right.stdout), right.stdout


def test_missing_route_and_todo_are_refused(tmp_path: Path) -> None:
    # Missing canonical route (github) and Route 0 (decisions).
    missing_rec = _record_research(
        tmp_path,
        harness="claude",
        session="sess-miss-route",
        topic="hook receipt validation",
        research=_valid_research(drop=("decisions", "github")),
    )
    assert missing_rec.returncode != 0
    assert "decisions" in missing_rec.stderr
    assert "github" in missing_rec.stderr

    # TODO placeholder is refused.
    todo_rec = _record_research(
        tmp_path,
        harness="claude",
        session="sess-todo-route",
        topic="hook receipt validation",
        research=_valid_research(overrides={"exa": {"result": "TODO"}}),
    )
    assert todo_rec.returncode != 0
    assert "TODO" in todo_rec.stderr

    # Also verify hook mode rejects a receipt on disk that is missing a route.
    sess_file = tmp_path / "sessions" / "claude-sess-tampered.json"
    sess_file.parent.mkdir(parents=True, exist_ok=True)
    sess_file.write_text(
        json.dumps(
            {
                "schema": "dotfiles-v2/research-question-receipt/1",
                "mode": "research",
                "harness": "claude",
                "session_key": "sess-tampered",
                "topic": "hook receipt validation",
                "created_at": datetime.now(UTC).isoformat(),
                "research": _valid_research(drop=("exa",)),
                "consumed": False,
            }
        ),
        encoding="utf-8",
    )
    proc = _run_cli(
        ["--harness", "claude"],
        tmp_path,
        stdin_text=_question_payload(
            "claude",
            "sess-tampered",
            "Should hook receipt validation reject missing routes?",
        ),
    )
    denied, reason = _is_denied("claude", proc.stdout)
    assert denied and "exa" in reason


def test_failed_route_requires_reason_and_degraded_last30days_requires_browser(
    tmp_path: Path,
) -> None:
    # Failed route without note -> refused.
    bad_fail = _record_research(
        tmp_path,
        harness="claude",
        session="sess-fail-bad",
        topic="proxy retry behavior",
        research=_valid_research(
            overrides={"exa": {"result": "failed", "query": "proxy retry", "note": ""}}
        ),
    )
    assert bad_fail.returncode != 0
    assert "exa" in bad_fail.stderr and "note" in bad_fail.stderr.lower()

    # Degraded last30days without browser-browse -> refused.
    bad_l30d = _record_research(
        tmp_path,
        harness="claude",
        session="sess-l30d-bad",
        topic="proxy retry behavior",
        research=_valid_research(
            overrides={
                "last30days": {
                    "result": "failed",
                    "query": "proxy retry",
                    "note": "Reddit HTTP 402 credits exhausted",
                }
            }
        ),
    )
    assert bad_l30d.returncode != 0
    assert "browser-browse" in bad_l30d.stderr

    # Failed route WITH reason + browser-browse WITH note -> allowed.
    ok_rec = _record_research(
        tmp_path,
        harness="claude",
        session="sess-fail-ok",
        topic="proxy retry behavior",
        research=_valid_research(
            overrides={
                "exa": {
                    "result": "failed",
                    "query": "proxy retry",
                    "note": "401 missing research profile key in container",
                },
                "last30days": {
                    "result": "failed",
                    "query": "proxy retry",
                    "note": "Degraded: Reddit HTTP 402 credits exhausted",
                },
            },
            extras=[
                {
                    "route": "browser-browse",
                    "query": "proxy retry",
                    "result": "failed",
                    "note": "Load blocker: browse relay returned 401 missing token",
                }
            ],
        ),
    )
    assert ok_rec.returncode == 0, ok_rec.stderr
    proc = _run_cli(
        ["--harness", "claude"],
        tmp_path,
        stdin_text=_question_payload(
            "claude",
            "sess-fail-ok",
            "Should proxy retry behavior back off exponentially?",
        ),
    )
    assert _is_allowed("claude", proc.stdout), proc.stdout


@pytest.mark.parametrize("category", ["security", "data-loss", "owner-only"])
def test_exception_categories_allow_and_are_counted(
    tmp_path: Path, category: str
) -> None:
    rec = _run_cli(
        [
            "--exception",
            "--harness",
            "codex",
            "--session",
            f"sess-exc-{category}",
            "--category",
            category,
            "--topic",
            "rotate production signing credential",
            "--reason",
            "Owner must click hardware key prompt to complete this step.",
        ],
        tmp_path,
    )
    assert rec.returncode == 0, rec.stderr

    proc = _run_cli(
        ["--harness", "codex"],
        tmp_path,
        stdin_text=_question_payload(
            "codex",
            f"sess-exc-{category}",
            "Confirm when to rotate the production signing credential?",
        ),
    )
    assert _is_allowed("codex", proc.stdout), proc.stdout

    stats = _stats(tmp_path)
    assert stats["allows_exception"] == 1
    assert stats["exceptions_by_category"][category] == 1


def test_exception_rejects_bad_category_short_reason_and_wrong_topic(
    tmp_path: Path,
) -> None:
    bad_cat = _run_cli(
        [
            "--exception",
            "--harness",
            "agy",
            "--session",
            "sess-exc-bad",
            "--category",
            "convenience",
            "--topic",
            "signing key rotation",
            "--reason",
            "Want to ask quickly without finishing the lookup.",
        ],
        tmp_path,
    )
    assert bad_cat.returncode != 0
    assert "category" in bad_cat.stderr.lower()

    short_reason = _run_cli(
        [
            "--exception",
            "--harness",
            "agy",
            "--session",
            "sess-exc-short",
            "--category",
            "security",
            "--topic",
            "signing key rotation",
            "--reason",
            "urgent",
        ],
        tmp_path,
    )
    assert short_reason.returncode != 0
    assert "reason" in short_reason.stderr.lower()

    todo_reason = _run_cli(
        [
            "--exception",
            "--harness",
            "agy",
            "--session",
            "sess-exc-todo",
            "--category",
            "security",
            "--topic",
            "signing key rotation",
            "--reason",
            "TODO fill in real exception reason later",
        ],
        tmp_path,
    )
    assert todo_reason.returncode != 0

    ok_exc = _run_cli(
        [
            "--exception",
            "--harness",
            "agy",
            "--session",
            "sess-exc-topic",
            "--category",
            "owner-only",
            "--topic",
            "signing key rotation",
            "--reason",
            "Requires owner sign-in in a browser window.",
        ],
        tmp_path,
    )
    assert ok_exc.returncode == 0, ok_exc.stderr
    wrong_topic = _run_cli(
        ["--harness", "agy"],
        tmp_path,
        stdin_text=_question_payload(
            "agy",
            "sess-exc-topic",
            "Which font size should the terminal theme use?",
        ),
    )
    denied, reason = _is_denied("agy", wrong_topic.stdout)
    assert denied and "topic" in reason.lower()


@pytest.mark.parametrize(
    "raw_contents",
    [
        "{not valid json",
        "",
        "[]",
        '{"schema": "wrong/1", "mode": "research"}',
        '{"schema": "dotfiles-v2/research-question-receipt/1", "mode": "research", "topic": "cache policy", "research": "oops"}',
    ],
)
def test_corrupt_receipt_file_is_refused(tmp_path: Path, raw_contents: str) -> None:
    sess_file = tmp_path / "sessions" / "claude-sess-corrupt.json"
    sess_file.parent.mkdir(parents=True, exist_ok=True)
    sess_file.write_text(raw_contents, encoding="utf-8")

    proc = _run_cli(
        ["--harness", "claude"],
        tmp_path,
        stdin_text=_question_payload(
            "claude",
            "sess-corrupt",
            "Which cache policy should the daemon use?",
        ),
    )
    assert proc.returncode == 0, proc.stderr
    denied, reason = _is_denied("claude", proc.stdout)
    assert denied, proc.stdout
    assert "--record" in reason
    assert "corrupt" in reason.lower() or "invalid" in reason.lower()


def test_two_concurrent_sessions_isolated_and_stats_consistent(tmp_path: Path) -> None:
    rec = _record_research(
        tmp_path,
        harness="claude",
        session="sess-A",
        topic="daemon cache eviction policy",
        research=_valid_research(),
    )
    assert rec.returncode == 0, rec.stderr

    def invoke(idx: int) -> tuple[str, bool]:
        if idx == 0:
            p = _run_cli(
                ["--harness", "claude"],
                tmp_path,
                stdin_text=_question_payload(
                    "claude",
                    "sess-A",
                    "Which cache eviction policy should the daemon use?",
                ),
            )
            return "A", _is_allowed("claude", p.stdout)
        sid = f"sess-B-{idx}"
        p = _run_cli(
            ["--harness", "claude"],
            tmp_path,
            stdin_text=_question_payload(
                "claude",
                sid,
                "Which cache eviction policy should the daemon use?",
            ),
        )
        denied, _ = _is_denied("claude", p.stdout)
        return "B", denied

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(invoke, range(16)))

    assert ("A", True) in results
    assert sum(1 for k, ok in results if k == "B" and ok) == 15

    stats = _stats(tmp_path)
    assert stats["allows_research"] == 1
    assert stats["refusals"] == 15
    events_path = tmp_path / "events.jsonl"
    lines = [
        ln for ln in events_path.read_text(encoding="utf-8").splitlines() if ln.strip()
    ]
    assert len(lines) == 16
    for ln in lines:
        json.loads(ln)


# altitude-ok: executes the registered shell wrapper against a temporary HOME to verify fail-open and routing logic
@pytest.mark.parametrize(
    ("asset", "harness"),
    [(CLAUDE_DCG_HOOKS, "claude"), (CODEX_DCG_HOOKS, "codex")],
)
def test_shell_wrapper_fails_open_when_hook_missing_or_crashes(
    tmp_path: Path, asset: Path, harness: str
) -> None:
    data = json.loads(asset.read_text(encoding="utf-8"))
    matching = [
        h["command"]
        for g in data["hooks"]["PreToolUse"]
        for h in g["hooks"]
        if "research-question-gate.py" in h["command"]
    ]
    assert matching, f"{harness} dcg-hooks.json must contain a wrapper command"
    cmd = matching[0]
    tool = "AskUserQuestion" if harness == "claude" else "request_user_input"
    # 1. Missing hook file -> clean {} and exit 0.
    missing_proc = subprocess.run(
        ["/bin/sh", "-c", cmd],
        input=_question_payload(
            harness, "sess-missing-bin", "Any question?", tool_name=tool
        ),
        text=True,
        capture_output=True,
        env={"HOME": str(tmp_path / "empty-home"), "PATH": "/usr/bin:/bin"},
        timeout=15,
        check=False,
    )
    assert missing_proc.returncode == 0
    assert json.loads(missing_proc.stdout) == {}

    # 2. Crashing hook that prints partial stdout before exiting non-zero -> clean {} and exit 0.
    crash_home = tmp_path / "crash-home"
    crash_hook = crash_home / ".gemini/config/hooks/research-question-gate.py"
    crash_hook.parent.mkdir(parents=True, exist_ok=True)
    crash_hook.write_text(
        "import sys\nsys.stdout.write('{partial')\nsys.exit(1)\n",
        encoding="utf-8",
    )
    crash_proc = subprocess.run(
        ["/bin/sh", "-c", cmd],
        input=_question_payload(
            harness, "sess-crash-bin", "Any question?", tool_name=tool
        ),
        text=True,
        capture_output=True,
        env={"HOME": str(crash_home), "PATH": "/usr/bin:/bin"},
        timeout=15,
        check=False,
    )
    assert crash_proc.returncode == 0
    assert json.loads(crash_proc.stdout) == {}


@pytest.mark.parametrize("harness", ["claude", "codex", "agy"])
def test_hook_self_failure_fails_open_and_logs_hook_error(
    tmp_path: Path, harness: str
) -> None:
    # Copy hook into an isolated directory WITHOUT sibling agy-code-review-guard.py.
    isolated = tmp_path / "isolated-hooks"
    isolated.mkdir()
    hook_copy = isolated / "research-question-gate.py"
    shutil.copy2(HOOK, hook_copy)
    hook_copy.chmod(0o755)

    state_dir = tmp_path / "state"
    rec = _record_research(
        state_dir,
        harness=harness,
        session="sess-self-err",
        topic="daemon cache eviction policy",
        research=_valid_research(),
    )
    assert rec.returncode == 0, rec.stderr

    proc = _run_cli(
        ["--harness", harness],
        state_dir,
        stdin_text=_question_payload(
            harness,
            "sess-self-err",
            "Which cache eviction policy should the daemon use?",
        ),
        hook_path=hook_copy,
    )
    assert proc.returncode == 0, proc.stderr
    assert _is_allowed(harness, proc.stdout), proc.stdout
    assert "research-question-gate" in proc.stderr.lower()
    stats = _stats(state_dir)
    assert stats["hook_errors"] == 1


@pytest.mark.parametrize("harness", ["claude", "codex", "agy"])
def test_non_question_tool_passes_without_writing_events(
    tmp_path: Path, harness: str
) -> None:
    if harness == "agy":
        payload = json.dumps(
            {
                "conversationId": "sess-bash",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "echo hi"}},
            }
        )
    else:
        payload = json.dumps(
            {
                "session_id": "sess-bash",
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "echo hi"},
            }
        )
    proc = _run_cli(["--harness", harness], tmp_path, stdin_text=payload)
    assert proc.returncode == 0, proc.stderr
    assert _is_allowed(harness, proc.stdout), proc.stdout
    assert not (tmp_path / "events.jsonl").exists()


def test_privacy_rejects_home_paths_private_hosts_and_secrets(tmp_path: Path) -> None:
    fake_gh = "gh" + "p_" + "a" * 36
    fake_home = "/Users/" + "alice/dev/repo"
    fake_host = "myhost." + "ts.net"

    for bad_note in (fake_gh, fake_home, fake_host):
        res = _record_research(
            tmp_path,
            harness="claude",
            session="sess-priv",
            topic="privacy filter check",
            research=_valid_research(
                overrides={
                    "local": {"result": "used", "query": "check", "note": bad_note}
                }
            ),
        )
        assert res.returncode != 0, bad_note
        assert "privacy" in res.stderr.lower()

    exc_res = _run_cli(
        [
            "--exception",
            "--harness",
            "claude",
            "--session",
            "sess-priv-exc",
            "--category",
            "security",
            "--topic",
            "privacy filter check",
            "--reason",
            f"Need owner rotation of token {fake_gh} immediately.",
        ],
        tmp_path,
    )
    assert exc_res.returncode != 0
    assert "privacy" in exc_res.stderr.lower()
    assert fake_gh not in exc_res.stderr

    # Secret-shaped dict key paired with a violating value must never echo either verbatim.
    bad_key_entry = {fake_gh: fake_home}
    key_res = _run_cli(
        [
            "--record",
            "--harness",
            "claude",
            "--session",
            "sess-priv-key",
            "--topic",
            "privacy filter check",
            "--file",
            "-",
        ],
        tmp_path,
        stdin_text=json.dumps({"research": [bad_key_entry]}),
    )
    assert key_res.returncode != 0
    assert "privacy" in key_res.stderr.lower()
    assert fake_gh not in key_res.stderr
    assert fake_home not in key_res.stderr


def test_stats_filters_by_days_window(tmp_path: Path) -> None:
    old_ts = (datetime.now(UTC) - timedelta(days=10)).isoformat()
    new_ts = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    events = tmp_path / "events.jsonl"
    events.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "schema": "dotfiles-v2/research-question-event/1",
                        "timestamp": old_ts,
                        "harness": "claude",
                        "action": "refuse",
                        "reason_code": "missing_receipt",
                    }
                ),
                json.dumps(
                    {
                        "schema": "dotfiles-v2/research-question-event/1",
                        "timestamp": new_ts,
                        "harness": "codex",
                        "action": "allow_exception",
                        "category": "owner-only",
                        "reason_code": "exception_allowed",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    week = _stats(tmp_path, days=7)
    assert week["refusals"] == 0
    assert week["allows_exception"] == 1
    assert week["exceptions_by_category"] == {"owner-only": 1}

    month = _stats(tmp_path, days=30)
    assert month["refusals"] == 1
    assert month["allows_exception"] == 1


def test_owner_mismatch_symlink_corrupt_retry_and_trimmed_session(
    tmp_path: Path,
) -> None:
    # 1. Trimmed --session matches hook lookup.
    rec = _record_research(
        tmp_path,
        harness="claude",
        session="  sess-trim  ",
        topic="daemon cache eviction policy",
        research=_valid_research(),
    )
    assert rec.returncode == 0, rec.stderr
    assert json.loads(rec.stdout)["session_key"] == "sess-trim"
    ok_trim = _run_cli(
        ["--harness", "claude"],
        tmp_path,
        stdin_text=_question_payload(
            "claude", "sess-trim", "Which cache eviction policy should the daemon use?"
        ),
    )
    assert _is_allowed("claude", ok_trim.stdout), ok_trim.stdout

    # 2. Cross-session / cross-harness copied receipt refused.
    copied = tmp_path / "sessions" / "codex-sess-copy.json"
    shutil.copy2(tmp_path / "sessions" / "claude-sess-trim.json", copied)
    p_copy = _run_cli(
        ["--harness", "codex"],
        tmp_path,
        stdin_text=_question_payload(
            "codex", "sess-copy", "Which cache eviction policy should the daemon use?"
        ),
    )
    denied, reason = _is_denied("codex", p_copy.stdout)
    assert denied and "ownership" in reason.lower()

    # 3. Symlink (including broken symlink) refused as corrupt.
    link = tmp_path / "sessions" / "claude-sess-link.json"
    link.symlink_to(tmp_path / "sessions" / "does-not-exist.json")
    p_link = _run_cli(
        ["--harness", "claude"],
        tmp_path,
        stdin_text=_question_payload(
            "claude", "sess-link", "Which cache eviction policy should the daemon use?"
        ),
    )
    denied_link, reason_link = _is_denied("claude", p_link.stdout)
    assert denied_link and "symlink" in reason_link.lower()

    # 4. Corrupt negative retry_count and future consumed_at refused.
    q = "Which cache eviction policy should the daemon use?"
    mod = _load_module()
    base = {
        "schema": "dotfiles-v2/research-question-receipt/1",
        "mode": "research",
        "harness": "claude",
        "session_key": "sess-bad-retry",
        "topic": "daemon cache eviction policy",
        "created_at": datetime.now(UTC).isoformat(),
        "research": _valid_research(),
        "consumed": True,
        "consumed_at": datetime.now(UTC).isoformat(),
        "consumed_question_sha256": mod.question_text_sha256(q),
        "retry_count": -1,
    }
    bad_retry = tmp_path / "sessions" / "claude-sess-bad-retry.json"
    bad_retry.write_text(json.dumps(base), encoding="utf-8")
    p_bad = _run_cli(
        ["--harness", "claude"],
        tmp_path,
        stdin_text=_question_payload("claude", "sess-bad-retry", q),
    )
    denied_bad, reason_bad = _is_denied("claude", p_bad.stdout)
    assert denied_bad and "retry_count" in reason_bad

    future = dict(
        base,
        session_key="sess-future",
        retry_count=0,
        consumed_at=(datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
    )
    fut_file = tmp_path / "sessions" / "claude-sess-future.json"
    fut_file.write_text(json.dumps(future), encoding="utf-8")
    p_fut = _run_cli(
        ["--harness", "claude"],
        tmp_path,
        stdin_text=_question_payload("claude", "sess-future", q),
    )
    denied_fut, reason_fut = _is_denied("claude", p_fut.stdout)
    assert denied_fut and "consumed" in reason_fut.lower()

    # 5. Trailing newline rejected by fullmatch helpers.
    assert mod._safe_session_key("sess-1\n") != "sess-1\n"
    assert (
        _record_research(
            tmp_path,
            harness="claude",
            session="sess-nl",
            topic="daemon cache eviction policy",
            research=_valid_research(),
            question_sha256=("a" * 64) + "\n",
        ).returncode
        != 0
    )


def test_check_hooks_json_validator_on_fixtures(tmp_path: Path) -> None:
    mod = _load_module()
    bad_home = tmp_path / "bad-home.json"
    bad_home.write_text(
        json.dumps(
            {
                "research-question-gate": {
                    "PreToolUse": [
                        {
                            "matcher": "ask_question",
                            "hooks": [
                                {
                                    "command": "/usr/bin/python3 -I -B /home/"
                                    + "alice/research-question-gate.py --harness agy"
                                }
                            ],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="portable"):
        mod._check_hooks_json(bad_home)

    good = tmp_path / "good.json"
    good.write_text(
        json.dumps(
            {
                "research-question-gate": {
                    "PreToolUse": [
                        {
                            "matcher": "ask_question",
                            "hooks": [
                                {
                                    "command": "/usr/bin/python3 -I -B ./hooks/research-question-gate.py --harness agy"
                                }
                            ],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    mod._check_hooks_json(good)

    bad_abs = tmp_path / "bad-abs.json"
    bad_abs.write_text(
        json.dumps(
            {
                "research-question-gate": {
                    "PreToolUse": [
                        {
                            "matcher": "ask_question",
                            "hooks": [
                                {
                                    "command": "/usr/bin/python3 -I -B /opt/custom/research-question-gate.py --harness agy"
                                }
                            ],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="portable"):
        mod._check_hooks_json(bad_abs)

    bad_matcher = tmp_path / "bad-matcher.json"
    bad_matcher.write_text(
        json.dumps(
            {
                "research-question-gate": {
                    "PreToolUse": [
                        {
                            "matcher": "ask_question|other",
                            "hooks": [
                                {
                                    "command": "/usr/bin/python3 -I -B ./hooks/research-question-gate.py --harness agy"
                                }
                            ],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="matcher"):
        mod._check_hooks_json(bad_matcher)
