"""Offline unit tests for .github/ai-pr/agent.py logic."""

from __future__ import annotations

import importlib.util
import subprocess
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


def _pr(
    repo: str = "ray-manaloto/dotfiles-v2",
    ref: str = "wt/x",
    private: Any = False,
) -> dict[str, Any]:
    return {
        "state": "open",
        "draft": False,
        "user": {"login": "dev"},
        "head": {
            "ref": ref,
            "sha": "a" * 40,
            "repo": {"full_name": repo, "private": private},
        },
        "base": {
            "ref": "main",
            "sha": "b" * 40,
            "repo": {"private": private, "default_branch": "main"},
        },
    }


def test_cost_budget_and_monthly_spend() -> None:
    u1 = {
        "input_tokens": 100_000,
        "output_tokens": 2_000,
        "input_tokens_details": {"cached_tokens": 50_000},
    }
    assert agent.estimate_cost_usd(u1) == pytest.approx(0.125)
    assert agent.estimate_cost_usd(
        {"input_tokens": 300_000, "output_tokens": 1_000}
    ) == pytest.approx(1.215)
    assert agent.estimate_cost_usd({}) is None
    assert agent.estimate_cost_usd({"input_tokens": True, "output_tokens": 1}) is None
    assert agent._pos_float("nan", 1.0) is None
    assert agent._pos_float("0", 1.0) is None
    assert agent._pos_float("2.5", 1.0) == pytest.approx(2.5)
    assert 256 <= agent.max_output_tokens(0.50, 4096) <= 4096
    arts = [
        {"id": 1, "expired": False, "workflow_run": {"id": 10}},
        {"id": 2, "expired": False, "workflow_run": {"id": 99}},
        {"id": 3, "expired": True, "workflow_run": {"id": 11}},
    ]
    assert agent.monthly_spend([], {10}, 2, 0.50, 25.0, lambda _: 9.0) == pytest.approx(
        1.0
    )
    assert agent.monthly_spend(
        arts, {10, 11}, 1, 0.50, 25.0, lambda aid: 0.125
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
def test_quota_and_missing_usage_fallback(
    status: int, body: str, ok: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert agent.is_quota_error(status, body) is ok
    if ok:
        out_file = tmp_path / "gh_out.txt"
        monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
        monkeypatch.setattr(agent, "_req", lambda *a, **kw: (status, body))
        parsed, cost, msg = agent._billed_call(
            "k", "gpt-6.2-sol", 0.5, tmp_path, "i", "p", "r", agent.REVIEW_SCHEMA, 512
        )
        assert parsed is None and cost == 0.0 and msg and "exhausted" in msg
        lines = out_file.read_text(encoding="utf-8").splitlines()
        assert lines[-1] == "called=false"
    elif status == 500:
        monkeypatch.setattr(
            agent,
            "_req",
            lambda *a, **kw: (
                200,
                {
                    "status": "completed",
                    "usage": {},
                    "output": [
                        {
                            "content": [
                                {"type": "output_text", "text": '{"findings":[]}'}
                            ]
                        }
                    ],
                },
            ),
        )
        parsed, cost, msg = agent._billed_call(
            "k", "gpt-6.2-sol", 0.5, tmp_path, "i", "p", "r", agent.REVIEW_SCHEMA, 512
        )
        assert parsed == {"findings": []} and cost == pytest.approx(0.5) and msg is None
        assert '"usd": 0.5' in (tmp_path / "spend.json").read_text(encoding="utf-8")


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


def test_changed_lines_filter_and_comment() -> None:
    patch = "@@ -1,3 +1,4 @@\n a\n-old\n\\ No newline at end of file\n+++count;\n+c\n"
    lines = agent.changed_lines(patch)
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
            "title": None,
            "trigger": "valid trigger text",
            "consequence": "valid consequence text",
            "fix_hint": None,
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


def test_build_patch_no_newline_and_verify_allowlist(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("x = 1\ny = 2", encoding="utf-8")
    patch, digest = agent.build_patch(
        [{"path": "app.py", "old": "y = 2", "new": "y = 3"}],
        {"app.py": "x = 1\ny = 2"},
    )
    assert len(digest) == 64 and agent.NO_NEWLINE in patch
    assert agent.verify_patch(patch, tmp_path) == ["app.py"]
    pfile = tmp_path / ".tmp.patch"
    pfile.write_text(patch, encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "app.py"], check=True)
    agent._git(tmp_path, "apply", "--index", "--check", str(pfile))
    pfile.unlink()
    with pytest.raises(ValueError, match="strings"):
        agent.build_patch(
            [{"path": "app.py", "old": "y = 2", "new": None}], {"app.py": "y = 2"}
        )
    with pytest.raises(ValueError, match="unexpected minus"):
        agent.verify_patch(
            "diff --git a/app.py b/app.py\n--- a/hk.pkl\n+++ b/hk.pkl\n@@ -1 +1 @@\n-a\n+b\n"
        )
    with pytest.raises(ValueError, match="forbidden diff"):
        agent.verify_patch(
            'diff --git "a/hk.pkl" "b/hk.pkl"\n--- a/hk.pkl\n+++ b/hk.pkl\n@@ -1 +1 @@\n-a\n+b\n'
        )
    with pytest.raises(ValueError, match="unexpected minus"):
        agent.verify_patch(
            "diff --git a/app.py b/app.py\nnew file mode 100644\n--- /dev/null\n+++ b/app.py\n@@ -0,0 +1 @@\n+a\n"
        )
    link_dir = tmp_path / "sub"
    link_dir.symlink_to(tmp_path)
    with pytest.raises(ValueError, match="symlink"):
        agent.verify_patch(
            "diff --git a/sub/app.py b/sub/app.py\n--- a/sub/app.py\n+++ b/sub/app.py\n@@ -1 +1 @@\n-x\n+y\n",
            tmp_path,
        )


def test_redirect_gh_all_and_auto_merge_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    # gh_all fails closed on GitHub 1,000-item API cap truncation and degraded 200 payloads.
    monkeypatch.setattr(
        agent,
        "gh",
        lambda *a, **kw: (200, {"total_count": 1200, "workflow_runs": []}),
    )
    with pytest.raises(RuntimeError, match="truncated"):
        agent.gh_all("/x", "t", "workflow_runs")
    monkeypatch.setattr(agent, "gh", lambda *a, **kw: (200, {"workflow_runs": None}))
    with pytest.raises(RuntimeError, match="malformed"):
        agent.gh_all("/x", "t", "workflow_runs")
    # Auto-merge disable fails closed when node_id missing or GraphQL data is null.
    assert not agent._disable_auto_merge("o/r", {"auto_merge": {}}, "t")
    monkeypatch.setattr(
        agent,
        "gh",
        lambda *a, **kw: (200, {"data": {"disablePullRequestAutoMerge": None}}),
    )
    assert not agent._disable_auto_merge("o/r", {"node_id": "PR_1"}, "t")
    monkeypatch.setattr(
        agent,
        "gh",
        lambda *a, **kw: (
            200,
            {"data": {"disablePullRequestAutoMerge": {"pullRequest": {"id": "PR_1"}}}},
        ),
    )
    assert agent._disable_auto_merge("o/r", {"node_id": "PR_1"}, "t")


def test_attempts_checks_public_and_actor_eligibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arts = [
        {"expired": False, "workflow_run": {"id": 1}},
        {"expired": False, "workflow_run": {"id": 2}},
        {"expired": False, "workflow_run": {"id": 999}},
        {"expired": True, "workflow_run": {"id": 1}},
    ]
    assert agent.count_attempts(arts, 77, lambda rid: 77 if rid in (1, 2) else 88) == 2
    assert "Lint, Gates, and Tests" in agent.parse_checks(
        "Lint and gates|Lint, Gates, and Tests|Image Build"
    )
    assert (
        not agent.is_safe_branch("-bad")
        and not agent.is_safe_branch("a..b")
        and agent.is_safe_branch("wt/fix-1")
    )
    cur = _pr(repo="evil/dotfiles-v2")
    perms = {"dev": "admin", "writer": "write"}
    monkeypatch.setattr(
        agent,
        "gh",
        lambda path, tok, *a, **kw: (
            (200, cur)
            if "/pulls/" in path
            else (200, {"permission": perms.get(path.split("/")[-2], "none")})
        ),
    )
    assert (
        agent.eligible_pr(
            "ray-manaloto/dotfiles-v2",
            1,
            "t",
            allow_draft=False,
            bots=set(),
            actor="dev",
        )
        is None
    )
    cur = _pr(ref="wt/ok", private=True)
    assert (
        agent.eligible_pr(
            "ray-manaloto/dotfiles-v2",
            1,
            "t",
            allow_draft=False,
            bots=set(),
            actor="dev",
        )
        is None
    )
    cur = _pr(ref="wt/ok", private=None)
    assert (
        agent.eligible_pr(
            "ray-manaloto/dotfiles-v2",
            1,
            "t",
            allow_draft=False,
            bots=set(),
            actor="dev",
        )
        is None
    )
    cur = _pr(ref="wt/ok", private=False)
    # Admin PR triggered by write-only collaborator is rejected.
    assert (
        agent.eligible_pr(
            "ray-manaloto/dotfiles-v2",
            1,
            "t",
            allow_draft=False,
            bots=set(),
            actor="writer",
        )
        is None
    )
    assert (
        agent.eligible_pr(
            "ray-manaloto/dotfiles-v2",
            1,
            "t",
            allow_draft=False,
            bots=set(),
            actor="dev",
        )
        is cur
    )
    cur["user"] = {"login": "ray-manaloto-agents[bot]"}
    assert (
        agent.eligible_pr(
            "ray-manaloto/dotfiles-v2",
            1,
            "t",
            allow_draft=False,
            bots={"ray-manaloto-agents[bot]"},
            actor="ray-manaloto-agents[bot]",
        )
        is cur
    )
    cur = _pr(ref="main")
    assert (
        agent.eligible_pr(
            "ray-manaloto/dotfiles-v2",
            1,
            "t",
            allow_draft=False,
            bots=set(),
            actor="dev",
        )
        is None
    )
