"""pr:finish planning, arg and fail-closed logic, with `gh` and `mise` stubbed first on PATH.

The fixture is a real two-checkout repo (`main` plus a `wt/fixture` worktree) so the local preflight, the
PLAN_ID lookup and the post-land main-checkout check all run for real; only `gh` and `mise` are stubs.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from tasks_py_loader import load_module

pf = load_module("pr_finish")
ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tasks/py/pr_finish.py"
WRAPPER = ROOT / "tasks/pr/finish"
# Every nested task pr:finish runs is pinned to the repository the script runs from (hk step sanctioned-pinned-mise).
RUN = f"mise -C {ROOT} run"
REASON = "No reusable lesson survived this fixture run at all."
OVERRIDE = "Triaged by the reviewer: every finding is a false positive here."
PROPOSAL = {
    "dedup_key": "k",
    "title": "t",
    "summary": "s",
    "target_path": "p",
    "tier": "skill",
    "retention_class": "workflow-skill",
    "transcript_step": "s",
}


def bot(login: str, cid: int, body: str = "x", **extra) -> dict:
    return {"id": cid, "user": {"login": login, "type": "Bot"}, "body": body, **extra}


def advisory(sha: str, rows: list, extra: str = "") -> dict:
    body = (
        f"## Advisory OpenAI review for #9\n\nHead: `{sha}`\n\n<pre>\n"
        + "\n".join(rows or ["No findings passed triage."])
        + f"\n</pre>{extra}"
    )
    return bot("github-actions[bot]", 900, body)


@dataclass
class Fx:
    bin: Path
    calls: Path
    sha: str
    wt: Path
    main: Path
    state: Path
    fx: Path

    def log(self) -> str:
        return self.calls.read_text() if self.calls.exists() else ""

    def put(self, name: str, data) -> None:
        (self.fx / name).write_text(json.dumps(data))


def git(cwd: Path, *cmd: str) -> str:
    env = {**os.environ, "HK": "0"}
    argv = ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *cmd]
    return subprocess.run(
        argv, check=True, env=env, capture_output=True, text=True
    ).stdout.strip()


def seed_review_receipt(main: Path, wt: Path, sha: str) -> None:
    report = wt / ".planning/PID/reviews/stage1.md"
    report.parent.mkdir(exist_ok=True)
    report.write_text("independent Stage 1 review")
    receipt = {
        "commit_sha": sha,
        "tree_sha": git(wt, "rev-parse", "HEAD^{tree}"),
        "summary": "review:stage1 fallback: agy request unclaimed for 1801 seconds",
        "review_report": {
            "path": str(report.relative_to(wt)),
            "sha256": hashlib.sha256(report.read_bytes()).hexdigest(),
        },
    }
    (main / ".git/agy-code-review-receipt.json").write_text(
        json.dumps({"receipts": {sha: receipt}})
    )


def make_fx(
    tmp_path: Path, *, plan_errors: bool = False, branch_change: bool = False
) -> Fx:
    main, wt = tmp_path / "main", tmp_path / "wt"
    main.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(main)],
        check=True,
        env={**os.environ, "HK": "0"},
    )
    (main / ".gitignore").write_text(".planning/\nmise.local.toml\n")
    git(main, "add", ".gitignore")
    git(main, "commit", "-q", "-m", "i")
    git(main, "worktree", "add", "-q", "-b", "wt/fixture", str(wt))
    if branch_change:
        git(wt, "update-ref", "refs/remotes/origin/main", "main")
        (wt / "work.py").write_text("value = 1\n")
        git(wt, "add", "work.py")
        git(wt, "commit", "-q", "-m", "reviewed change")
    (wt / "mise.local.toml").write_text('[env]\nPLAN_ID = "PID"\n')
    (wt / ".planning/PID").mkdir(parents=True)
    plan = "## Errors Encountered\n| Error | Resolution |\n|---|---|\n"
    (wt / ".planning/PID/task_plan.md").write_text(
        plan + ("| boom | fixed |\n" if plan_errors else "")
    )
    sha = git(wt, "rev-parse", "HEAD")
    seed_review_receipt(main, wt, sha)
    fx = tmp_path / "fx"
    fx.mkdir()
    (tmp_path / "state").mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "calls.log"
    f = Fx(bindir, calls, sha, wt, main, tmp_path / "state", fx)
    view = {
        "state": "OPEN",
        "headRefOid": sha,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "mergeCommit": {"oid": sha},
        "headRefName": "wt/fixture",
        "baseRefName": "main",
        "url": "u",
        "isCrossRepository": False,
        "files": [{"path": "tasks/x.py"}],
        "commits": [
            {"committedDate": "2026-01-01T00:00:00Z"},
            {"committedDate": "2026-01-02T00:00:00Z"},
        ],
    }
    f.put("view.json", view)
    f.put("view_unknown.json", {**view, "mergeable": "UNKNOWN"})
    f.put("view_merged.json", {**view, "state": "MERGED"})
    f.put("repo.json", {"nameWithOwner": "o/r", "isPrivate": False})
    f.put("checks.json", [{"name": "CI", "bucket": "pass", "state": "SUCCESS"}])
    f.put("issues.json", [advisory(sha, [])])
    f.put("pulls.json", [])
    f.put(
        "runs.json",
        {
            "workflow_runs": [
                {
                    "id": 77,
                    "head_sha": sha,
                    "status": "completed",
                    "conclusion": "success",
                    "created_at": "2026-01-01T00:00:00Z",
                }
            ]
        },
    )
    f.put(
        "artifacts.json",
        {"artifacts": [{"name": f"openai-review-auto-9-main-{sha}-empty"}]},
    )
    f.put(
        "graphql.json",
        {"data": {"repository": {"pullRequest": {"isMergeQueueEnabled": False}}}},
    )
    (fx / "unknown").write_text("0")
    (bindir / "gh").write_text(
        f"""#!/bin/sh
