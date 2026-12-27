"""Offline unit tests for .github/ai-pr/agent.py logic."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "ai_pr_agent", Path(__file__).resolve().parents[1] / ".github/ai-pr/agent.py"
)
assert _SPEC and _SPEC.loader
agent: Any = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(agent)

ALLOW = ("app/", "tasks/py/", "tests/")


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
            "repo": {
                "private": private,
                "default_branch": "main",
                "owner": {"login": "dev", "type": "User"},
            },
        },
    }


def test_cost_per_run_fit_and_billing_month_spend() -> None:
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
    # Per-run cap enforces worst-case 1-token/byte input+output AND allowlisted model BEFORE calling OpenAI.
    assert agent.fit_output_tokens(0.01, "i", "x" * 6_000, 4096) is None
    assert (
        agent.fit_output_tokens(0.50, "i", "x" * 6_000, 4096, "unknown-model") is None
    )
    assert agent.estimate_cost_usd(u1, "unknown-model") is None
    fit = agent.fit_output_tokens(0.50, "i", "x" * 6_000, 4096)
    assert fit is not None and 256 <= fit <= 4096
    # Billing month relies on trusted workflow_id + spend.json["month"] (handles month-end upload drift).
    arts = [
        {
            "id": 1,
            "expired": False,
            "created_at": "2027-01-01T00:00:05Z",
            "workflow_run": {"id": 10},
        },
        {
            "id": 2,
            "expired": False,
            "created_at": "2026-12-10T00:00:00Z",
            "workflow_run": {"id": 99},
        },
        {
            "id": 3,
            "expired": False,
            "created_at": "2026-11-30T23:59:59Z",
            "workflow_run": {"id": 10},
        },
        {
            "id": 4,
            "expired": True,
            "created_at": "2026-12-10T00:00:00Z",
            "workflow_run": {"id": 10},
        },
    ]
    assert agent.monthly_spend(
        arts,
        77,
        "2026-12",
        1,
        0.50,
        25.0,
        lambda rid: 77 if rid == 10 else 88,
        lambda aid: 0.125 if aid == 1 else 0.0,
    ) == pytest.approx(0.625)


@pytest.mark.parametrize(
    ("status", "body", "ok"),
    [
        (402, "pay", True),
        (429, '{"code":"insufficient_quota"}', True),
        (429, "rate limit", False),
        (500, "server error", False),
    ],
)
def test_quota_server_error_and_missing_usage_fallback(
    status: int, body: str, ok: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert agent.is_quota_error(status, body) is ok
    out_file = tmp_path / "gh_out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    monkeypatch.setattr(agent, "_req", lambda *a, **kw: (status, body))
    parsed, cost, msg = agent._billed_call(
        "k", "gpt-6.2-sol", 0.5, tmp_path, "i", "p", "r", agent.REVIEW_SCHEMA, 512
    )
    assert parsed is None and msg
    if ok:
        assert cost == 0.0 and "exhausted" in msg
        assert out_file.read_text(encoding="utf-8").splitlines()[-1] == "called=false"
    else:
        # Non-quota HTTP 429/500 skips quietly while retaining per_run fallback spend.
        assert cost == pytest.approx(0.5) and "unavailable" in msg
        assert '"usd": 0.5' in (tmp_path / "spend.json").read_text(encoding="utf-8")


def test_missing_usage_and_per_run_skip_before_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = False

    def boom(*a: Any, **kw: Any) -> Any:
        nonlocal called
        called = True
        return (
            200,
            {
                "status": "completed",
                "usage": {},
                "output": [
                    {"content": [{"type": "output_text", "text": '{"findings":[]}'}]}
                ],
            },
        )

    monkeypatch.setattr(agent, "_req", boom)
    # Huge input with tiny per_run skips BEFORE invoking _req.
    p0, c0, m0 = agent._billed_call(
        "k",
        "gpt-6.2-sol",
        0.01,
        tmp_path,
        "i",
        "x" * 20_000,
        "r",
        agent.REVIEW_SCHEMA,
        512,
    )
    assert not called and p0 is None and c0 == 0.0 and m0 and "per-run cap" in m0
    # HTTP 200 with empty usage retains per_run fallback cost.
    p1, c1, m1 = agent._billed_call(
        "k", "gpt-6.2-sol", 0.5, tmp_path, "i", "p", "r", agent.REVIEW_SCHEMA, 512
    )
    assert called and p1 == {"findings": []} and c1 == pytest.approx(0.5) and m1 is None


@pytest.mark.parametrize(
    ("path", "allowed"),
    [
        ("tasks/py/foo.py", True),
        ("tests/test_x.py", True),
        ("unix/home/.config/mise/assets/claude/settings-common.json", False),
        ("mise/conf.d/doctor-repo.toml", False),
        ("tasks/pr/ship", False),
        ("AGENTS.md", False),
        (".GitHub/workflows/ci.yml", False),
        ("tasks/py/secret_helper.py", False),
    ],
)
def test_allowlist_fix_paths_pem_and_summary(
    path: str, allowed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert agent.is_allowed_fix_path(path, ALLOW) is allowed
    assert not agent.is_allowed_fix_path("tasks/py/foo.py", ())
    assert not agent.is_protected_path("AGENTS.md", for_fix=False)
    assert agent.is_protected_path("AGENTS.md", for_fix=True)
    # parse_fix_prefixes must never mangle traversal, absolute, or .github prefixes.
    assert agent.parse_fix_prefixes("../tests/|/tasks/py/|.github/workflows/") == ()
    assert agent.parse_fix_prefixes("./tests/|tasks/py") == ("tests/", "tasks/py/")
    pem = (
        "-----BEGIN "
        + "PRIVATE KEY-----\nMIIE_FAKE_BODY\n-----END "
        + "PRIVATE KEY-----"
    )
    assert agent.PEM_KEY_RE.search(pem)
    assert "MIIE_FAKE_BODY" not in agent.SECRET_RE.sub("[REDACTED]", pem)
    res = agent.sanitize_summary(
        "fix bug\n[skip  ci] [skip\u00a0ci] [skip[skip ci]ci] ping @@someone\nTrailer: x"
    )
    assert res == "fix bug ping user Trailer: x"
    res2 = agent.sanitize_summary("fix [sk[skip ci]ip ci] @@org/team")
    assert "[skip ci]" not in res2.lower() and "@" not in res2
    tok = "sk-" + "proj-" + "AbCdEf1234567890"
    with pytest.raises(ValueError, match="secret"):
        agent.sanitize_summary(f"leak {tok}")
    # Repo token formats (Tailscale, Doppler, Bearer) must all be caught by SECRET_RE.
    for fake in (
        "tskey-" + "auth-kAbCd1234",
        "dp.st." + "prd.AbCdEf1234",
        "Bearer " + "AbCdEf0123456789_xyz987",
    ):
        assert agent.SECRET_RE.search(fake), f"missed {fake[:8]}"
    # _zip_usd fails closed on non-dict JSON or missing/null month, returns 0.0 only on other valid month.
    for raw, exp in (
        ("[]", 0.5),
        ('{"usd": 0.1}', 0.5),
        ('{"month": null, "usd": 0.1}', 0.5),
        ('{"month": "2026-11", "usd": 0.1}', 0.0),
    ):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("spend.json", raw)
        raw_zip = buf.getvalue()
        monkeypatch.setattr(agent, "gh", lambda *a, _b=raw_zip, **kw: (200, _b))
        assert agent._zip_usd("o/r", 1, "t", "2026-12", 0.5) == pytest.approx(exp)


def test_annotate_filter_skipped_and_extract_finding() -> None:
    patch = "@@ -1,3 +1,4 @@\n a\n-old\n\\ No newline at end of file\n+++count;\n+c\n"
    ann, lines = agent.annotate_patch(patch)
    assert lines == {2, 3} and "L2: +++count;" in ann and "L3: +c" in ann
    raw = [
        {
            "id": "1",
            "severity": "high",
            "file": "./a.py",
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
    ]
    kept, dropped = agent.filter_findings(raw, {"a.py": lines})
    assert (
        [f["id"] for f in kept] == ["F1"] and kept[0]["file"] == "a.py" and dropped == 1
    )
    body = agent.format_review(
        "a" * 40,
        kept,
        0.0123,
        "gpt-6.2-sol",
        skipped=[(".github/ci.yml", "protected path")],
        dropped=dropped,
    )
    assert "Skipped files (1):" in body and "Filtered out 1 model finding" in body
    f1 = agent.extract_finding_block(body, "F1")
    assert "**F1 [high]" in f1 and "Skipped files" not in f1
    assert agent.extract_finding_block(body, "F9") == ""
    partial_clean = agent.format_review(
        "a" * 40, [], 0.01, "gpt-6.2-sol", skipped=[("x.bin", "no diff patch")]
    )
    assert (
        "partial review" in partial_clean
        and "No high/medium findings with" not in partial_clean
    )


def test_patch_hunk_counts_literal_pathspecs_and_load_guard(tmp_path: Path) -> None:
    sub = tmp_path / "app" / "[id]"
    sub.mkdir(parents=True)
    (sub / "page.py").write_text("x = 1\ny = 2", encoding="utf-8")
    rel = "app/[id]/page.py"
    patch, digest = agent.build_patch(
        [{"path": rel, "old": "y = 2", "new": "y = 3"}], {rel: "x = 1\ny = 2"}, ALLOW
    )
    assert len(digest) == 64 and agent.NO_NEWLINE in patch
    assert agent.verify_patch(patch, ALLOW, tmp_path) == [rel]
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
    with pytest.raises(ValueError, match="digest"):
        agent._load_patch(pdir, ALLOW, expected_sha256="")
    assert agent._load_patch(pdir, ALLOW, expected_sha256=digest)[0]["sha256"] == digest
    agent._git(tmp_path, "apply", "--index", str(pdir / "fix.patch"))
    agent._verify_staged_diff(tmp_path, [rel], ALLOW)
    smuggled = (
        f"diff --git a/{rel} b/{rel}\n--- a/{rel}\n+++ b/{rel}\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
        "--- a/.github/workflows/ci.yml\n+++ b/.github/workflows/ci.yml\n@@ -1 +1 @@\n-a\n+b\n"
    )
    with pytest.raises(ValueError, match="unexpected line"):
        agent.verify_patch(smuggled, ALLOW)
    with pytest.raises(ValueError, match="non-LF"):
        agent.verify_patch(
            f"diff --git a/{rel} b/{rel}\r\n--- a/{rel}\n+++ b/{rel}\n@@ -1 +1 @@\n-a\n+b\n",
            ALLOW,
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
        agent, "gh", lambda *a, **kw: (200, {"total_count": 1200, "workflow_runs": []})
    )
    with pytest.raises(RuntimeError, match="truncated"):
        agent.gh_all("/x", "t", "workflow_runs")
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


def test_attempts_public_upgrade_exclusion_and_actor_eligibility(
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
    cur = _pr(ref="mise/upgrade-apt", private=False)
    perms = {"dev": "admin", "other_admin": "admin", "writer": "write"}
    monkeypatch.setattr(
        agent,
        "gh",
        lambda path, tok, *a, **kw: (
            (200, cur)
            if "/pulls/" in path
            else (200, {"permission": perms.get(path.split("/")[-2], "none")})
        ),
    )
    # Fixer excludes mise/upgrade-* branches (so daily apt mirror builds never stall), review allows them.
    assert (
        agent.eligible_pr(
            "ray-manaloto/dotfiles-v2",
            1,
            "t",
            allow_draft=True,
            bots=set(),
            actor="dev",
            for_fix=True,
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
            for_fix=False,
        )
        is cur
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
    cur = _pr(ref="wt/ok", private=False)
    cur["base"]["repo"]["visibility"] = "internal"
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
    # Non-owner admin collaborator is rejected on a personal repo; owner passes.
    assert (
        agent.eligible_pr(
            "ray-manaloto/dotfiles-v2",
            1,
            "t",
            allow_draft=False,
            bots=set(),
            actor="other_admin",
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
