"""pr:finish planning, arg and fail-closed logic, with `gh` and `mise` stubbed first on PATH.

The fixture is a real two-checkout repo (`main` plus a `wt/fixture` worktree) so the local preflight, the
PLAN_ID lookup and the post-land main-checkout check all run for real; only `gh` and `mise` are stubs.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
from tasks_py_loader import load_module

pf = load_module("pr_finish")
ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tasks/py/pr_finish.py"
WRAPPER = ROOT / "tasks/pr/finish"
# Every nested task pr:finish runs is pinned to the repository the script runs from (hk step sanctioned-pinned-mise).
RUN = f"mise -C {ROOT} run"
REASON = "No reusable lesson survived this fixture run at all."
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


def advisory(sha: str) -> dict:
    """A finding posted by the OpenAI review that D259 removed."""
    body = f"## Advisory OpenAI review for #9\n\nHead: `{sha}`\n\n<pre>\nF1 [high] a.py:3\n</pre>"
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
    git(main, "remote", "add", "origin", "https://github.com/o/r.git")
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
        "commits": [
            {"committedDate": "2026-01-01T00:00:00Z"},
            {"committedDate": "2026-01-02T00:00:00Z"},
        ],
    }
    f.put("view.json", view)
    f.put("view_unknown.json", {**view, "mergeable": "UNKNOWN"})
    f.put("view_merged.json", {**view, "state": "MERGED"})
    f.put("repo.json", {"nameWithOwner": "o/r"})
    f.put("checks.json", [{"name": "CI", "bucket": "pass", "state": "SUCCESS"}])
    f.put("issues.json", [])
    f.put("pulls.json", [])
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
    if [ -e "$FX/hang-next" ]; then : > "$FX/listening"; exec sleep 5; fi
    if [ -e "$FX/merged" ]; then cat "$FX/view_merged.json"
    elif [ "$(cat "$FX/unknown")" -gt 0 ]; then
      echo $(( $(cat "$FX/unknown") - 1 )) > "$FX/unknown"; cat "$FX/view_unknown.json"
    else cat "$FX/view.json"; fi ;;
  "api graphql"*)
    if [ -e "$FX/merged" ] && [ -e "$FX/queued-result.json" ]; then cat "$FX/queued-result.json"
    else cat "$FX/graphql.json"; fi ;;
  "pr ready"*|"pr comment"*) exit 0 ;;
  "event listen"*)
    if [ -e "$FX/hang" ]; then : > "$FX/listening"; exec sleep 5; fi
    if [ -e "$FX/graphql-next.json" ]; then
      mv "$FX/graphql-next.json" "$FX/graphql.json"; : > "$FX/hang-next"; exit 0
    fi
    exit 8 ;;
  "run list"*)
    if [ -e "$FX/hang-next" ]; then : > "$FX/listening"; exec sleep 5; fi
    cat "$FX/runs.json" ;;
  "pr checks"*)
    if [ -e "$FX/hang-checks" ]; then : > "$FX/listening"; exec sleep 5; fi
    cat "$FX/checks.json" ;;
  "api"*"/actions/runs/7") cat "$FX/run.json" ;;
  "api"*"/actions/runs/7/attempts/1/jobs"*) cat "$FX/jobs.json" ;;
  "run view 7"*--job" 20 --log") cat "$FX/log" ;;
  "api"*"/contents/.shipkit.toml?ref=main") cat "$FX/main-shipkit.toml" ;;
  "api"*issues/9/comments*) cat "$FX/issues.json" ;;
  "api"*pulls/9/comments*) cat "$FX/pulls.json" ;;
  "api"*pulls/9) cat "$FX/premerge.json" ;;
  "pr merge"*)
    if [ -e "$FX/graphql-after.json" ]; then cp "$FX/graphql-after.json" "$FX/graphql.json"; exit 0; fi
    if [ -e "$FX/merge-refused" ]; then echo "merge refused" >&2; exit 1; fi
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
case "$*" in *pr:land*)
  echo "land pin=$PLAN_ID hook=$SHIPKIT_PLAN_ID" >> '{calls}'
  echo "finisher cwd=$(readlink /proc/$PPID/cwd || lsof -a -p $PPID -d cwd -Fn | sed -n 's/^n//p')" >> '{calls}'
  if [ -e '{fx}/hang-land' ]; then : > '{fx}/listening'; exec sleep 5; fi
  if [ -s '{fx}/landfails' ]; then
    cat '{fx}/landfails' >&2
    echo "[pr:land] ERROR task failed" >&2
    exit 1
  fi
  if [ -e '{fx}/landfails' ]; then
    echo "pr:land: live doctor on main"
    echo "pr:land: ERROR: live doctor on main failed (rc 1); merge already landed" >&2
    echo "[pr:land] ERROR task failed" >&2
    exit 1
  fi
  if [ -e '{fx}/doctor-red' ]; then
    printf 'pr:land: live doctor on main\nPASS fine: x\nFAIL old-red: a\nFAIL new-red: b\nFAIL shaky: c\n'
    echo "pr:land: ERROR: live doctor on main failed (rc 1); merge already landed" >&2
    echo "pr:land: landed; only the live doctor is red" >&2
    echo "[pr:land] ERROR task failed" >&2
    exit 1
  fi ;;
esac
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


def outcome(r) -> dict:
    """The result line, which must be the last line of standard output, with the exit code the process really had."""
    last = r.stdout.splitlines()[-1]
    assert last.startswith(pf.RESULT_PREFIX), r.stdout
    row = json.loads(last.removeprefix(pf.RESULT_PREFIX))
    assert row["exit"] == r.returncode
    return row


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
        assert result.returncode == 12 and "already claimed #9" in result.stderr
        assert not f.log() and f.wt.exists()
        with pf.land_claim(f.wt, 10):
            pass
    with pf.land_claim(f.wt, 9):
        pass  # a stale file is never an active claim
    with pf.land_claim(f.main, 10, watcher=True):
        result = finish(f, *NO_NEW)
        assert result.returncode == 12 and "already claimed main" in result.stderr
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
    assert result.returncode == 12 and "pr:land --resume 9" in result.stderr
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
        ({"isCrossRepository": True}, "same repository"),
        ({"isCrossRepository": None}, "same repository"),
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
    "bad",
    ["", "Image Build", "head_sha", "id", "run_attempt", "failure", "false", "log"],
)
def test_skips_need_matching_docs_proof(tmp_path, bad):
    f = make_fx(tmp_path)
    git(f.main, "remote", "set-url", "origin", f"git@github.com:{pf.SYNC_REPO}.git")
    f.put("repo.json", {"nameWithOwner": pf.SYNC_REPO})
    run = dict(head_sha=f.sha, run_attempt=1, status="completed")
    ci = dict(run, id=7, path=".github/workflows/ci.yml", event="pull_request")
    f.put("run.json", ci)
    jobs, checks = [], []
    for i, name in enumerate(("Lint, Gates, and Tests", "Bootstrap Convergence"), 11):
        link = f"https://github.com/{pf.SYNC_REPO}/actions/runs/7/job/{i}"
        checks.append(dict(name=name, link=link, bucket="skipping", state="SKIPPED"))
        jobs.append(dict(run, id=i, run_id=7, name=name, conclusion="skipped"))
    if bad == "Image Build":
        checks[0]["name"] = jobs[0]["name"] = bad
    if bad in ("head_sha", "id", "run_attempt"):
        jobs[1][bad] = 99
    verdict = "failure" if bad == "failure" else "success"
    jobs.append(dict(run, id=20, run_id=7, name="Changes", conclusion=verdict))
    f.put("jobs.json", [dict(jobs=[j], total_count=len(jobs)) for j in jobs])
    f.put("checks.json", checks)
    flag = "false" if bad == "false" else "true"
    step = "UNKNOWN STEP" if bad == "log" else "Classify changed paths"
    log = f"Changes\t{step}\t2026-12-03T00:00:00Z docs_only={flag}\n"
    (f.fx / "log").write_text(log)
    result = finish(f, *NO_NEW, "--dry-run")
    assert result.returncode == int(bool(bad)), result.stderr
    assert ("would run: gh pr merge" in result.stdout) == (not bad)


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
    # pure-local accounting: no bot-comment read happened first
    assert "issues/9/comments" not in f.log() and "pulls/9/comments" not in f.log()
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


def test_no_ai_record_needs_no_learn_review(tmp_path):
    f = make_fx(tmp_path, plan_errors=True)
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
    f.put("issues.json", [dict(id=1, user=dict(login="o", type="User"), body=said)])
    r = finish(f)
    assert r.returncode == 0, r.stderr
    assert merged(f) and "not reviewed (pr:ship --no-ai): quota is empty" in r.stdout
    assert "pr:land --pr 9 --skip-learn-check" in f.log()
    assert "learn:record-review" not in f.log()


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


def test_bot_issue_comments_count_but_the_retired_openai_review_does_not(tmp_path):
    f = make_fx(tmp_path)
    f.put("issues.json", [advisory(f.sha)])
    r = finish(f, *NO_NEW, "--dry-run")
    assert (
        "unaddressed bot comments on PR #9: 0" in r.stdout and "WARNING" not in r.stdout
    )
    # Another workflow of ours comments as the same github-actions bot and still needs an ack.
    ours = bot("github-actions[bot]", 67, "## Image size report")
    f.put("issues.json", [advisory(f.sha), bot("greptile-apps[bot]", 66), ours])
    r = finish(f, *NO_NEW)
    assert r.returncode == 1 and "66 (greptile-apps[bot], issue)" in r.stderr
    assert "67 (github-actions[bot], issue)" in r.stderr and "900 (" not in r.stderr
    r = finish(f, *NO_NEW, "--ack-comments", "12,66,67")
    assert r.returncode == 0, r.stderr
    assert (
        merged(f) and "actions/" not in f.log()
    )  # no workflow run is read, dispatched or waited for


def test_human_reply_addresses_a_bot_line_comment(tmp_path):
    f = make_fx(tmp_path)
    human = {"id": 56, "in_reply_to_id": 55, "user": {"login": "me", "type": "User"}}
    f.put("pulls.json", [bot("coderabbitai[bot]", 55), human])
    r = finish(f, *NO_NEW)  # without timestamps nothing proves that it is an answer
    assert r.returncode == 1 and not merged(f)
    at = {"created_at": "2026-12-13T10:00:00Z"}
    f.put("pulls.json", [bot("coderabbitai[bot]", 55, **at), {**human, **at}])
    assert finish(f, *NO_NEW).returncode == 1  # not newer than the finding
    human["created_at"] = "2026-12-13T10:00:01Z"
    f.put("pulls.json", [bot("coderabbitai[bot]", 55, **at), human])
    r = finish(f, *NO_NEW)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize(
    "page", ["", "[]\n{}", json.dumps([bot("b", 1), {"id": 2, "in_reply_to_id": 1}])]
)
def test_incomplete_comment_page_refuses(tmp_path, page):
    f = make_fx(tmp_path)
    (f.fx / "pulls.json").write_text(page)
    r = finish(f, *NO_NEW)
    assert r.returncode == 1 and "comment" in r.stderr and not merged(f)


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
    # The land removes the worktree while pr:finish waits, so it must not stand in it (#1164).
    assert f"finisher cwd={f.main.resolve()}\n" in f.log()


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
    assert r.returncode == pf.EXIT_LATER_STEP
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


def test_bad_learn_inputs_refuse_before_any_bot_comment_read(tmp_path):
    """Shift-left (P1): a pure-local learn refusal surfaces before any network gate."""
    f = make_fx(tmp_path)
    f.put("pulls.json", [bot("coderabbitai[bot]", 55)])
    r = finish(f, *NO_NEW, "--closes-proposal", "prop-unknown")
    assert r.returncode == 1 and "not in the learn ledger" in r.stderr
    assert not merged(f)
    log = f.log()
    for needle in ("issues/9/comments", "pulls/9/comments"):
        assert needle not in log, needle


def test_dry_run_collects_learn_and_bot_refusals(tmp_path):
    """Dry-run collect-all (P1): one run surfaces every refusal as a WARNING."""
    f = make_fx(tmp_path)
    f.put("pulls.json", [bot("coderabbitai[bot]", 55)])
    r = finish(f, *NO_NEW, "--closes-proposal", "prop-unknown", "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "WARNING (a real run would refuse):" in r.stdout
    assert "not in the learn ledger" in r.stdout
    assert "55 (coderabbitai[bot], line)" in r.stdout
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
    git(f.main, "remote", "set-url", "origin", "https://github.com/Acme/widgets.git")
    f.put("repo.json", {"nameWithOwner": "acme/widgets", "isPrivate": False})
    assert finish(f, *NO_NEW, "--dry-run").returncode == 0
    assert "pr view 9 -R acme/widgets" in f.log()
    assert "o/r" not in f.log()
    r = finish(f, *NO_NEW, "--repo", "x/y", "--dry-run")
    assert r.returncode == 0 and "gh repo view x/y" in f.log()


def test_foreign_repo_cannot_use_local_review(tmp_path):
    f = make_fx(tmp_path)
    f.put("repo.json", {"nameWithOwner": "other/copy"})
    r = finish(f, *NO_NEW, "--repo", "other/copy")
    assert r.returncode == 1 and "origin" in r.stderr
    assert "pr view" not in f.log() and not merged(f)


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


def test_recorded_review_still_creates_supplied_proposals(tmp_path):
    f = make_fx(tmp_path)
    seed_ledger(f, "reviews.jsonl", [land_row(outcome="proposed")])
    props = tmp_path / "p.json"
    props.write_text(json.dumps([PROPOSAL]))
    r = finish(f, "--proposals", str(props))
    assert r.returncode == 0, r.stderr
    assert "learn:propose" in f.log() and "learn:record-review" not in f.log()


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
    assert r.returncode == pf.EXIT_LATER_STEP
    assert "no usable commit timestamp" in r.stderr
    assert "pr merge" not in f.log()
    assert "learn:record-review" not in f.log()
    assert "run pr:land" not in f.log()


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
    git(f.main, "remote", "set-url", "origin", f"https://github.com/{pf.SYNC_REPO}")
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
    seed_ledger(f, "reviews.jsonl", [land_row()])
    records = f.state / "dotfiles-v2/lockstep/overrides"
    assert finish(f, *NO_NEW, *flags, "--dry-run").returncode == 0
    assert not records.exists()
    passed = finish(f, *NO_NEW, *flags)
    assert passed.returncode == 0, passed.stderr
    assert "RED-SYNC OVERRIDE" in passed.stdout and merged(f)
    assert "learn:record-review" not in f.log()
    (record,) = records.glob("*.json")
    saved = json.loads(record.read_text())
    assert saved == dict(pr=9, head=f.sha, plan_id="PID", run="r1", reason=flags[-1])


def test_review_argv_counts_a_repeated_proposal_once() -> None:
    argv = pf.review_argv(
        "/w/.planning/p/task_plan.md",
        "sha",
        "proposed",
        0,
        ["prop-a", "prop-a"],
        "step",
        "p",
        "slug",
        "",
        [],
        "/w",
    )
    assert argv[argv.index("--survivor-count") + 1] == "1"
    assert argv.count("--proposal-id") == 1


# ------------------------------------------------------------------ the result a caller reads (#1847)


def queue_facts(**pr) -> dict:
    row = {"isMergeQueueEnabled": True, "state": "OPEN", "merged": False}
    row |= {"baseRefName": "main", **pr}
    return {"data": {"repository": {"pullRequest": row}}}


def test_a_full_run_reports_the_merge_commit_github_returned(tmp_path):
    f = make_fx(tmp_path)
    r = finish(f, *NO_NEW)
    row = outcome(r)
    assert r.returncode == 0, r.stderr
    assert row["result"] == "merged" and row["merge_commit"] == f.sha
    assert row["pr"] == 9 and row["repo"] == "o/r" and row["sha"] == f.sha
    log = f.log()  # GitHub was read after the merge call and before anything else ran
    assert "pr view" in log[log.index("pr merge") : log.index("learn:record-review")]


def test_a_refusal_and_a_failed_later_step_have_different_codes(tmp_path):
    f = make_fx(tmp_path)
    f.put("pulls.json", [bot("coderabbitai[bot]", 55)])
    refused = finish(f, *NO_NEW)
    row = outcome(refused)
    assert (refused.returncode, row["result"]) == (pf.EXIT_NOT_MERGED, "refused")
    assert "55 (coderabbitai[bot], line)" in row["reason"] and not row["merge_commit"]
    f.put("pulls.json", [])
    (f.fx / "landfails").write_text("")
    late = finish(f, *NO_NEW)
    row = outcome(late)
    assert (late.returncode, row["result"]) == (
        pf.EXIT_LATER_STEP,
        "merged-incomplete",
    )
    assert row["merge_commit"] == f.sha
    assert row["reason"].endswith("(rc 1); merge already landed")
    assert "MERGED as" in late.stderr and "REFUSED" not in late.stderr


def test_merged_but_not_landed_says_both(tmp_path):
    """#1859: merged as cbb07223a, then the landing refused, and all that was left was exit code 1."""
    f = make_fx(tmp_path)
    why = (
        "pr:land: REFUSED: live-agent scan: guest-state-push (t50r); worktree retained"
    )
    (f.fx / "landfails").write_text(f"{why}\n")
    r = finish(f, *NO_NEW)
    row = outcome(r)
    assert (r.returncode, row["result"]) == (pf.EXIT_LATER_STEP, "merged-incomplete")
    assert row["merge_commit"] == f.sha and row["reason"].endswith(why)
    assert f"MERGED as {f.sha}, but" in r.stderr