FX='{fx}'
echo "gh $*" >> '{calls}'
case "$*" in
  "repo view"*) cat "$FX/repo.json" ;;
  "pr view"*)
    if [ -e "$FX/merged" ]; then cat "$FX/view_merged.json"
    elif [ "$(cat "$FX/unknown")" -gt 0 ]; then
      echo $(( $(cat "$FX/unknown") - 1 )) > "$FX/unknown"; cat "$FX/view_unknown.json"
    else cat "$FX/view.json"; fi ;;
  "api graphql"*)
    if [ -e "$FX/merged" ] && [ -e "$FX/queued-result.json" ]; then cat "$FX/queued-result.json"
    else cat "$FX/graphql.json"; fi ;;
  "pr ready"*|"pr comment"*) exit 0 ;;
  "event listen"*) exit 8 ;;
  "pr checks"*) cat "$FX/checks.json" ;;
  "api"*"/contents/.shipkit.toml?ref=main") cat "$FX/main-shipkit.toml" ;;
  "api"*issues/9/comments*) cat "$FX/issues.json" ;;
  "api"*pulls/9/comments*) cat "$FX/pulls.json" ;;
  "api"*pulls/9) cat "$FX/premerge.json" ;;
  "api"*workflows/openai-pr-review.yml/dispatches*) cat "$FX/dispatch.json" ;;
  "api"*actions/runs/81) cat "$FX/dispatched-run.json" ;;
  "api"*actions/runs/77) jq '.workflow_runs[0]' "$FX/runs.json" ;;
  "api"*workflows/openai-pr-review.yml/runs*) cat "$FX/runs.json" ;;
  "api"*actions/runs/*/artifacts*) cat "$FX/artifacts.json" ;;
  "pr merge"*)
    if [ -e "$FX/queued-result.json" ]; then
      git -C "$FX/../main" merge -q --ff-only "$(jq -r .mergeCommit.oid "$FX/view_merged.json")" || exit 1
    fi
    : > "$FX/merged" ;;
  *) echo "unexpected gh $*" >&2; exit 1 ;;
esac
"""
    )
    (bindir / "mise").write_text(
        f"""#!/bin/sh
echo "mise $*" >> '{calls}'
case "$*" in *pr:land*) echo "land pin=$PLAN_ID hook=$SHIPKIT_PLAN_ID" >> '{calls}' ;; esac
case "$*" in *learn:propose*) echo '{{"proposal_id": "prop-fixture1"}}' ;; esac
case "$*" in *learn:record-review*)
  if [ ! -e '{fx}/norecord' ]; then
    mkdir -p "$XDG_STATE_HOME/agy-learn"
    echo '{{"plan_id": "PID", "worktree_slug": "fixture", "outcome": "no_new_proposals", "timestamp_unix_ns": 4102444800000000000}}' >> "$XDG_STATE_HOME/agy-learn/reviews.jsonl"
  fi ;;
esac
"""
    )
    for p in bindir.iterdir():
        p.chmod(0o755)
    return f


def env_for(f: Fx, **extra) -> dict:
    env = {
        **os.environ,
        "PATH": f"{f.bin}:{os.environ['PATH']}",
        "PLAN_ID": "PID",
        "HK": "0",
        "XDG_STATE_HOME": str(f.state),
        "PR_FINISH_RETRY_DELAY_S": "0",
    }
    env.update(extra)
    return env


def finish(f: Fx, *extra: str, sha: str = "", env: dict | None = None):
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(SCRIPT),
            "--pr",
            "9",
            "--sha",
            sha or f.sha,
            *extra,
        ],
        cwd=f.wt,
        env=env or env_for(f),
        capture_output=True,
        text=True,
    )


NO_NEW = ("--no-new-proposals", "--reason", REASON)


@pytest.mark.parametrize("binding", ["missing-sha", "short-sha", "short-path", "exact"])
def test_merge_rechecks_pool_pass(tmp_path, binding):
    f = make_fx(tmp_path)
    home = tmp_path / "home"
    queue = home / "dev/tmp/agy-review-queue"
    queue.mkdir(parents=True)
    suffix = f.sha[:8] if binding == "short-path" else f.sha
    path = f.wt / f".planning/PID/reviews/agy-stage1-{suffix}.md"
    path.write_text("reviewed")
    record = {"verdict": "PASS", "report": str(path)}
    if binding != "missing-sha":
        record["sha"] = f.sha[:8] if binding == "short-sha" else f.sha
    (queue / f"fixture-{f.sha[:8]}.result.json").write_text(json.dumps(record))
    receipt = {
        "commit_sha": f.sha,
        "tree_sha": git(f.wt, "rev-parse", "HEAD^{tree}"),
        "review_report": {
            "path": str(path.relative_to(f.wt)),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        },
    }
    (f.main / ".git/agy-code-review-receipt.json").write_text(
        json.dumps({"receipts": {f.sha: receipt}})
    )
    result = finish(f, *NO_NEW, env=env_for(f, HOME=str(home)))
    assert merged(f) == (binding == "exact"), result.stderr


def merged(f: Fx) -> bool:
    return "pr merge" in f.log()


def seed_ledger(f: Fx, name: str, rows: list) -> None:
    d = f.state / "agy-learn"
    d.mkdir(exist_ok=True)
    with (d / name).open("a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


# ------------------------------------------------------------------ pure helpers


def test_merge_argv_is_the_sanctioned_form():
    argv = pf.merge_argv(7, "o/r", "a" * 40)
    assert argv == [
        "gh",
        "pr",
        "merge",
        "7",
        "-R",
        "o/r",
        "--merge",
        "--match-head-commit",
        "a" * 40,
        "--author-email",
        pf.OWNER_EMAIL,
    ]
    for banned in ("--admin", "--auto", "--squash", "--rebase", "--force"):
        assert banned not in argv


def test_merge_argv_on_a_queue_branch_omits_author_email():
    """GitHub rejects the no-reply authorEmail on enablePullRequestAutoMerge (issue #812)."""
    queued = pf.merge_argv(7, "o/r", "a" * 40, queue=True)
    assert "--author-email" not in queued
    assert queued == pf.merge_argv(7, "o/r", "a" * 40)[:-2]


def test_count_plan_errors_skips_header_and_rule():
    empty = "## Errors Encountered\n| Error | Resolution |\n|---|---|\n"
    assert pf.count_plan_errors(empty) == 0
    two = empty + "| boom | fixed |\n| bang | fixed |\n\n## Next\n| x | y |\n"
    assert pf.count_plan_errors(two) == 2


def test_propose_argv_maps_keys_and_defaults_plan_path():
    item = {k: v for k, v in PROPOSAL.items() if k != "transcript_step"}
    argv = pf.propose_argv(item, ".planning/x/task_plan.md")
    assert argv[:5] == ["mise", "-C", str(ROOT), "run", "learn:propose"]
    assert argv[argv.index("--dedup-key") + 1] == "k"
    assert argv[argv.index("--plan-path") + 1] == ".planning/x/task_plan.md"


def test_review_argv_passes_absolute_plan_path_and_repo_root():
    argv = pf.review_argv(
        "/w/.planning/P/task_plan.md",
        "h",
        "no_new_proposals",
        0,
        [],
        "s",
        "P",
        "slug",
        "n",
        [],
        "/w",
    )
    assert argv[argv.index("--plan-key") + 1] == "/w/.planning/P/task_plan.md"
    assert argv[argv.index("--plan-path") + 1] == "/w/.planning/P/task_plan.md"
    assert argv[argv.index("--repo-root") + 1] == "/w"


def test_every_nested_task_is_pinned_to_the_script_root():
    """No PATH shim pins nested tasks any more (LR6): each argv names the root pr_finish.py runs from, which is the
    verified export under dotfiles-sanctioned, so the task never resolves from the caller's worktree."""
    assert pf.TRUSTED_ROOT == ROOT
    pinned = ["mise", "-C", str(ROOT), "run"]
    assert pf.mise_run("pr:land", "--pr", "7") == [*pinned, "pr:land", "--pr", "7"]
    assert pf.mark_shipped_argv("prop-a", "f" * 40, 7)[:5] == [*pinned, "learn:mark"]
    review = pf.review_argv("/p", "h", "o", 0, [], "s", "P", "slug", "", [], "/w")
    assert review[:5] == [*pinned, "learn:record-review"]


def test_load_proposals_rejects_bad_shapes(tmp_path):
    f = tmp_path / "p.json"
    for body in ("[]", "{}", '[{"title": "x"}]', '[{"bogus": "x"}]'):
        f.write_text(body)
        with pytest.raises(pf.Fail):
            pf.load_proposals(str(f))


def test_proposal_without_provenance_or_dash_value_is_rejected(tmp_path):
    base = {k: v for k, v in PROPOSAL.items() if k != "transcript_step"}
    f = tmp_path / "p.json"
    f.write_text(json.dumps([base]))
    with pytest.raises(pf.Fail):
        pf.load_proposals(str(f))
    f.write_text(json.dumps([{**base, "transcript_step": "--admin"}]))
    with pytest.raises(pf.Fail):
        pf.load_proposals(str(f))
    f.write_text(json.dumps([{**base, "transcript_step": "step"}]))
    assert pf.load_proposals(str(f))


def test_find_proposal_id_parses_nested_json_and_falls_back():
    assert (
        pf.find_proposal_id('{"returns": [{"proposal": {"proposal_id": "prop-1"}}]}')
        == "prop-1"
    )
    assert pf.find_proposal_id('noise "proposal_id": "prop-2" noise') == "prop-2"
    assert pf.find_proposal_id("nothing") == ""


@pytest.mark.parametrize(
    ("path", "ignored"),
    [
        ("docs/pr-shipping-protocol.md", True),
        ("README.md", True),
        ("unix/home/.agents/AGENTS.md", False),
        ("AGENTS.md", False),
        ("unix/home/.agents/skills/x/SKILL.md", False),
        ("CLAUDE.md", False),
        ("docs/CLAUDE.md", False),
        ("tasks/py/pr_finish.py", False),
    ],
)
def test_openai_ignores_mirrors_the_workflow_paths_filter(path, ignored):
    assert pf.openai_ignores(path) is ignored


def test_workflow_paths_filter_keeps_agent_instruction_markdown():
    text = (ROOT / ".github/workflows/openai-pr-review.yml").read_text()
    assert "paths-ignore:" not in text
    for needle in ("'!**/*.md'", "'**/AGENTS.md'", "'**/SKILL.md'", "'**/CLAUDE.md'"):
        assert needle in text


