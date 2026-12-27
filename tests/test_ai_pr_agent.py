"""Offline tests for .github/ai-pr/agent.py: who may start it, what a model sees, what happens without credit, and
what a fix may change. No test reaches a network."""

from __future__ import annotations

import base64
import importlib.util
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "ai_pr_agent", Path(__file__).resolve().parents[1] / ".github/ai-pr/agent.py"
)
assert _SPEC and _SPEC.loader
agent: Any = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(agent)

REPO = "ray-manaloto/dotfiles-v2"
HEAD = "a" * 40
LIB = "unix/home/.config/mise/lib/"
FAKE_KEY = "sk-" + "proj-" + "AbCdEf1234567890"
FINDING = {
    "file": "a.py",
    "line": 2,
    "severity": "high",
    "title": "Crash for @owner <!-- x",
    "trigger": "an empty input list",
    "consequence": "raises an IndexError",
    "fix_hint": "",
}


def make_pr(**changes: Any) -> dict[str, Any]:
    repo = {"full_name": REPO, "visibility": "public", "default_branch": "main"}
    pr = {
        "number": 7,
        "state": "open",
        "draft": False,
        "auto_merge": None,
        "user": {"login": "dev"},
        "head": {"ref": "wt/x", "sha": HEAD, "repo": dict(repo)},
        "base": {"ref": "main", "sha": "b" * 40, "repo": dict(repo)},
    }
    for path, value in changes.items():
        *parents, last = path.split("__")
        spot: Any = pr
        for key in parents:
            spot = spot[key]
        spot[last] = value
    return pr


class GitHub:
    """Stands in for `gh api`: answers by the end of the path and records what was sent."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.sent: list[tuple[tuple[str, ...], Any]] = []

    def __call__(self, *args: str, data: Any = None) -> str:
        if data is not None:
            self.sent.append((args, data))
        path = args[-1].split("?")[0]
        hits = [k for k in self.answers if path.endswith(k)]
        if not hits:
            raise agent.Skip(f"HTTP 404 {path}")
        got = self.answers[max(hits, key=len)]
        if isinstance(got, str):
            return got
        return json.dumps([got] if "--slurp" in args else got)


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Run one command; returns its outputs, the step summary and the fake GitHub."""

    def go(
        command: str, answers: dict[str, Any], **env: str
    ) -> tuple[dict[str, Any], str, GitHub]:
        hub = GitHub(answers)
        out, summary = tmp_path / "out", tmp_path / "summary"
        out.write_text("")
        summary.write_text("")
        monkeypatch.setattr(agent, "gh_text", hub)
        base = {
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_OUTPUT": str(out),
            "GITHUB_STEP_SUMMARY": str(summary),
            "PR_NUMBER": "7",
            "ACTOR": "dev",
            "ALLOWED_BOTS": "app[bot]",
            "FIX_PREFIXES": LIB,
            "REQUIRED_CHECKS": "Lint and gates",
        }
        for key, value in {**base, **env}.items():
            monkeypatch.setenv(key, value)
        assert agent.main([command]) == 0
        lines = out.read_text().splitlines()
        return (
            {k: json.loads(v) for k, v in (x.split("=", 1) for x in lines)},
            summary.read_text(),
            hub,
        )

    return go


def provide(monkeypatch: pytest.MonkeyPatch, **answers: Any) -> list[str]:
    """Replace the providers; a string is the reason why one is not available. Returns who was asked."""
    asked: list[str] = []

    def make(name: str, answer: Any) -> tuple[str, Any]:
        def call(
            _env: Any, _prompt: str, data: str, _schema: Any
        ) -> tuple[str, int, int]:
            asked.append(name)
            assert FAKE_KEY not in data
            if isinstance(answer, str):
                raise agent.Unavailable(answer)
            return json.dumps(answer), 10, 5

        return name, call

    monkeypatch.setattr(agent, "PROVIDERS", [make(n, a) for n, a in answers.items()])
    return asked


ADMIN = {"collaborators/dev/permission": {"permission": "admin"}}
PATCH = "@@ -1,2 +1,3 @@\n a\n+b\n c"


def pr_answers(path: str = "a.py", **changes: Any) -> dict[str, Any]:
    files = [
        {"filename": path, "patch": PATCH, "status": "modified"},
        {"filename": "uv.lock", "patch": PATCH, "status": "modified"},
        {
            "filename": "b.py",
            "patch": f"@@ -1 +1 @@\n+k = '{FAKE_KEY}'",
            "status": "modified",
        },
    ]
    return {
        **ADMIN,
        "pulls/7": make_pr(**changes),
        "pulls/7/files": files,
        "pulls/7/commits": [],
    }


