"""Offline tests for .github/ai-pr/agent.py: who may start it, what a model sees, what happens without credit, and
what a fix may change. No test reaches a network."""

from __future__ import annotations

import base64
import http.client
import importlib.util
import io
import json
import random
import string
import subprocess
from email.message import Message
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
# betterleaks skips values that repeat or have an example's shape, so the made-up ones are random, the same each run.
_RANDOM = random.Random(26)


def fake(size: int, chars: str = string.ascii_letters + string.digits) -> str:
    return "".join(_RANDOM.choice(chars) for _ in range(size))


FAKE_KEY = "gh" + "p_" + fake(36)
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
        "commits": 0,
        "changed_files": 3,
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
            raise agent.Missing(f"HTTP 404 {path}")
        got = self.answers[max(hits, key=len)]
        if isinstance(got, Exception):
            raise got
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
            "GITHUB_ACTOR": "dev",
            "GITHUB_TRIGGERING_ACTOR": "dev",
            "RUN_ACTOR": "dev",
            "FIX_FILES": f"{LIB}*.py",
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
                "message": f"In org-AbC123 a bad key {FAKE_KEY}",
            }
        }
    )
    assert (
        agent._why(401, raw.encode())
        == "HTTP 401 invalid_api_key: In [id] a bad key [secret]"
    )
    assert agent._why(502, b"<html>") == "HTTP 502"


def test_a_broken_connection_counts_as_no_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Broken:
        def open(self, *_: Any, **__: Any) -> Any:
            raise http.client.IncompleteRead(b"{")

    monkeypatch.setattr(agent.urllib.request, "build_opener", lambda *_: Broken())
    with pytest.raises(agent.Unavailable, match="IncompleteRead"):
        agent.http("https://api.example", "")


def test_an_error_answer_that_breaks_off_keeps_its_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Reset(io.BytesIO):
        def read(self, *_: Any) -> bytes:
            raise ConnectionResetError

    class Broken:
        def open(self, *_: Any, **__: Any) -> Any:
            raise agent.urllib.error.HTTPError("", 529, "", Message(), Reset())

    monkeypatch.setattr(agent.urllib.request, "build_opener", lambda *_: Broken())
    with pytest.raises(agent.Unavailable, match="HTTP 529"):
        agent.http("https://api.example", "")


def test_claude_sign_in_and_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, Any]] = []
    reply = {
        "stop_reason": "end_turn",
        "content": [{"type": "thinking"}, {"type": "text", "text": "{}"}],
    }

    headers: list[dict[str, str]] = []

    def http(url: str, token: str, body: Any = None, **more: str) -> dict[str, Any]:
        calls.append((url, token, body))
        headers.append(more)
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
    assert headers[2] == {"anthropic_version": "2026-10-21"}
    reply["stop_reason"] = "max_tokens"
    calls.clear()
    with pytest.raises(agent.Unavailable, match="max_tokens"):
        agent.ask_claude(env, "p", "d", {})


def test_openai_request_and_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, Any]] = []
    reply = {
        "status": "completed",
        "output": [
            {"type": "reasoning"},
            {"type": "message", "content": [{"type": "output_text", "text": "{}"}]},
        ],
        "usage": {"input_tokens": 3, "output_tokens": 2},
    }

    def http(url: str, token: str, body: Any = None, **_: str) -> dict[str, Any]:
        calls.append((url, token, body))
        return reply

    monkeypatch.setattr(agent, "http", http)
    with pytest.raises(agent.Unavailable, match="not set up"):
        agent.ask_openai({"OPENAI_MODEL": "m"}, "p", "d", {})
    env = {"OPENAI_MODEL": "m", "OPENAI_API_KEY": "k"}
    assert agent.ask_openai(env, "p", "d", {}) == ("{}", 3, 2)
    url, token, body = calls[0]
    assert url == "https://api.openai.com/v1/responses" and token == "k"
    assert body["tools"] == [] and body["store"] is False and body["input"] == "d"
    reply["status"] = "incomplete"
    with pytest.raises(agent.Unavailable, match="incomplete"):
        agent.ask_openai(env, "p", "d", {})