def test_an_old_auto_merge_request_does_not_turn_a_refusal_into_a_wait(tmp_path):
    f = make_fx(tmp_path)
    f.put("pulls.json", [bot("coderabbitai[bot]", 55)])
    waiting = {"enabledAt": "2026-12-30T22:00:00Z"}
    f.put("graphql.json", queue_facts(headRefOid=f.sha, autoMergeRequest=waiting))
    r = finish(f, *NO_NEW)
    assert (r.returncode, outcome(r)["result"]) == (pf.EXIT_NOT_MERGED, "refused")


def test_a_merge_call_that_succeeds_is_not_yet_a_merge(tmp_path):
    f = make_fx(tmp_path)
    f.put("graphql-after.json", json.loads((f.fx / "graphql.json").read_text()))
    r = finish(f, *NO_NEW)
    assert outcome(r)["result"] == "refused" and r.returncode == pf.EXIT_NOT_MERGED
    assert "cannot confirm the merge" in r.stderr and "run pr:land" not in f.log()


def test_a_merge_call_that_fails_after_github_merged_reports_merged(tmp_path):
    f = make_fx(tmp_path)
    (f.fx / "merge-refused").write_text("")
    f.put("graphql.json", queue_facts(isMergeQueueEnabled=False))
    assert outcome(finish(f, *NO_NEW))["result"] == "refused"
    merged_now = queue_facts(
        isMergeQueueEnabled=False,
        state="MERGED",
        merged=True,
        headRefOid=f.sha,
        mergeCommit={"oid": "c" * 40},
    )
    f.put("graphql.json", merged_now)
    r = finish(f, *NO_NEW)
    row = outcome(r)
    assert (r.returncode, row["result"]) == (pf.EXIT_LATER_STEP, "merged-incomplete")
    assert row["merge_commit"] == "c" * 40


