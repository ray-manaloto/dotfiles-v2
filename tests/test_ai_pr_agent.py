"""Offline unit tests for .github/ai-pr/agent.py logic."""

from __future__ import annotations

import importlib.util
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "ai_pr_agent", Path(__file__).resolve().parents[1] / ".github/ai-pr/agent.py"
)
assert _SPEC and _SPEC.loader
agent: Any = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(agent)


def _pr(repo: str = "ray-manaloto/dotfiles-v2", ref: str = "wt/x") -> dict[str, Any]:
    return {
        "state": "open",
        "draft": False,
        "user": {"login": "dev"},
        "head": {"ref": ref, "sha": "a" * 40, "repo": {"full_name": repo}},
        "base": {
            "ref": "main",
            "sha": "b" * 40,
            "repo": {"private": False, "default_branch": "main"},
        },
    }


def test_cost_and_monthly_spend() -> None:
    u1 = {
        "input_tokens": 100_000,
        "output_tokens": 2_000,
        "input_tokens_details": {"cached_tokens": 50_000},
    }
    assert agent.estimate_cost_usd(u1) == pytest.approx(0.125)
    assert agent.estimate_cost_usd(
        {"input_tokens": 300_000, "output_tokens": 1_000}
    ) == pytest.approx(1.215)
    assert 256 <= agent.max_output_tokens(0.50, 4096) <= 4096
    arts = [
        {"id": 1, "expired": False, "workflow_run": {"id": 10}},
        {"id": 2, "expired": False, "workflow_run": {"id": 99}},
        {"id": 3, "expired": True, "workflow_run": {"id": 11}},
    ]
    fetched: list[int] = []
    # Fast path: upper bound (1 + 2 + 1) * 0.50 <= 25.0 skips zip downloads.
    assert agent.monthly_spend(
        arts, {10, 11}, 2, 0.50, 25.0, fetched.append
    ) == pytest.approx(1.50)
    assert not fetched
    # Exact path: bound exceeds cap so trusted artifact zip is summed, untrusted & expired ignored.
    assert agent.monthly_spend(
        arts, {10, 11}, 1, 0.50, 1.0, lambda aid: 0.125
    ) == pytest.approx(0.625)


