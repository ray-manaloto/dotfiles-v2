"""pr:finish planning, arg and fail-closed logic, with `gh` and `mise` stubbed first on PATH."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from tasks_py_loader import load_module

pf = load_module("pr_finish")
SCRIPT = Path(__file__).resolve().parents[1] / "tasks/py/pr_finish.py"
SHA = "a" * 40
REASON = "No reusable lesson survived this fixture run at all."


def test_merge_argv_is_the_sanctioned_form():
    argv = pf.merge_argv(7, "o/r", SHA)
    assert argv == [
        "gh",
        "pr",
        "merge",
        "7",
        "-R",
        "o/r",
        "--merge",
        "--match-head-commit",
        SHA,
        "--author-email",
        pf.OWNER_EMAIL,
    ]
    for banned in ("--admin", "--auto", "--squash", "--rebase", "--force"):
        assert banned not in argv


def test_count_plan_errors_skips_header_and_rule():
    empty = "## Errors Encountered\n| Error | Resolution |\n|---|---|\n"
    assert pf.count_plan_errors(empty) == 0
    two = empty + "| boom | fixed |\n| bang | fixed |\n\n## Next\n| x | y |\n"
    assert pf.count_plan_errors(two) == 2


def test_propose_argv_maps_keys_and_defaults_plan_path():
    item = {
        "dedup_key": "k",
        "title": "t",
        "summary": "s",
        "target_path": "p",
        "tier": "skill",
        "retention_class": "workflow-skill",
    }
    argv = pf.propose_argv(item, ".planning/x/task_plan.md")
    assert argv[:3] == ["mise", "run", "learn:propose"]
    assert argv[argv.index("--dedup-key") + 1] == "k"
    assert argv[argv.index("--plan-path") + 1] == ".planning/x/task_plan.md"


def test_load_proposals_rejects_bad_shapes(tmp_path):
    f = tmp_path / "p.json"
    for body in ("[]", "{}", '[{"title": "x"}]', '[{"bogus": "x"}]'):
        f.write_text(body)
        with pytest.raises(pf.Fail):
            pf.load_proposals(str(f))


def _stubs(
    tmp_path: Path,
    *,
    state="OPEN",
    head=SHA,
    bucket="pass",
    mergeable="MERGEABLE",
    head_ref="wt/fixture",
) -> dict:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "calls.log"
    view = json.dumps(
        {
            "state": state,
            "headRefOid": head,
            "mergeable": mergeable,
            "mergeStateStatus": "CLEAN",
            "mergeCommit": {"oid": "m" * 40},
            "headRefName": head_ref,
            "baseRefName": "main",
            "url": "u",
        }
    )
    checks = json.dumps([{"name": "CI", "bucket": bucket, "state": "SUCCESS"}])
    (bindir / "gh").write_text(
        f"""#!/bin/sh
echo "gh $*" >> '{calls}'
case "$*" in
  "pr view"*) printf '%s\\n' '{view}' ;;
  "pr checks"*) printf '%s\\n' '{checks}' ;;
  "api"*) printf 'coderabbitai[bot]\\n' ;;
  "pr merge"*) exit 0 ;;
  *) echo "unexpected gh $*" >&2; exit 1 ;;
esac
"""
    )
    (bindir / "mise").write_text(
        f"""#!/bin/sh