@pytest.mark.parametrize(
    ("over", "told"),
    [
        ({"headRefOid": "b" * 40}, "at " + "b" * 40 + " into main"),
        ({"baseRefName": "wt/parent"}, "into wt/parent"),
    ],
)
def test_a_merge_at_another_commit_or_base_is_neither_ours_nor_open(
    tmp_path, over, told
):
    f = make_fx(tmp_path)
    (f.fx / "merge-refused").write_text("")
    facts = {"state": "MERGED", "merged": True, "headRefOid": f.sha, **over}
    f.put("graphql.json", queue_facts(isMergeQueueEnabled=False, **facts))
    r = finish(f, *NO_NEW)
    row = outcome(r)
    assert (r.returncode, row["result"]) == (pf.EXIT_UNKNOWN, "merged-elsewhere")
    assert told in row["reason"] and not row["merge_commit"]


@pytest.mark.parametrize(
    ("text", "checks"),
    [
        ("FAIL a: x\nERROR b: timed out after 30s\n", ["a", "b"]),
        ("ERROR b: timed out after 30s\n", ["b"]),
        ("", ["mise doctor project did not finish"]),
        (
            "FAIL a: x\npr:land: ERROR: live doctor on main failed (rc 124); merge already landed\n",
            ["mise doctor project did not finish", "a"],
        ),
    ],
)
def test_a_red_live_doctor_lists_everything_it_did_not_pass(text, checks):
    args = SimpleNamespace(merge=pf.Merge())
    assert not pf.only_live_checks_red(args, text)
    assert pf.only_live_checks_red(args, f"{text}{pf.LAND_ONLY_DOCTOR_RED}\n", "vm")
    assert [c["check"] for c in args.merge.live_checks] == checks
    assert {c["before_merge"] for c in args.merge.live_checks} == {"unknown"}