@pytest.mark.parametrize(
    ("status", "body", "ok"),
    [
        (402, "pay", True),
        (429, '{"code":"insufficient_quota"}', True),
        (429, "rate limit", False),
        (500, "err", False),
    ],
)
def test_quota_quiet_skip(
    status: int, body: str, ok: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert agent.is_quota_error(status, body) is ok
    if ok:
        monkeypatch.setattr(agent, "_req", lambda *a, **kw: (status, body))
        parsed, cost, msg = agent._billed_call(
            "k", "gpt-6.2-sol", 0.5, tmp_path, "i", "p", "r", agent.REVIEW_SCHEMA, 512
        )
        assert parsed is None and cost == 0.0 and msg and "exhausted" in msg


@pytest.mark.parametrize(
    ("path", "for_fix", "blocked"),
    [
        (".github/workflows/ci.yml", False, True),
        ("../x.py", False, True),
        ("hk.pkl", True, True),
        ("secrets.env", False, True),
        ("tasks/py/foo.py", True, False),
        ("lib/secret_helper.py", True, True),
    ],
)
def test_protected_paths_and_secrets(path: str, for_fix: bool, blocked: bool) -> None:
    assert agent.is_protected_path(path, for_fix=for_fix) is blocked
    tok = "sk-" + "proj-" + "AbCdEf1234567890"
    assert agent.SECRET_RE.search(f"x={tok}") and "[REDACTED]" in agent.SECRET_RE.sub(
        "[REDACTED]", f"x={tok}"
    )


def test_filter_findings_and_comment() -> None:
    lines = agent.changed_lines("@@ -1,2 +1,3 @@\n a\n+b\n+c\n")
    assert lines == {2, 3}
    raw = [
        {
            "id": "1",
            "severity": "high",
            "file": "a.py",
            "line": 2,
            "title": "Crash",
            "trigger": "empty input list",
            "consequence": "raises IndexError",
            "fix_hint": "guard empty",
        },
        {
            "id": "2",
            "severity": "high",
            "file": "a.py",
            "line": 99,
            "title": "Off",
            "trigger": "always happens",
            "consequence": "not on diff",
            "fix_hint": "",
        },
        {
            "id": "3",
            "severity": "medium",
            "file": "a.py",
            "line": 3,
            "title": "Vague",
            "trigger": "maybe",
            "consequence": "bad",
            "fix_hint": "",
        },
    ]
    kept = agent.filter_findings(raw, {"a.py": lines})
    assert [f["id"] for f in kept] == ["F1"]
    body = agent.format_review("a" * 40, kept, 0.0123, "gpt-6.2-sol")
    assert (
        agent.REVIEW_MARK in body
        and f"<!-- head:{'a' * 40} -->" in body
        and "F1 [high]" in body
    )


def test_build_patch_and_verify(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    patch, digest = agent.build_patch(
        [{"path": "app.py", "old": "y = 2", "new": "y = 3"}],
        {"app.py": "x = 1\ny = 2\n"},
    )
    assert len(digest) == 64 and agent.verify_patch(patch, tmp_path) == ["app.py"]
    with pytest.raises(ValueError, match="matched 2"):
        agent.build_patch(
            [{"path": "app.py", "old": "x", "new": "z"}], {"app.py": "x\nx\n"}
        )
    with pytest.raises(ValueError, match="rejected"):
        agent.build_patch(
            [{"path": ".github/workflows/ci.yml", "old": "a", "new": "b"}],
            {".github/workflows/ci.yml": "a"},
        )
    with pytest.raises(ValueError, match="forbidden patch"):
        agent.verify_patch("diff --git a/app.py b/app.py\nnew file mode 100644\n")


def test_redirect_security() -> None:
    req = urllib.request.Request(
        "https://api.github.com/x",
        headers={"Authorization": "Bearer tok", "X-GitHub-Api-Version": "2022-11-28"},
    )
    nxt = agent._SafeRedirect(True).redirect_request(
        req, None, 302, "Found", {}, "https://blob.example/z"
    )
    assert (
        nxt is not None
        and not nxt.has_header("Authorization")
        and not nxt.has_header("X-github-api-version")
    )
    with pytest.raises(urllib.error.HTTPError):
        agent._SafeRedirect(False).redirect_request(
            req, None, 302, "Found", {}, "https://evil.example/x"
        )


def test_attempts_checks_branch_and_eligibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arts = [
        {"expired": False, "workflow_run": {"id": 1}},
        {"expired": False, "workflow_run": {"id": 2}},
        {"expired": False, "workflow_run": {"id": 999}},
        {"expired": True, "workflow_run": {"id": 1}},
    ]
    assert agent.count_attempts(arts, {1, 2}) == 2
    assert "Lint, Gates, and Tests" in agent.parse_checks(
        "Lint and gates|Lint, Gates, and Tests|Image Build"
    )
    assert (
        not agent.is_safe_branch("-bad")
        and not agent.is_safe_branch("a..b")
        and agent.is_safe_branch("wt/fix-1")
    )
    cur = _pr(repo="evil/dotfiles-v2")
    perm = {"permission": "admin"}
    monkeypatch.setattr(
        agent,
        "gh",
        lambda path, tok, *a, **kw: (200, cur) if "/pulls/" in path else (200, perm),
    )
    assert (
        agent.eligible_pr(
            "ray-manaloto/dotfiles-v2",
            1,
            "t",
            allow_draft=False,
            allow_priv=False,
            bots=set(),
        )
        is None
    )
    cur = _pr(ref="wt/ok")
    assert (
        agent.eligible_pr(
            "ray-manaloto/dotfiles-v2",
            1,
            "t",
            allow_draft=False,
            allow_priv=False,
            bots=set(),
        )
        is cur
    )
    perm = {"permission": "write"}
    assert (
        agent.eligible_pr(
            "ray-manaloto/dotfiles-v2",
            1,
            "t",
            allow_draft=False,
            allow_priv=False,
            bots=set(),
        )
        is None
    )
    cur["user"] = {"login": "ray-manaloto-agents[bot]"}
    assert (
        agent.eligible_pr(
            "ray-manaloto/dotfiles-v2",
            1,
            "t",
            allow_draft=False,
            allow_priv=False,
            bots={"ray-manaloto-agents[bot]"},
        )
        is cur
    )
    cur = _pr(ref="main")
    perm = {"permission": "admin"}
    assert (
        agent.eligible_pr(
            "ray-manaloto/dotfiles-v2",
            1,
            "t",
            allow_draft=False,
            allow_priv=False,
            bots=set(),
        )
        is None
    )