echo "mise $*" >> '{calls}'
case "$*" in *learn:propose*) echo '{{"proposal_id": "prop-fixture1"}}' ;; esac
"""
    )
    for f in bindir.iterdir():
        f.chmod(0o755)
    return {"bin": bindir, "calls": calls}


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    if repo.exists():
        return repo
    (repo / ".planning/PID").mkdir(parents=True)
    (repo / ".planning/PID/task_plan.md").write_text(
        "## Errors Encountered\n| Error | Resolution |\n|---|---|\n"
    )
    for cmd in (
        ["init", "-q", "-b", "wt/fixture"],
        [
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "i",
        ],
    ):
        subprocess.run(
            ["git", "-C", str(repo), *cmd], check=True, env={**os.environ, "HK": "0"}
        )
    return repo


def _finish(tmp_path, stubs, *extra, plan_id="PID"):
    env = {
        **os.environ,
        "PATH": f"{stubs['bin']}:{os.environ['PATH']}",
        "PLAN_ID": plan_id,
        "HK": "0",
    }
    return subprocess.run(
        [
            "/usr/bin/python3",
            "-I",
            "-B",
            str(SCRIPT),
            "--pr",
            "9",
            "--sha",
            SHA,
            *extra,
        ],
        cwd=_repo(tmp_path),
        env=env,
        capture_output=True,
        text=True,
    )


def test_dry_run_merged_skips_merge_and_has_no_side_effects(tmp_path):
    s = _stubs(tmp_path, state="MERGED")
    r = _finish(tmp_path, s, "--no-new-proposals", "--reason", REASON, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "already merged" in r.stdout and "would skip merge" in r.stdout
    assert "bot line comments on PR #9: 1" in r.stdout
    assert (
        "would run: mise run learn:record-review" in r.stdout
        and "no_new_proposals" in r.stdout
    )
    log = s["calls"].read_text()
    assert "pr merge" not in log and "mise " not in log


def test_dry_run_open_prints_merge_without_running_it(tmp_path):
    s = _stubs(tmp_path)
    r = _finish(tmp_path, s, "--no-new-proposals", "--reason", REASON, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert (
        "would run: gh pr merge 9" in r.stdout
        and "--match-head-commit " + SHA in r.stdout
    )
    assert "pr merge" not in (s["calls"].read_text() if s["calls"].exists() else "")


@pytest.mark.parametrize(
    ("kw", "needle"),
    [
        ({"head": "b" * 40}, "head"),
        ({"bucket": "fail"}, "required checks not passing"),
        ({"mergeable": "CONFLICTING"}, "MERGEABLE"),
        ({"state": "CLOSED"}, "CLOSED"),
    ],
)
def test_fail_closed_before_merge(tmp_path, kw, needle):
    s = _stubs(tmp_path, **kw)
    r = _finish(tmp_path, s, "--no-new-proposals", "--reason", REASON)
    assert r.returncode == 1 and needle in r.stderr
    assert "pr merge" not in (s["calls"].read_text() if s["calls"].exists() else "")


def test_requires_exactly_one_of_proposals_or_no_new(tmp_path):
    s = _stubs(tmp_path)
    r = _finish(tmp_path, s)
    assert r.returncode == 1 and "exactly one" in r.stderr
    r = _finish(tmp_path, s, "--no-new-proposals", "--reason", "short")
    assert r.returncode == 1 and "40" in r.stderr


def test_real_run_order_merges_proposes_records_lands(tmp_path):
    s = _stubs(tmp_path)
    props = tmp_path / "p.json"
    props.write_text(
        json.dumps(
            [
                {
                    "dedup_key": "k",
                    "title": "t",
                    "summary": "s",
                    "target_path": "p",
                    "tier": "skill",
                    "retention_class": "workflow-skill",
                    "transcript_step": "s",
                }
            ]
        )
    )
    r = _finish(tmp_path, s, "--proposals", str(props))
    # Merged PR state is stubbed OPEN, so the post-merge re-read fails closed; the order up to there is what matters.
    lines = [ln.split()[1:3] for ln in s["calls"].read_text().splitlines()]
    flat = [" ".join(x) for x in lines]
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
    assert "--proposal-id prop-fixture1" in s["calls"].read_text()
    assert r.returncode == 1 and "after merge" in r.stderr


def test_errors_without_error_ref_fail_before_merge(tmp_path):
    s = _stubs(tmp_path)
    repo = _repo(tmp_path)
    plan = repo / ".planning/PID/task_plan.md"
    plan.write_text(plan.read_text() + "| boom | fixed |\n")
    r = _finish(tmp_path, s, "--no-new-proposals", "--reason", REASON, "--dry-run")
    assert r.returncode == 1 and "--plan-error-ref" in r.stderr
    assert "pr merge" not in (s["calls"].read_text() if s["calls"].exists() else "")
    r = _finish(
        tmp_path,
        s,
        "--no-new-proposals",
        "--reason",
        REASON,
        "--plan-error-ref",
        "boom row",
        "--dry-run",
    )
    assert r.returncode == 0, r.stderr


def test_proposal_without_provenance_or_dash_value_is_rejected(tmp_path):
    base = {
        "dedup_key": "k",
        "title": "t",
        "summary": "s",
        "target_path": "p",
        "tier": "skill",
        "retention_class": "workflow-skill",
    }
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


def test_wrong_pr_for_worktree_refuses_real_run_and_warns_in_dry_run(tmp_path):
    s = _stubs(tmp_path, head_ref="wt/other")
    r = _finish(tmp_path, s, "--no-new-proposals", "--reason", REASON)
    assert r.returncode == 1 and "wrong --pr" in r.stderr
    r = _finish(tmp_path, s, "--no-new-proposals", "--reason", REASON, "--dry-run")
    assert r.returncode == 0 and "would refuse" in r.stdout


def test_dash_reason_or_blank_error_ref_rejected(tmp_path):
    s = _stubs(tmp_path)
    r = _finish(tmp_path, s, "--no-new-proposals", "--reason", " -" + "x" * 45)
    assert r.returncode == 1 and "must be non-empty" in r.stderr