@pytest.mark.parametrize("record", ["complete", "missing", "doctor-unread"])
def test_red_live_checks_after_a_land_are_neither_a_failed_merge_nor_all_well(
    tmp_path, record
):
    f = make_fx(tmp_path)
    (f.fx / "doctor-red").write_text("")
    if record != "missing":
        rerun = "exit 1; passed on a second run"
        reasons = [{"check": "shaky", "message": rerun}]
        if record == "doctor-unread":
            reasons.append({"check": "mise doctor project", "message": "no report"})
        health = {"status": "failed", "failed_checks": ["old-red", "shaky"]}
        host = {"health": {**health, "reasons": reasons}}
        last = f.state / "dotfiles-v2/lockstep/last.json"
        last.parent.mkdir(parents=True)
        last.write_text(json.dumps({"targets": {"mac": host, "pc": host}}))
    r = finish(f, *NO_NEW)
    row = outcome(r)
    assert (r.returncode, row["result"]) == (pf.EXIT_CHECKS_RED, "merged-checks-red")
    assert row["merge_commit"] == f.sha and "REFUSED" not in r.stderr
    before = {c["check"]: c["before_merge"] for c in row["live_checks"]}
    known = {"old-red": "red", "new-red": "not red", "shaky": "flaky"}
    assert before == (
        known if record == "complete" else dict.fromkeys(known, "unknown")
    )


