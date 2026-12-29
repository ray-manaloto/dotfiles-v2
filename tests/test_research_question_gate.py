"""Unit tests for the cross-harness research-before-questions PreToolUse hook (#1706)."""

from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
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


def _research(
    *,
    topic: str = "daemon cache eviction policy",
    overrides: dict[str, dict[str, Any]] | None = None,
    drop: tuple[str, ...] = (),
    extras: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    overrides = overrides or {}
    out = [
        {
            "route": r,
            "query": f"{topic} {r}",
            "result": "used" if r in {"decisions", "local"} else "no-hit",
            "note": "",
            **overrides.get(r, {}),
        }
        for r in ALL_ROUTES
        if r not in drop
    ]
    return [*out, *(extras or ())]


def _cli(
    args: list[str],
    state_dir: Path,
    stdin_text: str = "",
    hook: Path = HOOK,
) -> subprocess.CompletedProcess[str]:
    env = {
        "HOME": str(state_dir / "fake-home"),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "RESEARCH_GATE_STATE_DIR": str(state_dir),
    }
    return subprocess.run(
        ["/usr/bin/python3", "-I", "-B", str(hook), *args],
        input=stdin_text,
        text=True,
        capture_output=True,
        env=env,
        timeout=20,
        check=False,
    )


def _record(
    state_dir: Path,
    harness: str,
    session: str,
    topic: str,
    research: list[dict[str, Any]],
) -> subprocess.CompletedProcess[str]:
    return _cli(
        [
            "--record",
            "--harness",
            harness,
            "--session",
            session,
            "--topic",
            topic,
            "--file",
            "-",
        ],
        state_dir,
        json.dumps({"research": research}),
    )


def _payload(
    harness: str,
    session: str,
    question: str,
    *,
    header: str = "Cache",
    options: list[str] | None = None,
    tool_name: str | None = None,
) -> str:
    opts = options or ["Option A (Recommended)", "Option B"]
    if harness == "agy":
        return json.dumps(
            {
                "conversationId": session,
                "toolCall": {
                    "name": tool_name or "ask_question",
                    "args": {
                        "questions": [
                            {
                                "question": question,
                                "options": [
                                    f"{o} — Pros: fast | Cons: cost" for o in opts
                                ],
                            }
                        ]
                    },
                },
            }
        )
    default_tool = "AskUserQuestion" if harness == "claude" else "request_user_input"
    return json.dumps(
        {
            "session_id": session,
            "hook_event_name": "PreToolUse",
            "tool_name": tool_name or default_tool,
            "tool_input": {
                "questions": [
                    {
                        "question": question,
                        "header": header,
                        "options": [
                            {"label": o, "description": "tradeoff"} for o in opts
                        ],
                    }
                ]
            },
        }
    )


def _denied(harness: str, stdout: str) -> tuple[bool, str]:
    data = json.loads(stdout)
    if harness == "agy":
        return data.get("decision") == "deny", str(data.get("reason", ""))
    out = data.get("hookSpecificOutput") or {}
    assert out.get("permissionDecision") != "allow"
    return out.get("permissionDecision") == "deny", str(
        out.get("permissionDecisionReason", "")
    )


def _allowed(harness: str, stdout: str) -> bool:
    data = json.loads(stdout)
    return data == ({"decision": "allow"} if harness == "agy" else {})


def _stats(state_dir: Path, days: int = 7) -> dict[str, Any]:
    proc = _cli(["--stats", "--days", str(days), "--json"], state_dir)
    assert proc.returncode == 0, proc.stderr
    return dict(json.loads(proc.stdout))


@pytest.mark.parametrize(
    ("harness", "tool"),
    [
        ("claude", "AskUserQuestion"),
        ("codex", "request_user_input"),
        ("codex", "request_user_input_async"),
        ("agy", "ask_question"),
    ],
)
def test_missing_receipt_refused_with_fix_command(
    tmp_path: Path, harness: str, tool: str
) -> None:
    proc = _cli(
        ["--harness", harness],
        tmp_path,
        _payload(harness, "sess-1", "Which cache eviction policy?", tool_name=tool),
    )
    assert proc.returncode == 0, proc.stderr
    is_denied, reason = _denied(harness, proc.stdout)
    assert is_denied and "--record" in reason and "--exception" in reason
    assert f"--harness {harness}" in reason and "--session sess-1" in reason
    assert str(tmp_path) not in reason and "/home/" not in reason
    assert _stats(tmp_path)["refusals"] == 1


@pytest.mark.parametrize("harness", ["claude", "codex", "agy"])
def test_topic_mismatch_refused_and_matching_receipt_is_single_use(
    tmp_path: Path, harness: str
) -> None:
    assert (
        _record(
            tmp_path,
            harness,
            "sess-u",
            "daemon cache eviction policy",
            _research(),
        ).returncode
        == 0
    )
    wrong = _cli(
        ["--harness", harness],
        tmp_path,
        _payload(harness, "sess-u", "Which TLS cipher suite?", header="TLS"),
    )
    assert _denied(harness, wrong.stdout)[0]

    q1 = "Which cache eviction policy should the daemon use?"
    opts1 = ["LRU (Recommended)", "LFU"]
    retry = _payload(harness, "sess-u", q1, options=opts1)
    assert _allowed(harness, _cli(["--harness", harness], tmp_path, retry).stdout)
    # Changed header or options on the same prompt text is rejected BEFORE retries exhaust (F40).
    diff_opt = _payload(harness, "sess-u", q1, options=["FIFO (Recommended)", "LFU"])
    assert _denied(harness, _cli(["--harness", harness], tmp_path, diff_opt).stdout)[0]
    if harness != "agy":
        diff_hdr = _payload(harness, "sess-u", q1, header="Eviction", options=opts1)
        assert _denied(
            harness, _cli(["--harness", harness], tmp_path, diff_hdr).stdout
        )[0]
    # Exact same question/options retry passes twice, third is refused.
    assert _allowed(harness, _cli(["--harness", harness], tmp_path, retry).stdout)
    assert _allowed(harness, _cli(["--harness", harness], tmp_path, retry).stdout)
    assert _denied(harness, _cli(["--harness", harness], tmp_path, retry).stdout)[0]

    # Distinct question on similar topic is refused as consumed.
    q2 = "Should the daemon purge cache eviction entries during shutdown?"
    is_denied, reason = _denied(
        harness,
        _cli(["--harness", harness], tmp_path, _payload(harness, "sess-u", q2)).stdout,
    )
    assert is_denied and "consumed" in reason.lower()


def test_routes_failed_with_reason_and_degraded_last30days(tmp_path: Path) -> None:
    missing = _record(
        tmp_path,
        "claude",
        "s1",
        "hook receipt validation",
        _research(drop=("decisions", "github")),
    )
    assert missing.returncode != 0
    assert "decisions" in missing.stderr and "github" in missing.stderr

    out_of_order = _research()
    out_of_order.append(out_of_order.pop(0))
    reordered = _record(
        tmp_path, "claude", "s-ord", "hook receipt validation", out_of_order
    )
    assert reordered.returncode != 0 and "first" in reordered.stderr.lower()

    na_dec = _record(
        tmp_path,
        "claude",
        "s-na",
        "hook receipt validation",
        _research(
            overrides={
                "decisions": {
                    "result": "not-applicable",
                    "query": "",
                    "note": "Skipped route 0",
                }
            }
        ),
    )
    assert na_dec.returncode != 0 and "decisions" in na_dec.stderr.lower()

    empty_q = _record(
        tmp_path,
        "claude",
        "s-eq",
        "hook receipt validation",
        _research(
            overrides={
                "decisions": {
                    "result": "no-hit",
                    "query": "   ",
                    "note": "No matching decisions",
                }
            }
        ),
    )
    assert empty_q.returncode != 0 and "decisions" in empty_q.stderr.lower()

    todo = _record(
        tmp_path,
        "claude",
        "s2",
        "hook receipt validation",
        _research(overrides={"exa": {"result": "TODO"}}),
    )
    assert todo.returncode != 0 and "TODO" in todo.stderr

    no_note = _record(
        tmp_path,
        "claude",
        "s3",
        "proxy retry behavior",
        _research(
            overrides={"exa": {"result": "failed", "query": "proxy", "note": ""}}
        ),
    )
    assert no_note.returncode != 0 and "exa" in no_note.stderr

    no_browser = _record(
        tmp_path,
        "claude",
        "s4",
        "proxy retry behavior",
        _research(
            overrides={
                "last30days": {
                    "result": "failed",
                    "query": "proxy",
                    "note": "Reddit HTTP 402",
                }
            }
        ),
    )
    assert no_browser.returncode != 0 and "browser-browse" in no_browser.stderr

    ok = _record(
        tmp_path,
        "claude",
        "s5",
        "proxy retry behavior",
        _research(
            topic="proxy retry behavior",
            overrides={
                "exa": {
                    "result": "failed",
                    "query": "proxy",
                    "note": "401 missing key in container",
                },
                "last30days": {
                    "result": "failed",
                    "query": "proxy",
                    "note": "Degraded: Reddit HTTP 402",
                },
            },
            extras=[
                {
                    "route": "browser-browse",
                    "query": "proxy",
                    "result": "failed",
                    "note": "Load blocker: relay 401",
                }
            ],
        ),
    )
    assert ok.returncode == 0, ok.stderr
    assert _allowed(
        "claude",
        _cli(
            ["--harness", "claude"],
            tmp_path,
            _payload("claude", "s5", "Should proxy retry behavior back off?"),
        ).stdout,
    )


@pytest.mark.parametrize("category", ["security", "data-loss", "owner-only"])
def test_exceptions_allowed_counted_and_validated(
    tmp_path: Path, category: str
) -> None:
    rec = _cli(
        [
            "--exception",
            "--harness",
            "codex",
            "--session",
            f"e-{category}",
            "--category",
            category,
            "--topic",
            "rotate production signing key",
            "--reason",
            "Owner must confirm hardware key prompt directly.",
        ],
        tmp_path,
    )
    assert rec.returncode == 0, rec.stderr
    p = _cli(
        ["--harness", "codex"],
        tmp_path,
        _payload("codex", f"e-{category}", "Confirm rotating production signing key?"),
    )
    assert _allowed("codex", p.stdout)
    stats = _stats(tmp_path)
    assert stats["allows_exception"] == 1
    assert stats["exceptions_by_category"] == {category: 1}


def test_exception_rejects_bad_category_short_reason_and_wrong_topic(
    tmp_path: Path,
) -> None:
    for cat, reason in (
        ("convenience", "Want to ask quickly without searching."),
        ("security", "urgent"),
        ("security", "TODO fill in reason later"),
    ):
        res = _cli(
            [
                "--exception",
                "--harness",
                "agy",
                "--session",
                "bad-e",
                "--category",
                cat,
                "--topic",
                "signing key rotation",
                "--reason",
                reason,
            ],
            tmp_path,
        )
        assert res.returncode != 0

    assert (
        _cli(
            [
                "--exception",
                "--harness",
                "agy",
                "--session",
                "wrong-t",
                "--category",
                "owner-only",
                "--topic",
                "signing key rotation",
                "--reason",
                "Requires owner sign-in in a browser window.",
            ],
            tmp_path,
        ).returncode
        == 0
    )
    p = _cli(
        ["--harness", "agy"],
        tmp_path,
        _payload("agy", "wrong-t", "Which font size should the terminal use?"),
    )
    assert _denied("agy", p.stdout)[0]


@pytest.mark.parametrize("raw", ["{bad json", "", "[]", '{"schema": "wrong/1"}'])
def test_corrupt_receipt_refused(tmp_path: Path, raw: str) -> None:
    f = tmp_path / "sessions" / "claude-corrupt.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(raw, encoding="utf-8")
    p = _cli(
        ["--harness", "claude"],
        tmp_path,
        _payload("claude", "corrupt", "Which cache policy?"),
    )
    is_denied, reason = _denied("claude", p.stdout)
    assert is_denied and "--record" in reason


def test_concurrent_sessions_isolated_and_stats_windowed(tmp_path: Path) -> None:
    assert (
        _record(
            tmp_path,
            "claude",
            "sess-A",
            "daemon cache eviction policy",
            _research(),
        ).returncode
        == 0
    )

    def call(idx: int) -> tuple[str, bool]:
        sid = "sess-A" if idx == 0 else f"sess-B-{idx}"
        out = _cli(
            ["--harness", "claude"],
            tmp_path,
            _payload(
                "claude", sid, "Which cache eviction policy should the daemon use?"
            ),
        ).stdout
        return (
            ("A", _allowed("claude", out))
            if idx == 0
            else ("B", _denied("claude", out)[0])
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(call, range(12)))
    assert ("A", True) in results and sum(
        1 for k, ok in results if k == "B" and ok
    ) == 11
    stats = _stats(tmp_path, days=7)
    assert stats["allows_research"] == 1 and stats["refusals"] == 11

    old = (datetime.now(UTC) - timedelta(days=10)).isoformat()
    with (tmp_path / "events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "timestamp": old,
                    "harness": "claude",
                    "action": "refuse",
                    "reason_code": "missing_receipt",
                }
            )
            + "\n"
        )
    assert _stats(tmp_path, days=7)["refusals"] == 11
    assert _stats(tmp_path, days=30)["refusals"] == 12
    with (tmp_path / "events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write("[]\nnull\n")
    assert _stats(tmp_path, days=0)["refusals"] == 12


@pytest.mark.parametrize("harness", ["claude", "codex", "agy"])
def test_self_failure_fails_open_and_non_question_passes(
    tmp_path: Path, harness: str
) -> None:
    isolated = tmp_path / "isolated"
    isolated.mkdir()
    hook_copy = isolated / "research-question-gate.py"
    shutil.copy2(HOOK, hook_copy)
    hook_copy.chmod(0o755)
    state = tmp_path / "state"
    # Seed a valid receipt (write directly since isolated copy lacks sibling guard).
    rf = state / "sessions" / f"{harness}-sf.json"
    rf.parent.mkdir(parents=True, exist_ok=True)
    rf.write_text(
        json.dumps(
            {
                "schema": "dotfiles-v2/research-question-receipt/1",
                "mode": "research",
                "harness": harness,
                "session_key": "sf",
                "topic": "cache eviction policy",
                "research": _research(),
                "consumed": False,
            }
        ),
        encoding="utf-8",
    )
    proc = _cli(
        ["--harness", harness],
        state,
        _payload(harness, "sf", "Which cache eviction policy?"),
        hook=hook_copy,
    )
    assert proc.returncode == 0 and _allowed(harness, proc.stdout)
    assert "research-question-gate" in proc.stderr.lower()
    assert _stats(state)["hook_errors"] == 1

    bash = (
        json.dumps(
            {"conversationId": "b", "toolCall": {"name": "run_command", "args": {}}}
        )
        if harness == "agy"
        else json.dumps({"session_id": "b", "tool_name": "Bash", "tool_input": {}})
    )
    assert _allowed(harness, _cli(["--harness", harness], state, bash).stdout)


@pytest.mark.parametrize(
    ("asset", "harness"),
    [(CLAUDE_DCG_HOOKS, "claude"), (CODEX_DCG_HOOKS, "codex")],
)
def test_shell_wrapper_fails_open_on_missing_or_crashing_hook(
    tmp_path: Path, asset: Path, harness: str
) -> None:
    # altitude-ok: executes the registered shell wrapper against a temporary HOME to verify fail-open logic
    data = json.loads(asset.read_text(encoding="utf-8"))
    cmd = next(
        h["command"]
        for g in data["hooks"]["PreToolUse"]
        for h in g["hooks"]
        if "research-question-gate.py" in h["command"]
    )
    inp = _payload(harness, "w", "Any question?")
    missing = subprocess.run(
        ["/bin/sh", "-c", cmd],
        input=inp,
        text=True,
        capture_output=True,
        env={"HOME": str(tmp_path / "empty"), "PATH": "/usr/bin:/bin"},
        timeout=15,
        check=False,
    )
    assert missing.returncode == 0 and json.loads(missing.stdout) == {}
    assert "hook missing" in missing.stderr

    crash_home = tmp_path / "crash"
    crash_hook = crash_home / ".gemini/config/hooks/research-question-gate.py"
    crash_hook.parent.mkdir(parents=True, exist_ok=True)
    crash_hook.write_text(
        "import sys; sys.stderr.write('boom warn\\n'); sys.stdout.write('{bad'); sys.exit(1)\n"
    )
    crashing = subprocess.run(
        ["/bin/sh", "-c", cmd],
        input=inp,
        text=True,
        capture_output=True,
        env={"HOME": str(crash_home), "PATH": "/usr/bin:/bin"},
        timeout=15,
        check=False,
    )
    assert crashing.returncode == 0 and json.loads(crashing.stdout) == {}
    assert "boom warn" in crashing.stderr


def test_privacy_rejects_secrets_home_paths_and_hosts_without_echo(
    tmp_path: Path,
) -> None:
    fake_gh = "gh" + "p_" + "a" * 36
    fake_pat = "github_" + "pat_" + "b" * 24
    fake_ts = "tskey-" + "auth-" + "c" * 10
    fake_bearer = "Bear" + "er " + "A" * 24
    fake_url_cred = "https://alice:" + "s3cret" + "@example.com/api"
    fake_ip = "100.64." + "12.34"
    fake_param = "https://example.com/?api_key=" + "x" * 12
    fake_home = "/Users/" + "alice/dev/repo"
    fake_host = "myhost." + "ts.net"
    for bad in (
        fake_gh,
        fake_pat,
        fake_ts,
        fake_bearer,
        fake_url_cred,
        fake_ip,
        fake_param,
        fake_home,
        fake_host,
    ):
        res = _record(
            tmp_path,
            "claude",
            "priv",
            "privacy filter check",
            _research(
                overrides={"local": {"result": "used", "query": "q", "note": bad}}
            ),
        )
        assert res.returncode != 0 and "privacy" in res.stderr.lower()
        assert bad not in res.stderr
    # Prose mentioning Bearer authentication must not be rejected as a token.
    prose = _record(
        tmp_path,
        "claude",
        "priv-ok",
        "privacy filter check",
        _research(
            topic="privacy filter check",
            overrides={
                "local": {
                    "result": "used",
                    "query": "privacy filter check",
                    "note": "How does Bearer authentication work?",
                }
            },
        ),
    )
    assert prose.returncode == 0, prose.stderr
    key_res = _cli(
        [
            "--record",
            "--harness",
            "claude",
            "--session",
            "priv-k",
            "--topic",
            "privacy filter check",
            "--file",
            "-",
        ],
        tmp_path,
        json.dumps({"research": [{fake_gh: fake_home}]}),
    )
    assert key_res.returncode != 0 and "privacy" in key_res.stderr.lower()
    assert fake_gh not in key_res.stderr and fake_home not in key_res.stderr

    # F2: non-list options must refuse cleanly rather than crashing into fail-open.
    bad_opts = json.dumps(
        {
            "session_id": "opts-1",
            "tool_name": "AskUserQuestion",
            "tool_input": {"questions": [{"question": "Pick one?", "options": 123}]},
        }
    )
    opts_proc = _cli(["--harness", "claude"], tmp_path, bad_opts)
    assert _denied("claude", opts_proc.stdout)[0] and opts_proc.stderr == ""

    # F4: private session_id must not be echoed verbatim in refusal hints.
    sid_proc = _cli(
        ["--harness", "claude"], tmp_path, _payload("claude", fake_home, "Pick one?")
    )
    denied, reason = _denied("claude", sid_proc.stdout)
    assert denied and fake_home not in reason and "<session-id>" in reason

    # F5: unreadable --file must not echo the local path in stderr.
    miss = _cli(
        [
            "--record",
            "--harness",
            "claude",
            "--session",
            "s-miss",
            "--topic",
            "privacy filter check",
            "--file",
            fake_home,
        ],
        tmp_path,
    )
    assert miss.returncode != 0 and fake_home not in miss.stderr


def test_multi_question_surrogate_description_and_lock_timeout(
    tmp_path: Path,
) -> None:
    assert (
        _record(
            tmp_path,
            "claude",
            "mq-1",
            "daemon cache eviction policy",
            _research(),
        ).returncode
        == 0
    )
    # Mixed call (matching Q1 + unrelated Q2) must be refused without consuming.
    mixed = json.dumps(
        {
            "session_id": "mq-1",
            "tool_name": "AskUserQuestion",
            "tool_input": {
                "questions": [
                    {"question": "Which cache eviction policy for the daemon?"},
                    {"question": "Which TLS cipher suite should we pick?"},
                ]
            },
        }
    )
    assert _denied("claude", _cli(["--harness", "claude"], tmp_path, mixed).stdout)[0]

    # Lone Unicode surrogate refuses cleanly instead of crashing into fail-open.
    surrogate = json.dumps(
        {
            "session_id": "mq-1",
            "tool_name": "AskUserQuestion",
            "tool_input": {"questions": [{"question": "TLS cipher \ud800?"}]},
        },
        ensure_ascii=True,
    )
    sp = _cli(["--harness", "claude"], tmp_path, surrogate)
    assert _denied("claude", sp.stdout)[0] and sp.stderr == ""

    # Dict option description words must not satisfy topic matching.
    desc_only = json.dumps(
        {
            "session_id": "mq-1",
            "tool_name": "AskUserQuestion",
            "tool_input": {
                "questions": [
                    {
                        "question": "Which cipher suite?",
                        "options": [
                            {
                                "label": "AES",
                                "description": "Pros: daemon cache eviction policy",
                            }
                        ],
                    }
                ]
            },
        }
    )
    assert _denied("claude", _cli(["--harness", "claude"], tmp_path, desc_only).stdout)[
        0
    ]

    # Matching multi-question call passes.
    both_ok = json.dumps(
        {
            "session_id": "mq-1",
            "tool_name": "AskUserQuestion",
            "tool_input": {
                "questions": [
                    {"question": "Which cache eviction policy for the daemon?"},
                    {"question": "Should the daemon tune cache eviction size?"},
                ]
            },
        }
    )
    assert _allowed("claude", _cli(["--harness", "claude"], tmp_path, both_ok).stdout)

    # Bounded _lock raises TimeoutError when held by another process.
    import importlib.util

    spec = importlib.util.spec_from_file_location("rqg_lock_test", HOOK)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    lock_path = tmp_path / ".busy.lock"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import fcntl, sys, time; "
                "f = open(sys.argv[1], 'a+'); "
                "fcntl.flock(f.fileno(), fcntl.LOCK_EX); "
                "print('ready', flush=True); "
                "time.sleep(5)"
            ),
            str(lock_path),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout and holder.stdout.readline().strip() == "ready"
        with (
            pytest.raises(TimeoutError, match="lock timeout"),
            mod._lock(lock_path, timeout=0.15),
        ):
            pass
    finally:
        holder.terminate()
        holder.wait(timeout=5)