# ---------------------------------------------------------------- credit


@pytest.mark.parametrize(
    ("path", "claude", "openai", "asked", "text"),
    [
        (
            "a.py",
            {"findings": [FINDING]},
            {"findings": []},
            ["Claude"],
            "read by Claude.",
        ),
        (
            "hk.pkl",
            {"findings": []},
            {"findings": []},
            ["Claude", "OpenAI"],
            "read by Claude and OpenAI.",
        ),
        (
            "a.py",
            "HTTP 400 credit",
            {"findings": []},
            ["Claude", "OpenAI"],
            "Not available: Claude.",
        ),
        (
            "hk.pkl",
            {"findings": []},
            "HTTP 429",
            ["Claude", "OpenAI"],
            "Not available: OpenAI.",
        ),
    ],
)
def test_who_reviews(
    run: Any,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    claude: Any,
    openai: Any,
    asked: list[str],
    text: str,
) -> None:
    got = provide(monkeypatch, Claude=claude, OpenAI=openai)
    out, _, _ = run("review", pr_answers(path))
    assert got == asked
    body = out["review"]["body"]
    assert text in body
    assert "`uv.lock` (lock file)" in body and "`b.py` (looks like a secret)" in body


def test_no_credit_anywhere_is_quiet(run: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    provide(monkeypatch, Claude="HTTP 400 credit", OpenAI="HTTP 429 quota")
    out, summary, _ = run("review", pr_answers())
    assert out == {}
    assert "HTTP 400 credit" in summary and "no provider was available" in summary


def test_provider_error_hides_accounts_and_keys() -> None:
    raw = json.dumps(
        {
            "error": {
                "code": "invalid_api_key",
                "message": f"Bad key {FAKE_KEY} in org-AbC123",
            }
        }
    )
    assert (
        agent._why(401, raw.encode())
        == "HTTP 401 invalid_api_key: Bad key [secret] in [id]"
    )
    assert agent._why(502, b"<html>") == "HTTP 502"


def test_claude_sign_in_and_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, Any]] = []
    reply = {
        "stop_reason": "end_turn",
        "content": [{"type": "thinking"}, {"type": "text", "text": "{}"}],
    }

    def http(url: str, token: str, body: Any = None, **_: str) -> dict[str, Any]:
        calls.append((url, token, body))
        return [{"value": "jwt"}, {"access_token": "short"}, reply][len(calls) - 1]

    monkeypatch.setattr(agent, "http", http)
    env = {
        "ANTHROPIC_FEDERATION_RULE_ID": "r",
        "ANTHROPIC_ORGANIZATION_ID": "o",
        "ANTHROPIC_SERVICE_ACCOUNT_ID": "s",
        "ANTHROPIC_WORKSPACE_ID": "w",
        "CLAUDE_MODEL": "m",
    }
    with pytest.raises(agent.Unavailable, match="not set up"):
        agent.ask_claude(env, "p", "d", {})
    env |= {
        "ACTIONS_ID_TOKEN_REQUEST_URL": "https://gh.example/t?v=1",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "gh",
    }
    assert agent.ask_claude(env, "p", "d", {})[0] == "{}"
    assert calls[0][:2] == (
        "https://gh.example/t?v=1&audience=https%3A%2F%2Fapi.anthropic.com",
        "gh",
    )
    assert calls[1][2]["assertion"] == "jwt" and calls[2][1] == "short"
    assert "tools" not in calls[2][2]
    reply["stop_reason"] = "max_tokens"
    calls.clear()
    with pytest.raises(agent.Unavailable, match="max_tokens"):
        agent.ask_claude(env, "p", "d", {})


# ---------------------------------------------------------------- who and what


@pytest.mark.parametrize(
    ("changes", "env", "why"),
    [
        ({"head__repo__visibility": "private"}, {}, "public"),
        ({"base__repo__visibility": "internal"}, {}, "public"),
        ({"head__repo": None}, {}, "public"),
        ({"head__repo__full_name": "stranger/dotfiles-v2"}, {}, "fork"),
        ({"draft": True}, {}, "draft"),
        ({}, {"ACTOR": "stranger"}, "404"),
        ({}, {"ACTOR": "other[bot]"}, "not trusted"),
        ({"user__login": "other[bot]"}, {}, "not trusted"),
        ({}, {"PR_NUMBER": ""}, "number"),
    ],
)
def test_not_reviewed(
    run: Any, monkeypatch: pytest.MonkeyPatch, changes: Any, env: Any, why: str
) -> None:
    asked = provide(monkeypatch, Claude={"findings": []})
    out, summary, _ = run("review", pr_answers(**changes), **env)
    assert out == {} and asked == [] and why in summary