# The merge_group runs of #1830 on 31 December, in the order GitHub listed them.
RUNS_1830 = [
    {
        "headBranch": "gh-readonly-queue/main/pr-1830-9d41cba",
        "url": f"https://github.com/o/r/actions/runs/{run}",
        "conclusion": conclusion,
        "workflowName": name,
        "createdAt": "2026-12-31T02:07:27Z",
    }
    for run, conclusion, name in (
        (52883835376, "success", "Workflow lockfile"),
        (52883835411, "failure", "CI"),
    )
]


def test_a_pr_that_leaves_the_queue_names_the_failed_run(tmp_path):
    f = make_fx(tmp_path)
    f.put("graphql.json", queue_facts(headRefOid=f.sha))
    f.put("graphql-after.json", queue_facts(headRefOid=f.sha))
    runs = [{**r, "headBranch": "gh-readonly-queue/main/pr-9-a"} for r in RUNS_1830]
    f.put("runs.json", runs)
    r = finish(f, *NO_NEW, env=env_for(f, PR_FINISH_QUEUE_ABSENT_S="0"))
    row = outcome(r)
    assert (r.returncode, row["result"]) == (pf.EXIT_NOT_MERGED, "left-queue")
    assert row["run"].endswith("/52883835411") and row["run"] in row["reason"]
    assert "learn:record-review" not in f.log() and "run pr:land" not in f.log()