def test_policy_fixes_boilerplate_tradeoffs_stdin_ownership_and_counts(
    tmp_path: Path,
) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("rqg_policy_test", HOOK)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Finding 4: boilerplate words & option-only matches must NOT unlock unrelated prompts.
    assert (
        _record(
            tmp_path,
            "claude",
            "bp-1",
            "daemon cache eviction policy",
            _research(),
        ).returncode
        == 0
    )
    assert (
        _record(
            tmp_path,
            "claude",
            "bp-2",
            "option recommended choice",
            _research(),
        ).returncode
        != 0
    )
    assert (
        _record(
            tmp_path,
            "claude",
            "bp-2",
            "option recommended cache",
            _research(),
        ).returncode
        == 0
    )
    assert _denied(
        "claude",
        _cli(
            ["--harness", "claude"],
            tmp_path,
            _payload(
                "claude",
                "bp-2",
                "Which approach should we choose?",
                header="Choice",
                options=["Option A (Recommended)", "Option B"],
            ),
        ).stdout,
    )[0]
    opt_only = _payload(
        "claude",
        "bp-1",
        "Which TLS cipher suite?",
        header="TLS",
        options=["daemon cache eviction", "other"],
    )
    assert _denied("claude", _cli(["--harness", "claude"], tmp_path, opt_only).stdout)[
        0
    ]

    # Finding 5: **Pros:**, **Cons:**, and leading-whitespace Cons: stripped via sibling regexes.
    for opt in (
        "Option A **Pros:** daemon cache eviction",
        "  Cons: daemon cache eviction",
        "Option B — **Cons**: daemon cache eviction",
    ):
        p = _payload("agy", "bp-1", "Which cipher suite?", options=[opt, "Other"])
        assert _denied("agy", _cli(["--harness", "agy"], tmp_path, p).stdout)[0]

    # Finding 6: explicit --file required; /dev/null rejected; bounded _read_stdin times out on open pipe.
    no_file = _cli(
        ["--record", "--harness", "claude", "--session", "nf", "--topic", "hook stdin"],
        tmp_path,
    )
    assert no_file.returncode != 0 and "--file" in no_file.stderr
    devnull_res = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(HOOK),
            "--record",
            "--harness",
            "claude",
            "--session",
            "dn",
            "--topic",
            "hook stdin",
            "--file",
            "-",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env={**os.environ, "RESEARCH_GATE_STATE_DIR": str(tmp_path)},
        timeout=10,
        check=False,
    )
    assert devnull_res.returncode != 0
    r_fd, w_fd = os.pipe()
    old_stdin = sys.stdin
    try:
        sys.stdin = os.fdopen(r_fd, "r", closefd=False)
        with pytest.raises(TimeoutError, match="timed out"):
            mod._read_stdin(timeout=0.15)
    finally:
        sys.stdin.close()
        sys.stdin = old_stdin
        os.close(r_fd)
        os.close(w_fd)

    # Finding 2: receipt ownership (harness, session_key) and consumed/retry_count types enforced.
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir(parents=True, exist_ok=True)
    for name, bad in (
        ("own-h", {"harness": "codex", "session_key": "own-h", "consumed": False}),
        ("own-k", {"harness": "claude", "session_key": "other", "consumed": False}),
        ("own-c", {"harness": "claude", "session_key": "own-c", "consumed": "no"}),
        (
            "own-rb",
            {
                "harness": "claude",
                "session_key": "own-rb",
                "consumed": True,
                "consumed_at": datetime.now(UTC).isoformat(),
                "consumed_question_sha256": "x" * 64,
                "retry_count": True,
            },
        ),
        (
            "own-rn",
            {
                "harness": "claude",
                "session_key": "own-rn",
                "consumed": True,
                "consumed_at": datetime.now(UTC).isoformat(),
                "retry_count": -5,
            },
        ),
    ):
        (sess_dir / f"claude-{name}.json").write_text(
            json.dumps(
                {
                    "schema": "dotfiles-v2/research-question-receipt/1",
                    "mode": "research",
                    "topic": "daemon cache eviction policy",
                    "research": _research(),
                    **bad,
                }
            ),
            encoding="utf-8",
        )
        out = _cli(
            ["--harness", "claude"],
            tmp_path,
            _payload("claude", name, "Which cache eviction policy for the daemon?"),
        ).stdout
        assert _denied("claude", out)[0], name

    # Finding 1: non-Route-0 not-applicable route is allowed with note and counted in stats.
    na_state = tmp_path / "na-state"
    assert (
        _record(
            na_state,
            "claude",
            "na-1",
            "daemon cache eviction policy",
            _research(
                overrides={
                    "openwiki": {
                        "result": "not-applicable",
                        "note": "No OpenWiki workspace for this topic",
                    }
                }
            ),
        ).returncode
        == 0
    )
    assert _allowed(
        "claude",
        _cli(
            ["--harness", "claude"],
            na_state,
            _payload("claude", "na-1", "Which cache eviction policy for the daemon?"),
        ).stdout,
    )
    assert _stats(na_state)["not_applicable_routes"] == 1

    # Finding 3: non-object JSON payload fails open with stderr warning AND counts hook_errors.
    before_err = _stats(na_state)["hook_errors"]
    non_obj = _cli(["--harness", "claude"], na_state, "[]")
    assert _allowed("claude", non_obj.stdout) and non_obj.stderr.strip()
    assert _stats(na_state)["hook_errors"] == before_err + 1

    # Fresh-review F1: changed option description or Pros: body must NOT pass as retry.
    f1_state = tmp_path / "f1-state"
    assert (
        _record(
            f1_state, "claude", "f1", "daemon cache eviction", _research()
        ).returncode
        == 0
    )

    def _q_desc(desc: str) -> str:
        return json.dumps(
            {
                "session_id": "f1",
                "tool_name": "AskUserQuestion",
                "tool_input": {
                    "questions": [
                        {
                            "question": "Cache eviction?",
                            "options": [{"label": "LRU", "description": desc}],
                        }
                    ]
                },
            }
        )

    assert _allowed(
        "claude", _cli(["--harness", "claude"], f1_state, _q_desc("Low memory")).stdout
    )
    assert _denied(
        "claude", _cli(["--harness", "claude"], f1_state, _q_desc("High disk")).stdout
    )[0]

    # Fresh-review F2: inflected boilerplate filtered; routes/route and policies/policy match.
    assert (
        _record(
            f1_state,
            "claude",
            "f2-bp",
            "approaches picks selects defaults uses",
            _research(),
        ).returncode
        != 0
    )
    assert mod._topic_ok("hook routes", "Which hook route?", "Which hook route?")
    assert mod._topic_ok("cache policies", "Which cache policy?", "Which cache policy?")
    assert mod._topic_ok("daemon caches", "Which daemon cache?", "Which daemon cache?")