def test_write_access_is_not_enough(run: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    asked = provide(monkeypatch, Claude={"findings": []})
    run(
        "review",
        {**pr_answers(), "collaborators/dev/permission": {"permission": "write"}},
    )
    assert asked == []


def test_limit_keeps_risky_files() -> None:
    files = [
        {"filename": "a.py", "patch": PATCH},
        {"filename": "hk.pkl", "patch": PATCH},
    ]
    patches, lines, left_out = agent.pick_patches(files, limit=40)
    assert [p["file"] for p in patches] == ["hk.pkl"] and lines == {"hk.pkl": {2}}
    assert patches[0]["patch"].split("\n")[2] == "L2: +b"
    assert len(left_out) == 1 and "`a.py` (over the limit" in left_out[0]


def test_only_real_findings_and_safe_text() -> None:
    raw = [
        FINDING,
        {**FINDING, "line": 3},
        {**FINDING, "trigger": "x"},
        {**FINDING, "file": "c.py"},
        "x",
    ]
    body = agent.render_review(
        HEAD, [("Claude", {"findings": raw})], [], {"a.py": {2}}, []
    )
    assert body.count("- **F") == 1 and "`a.py:2`" in body
    assert "@owner" not in body and "<!-- x" not in body
    assert "[secret]" in agent.plain(f"leaks {FAKE_KEY}")


def test_comment_passes_pr_finish_and_is_updated_in_place(run: Any) -> None:
    spec = importlib.util.spec_from_file_location(
        "pr_finish", agent.ROOT / "tasks/py/pr_finish.py"
    )
    assert spec and spec.loader
    pr_finish: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pr_finish)
    body = agent.render_review(
        HEAD, [("Claude", {"findings": [FINDING]})], [], {"a.py": {2}}, []
    )
    ours = {
        "id": 5,
        "user": {"login": "github-actions[bot]", "type": "Bot"},
        "body": body,
    }
    assert pr_finish.pending_bot_comments([ours], []) == []

    other = {"id": 4, "user": {"login": "stranger"}, "body": body}
    review = json.dumps({"pr": 7, "head": HEAD, "body": "new"})
    answers = {
        "pulls/7": make_pr(),
        "issues/7/comments": [other, ours],
        "issues/comments/5": {},
    }
    _, _, hub = run("comment", answers, REVIEW=review)
    assert [(a[1], a[2].split("/")[-1], d) for a, d in hub.sent] == [
        ("PATCH", "5", {"body": "new"})
    ]
    _, summary, hub = run(
        "comment", {**answers, "pulls/7": make_pr(head__sha="c" * 40)}, REVIEW=review
    )
    assert hub.sent == [] and "newer commit" in summary


# ---------------------------------------------------------------- fix

TARGET = f"{LIB}tool.py"
EDIT = {"path": TARGET, "old": "y = 2", "new": "y = 3"}


def fix_answers(text: str = "x = 1\ny = 2\n", **changes: Any) -> dict[str, Any]:
    jobs = {"jobs": [{"id": 3, "name": "Lint and gates", "conclusion": "failure"}]}
    return {
        **pr_answers(TARGET, **changes),
        "contents/" + TARGET: {"content": base64.b64encode(text.encode()).decode()},
        "runs/9/jobs": jobs,
        "jobs/3/logs": f"\x1b[31mboom\x1b[0m {FAKE_KEY}",
        "graphql": {"data": {"createCommitOnBranch": {"commit": {"oid": "d" * 40}}}},
    }