def test_advisory_findings_parse_severity():
    body = "F1 [High] a.py:3\nclaim\nF2 [low] b.py:1\nF3 [medium] c.py:9"
    assert pf.advisory_findings(body) == [
        ("high", "a.py:3"),
        ("low", "b.py:1"),
        ("medium", "c.py:9"),
    ]


def test_parse_ack_ids_splits_commas_and_rejects_text():
    assert pf.parse_ack_ids(["1,2", "3 4"]) == {1, 2, 3, 4}
    with pytest.raises(pf.Fail):
        pf.parse_ack_ids(["x"])


def test_resolve_plan_id_prefers_mise_local_toml(tmp_path, monkeypatch):
    monkeypatch.setenv("PLAN_ID", "inherited")
    with pytest.raises(pf.Fail, match="PLAN_ID"):
        pf.resolve_plan_id(str(tmp_path))
    (tmp_path / "mise.local.toml").write_text('[env]\nPLAN_ID = "pinned"\n')
    assert pf.resolve_plan_id(str(tmp_path)) == "pinned"
    monkeypatch.delenv("PLAN_ID")
    assert pf.resolve_plan_id(str(tmp_path)) == "pinned"
    (tmp_path / "mise.local.toml").write_text("[env]\n")
    with pytest.raises(pf.Fail):
        pf.resolve_plan_id(str(tmp_path))


# ------------------------------------------------------------------ flow, args and the old gates


def test_watcher_claim_excludes_finish_before_any_merge_or_ledger_write(tmp_path):
    f = make_fx(tmp_path)
    with pf.land_claim(f.main, 9):
        result = finish(f, *NO_NEW)
        assert result.returncode == 1 and "already claimed #9" in result.stderr
        assert not f.log() and f.wt.exists()
        with pf.land_claim(f.wt, 10):
            pass
    with pf.land_claim(f.wt, 9):
        pass  # a stale file is never an active claim
    with pf.land_claim(f.main, 10, watcher=True):
        result = finish(f, *NO_NEW)
        assert result.returncode == 1 and "already claimed main" in result.stderr
        assert not f.log() and f.wt.exists()


def test_existing_herdr_handoff_excludes_finish_and_watcher(tmp_path):
    f = make_fx(tmp_path)
    path = f.state / "dotfiles-v2/land/9.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"pr": 9, "status": "running"}))
    with pf.land_claim(f.main, None):
        with (
            pytest.raises(pf.LandClaimed, match="already claimed main"),
            pf.land_claim(f.wt, 9, watcher=True),
        ):
            pytest.fail("watcher started while the Herdr worker was running")
        result = finish(f, *NO_NEW)
    assert result.returncode == 1 and "pr:land --resume 9" in result.stderr
    assert not f.log() and f.wt.exists()