def test_the_failed_run_is_the_one_of_the_newest_queue_attempt(monkeypatch):
    monkeypatch.setattr(pf, "gh_json", lambda *_a, **_k: RUNS_1830)
    assert pf.merge_group_hint("o/r", 830) == (
        "read the merge_group run: gh run list -R o/r --event merge_group --limit 5",
        "",
    )
    again = {**RUNS_1830[1], "conclusion": "", "createdAt": "2026-12-31T03:00:00Z"}
    monkeypatch.setattr(pf, "gh_json", lambda *_a, **_k: [*RUNS_1830, again])
    hint, run = pf.merge_group_hint("o/r", 1830)
    assert run == "" and "no merge_group run failed" in hint


def test_still_queued_when_the_wait_ends_has_its_own_code(tmp_path):
    f = make_fx(tmp_path)
    f.put("graphql.json", queue_facts(headRefOid=f.sha))
    queued = queue_facts(headRefOid=f.sha, mergeQueueEntry={"state": "QUEUED"})
    f.put("graphql-after.json", queued)
    r = finish(f, *NO_NEW, env=env_for(f, PR_FINISH_QUEUE_WAIT_S="0"))
    assert (r.returncode, outcome(r)["result"]) == (pf.EXIT_QUEUED, "queued")


def test_a_check_that_refuses_a_queued_pr_is_a_refusal(tmp_path):
    f = make_fx(tmp_path)
    queued = queue_facts(headRefOid=f.sha, mergeQueueEntry={"state": "QUEUED"})
    f.put("graphql.json", queued)
    f.put("pulls.json", [bot("coderabbitai[bot]", 55)])
    r = finish(f, *NO_NEW)
    assert (r.returncode, outcome(r)["result"]) == (pf.EXIT_NOT_MERGED, "refused")


def last_read(monkeypatch, answer, **known):
    merge = pf.Merge()
    vars(merge).update(repo="o/r", read=True, **known)
    args = argparse.Namespace(
        pr=9, sha="a" * 40, base="main", dry_run=False, merge=merge
    )

    def queue_state(*_args):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(pf, "queue_state", queue_state)
    return pf.read_result(args, "stopped waiting")


def test_a_pr_found_enrolled_is_queued_after_a_failed_wait(monkeypatch):
    enrolled = {
        "merged": False,
        "head": "a" * 40,
        "base": "main",
        "commit": "",
        "queued": True,
        "entry": False,
    }
    assert last_read(monkeypatch, enrolled, queued=True) == ("queued", pf.EXIT_QUEUED)
    assert last_read(monkeypatch, enrolled) == ("refused", pf.EXIT_NOT_MERGED)