def test_fix_from_failed_check_to_commit(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    provide(monkeypatch, Claude={"summary": "fix y [skip ci] @dev", "edits": [EDIT]})
    out, _, _ = run("propose", fix_answers(), RUN_ID="9", RUN_SHA=HEAD)
    assert out["fix"]["edits"] == [EDIT] and out["fix"]["head"] == HEAD
    _, summary, hub = run("publish", fix_answers(), FIX=json.dumps(out["fix"]))
    change = hub.sent[0][1]["variables"]["i"]
    assert (
        change["expectedHeadOid"] == HEAD and change["branch"]["branchName"] == "wt/x"
    )
    assert change["message"]["headline"] == "fix(ai): fix y skip ci dev"
    assert (
        base64.b64decode(change["fileChanges"]["additions"][0]["contents"])
        == b"x = 1\ny = 3\n"
    )
    assert "dddddddddd" in summary


@pytest.mark.parametrize(
    ("changes", "env", "why"),
    [
        ({"auto_merge": {"method": "squash"}}, {}, "auto-merge"),
        ({"head__ref": "mise/upgrade-apt"}, {}, "update branches"),
        ({"head__ref": "main"}, {}, "base branch"),
        ({}, {"RUN_SHA": "c" * 40}, "older commit"),
        ({}, {"REQUIRED_CHECKS": "Other"}, "no check"),
        ({}, {"FIX_PREFIXES": "app/"}, "no file"),
        ({}, {"RUN_ID": "", "COMMENT_BODY": "/ai-fixup"}, "the command is"),
        ({}, {"RUN_ID": "", "COMMENT_BODY": "/ai-fix F1"}, "no such finding"),
    ],
)
def test_no_fix(
    run: Any, monkeypatch: pytest.MonkeyPatch, changes: Any, env: Any, why: str
) -> None:
    asked = provide(monkeypatch, Claude={"summary": "", "edits": [EDIT]})
    answers = {**fix_answers(**changes), "issues/7/comments": []}
    out, summary, _ = run("propose", answers, **{"RUN_ID": "9", "RUN_SHA": HEAD, **env})
    assert out == {} and asked == [] and why in summary


def test_two_fixer_commits_are_the_end(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = provide(monkeypatch, Claude={"summary": "", "edits": [EDIT]})
    commits = [{"author": {"login": agent.FIX_BOT}}] * 2
    run(
        "propose",
        {**fix_answers(), "pulls/7/commits": commits},
        RUN_ID="9",
        RUN_SHA=HEAD,
    )
    assert asked == []


def test_fix_one_finding_of_this_commit(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    two = {"findings": [FINDING, {**FINDING, "title": "Second thing"}]}
    body = agent.render_review(HEAD, [("Claude", two)], [], {"a.py": {2}}, [])
    seen: list[str] = []

    def call(_env: Any, _prompt: str, data: str, _schema: Any) -> tuple[str, int, int]:
        seen.append(json.loads(data)["report"])
        return json.dumps({"summary": "s", "edits": [EDIT]}), 1, 1

    monkeypatch.setattr(agent, "PROVIDERS", [("Claude", call)])
    thread = [{"id": 1, "user": {"login": agent.REVIEW_BOT}, "body": body}]
    out, _, _ = run(
        "propose",
        {**fix_answers(), "issues/7/comments": thread},
        COMMENT_BODY="/ai-fix f2",
    )
    assert out["fix"] and "Second thing" in seen[0] and "Crash" not in seen[0]


@pytest.mark.parametrize(
    "edit",
    [
        {**EDIT, "path": "tasks/py/pr_finish.py"},
        {**EDIT, "path": f"{LIB}../../x.py"},
        {**EDIT, "path": f"{LIB}hook_guard.py"},
        {**EDIT, "path": f"{LIB}data.json"},
        {**EDIT, "old": "="},
        {**EDIT, "old": ""},
        {**EDIT, "new": FAKE_KEY},
        {"path": TARGET},
    ],
)
def test_refused_edits(edit: dict[str, str]) -> None:
    with pytest.raises(agent.Skip):
        agent.apply_edits([edit], lambda _: "x = 1\ny = 2\n", [LIB])


def test_apply_writes_plain_files_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = tmp_path / TARGET
    file.parent.mkdir(parents=True)
    file.write_bytes(b"x = 1\r\ny = 2")
    git = ["git", "-C", str(tmp_path)]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "--", TARGET], check=True)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setenv("PR_DIR", str(tmp_path))
    monkeypatch.setenv("FIX", json.dumps({"edits": [EDIT]}))
    monkeypatch.setenv("FIX_PREFIXES", LIB)
    assert agent.main(["apply"]) == 0
    assert file.read_bytes() == b"x = 1\r\ny = 3"
    file.write_bytes(b"y = 2")
    subprocess.run([*git, "update-index", "--chmod=+x", "--", TARGET], check=True)
    assert agent.main(["apply"]) == 3