def test_dry_run_merged_skips_merge_and_has_no_side_effects(tmp_path):
    f = make_fx(tmp_path)
    (f.fx / "merged").write_text("")
    r = finish(f, *NO_NEW, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "already merged" in r.stdout and "would skip merge" in r.stdout
    assert (
        f"would run: {RUN} learn:record-review" in r.stdout
        and "no_new_proposals" in r.stdout
    )
    log = f.log()
    assert "pr merge" not in log and "mise " not in log
    assert "issues/9/comments" not in log  # merged retry: no gates, no comment scan


def test_dry_run_open_prints_merge_without_running_it(tmp_path):
    f = make_fx(tmp_path)
    r = finish(f, *NO_NEW, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert (
        "would run: gh pr merge 9" in r.stdout
        and "--match-head-commit " + f.sha in r.stdout
    )
    assert not merged(f)


@pytest.mark.parametrize(
    ("patch", "needle"),
    [
        ({"headRefOid": "b" * 40}, "head"),
        ({"mergeable": "CONFLICTING"}, "MERGEABLE"),
        ({"state": "CLOSED"}, "CLOSED"),
    ],
)
def test_fail_closed_before_merge(tmp_path, patch, needle):
    f = make_fx(tmp_path)
    view = json.loads((f.fx / "view.json").read_text())
    f.put("view.json", {**view, **patch})
    r = finish(f, *NO_NEW)
    assert r.returncode == 1 and needle in r.stderr
    assert not merged(f)


def test_failing_required_check_refuses(tmp_path):
    f = make_fx(tmp_path)
    f.put("checks.json", [{"name": "CI", "bucket": "fail", "state": "FAILURE"}])
    r = finish(f, *NO_NEW)
    assert r.returncode == 1 and "required checks not passing" in r.stderr
    assert not merged(f)


@pytest.mark.parametrize(
    ("parent", "check", "ok"),
    [
        ("wt/parent", "pass", True),
        ("wt/other", "pass", False),
        ("wt/parent", "missing", False),
        ("wt/parent", "skipping", False),
        ("wt/parent", "linked", False),
        ("wt/parent", "retarget", False),
    ],
)
def test_finish_stack_layer(tmp_path, parent, check, ok):
    f = make_fx(tmp_path)
    (f.fx / "main-shipkit.toml").write_text('[ship]\nrequired_checks = ["CI"]\n')
    (f.wt / ".shipkit.toml").write_text('[ship]\nrequired_checks = ["Other"]\n')
    git(f.wt, "add", ".shipkit.toml")
    git(f.wt, "commit", "-qm", "declare CI")
    f.sha = git(f.wt, "rev-parse", "HEAD")
    seed_review_receipt(f.main, f.wt, f.sha)
    view = json.loads((f.fx / "view.json").read_text())
    view.update(baseRefName=parent, headRefOid=f.sha)
    f.put("view.json", view)
    f.put("view_merged.json", {**view, "state": "MERGED"})
    f.put("issues.json", [])
    f.put(
        "checks.json",
        []
        if check == "missing"
        else [{"name": "CI", "bucket": "skipping" if check == "skipping" else "pass"}],
    )
    f.put(
        "premerge.json",
        {
            "state": "open",
            "base": {"ref": "main" if check == "retarget" else parent},
            "head": {"sha": f.sha},
            "stack": {"number": 1} if check == "linked" else None,
        },
    )
    result = finish(f, *NO_NEW, "--base", "wt/parent")
    assert (result.returncode == 0) == ok, result.stderr
    assert merged(f) == ok
    if check in ("retarget", "linked"):
        assert (
            "changed before merge" if check == "retarget" else "gh stack unstack"
        ) in result.stderr
    assert "run pr:land" not in f.log()
    if ok:
        assert "deferred" in result.stdout and "learn:record-review" in f.log()


def test_requires_exactly_one_of_proposals_or_no_new(tmp_path):
    f = make_fx(tmp_path)
    r = finish(f)
    assert r.returncode == 1 and "exactly one" in r.stderr
    r = finish(f, "--no-new-proposals", "--reason", "short")
    assert r.returncode == 1 and "40" in r.stderr


def test_real_run_order_merges_proposes_records_lands(tmp_path):
    f = make_fx(tmp_path)
    props = tmp_path / "p.json"
    props.write_text(json.dumps([PROPOSAL]))
    r = finish(f, "--proposals", str(props))
    assert r.returncode == 0, r.stderr
    flat = [
        " ".join(ln.split()[3:5] if ln.startswith("mise -C ") else ln.split()[1:3])
        for ln in f.log().splitlines()
    ]
    order = [
        flat.index(k)
        for k in (
            "pr merge",
            "run learn:propose",
            "run learn:record-review",
            "run pr:land",
        )
    ]
    assert order == sorted(order)
    assert "--proposal-id prop-fixture1" in f.log()
    assert f"main checkout on main at {f.sha}" in r.stdout


def test_errors_without_error_ref_fail_before_merge(tmp_path):
    f = make_fx(tmp_path, plan_errors=True)
    r = finish(f, *NO_NEW)
    assert r.returncode == 1 and "--plan-error-ref" in r.stderr
    assert not merged(f)
    # pure-local accounting: no bot/OpenAI network read happened first
    assert "issues/9/comments" not in f.log() and "pulls/9/comments" not in f.log()
    assert "openai-pr-review.yml" not in f.log()
    # dry-run collects it as a warning and carries on (collect-all contract)
    r = finish(f, *NO_NEW, "--dry-run")
    assert r.returncode == 0 and "--plan-error-ref" in r.stdout
    assert "WARNING (a real run would refuse)" in r.stdout
    assert not merged(f)
    r = finish(f, *NO_NEW, "--plan-error-ref", "boom row", "--dry-run")
    assert r.returncode == 0, r.stderr


def test_wrong_pr_for_worktree_refuses_real_run_and_warns_in_dry_run(tmp_path):
    f = make_fx(tmp_path)
    view = json.loads((f.fx / "view.json").read_text())
    f.put("view.json", {**view, "headRefName": "wt/other"})
    r = finish(f, *NO_NEW)
    assert r.returncode == 1 and "wrong --pr" in r.stderr
    r = finish(f, *NO_NEW, "--dry-run")
    assert r.returncode == 0 and "would refuse" in r.stdout


def test_dash_reason_or_blank_error_ref_rejected(tmp_path):
    f = make_fx(tmp_path)
    r = finish(f, "--no-new-proposals", "--reason", " -" + "x" * 45)
    assert r.returncode == 1 and "must be non-empty" in r.stderr


# ------------------------------------------------------------------ OpenAI review disposition


def test_openai_clean_empty_review_merges(tmp_path):
    f = make_fx(tmp_path)
    r = finish(f, *NO_NEW)
    assert r.returncode == 0, r.stderr
    assert "OpenAI review verdict" in r.stdout and "clean" in r.stdout
    assert merged(f)


def test_openai_empty_artifact_without_comment_is_clean(tmp_path):
    f = make_fx(tmp_path)
    f.put("issues.json", [])
    r = finish(f, *NO_NEW, "--dry-run")
    assert r.returncode == 0 and "verdict" in r.stdout and ": clean" in r.stdout


def test_openai_low_only_findings_are_clean(tmp_path):
    f = make_fx(tmp_path)
    f.put("issues.json", [advisory(f.sha, ["F1 [low] a.py:1", "claim"])])
    r = finish(f, *NO_NEW)
    assert r.returncode == 0, r.stderr
    assert "1 low" in r.stdout


def test_openai_blocking_finding_refuses_then_override_records_note(tmp_path):
    f = make_fx(tmp_path)
    f.put(
        "issues.json",
        [advisory(f.sha, ["F1 [high] a.py:3", "claim", "F2 [low] b.py:1"])],
    )
    r = finish(f, *NO_NEW)
    assert r.returncode == 1 and "OpenAI review blocking" in r.stderr
    assert "[high] a.py:3" in r.stderr and not merged(f)
    r = finish(f, *NO_NEW, "--allow-openai-findings")
    assert r.returncode == 1 and "--openai-review-reason" in r.stderr
    assert not merged(f)
    r = finish(
        f, *NO_NEW, "--allow-openai-findings", "--openai-review-reason", OVERRIDE
    )
    assert r.returncode == 0, r.stderr
    assert merged(f)
    assert "allowed by --allow-openai-findings" in f.log()
    assert OVERRIDE.split(":")[0] in f.log()


def test_openai_medium_blocks_too(tmp_path):
    f = make_fx(tmp_path)
    f.put("issues.json", [advisory(f.sha, ["F1 [medium] a.py:3", "claim"])])
    assert finish(f, *NO_NEW).returncode == 1 and not merged(f)


def test_openai_advisory_for_another_head_is_ignored(tmp_path):
    f = make_fx(tmp_path)
    f.put("issues.json", [advisory("c" * 40, ["F1 [high] a.py:3", "claim"])])
    r = finish(f, *NO_NEW)
    assert r.returncode == 0, r.stderr  # the empty artifact for this head wins


def test_openai_run_in_progress_refuses_even_with_override(tmp_path):
    f = make_fx(tmp_path)
    runs = json.loads((f.fx / "runs.json").read_text())
    runs["workflow_runs"][0].update(status="in_progress", conclusion=None)
    f.put("runs.json", runs)
    r = finish(f, *NO_NEW)
    assert r.returncode == 1 and "not finished" in r.stderr and not merged(f)
    r = finish(
        f,
        *NO_NEW,
        "--allow-openai-findings",
        "--skip-openai-review",
        "--openai-review-reason",
        OVERRIDE,
    )
    assert r.returncode == 1 and "not finished" in r.stderr and not merged(f)
    r = finish(f, *NO_NEW, "--dry-run")
    assert r.returncode == 0 and "would refuse" in r.stdout


def test_openai_failed_run_refuses_then_skip_is_recorded(tmp_path):
    f = make_fx(tmp_path)
    runs = json.loads((f.fx / "runs.json").read_text())
    runs["workflow_runs"][0]["conclusion"] = "failure"
    f.put("runs.json", runs)
    r = finish(f, *NO_NEW)
    assert r.returncode == 1 and "OpenAI review failed" in r.stderr
    r = finish(
        f, *NO_NEW, "--allow-openai-findings", "--openai-review-reason", OVERRIDE
    )
    assert r.returncode == 1 and not merged(f)  # allow is not skip
    r = finish(f, *NO_NEW, "--skip-openai-review")
    assert r.returncode == 1 and "at least 20" in r.stderr
    r = finish(f, *NO_NEW, "--skip-openai-review", "--openai-review-reason", OVERRIDE)
    assert r.returncode == 0, r.stderr
    assert merged(f) and "skipped by --skip-openai-review" in f.log()


def test_no_ai_record_needs_no_openai_or_learn_override(tmp_path):
    f = make_fx(tmp_path, plan_errors=True)
    f.put("runs.json", {"workflow_runs": []})
    found = advisory(f.sha, ["F1 [high] a.py:3", "claim"])
    f.put("issues.json", [found])
    assert finish(f).returncode == 1 and not merged(f)
    (f.main / ".git/prepush-review").mkdir(parents=True)
    record = f.main / f".git/prepush-review/no-ai-{f.sha}.json"
    for broken in ("{", "[]", json.dumps({"commit": f.sha})):
        record.write_text(broken)
        r = finish(f)
        assert r.returncode == 1 and f"no-ai-{f.sha}.json" in r.stderr, r.stderr
    record.write_text(json.dumps({"commit": "0" * 40, "reason": "quota is empty"}))
    assert finish(f).returncode == 1 and not merged(f)
    record.write_text(json.dumps({"commit": f.sha, "reason": "quota is empty"}))
    r = finish(f)
    assert r.returncode == 1 and "was not reviewed" in r.stderr and not merged(f)
    said = f"**Not reviewed** (`pr:ship --no-ai`, commit {f.sha}): quota is empty"
    f.put("issues.json", [found, {"id": 1, "user": {"login": "o"}, "body": said}])
    r = finish(f)
    assert r.returncode == 0, r.stderr
    assert merged(f) and "not reviewed (pr:ship --no-ai): quota is empty" in r.stdout
    assert "[high] a.py:3" in r.stdout  # shown, never blocking
    assert "pr:land --pr 9 --skip-learn-check" in f.log()
    assert "learn:record-review" not in f.log() and "dispatches" not in f.log()


def test_the_review_before_the_push_is_printed(tmp_path):
    f = make_fx(tmp_path)
    said = [
        {
            "id": n,
            "user": {"login": "o"},
            "author_association": who,
            "body": f"<!-- pr-review:{sha} -->\n{text}\n",
        }
        for n, sha, text, who in (
            (1, "0" * 40, "an earlier commit", "MEMBER"),
            (2, f.sha, "- [P1] `a.py:4` x", "MEMBER"),
            (3, f.sha, "a stranger says it is clean", "NONE"),
        )
    ]
    f.put("issues.json", said)
    r = finish(f, *NO_NEW, "--dry-run")
    assert "- [P1] `a.py:4` x" in r.stdout, r.stderr
    assert "an earlier commit" not in r.stdout and "a stranger" not in r.stdout
    f.put("issues.json", said[2:])
    assert "does not say who reviewed" in finish(f, *NO_NEW, "--dry-run").stdout


def test_openai_missing_run_refuses_then_skip_works(tmp_path):
    f = make_fx(tmp_path)
    f.put("runs.json", {"workflow_runs": []})
    r = finish(f, *NO_NEW, "--dry-run")
    assert r.returncode == 0 and "OpenAI review missing" in r.stdout
    assert "/dispatches" not in f.log()
    r = finish(f, *NO_NEW, "--skip-openai-review", "--openai-review-reason", OVERRIDE)
    assert r.returncode == 0, r.stderr


def test_openai_run_for_other_sha_does_not_count(tmp_path):
    f = make_fx(tmp_path)
    runs = json.loads((f.fx / "runs.json").read_text())
    runs["workflow_runs"][0]["head_sha"] = "d" * 40
    f.put("runs.json", runs)
    assert "OpenAI review missing" in finish(f, *NO_NEW, "--dry-run").stdout


@pytest.mark.parametrize(
    "existing",
    ["none", "manual", "legacy", "automatic", "skipped", "skipped-and-manual", "saved"],
)
def test_finish_requests_only_missing_review(tmp_path, existing):
    f = make_fx(tmp_path)
    completed = {
        "id": 81,
        "status": "completed",
        "conclusion": "success",
        "head_branch": "main",
        "display_title": f"OpenAI review PR 9 head {f.sha}",
    }
    if existing == "legacy":
        completed["display_title"] = "Manual OpenAI review"
    if existing != "automatic":
        runs = (
            [completed]
            if existing in {"manual", "legacy", "skipped-and-manual"}
            else []
        )
        if existing.startswith("skipped"):
            runs.append(
                {
                    "id": 77,
                    "head_sha": f.sha,
                    "status": "completed",
                    "conclusion": "skipped",
                }
            )
        f.put("runs.json", {"workflow_runs": runs})
        f.put(
            "artifacts.json",
            {"artifacts": [{"name": f"openai-review-manual-9-main-{f.sha}-empty"}]},
        )
    if existing == "saved":
        (f.main / ".git" / f"pr-review-9-{f.sha}.run").write_text("81")
    f.put("dispatch.json", {"workflow_run_id": 81})
    f.put("dispatched-run.json", completed)
    r = finish(f, *NO_NEW)
    assert r.returncode == 0, r.stderr
    dispatch = existing in {"none", "skipped"}
    assert f.log().count("/dispatches") == int(dispatch)
    assert ("gh:watch-run" in f.log()) == (dispatch or existing == "saved")
    if dispatch:
        assert f"inputs[expected_head]={f.sha}" in f.log()
        assert f.log().index("gh:watch-run") < f.log().index("pr merge")


def test_openai_untriaged_artifact_needs_allow(tmp_path):
    f = make_fx(tmp_path)
    f.put(
        "artifacts.json",
        {"artifacts": [{"name": f"openai-review-auto-9-main-{f.sha}-untriaged"}]},
    )
    r = finish(f, *NO_NEW)
    assert r.returncode == 1 and "OpenAI review untriaged" in r.stderr
    r = finish(
        f, *NO_NEW, "--allow-openai-findings", "--openai-review-reason", OVERRIDE
    )
    assert r.returncode == 0, r.stderr


def test_openai_truncated_comment_is_untriaged(tmp_path):
    f = make_fx(tmp_path)
    f.put(
        "issues.json",
        [advisory(f.sha, [], "\nSee findings.json for the remaining findings.")],
    )
    assert "untriaged" in finish(f, *NO_NEW).stderr


def test_openai_docs_only_fork_and_private_skip_cleanly(tmp_path):
    f = make_fx(tmp_path)
    f.put("runs.json", {"workflow_runs": []})
    view = json.loads((f.fx / "view.json").read_text())
    f.put(
        "view.json", {**view, "files": [{"path": "docs/a.md"}, {"path": "README.md"}]}
    )
    r = finish(f, *NO_NEW)
    assert r.returncode == 0, r.stderr
    assert "docs-only" in r.stdout and "actions/workflows" not in f.log()
    f.put("view.json", {**view, "isCrossRepository": True})
    (f.fx / "merged").unlink()
    r = finish(f, *NO_NEW, "--dry-run")
    assert r.returncode == 0 and "fork PR" in r.stdout
    f.put("view.json", view)
    f.put("repo.json", {"nameWithOwner": "o/r", "isPrivate": True})
    r = finish(f, *NO_NEW, "--dry-run")
    assert r.returncode == 0 and "private repository" in r.stdout


def test_openai_skips_the_upgrade_worker_without_dispatching(tmp_path):
    f = make_fx(tmp_path)
    view = json.loads((f.fx / "view.json").read_text())
    worker = {"is_bot": True, "login": "app/ray-manaloto-mise-upgrade"}
    f.put("view.json", {**view, "author": worker})
    f.put("runs.json", {"workflow_runs": []})
    result = finish(f, *NO_NEW)
    assert result.returncode == 0, result.stderr
    assert "D61" in result.stdout and "actions/workflows" not in f.log()


def test_openai_still_requires_review_for_the_agents_app(tmp_path):
    f = make_fx(tmp_path)
    f.put("runs.json", {"workflow_runs": []})
    view = json.loads((f.fx / "view.json").read_text())
    agent = {"is_bot": True, "login": "app/ray-manaloto-agents"}
    f.put("view.json", {**view, "author": agent})
    assert "OpenAI review missing" in finish(f, *NO_NEW, "--dry-run").stdout


def test_openai_agent_instruction_markdown_is_still_reviewed(tmp_path):
    f = make_fx(tmp_path)
    f.put("runs.json", {"workflow_runs": []})
    view = json.loads((f.fx / "view.json").read_text())
    f.put(
        "view.json", {**view, "files": [{"path": "docs/a.md"}, {"path": "AGENTS.md"}]}
    )
    assert "OpenAI review missing" in finish(f, *NO_NEW, "--dry-run").stdout


# ------------------------------------------------------------------ bot comments


def test_unaddressed_bot_line_comment_refuses_until_acked(tmp_path):
    f = make_fx(tmp_path)
    f.put("pulls.json", [bot("coderabbitai[bot]", 55)])
    r = finish(f, *NO_NEW)
    assert r.returncode == 1 and "55 (coderabbitai[bot], line)" in r.stderr
    assert not merged(f)
    r = finish(f, *NO_NEW, "--ack-comments", "55")
    assert r.returncode == 0, r.stderr
    assert merged(f)


def test_bot_issue_comment_counts_but_openai_advisory_does_not(tmp_path):
    f = make_fx(tmp_path)
    r = finish(f, *NO_NEW, "--dry-run")
    assert "unaddressed bot comments on PR #9: 0" in r.stdout
    f.put("issues.json", [advisory(f.sha, []), bot("greptile-apps[bot]", 66)])
    r = finish(f, *NO_NEW)
    assert r.returncode == 1 and "66 (greptile-apps[bot], issue)" in r.stderr
    r = finish(f, *NO_NEW, "--ack-comments", "12,66")
    assert r.returncode == 0, r.stderr


def test_human_reply_addresses_a_bot_line_comment(tmp_path):
    f = make_fx(tmp_path)
    human = {"id": 56, "in_reply_to_id": 55, "user": {"login": "me", "type": "User"}}
    f.put("pulls.json", [bot("coderabbitai[bot]", 55), human])
    r = finish(f, *NO_NEW)
    assert r.returncode == 0, r.stderr


def test_ack_comments_rejects_non_numeric(tmp_path):
    f = make_fx(tmp_path)
    r = finish(f, *NO_NEW, "--ack-comments", "abc")
    assert r.returncode == 1 and "numeric" in r.stderr


# ------------------------------------------------------------------ local preflight, PLAN_ID, repo, retries


def test_head_not_equal_sha_refuses_real_run_and_warns_in_dry_run(tmp_path):
    f = make_fx(tmp_path)
    git(f.wt, "commit", "-q", "--allow-empty", "-m", "more")
    r = finish(f, *NO_NEW)
    assert r.returncode == 1 and "local HEAD" in r.stderr and not merged(f)
    r = finish(f, *NO_NEW, "--dry-run")
    assert r.returncode == 0 and "local HEAD" in r.stdout


def test_dirty_worktree_refuses_real_run_and_warns_in_dry_run(tmp_path):
    f = make_fx(tmp_path)
    (f.wt / "stray.txt").write_text("x")
    r = finish(f, *NO_NEW)
    assert r.returncode == 1 and "not clean" in r.stderr and "stray.txt" in r.stderr
    assert not merged(f)
    r = finish(f, *NO_NEW, "--dry-run")
    assert r.returncode == 0 and "not clean" in r.stdout


def test_plan_id_comes_from_mise_local_toml_before_the_environment(tmp_path):
    f = make_fx(tmp_path)
    (f.wt / "mise.local.toml").write_text('[env]\nPLAN_ID = "PID"\n')
    r = finish(f, *NO_NEW, env=env_for(f, PLAN_ID="WRONG"))
    assert r.returncode == 0, r.stderr
    assert "--plan-id PID" in f.log() and "ignoring inherited value" in r.stderr
    assert "land pin=PID hook=PID" in f.log()


def test_record_review_gets_absolute_plan_path_and_repo_root(tmp_path):
    f = make_fx(tmp_path)
    assert finish(f, *NO_NEW).returncode == 0
    plan = str((f.wt / ".planning/PID/task_plan.md").resolve())
    line = next(ln for ln in f.log().splitlines() if "learn:record-review" in ln)
    assert f"--plan-key {plan} --plan-path {plan} --repo-root {f.wt.resolve()}" in line


LAND_TS = (
    1_800_000_000_000_000_000  # 2027-01, after the fixture's first commit (2026-01-01)
)


def land_row(**over) -> dict:
    """A review row of the shape pr:land accepts, with overrides for each predicate leg."""
    return {
        "plan_key": "k",
        "plan_sha256": "s",
        "plan_id": "PID",
        "worktree_slug": "fixture",
        "outcome": "no_new_proposals",
        "timestamp_unix_ns": LAND_TS,
        **over,
    }


def test_review_already_recorded_is_not_recorded_twice(tmp_path):
    f = make_fx(tmp_path)
    seed_ledger(f, "reviews.jsonl", [land_row()])
    r = finish(f, *NO_NEW)
    assert r.returncode == 0, r.stderr
    assert "already recorded" in r.stdout
    assert "learn:record-review" not in f.log() and "learn:propose" not in f.log()
    assert "pr merge" in f.log() and "pr:land" in f.log()


def test_plan_key_only_row_does_not_count_as_recorded(tmp_path):
    """Regression (#405): a row with the same plan_key+sha but no plan_id is invisible to pr:land."""
    f = make_fx(tmp_path)
    plan = f.wt / ".planning/PID/task_plan.md"
    seed_ledger(
        f,
        "reviews.jsonl",
        [
            {
                "plan_key": str(plan.resolve()),
                "plan_sha256": hashlib.sha256(plan.read_bytes()).hexdigest(),
                "plan_id": None,
                "worktree_slug": None,
                "outcome": "no_new_proposals",
                "timestamp_unix_ns": LAND_TS,
            }
        ],
    )
    r = finish(f, *NO_NEW)
    assert r.returncode == 0, r.stderr
    assert "already recorded" not in r.stdout
    assert "learn:record-review" in f.log()


@pytest.mark.parametrize(
    ("over", "already"),
    [
        ({"outcome": "owing_learn"}, False),
        ({"outcome": None}, False),
        ({"outcome": ["applied"]}, False),
        ({"outcome": {"v": "applied"}}, False),
        ({"outcome": "applied"}, True),
        ({"outcome": "proposed"}, True),
        ({"plan_id": "OTHER"}, False),
        ({"plan_id": None}, False),
        (
            {"timestamp_unix_ns": 1_700_000_000_000_000_000},
            False,
        ),  # before first commit
        ({"timestamp_unix_ns": None}, False),
        ({"timestamp_unix_ns": True}, False),
        ({"plan_sha256": "0", "plan_key": "other"}, True),  # sha and key do not matter
    ],
)
def test_only_pr_land_satisfying_reviews_count_as_recorded(tmp_path, over, already):
    f = make_fx(tmp_path)
    seed_ledger(f, "reviews.jsonl", [land_row(**over)])
    r = finish(f, *NO_NEW)
    assert r.returncode == 0, r.stderr
    assert ("already recorded" in r.stdout) is already
    assert ("learn:record-review" in f.log()) is not already


def test_commit_time_is_the_earliest_of_the_prs_commits(tmp_path):
    f = make_fx(tmp_path)
    view = json.loads((f.fx / "view.json").read_text())
    view["commits"] = [
        {"committedDate": "2026-06-01T00:00:00Z"},
        {"committedDate": "2026-01-01T00:00:00Z"},
    ]
    f.put("view.json", view)
    # Between the two commits: counts only if the first commit is the later one.
    seed_ledger(
        f, "reviews.jsonl", [land_row(timestamp_unix_ns=1_770_000_000_000_000_000)]
    )
    assert "already recorded" in finish(f, *NO_NEW).stdout


def test_a_recorded_review_pr_land_would_refuse_stops_before_land(tmp_path):
    f = make_fx(tmp_path)
    (f.fx / "norecord").write_text("")  # the recorder wrote nothing pr:land can match
    r = finish(f, *NO_NEW)
    assert r.returncode == 1
    assert "would satisfy pr:land" in r.stderr
    assert "run pr:land" not in f.log()


def test_learn_inputs_are_validated_before_the_merge(tmp_path):
    f = make_fx(tmp_path)
    r = finish(f, *NO_NEW, "--closes-proposal", "prop-unknown")
    assert r.returncode == 1 and "not in the learn ledger" in r.stderr
    assert not merged(f)
    f = make_fx(tmp_path / "e", plan_errors=True)
    r = finish(f, *NO_NEW, "--plan-error-ref", "ab")
    assert r.returncode == 1 and "--plan-error-ref" in r.stderr and not merged(f)
    r = finish(
        f, "--no-new-proposals", "--reason", "x" * 45, "--plan-error-ref", "boom row"
    )
    assert r.returncode == 1 and "substantive" in r.stderr and not merged(f)


def test_bad_learn_inputs_refuse_before_any_bot_or_openai_network_call(tmp_path):
    """Shift-left (P1): a pure-local learn refusal surfaces before any network gate."""
    f = make_fx(tmp_path)
    f.put("pulls.json", [bot("coderabbitai[bot]", 55)])
    f.put("runs.json", {"workflow_runs": []})  # OpenAI would be missing too
    r = finish(f, *NO_NEW, "--closes-proposal", "prop-unknown")
    assert r.returncode == 1 and "not in the learn ledger" in r.stderr
    assert not merged(f)
    log = f.log()
    for needle in (
        "issues/9/comments",
        "pulls/9/comments",
        "openai-pr-review.yml",
        "actions/runs",
        "/dispatches",
    ):
        assert needle not in log, needle


def test_dry_run_collects_learn_bot_and_openai_refusals(tmp_path):
    """Dry-run collect-all (P1): one run surfaces every refusal as a WARNING."""
    f = make_fx(tmp_path)
    f.put("pulls.json", [bot("coderabbitai[bot]", 55)])
    f.put("issues.json", [advisory(f.sha, ["F1 [high] a.py:3", "claim"])])
    r = finish(f, *NO_NEW, "--closes-proposal", "prop-unknown", "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "WARNING (a real run would refuse):" in r.stdout
    assert "not in the learn ledger" in r.stdout
    assert "55 (coderabbitai[bot], line)" in r.stdout
    assert "OpenAI review blocking" in r.stdout
    assert not merged(f)


def test_dry_run_reports_only_the_first_learn_refusal(tmp_path):
    """Bot finding on #760: missing --plan-error-ref and a non-substantive
    --reason are two learn problems; a dry run reports only the first."""
    f = make_fx(tmp_path, plan_errors=True)
    r = finish(f, "--no-new-proposals", "--reason", "x" * 45, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert r.stdout.count("WARNING (a real run would refuse)") == 1
    assert "--plan-error-ref" in r.stdout and "substantive" not in r.stdout


def test_clean_inputs_dry_run_has_no_learn_warnings(tmp_path):
    f = make_fx(tmp_path)
    r = finish(f, *NO_NEW, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "WARNING" not in r.stdout


def test_closes_proposal_marks_shipped_with_the_merge_sha_after_record(tmp_path):
    f = make_fx(tmp_path)
    seed_ledger(
        f, "proposals.jsonl", [{"proposal_id": "prop-a"}, {"proposal_id": "prop-b"}]
    )
    r = finish(f, *NO_NEW, "--closes-proposal", "prop-a", "--closes-proposal", "prop-b")
    assert r.returncode == 0, r.stderr
    marks = [ln for ln in f.log().splitlines() if "learn:mark" in ln]
    assert len(marks) == 2
    assert f"--proposal-id prop-a --status shipped --shipped-commit {f.sha}" in marks[0]
    order = [ln.split()[4] for ln in f.log().splitlines() if ln.startswith("mise")]
    assert order.index("learn:record-review") < order.index("learn:mark")
    assert order.index("learn:mark") < order.index("pr:land")


def test_closes_proposal_dry_run_prints_the_mark(tmp_path):
    f = make_fx(tmp_path)
    seed_ledger(f, "proposals.jsonl", [{"proposal_id": "prop-a"}])
    r = finish(f, *NO_NEW, "--closes-proposal", "prop-a", "--dry-run")
    assert r.returncode == 0, r.stderr
    assert (
        f"would run: {RUN} learn:mark --proposal-id prop-a --status shipped" in r.stdout
    )


def test_repo_is_detected_dynamically_and_repo_flag_is_passed_through(tmp_path):
    f = make_fx(tmp_path)
    f.put("repo.json", {"nameWithOwner": "acme/widgets", "isPrivate": False})
    assert finish(f, *NO_NEW, "--dry-run").returncode == 0
    assert "pr view 9 -R acme/widgets" in f.log()
    assert "o/r" not in f.log()
    r = finish(f, *NO_NEW, "--repo", "x/y", "--dry-run")
    assert r.returncode == 0 and "gh repo view x/y" in f.log()


def test_unknown_mergeable_is_reread_a_bounded_number_of_times(tmp_path):
    f = make_fx(tmp_path)
    (f.fx / "unknown").write_text("2")
    r = finish(f, *NO_NEW, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert r.stdout.count("mergeable is UNKNOWN") == 2
    f = make_fx(tmp_path / "x")
    (f.fx / "unknown").write_text("99")
    r = finish(f, *NO_NEW)
    assert r.returncode == 1 and "mergeable=UNKNOWN" in r.stderr and not merged(f)
    assert r.stdout.count("mergeable is UNKNOWN") == pf.MERGEABLE_RETRIES


# ------------------------------------------------------------------ mise python only, no /usr/bin


def test_wrapper_runs_with_no_usr_bin_on_path(tmp_path):
    f = make_fx(tmp_path)
    seed_ledger(f, "proposals.jsonl", [{"proposal_id": "prop-a"}])
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("git", "cat", "dirname"):
        found = shutil.which(name)
        assert found, name
        (tools / name).symlink_to(found)
    (tools / "python3").symlink_to(sys.executable)
    path = f"{f.bin}:{tools}"
    assert "/usr/bin" not in path.split(":")
    env = {
        "PATH": path,
        "HOME": str(tmp_path),
        "PLAN_ID": "PID",
        "HK": "0",
        "XDG_STATE_HOME": str(f.state),
        "usage_pr": "9",
        "usage_sha": f.sha,
        "usage_no_new_proposals": "true",
        "usage_reason": REASON,
        "usage_dry_run": "true",
        "usage_closes_proposal": "prop-a",
        "usage_ack_comments": "5,6",
    }
    r = subprocess.run(
        [str(shutil.which("bash")), str(WRAPPER)],
        cwd=f.wt,
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    assert f"would run: {RUN} learn:mark --proposal-id prop-a" in r.stdout
    assert "/usr/bin/python3" not in WRAPPER.read_text()


def test_script_no_longer_names_the_system_python():
    for path in (SCRIPT, WRAPPER):
        for line in path.read_text().splitlines():
            code = line.split("#")[0] if path == WRAPPER else line
            assert not code.strip().startswith("exec /usr/bin/python3")
    assert "DEFAULT_REPO" not in SCRIPT.read_text()


@pytest.mark.parametrize(
    ("section", "clean"),
    [
        ("**Not reviewed: 2 changed file(s) were skipped**", False),
        (
            "### Skipped files (1)\n\n<pre>\nuv.lock (generated-or-lockfile)\n</pre>",
            True,
        ),
        (
            "### Skipped files (2)\n\n<pre>\nuv.lock (generated-or-lockfile)\nsource.py (missing-patch)\n</pre>",
            False,
        ),
        (
            "### Skipped files (2)\n\n<pre>\nuv.lock (generated-or-lockfile)\n</pre>",
            False,
        ),
    ],
)
def test_openai_partial_review_is_untriaged(tmp_path, section, clean):
    f = make_fx(tmp_path)
    f.put(
        "issues.json",
        [advisory(f.sha, [], "\n" + section)],
    )
    r = finish(f, *NO_NEW)
    if clean:
        assert r.returncode == 0 and merged(f), r.stderr
    else:
        assert r.returncode == 1 and "partial review" in r.stderr and not merged(f)


def test_openai_ready_artifact_without_shown_findings_is_untriaged(tmp_path):
    f = make_fx(tmp_path)
    f.put(
        "artifacts.json",
        {"artifacts": [{"name": f"openai-review-auto-9-main-{f.sha}-ready"}]},
    )
    f.put("issues.json", [advisory(f.sha, [])])
    r = finish(f, *NO_NEW)
    assert r.returncode == 1 and "does not show" in r.stderr and not merged(f)


def test_recorded_review_still_creates_supplied_proposals(tmp_path):
    f = make_fx(tmp_path)
    seed_ledger(f, "reviews.jsonl", [land_row(outcome="proposed")])
    props = tmp_path / "p.json"
    props.write_text(json.dumps([PROPOSAL]))
    r = finish(f, "--proposals", str(props))
    assert r.returncode == 0, r.stderr
    assert "learn:propose" in f.log() and "learn:record-review" not in f.log()


def test_openai_artifact_from_another_pr_does_not_satisfy_the_gate(tmp_path):
    f = make_fx(tmp_path)
    f.put(
        "artifacts.json",
        {"artifacts": [{"name": f"openai-review-auto-88-main-{f.sha}-empty"}]},
    )
    f.put("issues.json", [])
    r = finish(f, *NO_NEW, "--dry-run")
    assert r.returncode == 0 and "OpenAI review missing" in r.stdout and not merged(f)


def test_openai_run_listing_another_pr_is_ignored(tmp_path):
    f = make_fx(tmp_path)
    f.put(
        "runs.json",
        {
            "workflow_runs": [
                {
                    "id": 78,
                    "head_sha": f.sha,
                    "status": "completed",
                    "conclusion": "success",
                    "created_at": "2026-01-01T00:00:00Z",
                    "pull_requests": [{"number": 88}],
                }
            ]
        },
    )
    r = finish(f, *NO_NEW, "--dry-run")
    assert r.returncode == 0 and "no openai-pr-review.yml run" in r.stdout
    assert not merged(f)


def test_openai_advisory_comment_for_another_pr_is_ignored(tmp_path):
    f = make_fx(tmp_path)
    other = advisory(f.sha, ["F1 [high] a.py:1", "  bad"]).copy()
    other["body"] = other["body"].replace("for #9", "for #88")
    f.put("issues.json", [other])
    f.put(
        "artifacts.json",
        {"artifacts": [{"name": f"openai-review-auto-9-main-{f.sha}-ready"}]},
    )
    r = finish(f, *NO_NEW)
    assert r.returncode == 1 and "merged" not in r.stdout and not merged(f)


@pytest.mark.parametrize("commits", [[], None, [{"committedDate": "not-a-date"}]])
def test_missing_commit_times_stop_before_merge_and_ledger(tmp_path, commits):
    f = make_fx(tmp_path)
    view = json.loads((f.fx / "view.json").read_text())
    if commits is None:
        view.pop("commits")
    else:
        view["commits"] = commits
    f.put("view.json", view)
    r = finish(f, *NO_NEW)
    assert r.returncode == 1
    assert "no usable commit timestamp" in r.stderr
    assert "pr merge" not in f.log()
    assert "learn:record-review" not in f.log()


def test_missing_commit_times_warn_and_continue_in_dry_run(tmp_path):
    f = make_fx(tmp_path)
    view = json.loads((f.fx / "view.json").read_text())
    view["commits"] = []
    f.put("view.json", view)
    r = finish(f, *NO_NEW, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "WARNING (a real run would refuse):" in r.stdout
    assert "no usable commit timestamp" in r.stdout
    assert f"would run: {RUN} learn:record-review" in r.stdout
    assert not merged(f)


def test_missing_commit_times_on_merged_pr_stop_before_ledger(tmp_path):
    f = make_fx(tmp_path)
    view = json.loads((f.fx / "view_merged.json").read_text())
    view["commits"] = []
    f.put("view_merged.json", view)
    (f.fx / "merged").write_text("")
    r = finish(f, *NO_NEW)
    assert r.returncode == 1
    assert "no usable commit timestamp" in r.stderr
    assert "pr merge" not in f.log()
    assert "learn:record-review" not in f.log()
    assert "run pr:land" not in f.log()


def test_openai_missing_hint_names_the_sanctioned_dispatch_task():
    args = type(
        "A",
        (),
        {
            "pr": 564,
            "sha": "b" * 40,
            "skip_openai_review": False,
            "openai_review_reason": "",
            "allow_openai_findings": False,
        },
    )()
    with pytest.raises(pf.Fail) as err:
        pf.openai_policy(args, {"kind": "missing", "detail": "no run"})
    assert (
        "dotfiles-sanctioned gh:dispatch --workflow openai-pr-review.yml -f pr_number=564 "
        f"-f expected_head={'b' * 40}" in str(err.value)
    )


def _line(cid, login, kind, created, reply_to=None):
    return {
        "id": cid,
        "user": {"login": login, "type": kind},
        "created_at": created,
        "in_reply_to_id": reply_to,
        "body": "x",
    }


def test_pending_bot_comments_count_a_reply_by_a_human_or_our_agent_app_only() -> None:
    bot = _line(1, "coderabbitai[bot]", "Bot", "2026-12-13T10:00:00Z")
    app_reply = _line(2, pf.AGENT_APP_LOGIN, "Bot", "2026-12-13T10:05:00Z", 1)
    other_bot_reply = _line(3, "other-app[bot]", "Bot", "2026-12-13T10:05:00Z", 1)
    early_app_reply = _line(4, pf.AGENT_APP_LOGIN, "Bot", "2026-12-13T09:00:00Z", 1)
    human_reply = _line(5, "owner", "User", "2026-12-13T10:06:00Z", 1)
    other_thread = _line(6, pf.AGENT_APP_LOGIN, "Bot", "2026-12-13T10:05:00Z", 99)

    def ids(*replies):
        return [c["id"] for c in pf.pending_bot_comments([], [bot, *replies])]

    assert ids() == [1]
    assert ids(app_reply) == []  # our App's later reply in the same thread answers it
    assert ids(other_bot_reply) == [1, 3]  # any other Bot never does
    assert ids(early_app_reply) == [1]  # posted before the comment it answers
    assert ids(other_thread) == [1]  # a different thread
    assert ids(human_reply) == []


def seed_red_sync(f: Fx) -> None:
    receipts = f.state / "dotfiles-v2" / "lockstep"
    receipts.mkdir(parents=True)
    red = {
        "run_id": "r1",
        "sha": "a" * 40,
        "ref": "main",
        "status": "failed",
        "finished_unix_ns": 1,
        "targets": {"pc": {"status": "failed", "rc": 1}},
    }
    (receipts / "last.json").write_text(json.dumps(red))


def test_red_main_sync_refuses_the_merge_and_the_lead_flag_passes(tmp_path):
    f = make_fx(tmp_path)
    f.put("repo.json", {"nameWithOwner": pf.SYNC_REPO, "isPrivate": False})
    seed_red_sync(f)
    refused = finish(f, *NO_NEW)
    assert refused.returncode == 1 and not merged(f)
    assert "run r1" in refused.stderr and "mise run sync:all`" in refused.stderr
    dry = finish(f, *NO_NEW, "--dry-run")
    assert dry.returncode == 0 and "WARNING (a real run would refuse)" in dry.stdout
    flags = (
        "--red-sync-run",
        "r1",
        "--red-sync-reason",
        "this merge is the fix for the red run",
    )
    passed = finish(f, *NO_NEW, *flags)
    assert passed.returncode == 0, passed.stderr
    assert "RED-SYNC OVERRIDE" in passed.stdout and merged(f)