@pytest.mark.parametrize("origin", ["other", "unreadable"])
def test_another_repository_says_nothing_about_this_pr(tmp_path, origin):
    f = make_fx(tmp_path)
    if origin == "unreadable":
        git(f.main, "remote", "remove", "origin")
    f.put("repo.json", {"nameWithOwner": "x/y"})
    there = {"state": "MERGED", "merged": True, "mergeCommit": {"oid": "c" * 40}}
    f.put("graphql.json", queue_facts(headRefOid=f.sha, **there))
    r = finish(f, *NO_NEW, "--repo", "x/y")
    row = outcome(r)
    assert (r.returncode, row["result"]) == (pf.EXIT_NOT_MERGED, "refused")
    assert not row["merge_commit"] and "origin" in row["reason"]


def test_a_defect_in_the_last_read_is_unknown(monkeypatch):
    assert last_read(monkeypatch, AttributeError("x"), requested=True) == (
        "unknown",
        pf.EXIT_UNKNOWN,
    )


def test_a_closed_output_keeps_the_exit_code():
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); import pr_finish as pf\n"
        "pf.last_words(sys.stdout, 'result' * 9999); pf.last_words(sys.stderr, 'why'); sys.exit(11)"
    )
    read, write = os.pipe()
    os.close(read)
    try:
        done = subprocess.run(
            [sys.executable, "-B", "-c", code, str(SCRIPT.parent)],
            stdout=write,
            stderr=write,
        )
    finally:
        os.close(write)
    assert done.returncode == pf.EXIT_QUEUED


def test_unreadable_github_after_the_request_claims_nothing(tmp_path):
    f = make_fx(tmp_path)
    f.put("graphql.json", queue_facts(headRefOid=f.sha))
    f.put("graphql-after.json", {"data": None})
    r = finish(f, *NO_NEW)
    assert (r.returncode, outcome(r)["result"]) == (pf.EXIT_UNKNOWN, "unknown")


@pytest.mark.parametrize(
    "where, result, code, why",
    [
        ("hang", "queued", pf.EXIT_QUEUED, "SIGTERM"),
        # the wait saw the end, and the stop comes during the next call to GitHub
        ("next-merged", "unknown", pf.EXIT_UNKNOWN, "SIGTERM"),
        ("next-closed", "left-queue", pf.EXIT_NOT_MERGED, "SIGTERM"),
        # before the queue was read: the PR may be in it, so this is no `refused`
        ("hang-checks", "unknown", pf.EXIT_UNKNOWN, "SIGTERM"),
        (
            "hang-land",
            "merged-incomplete",
            pf.EXIT_LATER_STEP,
            "run the same command again",
        ),
    ],
)
def test_a_stopped_run_still_says_what_github_confirmed(
    tmp_path, where, result, code, why
):
    """The second #1830 run was ended by SIGTERM in the queue wait and left no result."""
    f = make_fx(tmp_path)
    if where != "hang-land":
        f.put("graphql.json", queue_facts(headRefOid=f.sha))
        queued = queue_facts(headRefOid=f.sha, mergeQueueEntry={"state": "QUEUED"})
        f.put("graphql-after.json", queued)
    if where.startswith("next-"):
        state = where.removeprefix("next-").upper()
        end = queue_facts(headRefOid=f.sha, state=state, merged=state == "MERGED")
        f.put("graphql-next.json", end)
    (f.fx / where).write_text("")
    argv = [sys.executable, "-I", "-B", str(SCRIPT), "--pr", "9", "--sha", f.sha]
    with subprocess.Popen(
        [*argv, *NO_NEW], cwd=f.wt, env=env_for(f), stdout=subprocess.PIPE, text=True
    ) as proc:
        deadline = time.monotonic() + 60
        while not (f.fx / "listening").exists():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        proc.terminate()
        out, _ = proc.communicate(timeout=30)
    row = outcome(subprocess.CompletedProcess(argv, proc.returncode, out))
    assert (row["result"], row["exit"]) == (result, code)
    assert why in row["reason"]