def test_d502_locks_topic_query_payload_file_selection_and_types(
    tmp_path: Path,
) -> None:
    import importlib.util
    import time

    spec = importlib.util.spec_from_file_location("rqg_d502_test", HOOK)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # 1. Print decision before event log + shared deadline well below 10s.
    ev_lock = tmp_path / ".events.lock"
    sess_lock = tmp_path / ".sessions.lock"
    ev_lock.parent.mkdir(parents=True, exist_ok=True)
    lock_script = (
        "import fcntl, sys, time; "
        "f = open(sys.argv[1], 'a+'); "
        "fcntl.flock(f.fileno(), fcntl.LOCK_EX); "
        "print('ready', flush=True); "
        "time.sleep(float(sys.argv[2]))"
    )
    ev_holder = subprocess.Popen(
        [sys.executable, "-c", lock_script, str(ev_lock), "8"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert ev_holder.stdout and ev_holder.stdout.readline().strip() == "ready"
        # Both locks held concurrently; .sessions.lock released at 0.6s while .events.lock stays held.
        sess_short = subprocess.Popen(
            [sys.executable, "-c", lock_script, str(sess_lock), "0.6"],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert sess_short.stdout and sess_short.stdout.readline().strip() == "ready"
            t0 = time.monotonic()
            p_refuse = _cli(
                ["--harness", "claude"],
                tmp_path,
                _payload("claude", "lk-ev", "Which cache policy?"),
            )
            elapsed_ev = time.monotonic() - t0
            assert p_refuse.returncode == 0 and _denied("claude", p_refuse.stdout)[0]
            assert elapsed_ev < 2.5, f"refusal delayed by locks: {elapsed_ev:.2f}s"
        finally:
            sess_short.wait(timeout=5)

        # Both locks held indefinitely (8s each) -> shared deadline triggers fail-open < 6.0s.
        sess_holder = subprocess.Popen(
            [sys.executable, "-c", lock_script, str(sess_lock), "8"],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert (
                sess_holder.stdout and sess_holder.stdout.readline().strip() == "ready"
            )
            t1 = time.monotonic()
            p_both = _cli(
                ["--harness", "claude"],
                tmp_path,
                _payload("claude", "lk-both", "Which cache policy?"),
            )
            elapsed_both = time.monotonic() - t1
            assert p_both.returncode == 0 and _allowed("claude", p_both.stdout)
            assert "TimeoutError" in p_both.stderr
            assert elapsed_both < 6.0, f"exceeded shared deadline: {elapsed_both:.2f}s"
        finally:
            sess_holder.terminate()
            sess_holder.wait(timeout=5)
    finally:
        ev_holder.terminate()
        ev_holder.wait(timeout=5)

    # 2a. Extended stopwords + real majority (len // 2 + 1).
    t_state = tmp_path / "topic-state"
    assert (
        _record(
            t_state, "claude", "sw-all", "add new now keep will does all", _research()
        ).returncode
        != 0
    )
    assert not mod._topic_ok(
        "add new cache now",
        "Should we add new auth now?",
        "Should we add new auth now?",
    )
    assert not mod._topic_ok(
        "daemon cache eviction policy",
        "Which cache eviction?",
        "Which cache eviction?",
    )
    assert mod._topic_ok(
        "daemon cache eviction policy",
        "Which daemon cache eviction?",
        "Which daemon cache eviction?",
    )

    # 2b. Topic keywords required in decisions query AND >= 1 used route query.
    bad_dec = _research(
        topic="daemon cache eviction policy",
        overrides={"decisions": {"query": "totally unrelated words"}},
    )
    assert (
        _record(
            t_state, "claude", "qb-1", "daemon cache eviction policy", bad_dec
        ).returncode
        != 0
    )
    bad_used = _research(
        topic="daemon cache eviction policy",
        overrides={"local": {"result": "used", "query": "unrelated stuff"}},
    )
    assert (
        _record(
            t_state, "claude", "qb-2", "daemon cache eviction policy", bad_used
        ).returncode
        != 0
    )
    dec_only_used = _research(
        topic="daemon cache eviction policy",
        overrides={"local": {"result": "no-hit", "query": "unrelated"}},
    )
    assert (
        _record(
            t_state, "claude", "qb-3", "daemon cache eviction policy", dec_only_used
        ).returncode
        != 0
    )
    github_used = _research(
        topic="daemon cache eviction policy",
        overrides={
            "local": {"result": "no-hit", "query": "unrelated"},
            "github": {"result": "used"},
        },
    )
    assert (
        _record(
            t_state, "claude", "qb-3-ok", "daemon cache eviction policy", github_used
        ).returncode
        == 0
    )
    local_only_used = _research(
        topic="daemon cache eviction policy",
        overrides={"decisions": {"result": "no-hit"}},
    )
    assert (
        _record(
            t_state, "claude", "qb-4", "daemon cache eviction policy", local_only_used
        ).returncode
        == 0
    )

    # 2c. Consumed research payload hash cannot be re-recorded in same session.
    reuse_payload = _research(topic="daemon cache eviction policy")
    assert (
        _record(
            t_state, "claude", "ph-1", "daemon cache eviction policy", reuse_payload
        ).returncode
        == 0
    )
    q_ok = _payload("claude", "ph-1", "Which daemon cache eviction policy?")
    assert _allowed("claude", _cli(["--harness", "claude"], t_state, q_ok).stdout)
    # Intervening exception must preserve consumed_payload_hashes.
    assert (
        _cli(
            [
                "--exception",
                "--harness",
                "claude",
                "--session",
                "ph-1",
                "--category",
                "owner-only",
                "--topic",
                "hardware signing key",
                "--reason",
                "Requires owner physical security key approval.",
            ],
            t_state,
        ).returncode
        == 0
    )
    dup = _record(
        t_state, "claude", "ph-1", "daemon cache eviction policy", reuse_payload
    )
    assert dup.returncode != 0 and "already consumed" in dup.stderr.lower()
    padded_payload = [
        {**e, "query": f"  {e['query']}  ", "note": f"{e['note']} "}
        for e in reuse_payload
    ]
    dup_ws = _record(
        t_state, "claude", "ph-1", "daemon cache eviction policy", padded_payload
    )
    assert dup_ws.returncode != 0 and "already consumed" in dup_ws.stderr.lower()

    # 4. --file allows regular files and bounded pipes; rejects devices/dirs/oversized.
    f_state = tmp_path / "file-state"
    valid_json = json.dumps(
        {"research": _research(topic="daemon cache eviction policy")}
    )
    devstdin = _cli(
        [
            "--record",
            "--harness",
            "claude",
            "--session",
            "ds-1",
            "--topic",
            "daemon cache eviction policy",
            "--file",
            "/dev/stdin",
        ],
        f_state,
        valid_json,
    )
    assert devstdin.returncode == 0, devstdin.stderr
    for bad_path in ("/dev/null", str(tmp_path)):
        bad_f = _cli(
            [
                "--record",
                "--harness",
                "claude",
                "--session",
                "bf-1",
                "--topic",
                "daemon cache eviction policy",
                "--file",
                bad_path,
            ],
            f_state,
        )
        assert bad_f.returncode != 0
    big_file = tmp_path / "big.json"
    big_file.write_bytes(b" " * (1_048_576 + 1))
    big_res = _cli(
        [
            "--record",
            "--harness",
            "claude",
            "--session",
            "big-1",
            "--topic",
            "daemon cache eviction policy",
            "--file",
            str(big_file),
        ],
        f_state,
    )
    assert big_res.returncode != 0 and "size" in big_res.stderr.lower()
    fifo = tmp_path / "in.fifo"
    os.mkfifo(fifo)
    fifo_nowriter = _cli(
        [
            "--record",
            "--harness",
            "claude",
            "--session",
            "fi-1",
            "--topic",
            "daemon cache eviction policy",
            "--file",
            str(fifo),
        ],
        f_state,
    )
    assert fifo_nowriter.returncode != 0
    w_fd = os.open(str(fifo), os.O_RDWR | os.O_NONBLOCK)
    try:
        with pytest.raises(TimeoutError, match="timed out"):
            mod._read_file(str(fifo), timeout=0.15)
    finally:
        os.close(w_fd)

    # 5a. Selection mode enters retry fingerprint.
    sm_state = tmp_path / "sm-state"
    assert (
        _record(
            sm_state, "claude", "sm-1", "daemon cache eviction policy", _research()
        ).returncode
        == 0
    )

    def _sm_call(extra: dict[str, Any], opt_other: bool = False) -> str:
        return json.dumps(
            {
                "session_id": "sm-1",
                "tool_name": "AskUserQuestion",
                "tool_input": {
                    "questions": [
                        {
                            "question": "Which daemon cache eviction policy?",
                            "options": [
                                {"label": "LRU", "is_other": opt_other},
                                {"label": "LFU"},
                            ],
                            **extra,
                        }
                    ]
                },
            }
        )

    assert _allowed(
        "claude",
        _cli(
            ["--harness", "claude"], sm_state, _sm_call({"multiSelect": False})
        ).stdout,
    )
    for changed in (
        _sm_call({"multiSelect": True}),
        _sm_call({"is_multi_select": True}),
        _sm_call({"multi_select": True}),
        _sm_call({"is_other": True}),
        _sm_call({"multiSelect": False}, opt_other=True),
    ):
        assert _denied(
            "claude", _cli(["--harness", "claude"], sm_state, changed).stdout
        )[0]

    # 5b. Non-string reason/category in stored exception receipts are refused.
    ex_dir = tmp_path / "ex-state" / "sessions"
    ex_dir.mkdir(parents=True, exist_ok=True)
    for sid, cat_val, rsn_val in (
        ("ns-r", "owner-only", ["long enough list reason text"]),
        ("ns-c", 12345, "Valid string reason over fifteen chars."),
    ):
        (ex_dir / f"claude-{sid}.json").write_text(
            json.dumps(
                {
                    "schema": "dotfiles-v2/research-question-receipt/1",
                    "mode": "exception",
                    "harness": "claude",
                    "session_key": sid,
                    "topic": "daemon cache eviction policy",
                    "category": cat_val,
                    "reason": rsn_val,
                    "consumed": False,
                }
            ),
            encoding="utf-8",
        )
        out = _cli(
            ["--harness", "claude"],
            tmp_path / "ex-state",
            _payload("claude", sid, "Which daemon cache eviction policy?"),
        ).stdout
        denied, reason = _denied("claude", out)
        assert denied and "strings" in reason.lower()


def test_d506_canonical_route_hash_ident_lock_and_corrupt_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno
    import importlib.util

    spec = importlib.util.spec_from_file_location("rqg_d506_test", HOOK)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    failures: list[str] = []

    # F1: extra non-canonical route must not satisfy the topic-matched 'used' check.
    f1_state = tmp_path / "f1"
    bypass = _research(
        topic="daemon cache eviction policy",
        overrides={
            "decisions": {"result": "no-hit"},
            "local": {"result": "used", "query": "unrelated words"},
            **{
                r: {"result": "no-hit", "query": "unrelated words"}
                for r in ALL_ROUTES
                if r not in {"decisions", "local"}
            },
        },
        extras=[
            {
                "route": "fake-extra",
                "query": "daemon cache eviction policy",
                "result": "used",
                "note": "",
            }
        ],
    )
    f1_res = _record(
        f1_state, "claude", "f1-extra", "daemon cache eviction policy", bypass
    )
    if f1_res.returncode == 0:
        failures.append("F1: non-canonical extra route bypassed used-route check")

    # F2: omitted empty optional fields or swapped research[1:] order keep same hash.
    f2_state = tmp_path / "f2"
    base_res = _research(topic="daemon cache eviction policy")
    assert (
        _record(
            f2_state, "claude", "f2-1", "daemon cache eviction policy", base_res
        ).returncode
        == 0
    )
    assert _allowed(
        "claude",
        _cli(
            ["--harness", "claude"],
            f2_state,
            _payload("claude", "f2-1", "Which daemon cache eviction policy?"),
        ).stdout,
    )
    omitted_note = [{k: v for k, v in e.items() if k != "note"} for e in base_res]
    r_omit = _record(
        f2_state, "claude", "f2-1", "daemon cache eviction policy", omitted_note
    )
    if r_omit.returncode == 0 or "already consumed" not in r_omit.stderr.lower():
        failures.append(f"F2a: omitted empty note bypassed hash ({r_omit.returncode})")
    swapped = list(base_res)
    swapped[2], swapped[3] = swapped[3], swapped[2]
    r_swap = _record(
        f2_state, "claude", "f2-1", "daemon cache eviction policy", swapped
    )
    if r_swap.returncode == 0 or "already consumed" not in r_swap.stderr.lower():
        failures.append(
            f"F2b: swapped research[1:] bypassed hash ({r_swap.returncode})"
        )

    # F3: structured ident prevents ' | ' collisions across question/label/description.
    f3_state = tmp_path / "f3"
    assert (
        _record(
            f3_state, "claude", "f3-1", "daemon cache eviction policy", base_res
        ).returncode
        == 0
    )

    def _f3_call(q_text: str, label: str, desc: str) -> str:
        return json.dumps(
            {
                "session_id": "f3-1",
                "tool_name": "AskUserQuestion",
                "tool_input": {
                    "questions": [
                        {
                            "question": q_text,
                            "options": [{"label": label, "description": desc}],
                        }
                    ]
                },
            }
        )

    assert _allowed(
        "claude",
        _cli(
            ["--harness", "claude"],
            f3_state,
            _f3_call("Which daemon cache eviction? | A", "B", "C"),
        ).stdout,
    )
    f3_retry = _cli(
        ["--harness", "claude"],
        f3_state,
        _f3_call("Which daemon cache eviction?", "A", "B | C"),
    ).stdout
    if not _denied("claude", f3_retry)[0]:
        failures.append("F3: ' | ' field-boundary shift collided on retry hash")

    # F4: _lock closes fd when fcntl.flock raises non-BlockingIOError OSError.
    opened: list[int] = []
    closed: list[int] = []
    real_open, real_close = os.open, os.close

    def _track_open(*args: Any, **kwargs: Any) -> int:
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    def _track_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    def _boom_flock(fd: int, op: int) -> None:
        raise OSError(errno.ENOLCK, "no locks")

    monkeypatch.setattr(mod.os, "open", _track_open)
    monkeypatch.setattr(mod.os, "close", _track_close)
    monkeypatch.setattr(mod.fcntl, "flock", _boom_flock)
    try:
        with mod._lock(tmp_path / ".err.lock"):
            pass
    except OSError:
        pass
    finally:
        for fd in opened:
            if fd not in closed:
                real_close(fd)
                failures.append("F4: _lock leaked fd on non-BlockingIOError OSError")
    assert opened, "expected _lock to open lock file"

    # F5: corrupt existing session file emits stderr warning without echoing local path.
    f5_state = tmp_path / "f5"
    f5_file = f5_state / "sessions" / "claude-corrupt-warn.json"
    f5_file.parent.mkdir(parents=True, exist_ok=True)
    f5_file.write_text("{corrupt", encoding="utf-8")
    f5_res = _record(
        f5_state, "claude", "corrupt-warn", "daemon cache eviction policy", base_res
    )
    if (
        f5_res.returncode != 0
        or "warning: existing session receipt unreadable" not in f5_res.stderr.lower()
        or str(f5_state) in f5_res.stderr
    ):
        failures.append(f"F5: missing corrupt-receipt warning ({f5_res.stderr!r})")

    assert not failures, "\n".join(failures)
