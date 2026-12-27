"""Offline unit tests for .github/ai-pr/agent.py logic."""

from __future__ import annotations

import importlib.util
import json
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
        {"id": 3, "expired": False, "workflow_run": {"id": 12}},
        {"id": 4, "expired": True, "workflow_run": {"id": 10}},
    ]
    meta = {
        10: (77, "2026-12-10T00:00:00Z"),
        99: (88, "2026-12-10T00:00:00Z"),
        12: (77, "2026-11-30T23:59:59Z"),
    }
    assert agent.monthly_spend(
        [], 77, "2026-12", 2, 0.50, 25.0, meta.__getitem__, lambda _: 9.0
    ) == pytest.approx(1.0)
    assert agent.monthly_spend(
        arts, 77, "2026-12", 1, 0.50, 25.0, meta.__getitem__, lambda aid: 0.125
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
        assert out_file.read_text(encoding="utf-8").splitlines()[-1] == "called=false"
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
        (".GitHub/workflows/ci.yml", True, True),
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


def test_patch_hunk_counts_literal_pathspecs_and_load_guard(tmp_path: Path) -> None:
    # Bracketed path + no-newline file must work cleanly with literal pathspecs & staged diff verification.
    sub = tmp_path / "app" / "[id]"
    sub.mkdir(parents=True)
    target = sub / "page.py"
    target.write_text("x = 1\ny = 2", encoding="utf-8")
    rel = "app/[id]/page.py"
    patch, digest = agent.build_patch(
        [{"path": rel, "old": "y = 2", "new": "y = 3"}], {rel: "x = 1\ny = 2"}
    )
    assert len(digest) == 64 and agent.NO_NEWLINE in patch
    assert agent.verify_patch(patch, tmp_path) == [rel]
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    subprocess.run(
        ["git", "--literal-pathspecs", "-C", str(tmp_path), "add", "--", rel],
        check=True,
    )
    agent._git(
        tmp_path,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "-m",
        "init",
    )
    agent._check_index_modes(tmp_path, [rel])
    pdir = tmp_path / "_patch"
    pdir.mkdir()
    (pdir / "fix.patch").write_text(patch, encoding="utf-8")
    (pdir / "meta.json").write_text(json.dumps({"sha256": digest}), encoding="utf-8")
    # Empty expected_sha256 MUST fail closed when caller requires verification.
    with pytest.raises(ValueError, match="digest"):
        agent._load_patch(pdir, expected_sha256="")
    assert agent._load_patch(pdir, expected_sha256=digest)[0]["sha256"] == digest
    agent._git(tmp_path, "apply", "--index", str(pdir / "fix.patch"))
    agent._verify_staged_diff(tmp_path, [rel])
    # Smuggled traditional unified-diff headers inside BODY must be rejected by hunk count tracking.
    smuggled = (
        f"diff --git a/{rel} b/{rel}\n--- a/{rel}\n+++ b/{rel}\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
        "--- a/.github/workflows/ci.yml\n+++ b/.github/workflows/ci.yml\n@@ -1 +1 @@\n-a\n+b\n"
    )
    with pytest.raises(ValueError, match="unexpected line"):
        agent.verify_patch(smuggled)
    # Non-LF line separator (CRLF / lone CR) must be rejected.
    with pytest.raises(ValueError, match="non-LF"):
        agent.verify_patch(
            f"diff --git a/{rel} b/{rel}\r\n--- a/{rel}\n+++ b/{rel}\n@@ -1 +1 @@\n-a\n+b\n"
        )
    # Quoted headers, new file mode, and symlinks must be rejected.
    with pytest.raises(ValueError, match="forbidden diff"):
        agent.verify_patch(
            'diff --git "a/hk.pkl" "b/hk.pkl"\n--- a/hk.pkl\n+++ b/hk.pkl\n@@ -1 +1 @@\n-a\n+b\n'
        )
    with pytest.raises(ValueError, match="unexpected minus"):
        agent.verify_patch(
            f"diff --git a/{rel} b/{rel}\nnew file mode 100644\n--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1 @@\n+a\n"
        )
    link_dir = tmp_path / "sym"
    link_dir.symlink_to(sub)
    with pytest.raises(ValueError, match="symlink"):
        agent.verify_patch(
            "diff --git a/sym/page.py b/sym/page.py\n--- a/sym/page.py\n+++ b/sym/page.py\n@@ -1 +1 @@\n-x\n+y\n",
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
    assert "Image Build (linux/amd64)" in agent.parse_checks(
        "Lint and gates|Image Build (linux/amd64)|Compose Config"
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