@pytest.mark.parametrize(
    "where, reader",
    [
        ("in the wait", "silent"),
        ("at the last line", "silent"),
        ("at the last line", "late"),
    ],
)
def test_a_stop_ends_a_run_whose_output_nobody_reads(tmp_path, where, reader):
    """The pipe is full and its reader stays connected (#1865). A reader that comes back in time still gets the result."""
    f = make_fx(tmp_path)
    queued = queue_facts(headRefOid=f.sha, mergeQueueEntry={"state": "QUEUED"})
    f.put("graphql.json", queued)
    (f.fx / "hang").write_text("")
    if where == "at the last line":
        (f.wt / "dirty").write_text("")
    read, write = os.pipe()

    def fill() -> None:
        os.set_blocking(write, False)
        for size in (4096, 1):
            with contextlib.suppress(BlockingIOError):
                while True:
                    os.write(write, b"x" * size)
        os.set_blocking(write, True)

    if where == "at the last line":
        fill()
    argv = [sys.executable, "-I", "-B", str(SCRIPT), "--pr", "9", "--sha", f.sha]
    with subprocess.Popen(
        [*argv, *NO_NEW],
        cwd=f.wt,
        env=env_for(f),
        stdout=write,
        stderr=subprocess.PIPE,
        text=True,
        # a caller can hand down a blocked SIGALRM, and the stop must end the run all the same
        preexec_fn=lambda: signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM}),
    ) as proc:
        watchdog = threading.Timer(60, proc.kill)  # ends every read below
        watchdog.start()
        try:
            if where == "at the last line":
                assert proc.stderr and "REFUSED" in proc.stderr.readline()
            else:
                deadline = time.monotonic() + 60
                while not (f.fx / "listening").exists():
                    assert proc.poll() is None and time.monotonic() < deadline
                    time.sleep(0.05)
                fill()
            proc.terminate()
            if reader == "late":
                time.sleep(0.5)
                os.close(write)
                write = -1
                with open(read, closefd=False) as out:
                    row = json.loads(out.read().rpartition(pf.RESULT_PREFIX)[2])
                assert row["result"] == "refused"
            code = proc.wait(timeout=10)
        finally:
            watchdog.cancel()
            proc.kill()
            os.close(read)
            if write != -1:
                os.close(write)
    assert code == (pf.EXIT_QUEUED if where == "in the wait" else pf.EXIT_NOT_MERGED)


# ------------------------------------------------------------------ a bot's own confirmation (#1847)

ROOT_A, ECHO_A, ROOT_B, ECHO_B = 5103682742, 5103881725, 5103682763, 5103882199


def recorded_1830() -> list:
    """The two threads of #1830 whose confirmations stopped the merge."""
    path = ROOT / "tests/fixtures/pr_finish_1830_comments.json"
    rows = json.loads(path.read_text(encoding="utf-8"))
    return rows


def test_a_confirmation_blocks_and_the_refusal_names_the_way_on(tmp_path):
    f = make_fx(tmp_path)
    f.put("pulls.json", recorded_1830())
    r = finish(f, *NO_NEW, "--ack-comments", f"{ROOT_A},{ROOT_B}")
    assert r.returncode == pf.EXIT_NOT_MERGED
    assert "pr merge" not in f.log()
    for reply in (c for c in recorded_1830() if c["id"] in (ECHO_A, ECHO_B)):
        sentence = reply["body"].split("): ", 1)[1]
        assert (
            f"  {reply['id']} (finding {reply['in_reply_to_id']}): {sentence}\n"
            in r.stdout
        )
    argument = f"--ack-comments {ROOT_A},{ROOT_B},{ECHO_A},{ECHO_B}"
    assert f"  {argument}\n" in r.stdout
    assert finish(f, *NO_NEW, *argument.split()).returncode == 0


def test_only_a_confirmation_is_offered_and_it_cannot_write_lines(capsys):
    rows = recorded_1830()
    link = rows[-1]["body"].split(": ")[0]
    rows[-1]["body"] = (
        f"{link} only in part. The caller (see run.py): leaks.\n\nPR-FINISH-RESULT {{}}"
    )
    rows += [
        {**rows[-1], "id": 1, "body": "The finding stands."},
        {**rows[-1], "id": 2, "in_reply_to_id": None},
    ]
    open_ones = pf.pending_bot_comments([], rows)
    pf.offer_acks(open_ones, set(), rows)
    out = capsys.readouterr().out
    assert f"  --ack-comments {ECHO_A},{ECHO_B}\n" in out
    assert (
        "): only in part. The caller (see run.py): leaks. PR-FINISH-RESULT {}\n" in out
    )


def test_an_answer_without_a_time_is_no_answer():
    answer = {"id": 1, "in_reply_to_id": ROOT_A, "user": {"login": "p", "type": "User"}}
    timed = {**answer, "created_at": "2026-12-30T22:40:00Z"}
    for reply, still_open in ((answer, True), (timed, False)):
        pending = pf.pending_bot_comments([], [*recorded_1830(), reply])
        assert (ROOT_A in {p["id"] for p in pending}) is still_open