@pytest.mark.parametrize(
    "answer",
    [
        "no json",
        "[]",
        "{}",
        '{"findings": "none"}',
        '{"findings": [{}]}',
        json.dumps({"findings": [{**FINDING, "line": "2"}]}),
        json.dumps({"findings": [{**FINDING, "severity": "low"}]}),
    ],
)
def test_a_useless_answer_moves_on(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    good = {"findings": [FINDING]}
    first = ("Claude", lambda *_: (answer, 1, 1))
    second = ("OpenAI", lambda *_: (json.dumps(good), 1, 1))
    monkeypatch.setattr(agent, "PROVIDERS", [first, second])
    answers, missing = agent.ask({}, 1, "p", "d", agent.REVIEW_SCHEMA)
    assert answers == [("OpenAI", good)] and missing[0].startswith("Claude")


@pytest.mark.parametrize("content", [[{"type": "text"}], ["x"], 5])
def test_a_reply_built_differently_moves_on(
    monkeypatch: pytest.MonkeyPatch, content: Any
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    reply = {"stop_reason": "end_turn", "content": content}
    monkeypatch.setattr(agent, "claude_token", lambda _env: "t")
    monkeypatch.setattr(agent, "http", lambda *_, **__: reply)
    second = ("OpenAI", lambda *_: ('{"findings": []}', 1, 1))
    monkeypatch.setattr(agent, "PROVIDERS", [("Claude", agent.ask_claude), second])
    answers, missing = agent.ask(
        {"CLAUDE_MODEL": "m"}, 1, "p", "d", agent.REVIEW_SCHEMA
    )
    assert answers == [("OpenAI", {"findings": []})] and len(missing) == 1


def test_renaming_a_risky_file_keeps_two_reviewers(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = provide(monkeypatch, Claude={"findings": []}, OpenAI={"findings": []})
    moved = {
        "filename": "z.py",
        "previous_filename": "hk.pkl",
        "patch": PATCH,
        "status": "renamed",
    }
    plain = {"filename": "a.py", "patch": PATCH, "status": "modified"}
    run("review", {**pr_answers(), "pulls/7/files": [plain, moved]})
    assert asked == ["Claude", "OpenAI"]
    first = agent.pick_patches([plain, moved], limit=40)[0]
    assert [p["file"] for p in first] == ["z.py"]


# ---------------------------------------------------------------- who and what


@pytest.mark.parametrize(
    ("changes", "env", "why"),
    [
        ({"head__repo__visibility": "private"}, {}, "public"),
        ({"base__repo__visibility": "internal"}, {}, "public"),
        ({"head__repo": None}, {}, "public"),
        ({"head__repo__full_name": "stranger/dotfiles-v2"}, {}, "fork"),
        ({"draft": True}, {}, "draft"),
        ({}, {"GITHUB_ACTOR": "stranger"}, "404"),
        ({}, {"GITHUB_ACTOR": "other[bot]"}, "not trusted"),
        ({}, {"GITHUB_TRIGGERING_ACTOR": "stranger"}, "404"),
        ({}, {"GITHUB_TRIGGERING_ACTOR": ""}, "not trusted"),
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


def test_our_app_may_start_a_review(run: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    asked = provide(monkeypatch, Claude={"findings": []})
    app = "ray-manaloto-agents[bot]"
    run(
        "review",
        pr_answers(user__login=app),
        GITHUB_ACTOR=app,
        GITHUB_TRIGGERING_ACTOR=app,
    )
    assert asked == ["Claude"]


@pytest.mark.parametrize(
    "line",
    [
        "password=not-a-" + "real-one",
        "DB_PASSWORD=not-a-" + "real-one",
        "OPENAI_API_KEY=not-a-" + "real-one",
        "GITHUB_TOKEN=not-a-" + "real-one",
        "password = 'notareal" + "password(1'",
        'password = "notareal' + '[password]123"',
        'password = "[notareal' + 'password"',
        "password = \"it's-not-" + 'a-real1"',
        'password = "not a ' + 'real one"',
        "password=not@a!" + "real#one",
        "password=$2b$12$not" + "arealhash",
        "api-key: not-a-" + "real-one",
        "accesstoken=not-a-" + "real-one",
        '"accessToken": "not-a-' + 'real-one"',
        "WEBHOOK_SECRET=not-a-" + "real-one",
        "clientSecret: not-a-" + "real-one",
        "private_key = 'not-a-" + "real-one'",
        "dbPassword=not-a-" + "real-one",
        "password=notareal(" + "password1",
        "password=notareal[" + "password1",
        "password=notareal(1)" + "password",
        "password=notareal(" + "password1 # see (docs)",
        "password=ab(" + "cd",
        "password=ab(" + "cd)",
        "X(user=a, password=notareal(" + "password1, port=1)",
        "login failed (password=notareal(" + "password1)",
        "args: [--password=notareal[" + "password1, --port=1]",
        "password=$not-a-" + "real!one",
        "password=<notareal" + "password1",
        "password={notareal" + "password1",
        'password: "ab1' + '!x"',
        "password: '$ummer" + "Holiday2026'",
        "url = '?token={token}&password=hunter22" + "hunter'",
        "url = '<host>?token=<x>&password=hunter22" + "hunter'",
        "password=${X}" + "hunter22",
        "password: str = 'Winter-in-" + "Oslo'",
        "password = b'Winter-in-" + "Oslo'",
        "DB_PASS=Winter-in-" + "Oslo",
        "pwd=Winter-in-" + "Oslo",
        "passphrase: Winter-in-" + "Oslo",
        "tool --password Winter-in-" + "Oslo --x",
        '"{\\"password\\": \\"Winter-in-' + 'Oslo\\"}"',
        "Authorization: Basic bm90YTpyZWFs" + "b25lYXRhbGw=",
        # A default value beside a name, also inside a placeholder.
        "POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:-Winter-in-" + "Oslo}",
        'DB_PASSWORD="${DB_PASSWORD:-Winter-in-' + 'Oslo}"',
        "token=$(mysql --opt password=Winter-in-" + "Oslo)",
        "secret=$PASSWORD: Winter-in-" + "Oslo",
        # A quote that stays open on this line.
        'PASSWORD="Winter-in-' + "Oslo\n+second line",
        "password = 'Winter-in-" + "Oslo\\\n+second line",
        # Escaped once and twice, without an outer quote.
        'body={\\"password\\":\\"Winter-in-' + 'Oslo\\"}',
        '{\\\\\\"password\\\\\\": \\\\\\"Winter-in-' + 'Oslo\\\\\\"}',
        'gpg --passphrase "a few words of ' + 'mine" -c f',
        "tool --password hunt" + "er2",
        # What betterleaks' own exceptions let through in every rule.
        "password = '$summer" + "holiday'",
        'password = "/home/summer/' + 'holiday"',
        "password:\u00a0'Winter in " + "Oslo'",
        "url = f'https://{parts[0]}:{parts[1]}" + "@acme.net'",
        # A call looks the same, so it is held too, and the comment names the file.
        "token = resolve_token(env)",
    ],
)
def test_a_named_secret_is_not_sent(line: str) -> None:
    patch = f"@@ -1 +1 @@\n+{line}"
    sent, _, left_out = agent.pick_patches([{"filename": "a.py", "patch": patch}])
    assert sent == [] and "secret" in left_out[0]


@pytest.mark.parametrize(
    "key",
    [
        "AGE-SECRET-" + "KEY-1" + fake(58, "QPZRY9X8GF2TVDW0S3JN54KHCE6MUA7L"),
        "AGE-SECRET-" + "KEY-PQ-1" + fake(58, "QPZRY9X8GF2TVDW0S3JN54KHCE6MUA7L"),
        "dp." + "pt." + fake(43),
        "dp." + "ct." + fake(43),
        "dp." + "sa." + fake(43),
        "dp." + "st.prd." + fake(43),
        "ts" + "key-auth-" + fake(12) + "CNTRL-" + fake(32),
        "NR" + "AK-" + fake(27, string.ascii_uppercase + string.digits),
        "S" + "K" + fake(32, "0123456789abcdef"),
        "glpat" + "-" + fake(20),
        "gl" + "dt-" + fake(20),
        "hf" + "_" + fake(34, string.ascii_letters),
        "sk" + "_live_" + fake(24),
        "sk" + "_test_" + fake(24),
        "wh" + "sec_" + fake(32),
        "gs" + "k_" + fake(52),
        "xa" + "i-" + fake(80),
        "tv" + "ly-" + fake(32),
        "dckr" + "_pat_" + fake(27),
        "f" + "c-" + fake(32, "0123456789abcdef"),
        "S" + "G." + fake(22) + "." + fake(43),
        "sk-" + "ant-api03-" + fake(93) + "AA",
        "sk-" + "proj-" + fake(74) + "T3Blbk" + "FJ" + fake(74),
        "AK" + "IA" + fake(16, "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"),
        "AI" + "za" + fake(35),
        "np" + "m_" + fake(36),
        "xox"
        + "b-"
        + fake(12, "123456789")
        + "-"
        + fake(12, "123456789")
        + "-"
        + fake(24),
        "https://hooks.slack.com/"
        + f"services/T{fake(10, 'ABCDEF123456')}/B{fake(10, 'ABCDEF123456')}/"
        + fake(24),
        "https://discord.com/api/" + f"webhooks/{fake(18, '123456789')}/" + fake(68),
        "ey" + "J" + fake(33) + ".ey" + "J" + fake(60) + "." + fake(43),
        "postgres://app:" + fake(16) + "@db.acme-corp.net/x",
        "Authorization: Bearer " + fake(40),
        "-----BEGIN PGP " + "PRIVATE KEY BLOCK-----",
        "---- BEGIN SSH2 ENCRYPTED " + "PRIVATE KEY ----",
    ],
)
def test_a_known_key_format_is_not_sent(key: str) -> None:
    patch = f"@@ -1 +1 @@\n+run {key}"
    sent, _, left_out = agent.pick_patches([{"filename": "a.py", "patch": patch}])
    assert sent == [] and "secret" in left_out[0]
    assert key not in agent.plain(f"leaks {key}")


def test_a_key_is_found_beside_any_sign() -> None:
    """The default rules want a space or a quote after many keys, and a fitting name before others."""
    jwt = "ey" + "J" + fake(120) + ".ey" + "J" + fake(260) + "." + fake(120)
    keys = {
        "new GitHub App": "gh" + "s_" + fake(7, "123456789") + "_" + jwt,
        "sk 32": "sk" + "-" + fake(32, "0123456789abcdef"),
        "sk 48": "sk" + "-" + fake(48),
        "Google client": "GOC" + "SPX-" + fake(28),
        "Hugging Face": "hf" + "_" + fake(34),
        "npm": "np" + "m_" + fake(36),
        "Google": "AI" + "za" + fake(35),
        "Stripe": "sk" + "_live_" + fake(24),
        "Groq": "gs" + "k_" + fake(52),
        "Firecrawl": "f" + "c-" + fake(32, "0123456789abcdef"),
        "Discord": "discord.com/api/" + f"webhooks/{fake(18, '123456789')}/" + fake(68),
        "JWT": jwt,
        "in capitals": "SK" + "-" + fake(48).upper(),
    }
    around = (
        '{"m":"key:\\n{}\\n"}',
        "login({}, 1)",
        "Authorization: token {}",
        "https://h.acme.net/x?k={}&y=1",
        "It was {}.",
        "key_{}",
    )
    # One text per surrounding: betterleaks replaces a value that it found everywhere in the same text.
    for form in around:
        clean = agent.scrub("\n\n".join(form.replace("{}", k) for k in keys.values()))
        assert [n for n, k in keys.items() if k in clean] == [], form


def test_what_follows_a_secret_goes_too() -> None:
    text = "one\nsecret: postgres_password: hunter22" + "hunter and more\ntwo"
    assert agent.scrub(text) == "one\nsecret[secret]\ntwo"
    # What stands before a later `=` belongs to the value too.
    assert agent.scrub("token: hunter22" + "hunter user=robert") == "token[secret]"
    assert "hunter" not in agent.plain("It logs secret: password: hunter22" + "hunter")
    assert (
        agent.scrub("a [secret] b\n") == "a [secret] b\n"
    )  # nothing found, nothing cut


@pytest.mark.parametrize(
    "code",
    [
        "token = None",
        "def f(token: str, secret: str | None) -> None:",
        "password=$DB_PASSWORD",
        "password={db_password}",
        'token = "${SOME_TOKEN_NAME}"',
        'token = "<your-token-goes-here>"',
        "token: ${{ secrets.SOME_TOKEN_NAME }}",
        "password=$(read_the_password)",
        "tool --password $DB_PASSWORD --token <token> --secret {name}",
        "tool --token-file /run/x",
        'x = {"password": {pw}, "token": {tok}}',
    ],
)
def test_code_about_secrets_is_reviewed(code: str) -> None:
    patch = f"@@ -1 +1 @@\n+{code}"
    sent, _, left_out = agent.pick_patches([{"filename": "a.py", "patch": patch}])
    assert len(sent) == 1 and left_out == []


def test_a_marker_in_the_code_does_not_hide_a_secret() -> None:
    """In a normal scan these comments let a secret pass; a PR's author must not be able to."""
    for word in ("betterleaks:allow", "gitleaks:allow"):
        assert FAKE_KEY not in agent.scrub(f"x = 1\nkey = '{FAKE_KEY}'  # {word}\n")


@pytest.mark.parametrize("how", ["missing", "error", "slow", "empty", "bad rules"])
def test_without_betterleaks_nothing_goes_on(
    run: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, how: str
) -> None:
    asked = provide(
        monkeypatch, Claude={"findings": [FINDING], "summary": "x", "edits": [EDIT]}
    )
    if how == "bad rules":
        monkeypatch.setattr(agent, "LEAK_RULES", tmp_path / "none.toml")
    elif how == "slow":

        def slow(*_: Any, **kw: Any) -> None:
            raise subprocess.TimeoutExpired("betterleaks", kw["timeout"])

        monkeypatch.setattr(agent.subprocess, "run", slow)
    else:
        if how != "missing":
            tool = tmp_path / "betterleaks"
            tool.write_text(f"#!/bin/sh\n/bin/cat\nexit {how == 'error':d}\n")
            if how == "empty":
                tool.write_text("#!/bin/sh\n")
            tool.chmod(0o755)
        monkeypatch.setenv("PATH", str(tmp_path))
    out, summary, _ = run("review", pr_answers())
    assert out == {} and "betterleaks gave no answer" in summary
    out, summary, _ = run("propose", fix_answers(), RUN_ID="9", RUN_SHA=HEAD)
    assert out == {} and "betterleaks gave no answer" in summary
    assert asked == []
    review = json.dumps({"pr": 7, "head": HEAD, "body": "text"})
    answers = {**pr_answers(), "issues/7/comments": []}
    _, summary, sent = run("comment", answers, REVIEW=review)
    assert sent.sent == [] and "betterleaks gave no answer" in summary
    with pytest.raises(agent.Skip, match="betterleaks"):
        agent.apply_edits([EDIT], lambda _: "x = 1\ny = 2\n", ["*.py"])


def test_every_held_diff_is_named(run: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    held = {"filename": "z.py", "patch": f"@@ -1 +1 @@\n+k = '{FAKE_KEY}'"}
    locks = [{"filename": f"{n}/uv.lock", "patch": PATCH} for n in range(20)]
    held_many = [{**held, "filename": f"h{n}.py"} for n in range(20)]
    asked = provide(monkeypatch, Claude={"findings": []})
    answers = pr_answers()
    files = next(k for k in answers if k.endswith("/files"))
    answers[files] = [*answers[files], *locks, *held_many]
    out, _, _ = run("review", answers)
    body = out["review"]["body"]
    assert asked == ["Claude"]
    assert all(f"`h{n}.py` (looks like a secret)" in body for n in range(20))
    # The next job cleans the comment once more; the mark that finds it again must stay.
    assert agent.scrub(body) == body
    # Nothing to read: no paid call, but the PR is told.
    answers[files] = [held]
    out, _, _ = run("review", answers)
    body = out["review"]["body"]
    assert asked == ["Claude"] and "`z.py` (looks like a secret)" in body
    assert "read by no one" in body and "No findings" not in body


def test_a_huge_pr_ends_in_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each file is one call of betterleaks, so their number is limited, also when all of them are held back."""
    calls: list[str] = []
    monkeypatch.setattr(agent, "scrub", lambda text: calls.append(text) or "[secret]")
    files = [{"filename": f"f{n}.py", "patch": PATCH} for n in range(900)]
    sent, _, left_out = agent.pick_patches(files)
    assert sent == [] and len(calls) == agent.MAX_FILES < 900 == len(left_out)
    assert left_out[-1] == f"`f899.py` (over the limit of {agent.MAX_FILES} files)"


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
        HEAD, [("Claude", {"findings": raw})], [], {"a.py": {2}}, [], []
    )
    assert body.count("- **F") == 1 and "`a.py:2`" in body
    assert "/ai-fix" not in body
    assert "4 more finding(s) left out" in body
    assert "@owner" not in body and "<!-- x" not in body
    assert "[secret]" in agent.plain(f"leaks {FAKE_KEY}")


def test_a_fix_is_offered_only_where_one_is_possible() -> None:
    raw = [FINDING, {**FINDING, "file": "b.sh"}, {**FINDING, "file": "c.py"}]
    lines = {"a.py": {2}, "b.sh": {2}, "c.py": {2}}
    body = agent.render_review(
        HEAD, [("Claude", {"findings": raw})], [], lines, [], ["*.py"]
    )
    assert "a fix of F1, F3, `/ai-fix F1` for one" in body


def test_dropped_findings_are_not_no_findings() -> None:
    raw = [{**FINDING, "line": 9}]
    body = agent.render_review(
        HEAD, [("Claude", {"findings": raw})], [], {"a.py": {2}}, [], []
    )
    assert "No findings" not in body and "1 more finding(s) left out" in body


@pytest.mark.parametrize(
    ("patch", "lines"),
    [
        ("@@ -4,4 +4,2 @@\n a\n-b\n-c\n d", {4, 5}),
        ("@@ -1,2 +0,0 @@\n-a\n-b", {0}),
        ("@@ -1,2 +1,3 @@\n a\n+b\n c", {2}),
    ],
)
def test_a_finding_may_stand_next_to_a_deletion(patch: str, lines: set[int]) -> None:
    assert agent.annotate(patch)[1] == lines


def test_a_renamed_key_file_is_not_sent() -> None:
    file = {"filename": "a.txt", "previous_filename": "a.pem", "patch": PATCH}
    sent, _, left_out = agent.pick_patches([file])
    assert sent == [] and "may hold a key" in left_out[0]


@pytest.mark.parametrize(
    ("rules", "asked"),
    [
        (None, ["Claude"]),
        (agent.Skip("GitHub did not answer (TimeoutExpired)."), []),
        ({"content": base64.b64encode(b"\xff").decode()}, []),
    ],
)
def test_no_review_when_the_rules_cannot_be_read(
    run: Any, monkeypatch: pytest.MonkeyPatch, rules: Any, asked: list[str]
) -> None:
    got = provide(monkeypatch, Claude={"findings": []})
    answers = pr_answers() | ({"contents/REVIEW.md": rules} if rules else {})
    run("review", answers)
    assert got == asked


def test_only_a_404_means_there_is_no_such_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(text: str) -> type[Exception]:
        done = subprocess.CompletedProcess([], 1, "", text)
        monkeypatch.setattr(agent.subprocess, "run", lambda *_a, **_k: done)
        monkeypatch.setattr(agent, "scrub", str)
        with pytest.raises(agent.Skip) as got:
            agent.gh_text("x")
        return got.type

    assert fail("gh: Not Found (HTTP 404)") is agent.Missing
    assert fail("gh: API rate limit exceeded (HTTP 403)") is agent.Skip


def test_a_cut_off_file_list_is_named_and_counts_as_risky(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = provide(monkeypatch, Claude={"findings": []}, OpenAI={"findings": []})
    out, _, _ = run("review", pr_answers(changed_files=3001))
    assert "2998 file(s) that GitHub did not list" in out["review"]["body"]
    assert asked == ["Claude", "OpenAI"]


def test_a_file_name_like_a_key_keeps_its_row(run: Any) -> None:
    """The last look at the whole comment hides a secret, but not the finding beside it."""
    row = "- **F1 high** `src/npm_" + "lifecycle_scripts.js:3` Null is used (Claude)"
    names = "Not read (2): `sk-" + "learn_helpers_x.py` (a), `b.py` (c)."
    review = json.dumps({"pr": 7, "head": HEAD, "body": f"{row}\n\n{names}"})
    answers = {"pulls/7": make_pr(), "issues/7/comments": []}
    _, _, hub = run("comment", answers, REVIEW=review)
    text = json.dumps([d for _, d in hub.sent])
    assert "Null is used (Claude)" in text and "`b.py` (c)" in text


def test_comment_passes_pr_finish_and_is_updated_in_place(run: Any) -> None:
    spec = importlib.util.spec_from_file_location(
        "pr_finish", agent.ROOT / "tasks/py/pr_finish.py"
    )
    assert spec and spec.loader
    pr_finish: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pr_finish)
    body = agent.render_review(
        HEAD, [("Claude", {"findings": [FINDING]})], [], {"a.py": {2}}, [], []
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
    first = {**answers, "issues/7/comments": [other]}
    _, _, hub = run("comment", first, REVIEW=review)
    assert [(a[1], d) for a, d in hub.sent] == [("POST", {"body": "new"})]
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
    seen: list[str] = []

    def call(_env: Any, _prompt: str, data: str, _schema: Any) -> tuple[str, int, int]:
        seen.append(json.loads(data)["report"])
        return json.dumps({"summary": "fix y [skip ci] @dev", "edits": [EDIT]}), 1, 1

    monkeypatch.setattr(agent, "PROVIDERS", [("Claude", call)])
    out, _, _ = run("propose", fix_answers(), RUN_ID="9", RUN_SHA=HEAD)
    assert "boom" in seen[0] and "\x1b" not in seen[0] and FAKE_KEY not in seen[0]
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
    ("line", "value"),
    [
        ("secret: postgres_password: hunter" + "hunter22", "hunter22"),
        ("SECRET=DB_PASSWORD='correct horse " + "battery'", "battery"),
        ("secret=Server=db.example;Password='correct horse " + "battery'", "battery"),
        ("X(user=a, password=notareal(" + "password1, port=1)", "password1"),
        ("password=ab(" + "cd", "cd"),
        (f"{FAKE_KEY} pass" + "word hunter22", "hunter22"),
    ],
)
def test_a_log_line_ends_at_a_secret(
    monkeypatch: pytest.MonkeyPatch, line: str, value: str
) -> None:
    jobs = [{"id": 3, "name": "CI", "conclusion": "failure"}]
    monkeypatch.setattr(agent, "gh_all", lambda *_: jobs)
    monkeypatch.setattr(agent, "gh_text", lambda *_: f"one\n12:00 {line}\nthree")
    got = agent.failure_report({"REQUIRED_CHECKS": "CI", "RUN_ID": "9"}, REPO)
    assert value not in got and got.endswith("[secret]\nthree")
    assert "one\n12:00 " in got


@pytest.mark.parametrize(
    "marker",
    [
        "-----BEGIN RSA " + "PRIVATE KEY-----",
        "-----BEGIN PGP " + "PRIVATE KEY BLOCK-----",
        "---- BEGIN SSH2 ENCRYPTED " + "PRIVATE KEY ----",
    ],
)
def test_a_log_with_a_private_key_is_not_sent(
    run: Any, monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    asked = provide(monkeypatch, Claude={"summary": "x", "edits": [EDIT]})
    answers = {**fix_answers(), "jobs/3/logs": f"{marker}\n\nZm9vYmFy\n"}
    out, summary, _ = run("propose", answers, RUN_ID="9", RUN_SHA=HEAD)
    assert asked == [] and "private key" in summary and "fix" not in out


@pytest.mark.parametrize(
    ("changes", "env", "why"),
    [
        ({"auto_merge": {"method": "squash"}}, {}, "auto-merge"),
        ({"head__ref": "mise/upgrade-apt"}, {}, "update branches"),
        ({"head__ref": "main", "base__ref": "release"}, {}, "base branch"),
        ({"head__ref": "release", "base__ref": "release"}, {}, "base branch"),
        ({}, {"RUN_SHA": "c" * 40}, "older commit"),
        ({}, {"RUN_ACTOR": "stranger"}, "404"),
        ({}, {"RUN_ACTOR": ""}, "not trusted"),
        ({}, {"REQUIRED_CHECKS": "Other"}, "no check"),
        ({}, {"FIX_FILES": "app/*.py"}, "no file"),
        ({"text": f"x = 1\ny = 2\nk = '{FAKE_KEY}'\n"}, {}, "no file"),
        ({"draft": True}, {}, "draft"),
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


@pytest.mark.parametrize(("commits", "asked"), [(1, ["Claude"]), (2, [])])
def test_two_fixer_commits_are_the_end(
    run: Any, monkeypatch: pytest.MonkeyPatch, commits: int, asked: list[str]
) -> None:
    got = provide(monkeypatch, Claude={"summary": "", "edits": [EDIT]})
    done = [{"commit": {"message": agent.commit_title("x")}}] * commits
    human = {"commit": {"message": "fix(ci): by hand"}}
    answers = {
        **fix_answers(commits=commits + 1),
        "pulls/7/commits": [human, *done],
    }
    run("propose", answers, RUN_ID="9", RUN_SHA=HEAD)
    assert got == asked


def test_no_fix_when_github_cuts_off_the_commit_list(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = provide(monkeypatch, Claude={"summary": "", "edits": [EDIT]})
    human = {"commit": {"message": "fix(ci): by hand"}}
    answers = {**fix_answers(commits=252), "pulls/7/commits": [human] * 250}
    _, summary, _ = run("propose", answers, RUN_ID="9", RUN_SHA=HEAD)
    assert asked == [] and "did not list all commits" in summary


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({"head__sha": "c" * 40}, "newer commit"),
        ({"auto_merge": {"method": "squash"}}, "auto-merge"),
    ],
)
def test_no_commit_when_the_pr_changed(run: Any, changes: Any, why: str) -> None:
    fix = json.dumps({"pr": 7, "head": HEAD, "summary": "s", "edits": [EDIT]})
    _, summary, hub = run("publish", fix_answers(**changes), FIX=fix)
    assert hub.sent == [] and why in summary


def test_fix_one_finding_of_this_commit(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    two = {"findings": [FINDING, {**FINDING, "title": "Second thing"}]}
    body = agent.render_review(HEAD, [("Claude", two)], [], {"a.py": {2}}, [], [])
    seen: list[str] = []

    def call(_env: Any, _prompt: str, data: str, _schema: Any) -> tuple[str, int, int]:
        seen.append(json.loads(data)["report"])
        return json.dumps({"summary": "s", "edits": [EDIT]}), 1, 1

    monkeypatch.setattr(agent, "PROVIDERS", [("Claude", call)])
    stale = body.replace(HEAD, "c" * 40).replace("Second thing", "Old thing")
    thread = [
        {"id": n, "user": {"login": agent.REVIEW_BOT}, "body": b}
        for n, b in enumerate((stale, body))
    ]
    out, _, _ = run(
        "propose",
        {**fix_answers(), "issues/7/comments": thread},
        COMMENT_BODY="/ai-fix f2",
    )
    assert out["fix"] and "Second thing" in seen[0] and "Crash" not in seen[0]


@pytest.mark.parametrize(
    ("edit", "why"),
    [
        ({**EDIT, "path": "app/tool.py"}, "may not change"),
        ({**EDIT, "path": f"{LIB}../../x.py"}, "may not change"),
        ({**EDIT, "path": f"{LIB}hook_guard.py"}, "may not change"),
        ({**EDIT, "path": f"{LIB}data.json"}, "may not change"),
        ({**EDIT, "path": f"{LIB}run.sh"}, "may not change"),
        ({**EDIT, "old": "="}, "exactly once"),
        ({**EDIT, "old": ""}, "exactly once"),
        ({**EDIT, "new": FAKE_KEY}, "secret"),
        ({"path": TARGET}, "malformed"),
    ],
)
def test_refused_edits(edit: dict[str, str], why: str) -> None:
    with pytest.raises(agent.Skip, match=why):
        agent.apply_edits([edit], lambda _: "x = 1\ny = 2\n", [f"{LIB}*.py"])


def test_no_secret_that_only_the_whole_file_shows() -> None:
    """The name stands in the file, the value in the edit: neither is a hit alone."""
    before, value = "password = X1\n", fake(16)
    assert agent.scrub(before) == before and agent.scrub(value) == value
    edit = {"path": TARGET, "old": "X1", "new": value}
    with pytest.raises(agent.Skip, match="secret"):
        agent.apply_edits([edit], lambda _: before, [f"{LIB}*.py"])


@pytest.mark.parametrize(
    "summary",
    [
        f"use password: {fake(16)}",
        f"replace {FAKE_KEY}",
        f"{'long ' * 17}password: {fake(16)}",  # the cut at 100 characters leaves a part of the value
        f"use password: {fake(2)}${fake(14)}",  # the title loses the `$`, which splits the value
        f"use **password**: {fake(16)}",  # and the asterisks, which joins the name to the value
    ],
)
def test_no_secret_in_the_commit_title(summary: str) -> None:
    assert agent.commit_title(summary) == "fix(ai): automated fix"


def test_no_secret_in_the_output_of_the_proposal(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GitHub prints this output in the public log of the next jobs."""
    value = fake(16)
    answer = {
        "summary": f"use password: {value}",
        "edits": [{**EDIT, "why": f"password: {value}"}],
    }
    provide(monkeypatch, Claude=answer)
    out, _, _ = run("propose", fix_answers(), RUN_ID="9", RUN_SHA=HEAD)
    assert out["fix"]["edits"] == [EDIT] and value not in json.dumps(out)


def test_half_an_emoji_in_the_summary_is_a_quiet_skip(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    provide(monkeypatch, Claude={"summary": "fix \ud83d", "edits": [EDIT]})
    out, summary, _ = run("propose", fix_answers(), RUN_ID="9", RUN_SHA=HEAD)
    assert out == {} and "skipped" in summary


def test_no_path_of_the_model_in_the_log(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    value = fake(16)
    edit = {**EDIT, "path": f"{LIB}password: {value}.py"}
    provide(monkeypatch, Claude={"summary": "s", "edits": [edit]})
    out, summary, _ = run("propose", fix_answers(), RUN_ID="9", RUN_SHA=HEAD)
    assert out == {} and "exactly once" in summary and value not in summary


def test_no_secret_in_a_message_from_github(monkeypatch: pytest.MonkeyPatch) -> None:
    value, real = fake(16), subprocess.run

    def refuse(cmd: list[str], **kw: Any) -> Any:
        if cmd[0] != "gh":
            return real(cmd, **kw)
        return subprocess.CompletedProcess(cmd, 1, "", f"gh: password: {value} is bad")

    monkeypatch.setattr(agent.subprocess, "run", refuse)
    with pytest.raises(agent.Skip) as got:
        agent.gh_text("x")
    assert "refused" in str(got.value) and value not in str(got.value)


def test_no_secret_of_a_file_name_in_a_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    value = fake(16)
    path = f"{LIB}password: {value}.py"
    monkeypatch.setattr(agent, "gh", lambda _: {})
    with pytest.raises(agent.Skip, match="not a readable") as read:
        agent.file_text(REPO, path, HEAD)
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    fix = json.dumps({"edits": [{**EDIT, "path": path}]})
    env = {"PR_DIR": str(tmp_path), "FIX": fix, "FIX_FILES": f"{LIB}*.py"}
    with pytest.raises(agent.Skip, match="not a plain file") as applied:
        agent.apply(env)
    assert value not in f"{read.value} {applied.value}"


def test_no_secret_in_the_output_of_the_review(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GitHub prints this output in the public log of the job that writes the comment."""
    value = fake(16)
    provide(monkeypatch, Claude={"findings": []})
    answers = pr_answers()
    files = next(k for k in answers if k.endswith("/files"))
    odd = {"filename": f"password: {value}/uv.lock", "patch": PATCH}
    held = {"filename": "z.py", "patch": f"@@ -1 +1 @@\n+k = '{FAKE_KEY}'"}
    for listed in ([*answers[files], odd], [held, odd]):
        out, _, _ = run("review", {**answers, files: listed})
        assert "Not read" in out["review"]["body"]
        assert value not in json.dumps(out)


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
    monkeypatch.setenv("FIX_FILES", f"{LIB}*.py")
    assert agent.main(["apply"]) == 0
    assert file.read_bytes() == b"x = 1\r\ny = 3"
    file.write_bytes(b"y = 2")

    def hang(*_a: Any, **_k: Any) -> None:
        raise subprocess.TimeoutExpired("git", 60)

    with monkeypatch.context() as m:
        m.setattr(agent.subprocess, "run", hang)
        assert agent.main(["apply"]) == 3
    subprocess.run([*git, "update-index", "--chmod=+x", "--", TARGET], check=True)
    assert agent.main(["apply"]) == 3


# ---------------------------------------------------------------- private review (D568)

PRIVATE = {"base__repo__visibility": "private", "head__repo__visibility": "private"}
APPROVAL = {"property_name": "ai-pr-review", "value": "claude"}
SIGN_IN = {
    "ANTHROPIC_FEDERATION_RULE_ID": "r",
    "ANTHROPIC_ORGANIZATION_ID": "o",
    "ANTHROPIC_SERVICE_ACCOUNT_ID": "s",
    "ANTHROPIC_WORKSPACE_ID": "w",
    "ACTIONS_ID_TOKEN_REQUEST_URL": "https://identity.example/t?v=1",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "not" + "-real",
    "CLAUDE_MODEL": "m",
}


def private_answers(path: str = "a.py") -> dict[str, Any]:
    return {
        **pr_answers(path, **PRIVATE),
        "properties/values": [APPROVAL],
        "issues/7/comments": [],
    }


@pytest.fixture
def requests_made(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Exercise real provider selection and token exchange. Any other destination fails the test."""
    calls: list[str] = []

    def http(url: str, _token: str, body: Any = None, **_: str) -> dict[str, Any]:
        if url.startswith("https://identity.example/"):
            calls.append("identity")
            return {"value": "jwt"}
        if url == "https://api.anthropic.com/v1/oauth/token":
            calls.append("sign-in")
            return {"access_token": "short"}
        assert url == "https://api.anthropic.com/v1/messages"
        calls.append("Claude")
        assert (
            FAKE_KEY not in json.dumps(body) and "unchanged rules" not in body["system"]
        )
        assert "L2: +b" in body["messages"][0]["content"]
        if body["model"] == "busy":
            raise agent.Unavailable("HTTP 429")
        reply = {"findings": [FINDING]} if body["model"] == "m" else {}
        return {
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": json.dumps(reply)}],
        }

    def openai(*_: Any) -> None:
        pytest.fail("private review tried OpenAI, even without a key")

    monkeypatch.setattr(agent, "http", http)
    monkeypatch.setattr(
        agent, "PROVIDERS", [("Claude", agent.ask_claude), ("OpenAI", openai)]
    )
    return calls


@pytest.mark.parametrize(
    ("path", "model", "key", "why"),
    [
        pytest.param("hk.pkl", "m", "", "", id="no-second-reader"),
        pytest.param("a.py", "busy", "", "HTTP 429", id="no-stand-in"),
        pytest.param("hk.pkl", "busy", FAKE_KEY, "HTTP 429", id="stray-key"),
        pytest.param("a.py", "bad", FAKE_KEY, "shape", id="malformed-answer"),
        pytest.param("a.py", "m", FAKE_KEY, "", id="key-does-not-enable-openai"),
    ],
)
def test_private_claude_only(
    run: Any,
    requests_made: list[str],
    capsys: pytest.CaptureFixture[str],
    path: str,
    model: str,
    key: str,
    why: str,
) -> None:
    answers = private_answers(path)
    answers["contents/REVIEW.md"] = {
        "content": base64.b64encode(b"unchanged rules").decode()
    }
    env = {
        **SIGN_IN,
        "CLAUDE_MODEL": model,
        "OPENAI_API_KEY": key,
        "OPENAI_MODEL": "other",
    }
    out, summary, hub = run(
        "review", answers, **env, FIX_FILES="*", GITHUB_REPOSITORY_VISIBILITY="public"
    )
    assert requests_made == ["identity", "sign-in", "Claude"]
    assert not out and "Crash" not in summary + capsys.readouterr().out
    if why:
        assert not hub.sent and "Claude" in summary and why in summary
    else:
        [(args, sent)] = hub.sent
        assert args == ("-X", "POST", f"repos/{REPO}/issues/7/comments")
        assert "read by Claude." in sent["body"] and "/ai-fix" not in sent["body"]
        if path == "a.py":
            assert "Crash" in sent["body"]


def test_private_comment_updates_only_our_thread_and_keeps_markdown_inert(
    run: Any,
    requests_made: list[str],
) -> None:
    answers = private_answers()
    answers["pulls/7/files"].append(
        {"filename": "![x](https://example.org/image).lock"}
    )
    answers["issues/7/comments"] = [
        {
            "user": {"login": agent.REVIEW_BOT},
            "id": 5,
            "body": f"{agent.HEADING}\n{agent.MARK} head:old -->",
        }
    ]
    answers["issues/comments/5"] = {}
    out, summary, hub = run("review", answers, **SIGN_IN)
    [(args, sent)] = hub.sent
    assert "Claude" in requests_made and not out and "image" not in summary
    assert args == ("-X", "PATCH", f"repos/{REPO}/issues/comments/5")
    body = sent["body"]
    assert (
        body.startswith(f"{agent.HEADING}\n{agent.MARK} head:{HEAD} -->")
        and "![x]" in body
    )
    assert all(not line or line.startswith("    ") for line in body.splitlines()[2:])


def test_private_held_files_do_not_produce_output(
    run: Any, requests_made: list[str]
) -> None:
    out, summary, hub = run("review", private_answers(f"{FAKE_KEY}.py"), **SIGN_IN)
    assert requests_made == ["identity", "sign-in"]
    assert (
        not out
        and not hub.sent
        and "nothing to read" in summary
        and FAKE_KEY not in summary
    )


def test_private_review_fits_even_with_long_omitted_paths(
    run: Any, requests_made: list[str]
) -> None:
    answers = private_answers()
    answers["pulls/7/files"].extend(
        {"filename": f"{'long-folder/' * 30}{i}.png"} for i in range(200)
    )
    answers["pulls/7"]["changed_files"] += 200
    out, summary, hub = run("review", answers, **SIGN_IN)
    [(args, sent)] = hub.sent
    assert args == ("-X", "POST", f"repos/{REPO}/issues/7/comments")
    assert "Claude" in requests_made and not out and "long-folder" not in summary
    body = sent["body"]
    assert len(body) <= 65_536
    # The original fixture also has a lock file and a held patch.
    assert "Crash" in body and "Not read (202)" in body and "shortened" in body
    assert "long-folder" not in body


@pytest.mark.parametrize(
    "value",
    [
        [],
        None,
        [{}],
        [{**APPROVAL, "value": "off"}],
        [APPROVAL, APPROVAL],
        agent.Skip("HTTP 403"),
    ],
)
def test_private_variables_alone_never_authorize(
    run: Any,
    requests_made: list[str],
    value: Any,
) -> None:
    answers = private_answers()
    answers["properties/values"] = value
    answers["pulls/7/files"] = AssertionError("read a private patch")
    out, summary, hub = run("review", answers, **SIGN_IN)
    assert not out and not hub.sent and not requests_made and "skipped" in summary


def test_private_approval_is_scoped_to_the_organization(
    run: Any, requests_made: list[str]
) -> None:
    repo = "other/project"
    answers = private_answers()
    answers["pulls/7"] = make_pr(
        **PRIVATE, head__repo__full_name=repo, base__repo__full_name=repo
    )
    out, summary, hub = run("review", answers, **SIGN_IN, GITHUB_REPOSITORY=repo)
    assert not requests_made and not hub.sent and not out and "approval" in summary


@pytest.mark.parametrize("missing", [k for k in SIGN_IN if k != "CLAUDE_MODEL"])
def test_private_sign_in_before_reading_files(
    run: Any,
    requests_made: list[str],
    missing: str,
) -> None:
    answers = private_answers()
    answers["pulls/7/files"] = AssertionError("read a private patch")
    out, summary, hub = run(
        "review", answers, **{**SIGN_IN, missing: ""}, OPENAI_API_KEY=FAKE_KEY
    )
    assert not out and not hub.sent and not requests_made and "not set up" in summary


def test_private_rule_refusal_prevents_reading_files(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(url: str, *_: Any, **__: Any) -> Any:
        if url.startswith("https://identity.example/"):
            return {"value": "jwt"}
        assert url == "https://api.anthropic.com/v1/oauth/token"
        raise agent.Unavailable("HTTP 401")

    monkeypatch.setattr(agent, "http", denied)
    answers = private_answers()
    answers["pulls/7/files"] = AssertionError("read a private patch")
    out, summary, hub = run("review", answers, **SIGN_IN, OPENAI_API_KEY=FAKE_KEY)
    assert not out and not hub.sent and "Claude" in summary and "HTTP 401" in summary


@pytest.mark.parametrize(
    "change",
    [
        {"base__repo": None},
        {"head__repo": {}},
        {"head__repo__visibility": "public"},
        {"base__repo__visibility": "internal"},
        {"head__repo__visibility": None},
        {"base__repo__visibility": "internal", "head__repo__visibility": "internal"},
        {"base__repo__visibility": None, "head__repo__visibility": None},
        {"base__repo__private": False},
        {"head__repo__private": False},
        {"base__repo__full_name": "other/project"},
        {"head__repo__full_name": "other/project"},
        {"draft": True},
        {"state": "closed"},
        {"user__login": "other[bot]"},
    ],
)
def test_private_pr_must_be_live_and_unambiguous(
    run: Any,
    requests_made: list[str],
    change: Any,
) -> None:
    answers = private_answers()
    answers["pulls/7"] = make_pr(**{**PRIVATE, **change})
    answers["pulls/7/files"] = AssertionError("read a private patch")
    out, summary, hub = run(
        "review", answers, **SIGN_IN, GITHUB_REPOSITORY_VISIBILITY="public"
    )
    assert not requests_made and not hub.sent and not out and "skipped" in summary


def test_private_repo_cannot_receive_the_public_jobs_output(run: Any) -> None:
    review = json.dumps({"pr": 7, "head": HEAD, "body": "stale"})
    out, summary, hub = run("comment", private_answers(), REVIEW=review)
    assert not out and not hub.sent and "visibility" in summary


@pytest.mark.parametrize("command", ["review", "propose"])
def test_no_model_if_the_repository_turns_private_during_collection(
    run: Any,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    answers = pr_answers("hk.pkl") if command == "review" else fix_answers()
    answers["properties/values"] = [APPROVAL]
    original = agent.gh_all

    def collect(path: str, *args: str) -> Any:
        rows = original(path, *args)
        if path.endswith("/files"):
            answers["pulls/7"] = make_pr(**PRIVATE)
        return rows

    monkeypatch.setattr(agent, "gh_all", collect)
    asked = provide(monkeypatch, Claude="unavailable", OpenAI="unavailable")
    out, summary, hub = run(command, answers, RUN_ID="9", RUN_SHA=HEAD)
    assert not asked and not out and not hub.sent and "skipped" in summary


def test_recheck_after_claude_before_openai(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = pr_answers("hk.pkl")
    answers["properties/values"] = [APPROVAL]

    def first(*_: Any) -> Any:
        answers["pulls/7"] = make_pr(**PRIVATE)
        return '{"findings": []}', 1, 1

    def second(*_: Any) -> None:
        pytest.fail("the repository turned private while waiting for Claude")

    monkeypatch.setattr(agent, "PROVIDERS", [("Claude", first), ("OpenAI", second)])
    out, summary, hub = run("review", answers)
    assert not out and not hub.sent and "visibility" in summary


@pytest.mark.parametrize(
    "change", ["public", "revoked", "new-head", "public-while-listing"]
)
def test_private_comment_rechecks_destination(
    run: Any,
    requests_made: list[str],
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    answers = private_answers()
    original = agent.gh

    def gh(*args: str, **kwargs: Any) -> Any:
        if "Claude" in requests_made and (
            change != "public-while-listing" or "/comments?" in args[-1]
        ):
            if change.startswith("public"):
                answers["pulls/7"] = make_pr()
            elif change == "revoked":
                answers["properties/values"] = []
            else:
                answers["pulls/7"] = make_pr(**PRIVATE, head__sha="c" * 40)
        return original(*args, **kwargs)

    monkeypatch.setattr(agent, "gh", gh)
    out, summary, hub = run("review", answers, **SIGN_IN)
    assert (
        "Claude" in requests_made and not out and not hub.sent and "skipped" in summary
    )


def test_private_fixer_stays_off(run: Any, requests_made: list[str]) -> None:
    fix = json.dumps({"pr": 7, "head": HEAD, "summary": "s", "edits": [EDIT]})
    answers = {**fix_answers(**PRIVATE), "properties/values": [APPROVAL]}
    for command in ("propose", "publish"):
        out, summary, hub = run(
            command, answers, **SIGN_IN, FIX=fix, RUN_ID="9", RUN_SHA=HEAD
        )
        assert not out and not hub.sent and not requests_made and "public" in summary
