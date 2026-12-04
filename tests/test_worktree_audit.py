"""worktree:audit classification, --prune-merged, and the warn-only worktree-stale doctor check via shipkit."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DAY = 86400


@pytest.fixture
def git_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, empty_herdr_inventory
) -> dict[str, str]:
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    env = {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.com",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.com",
        # The post-task-learn ledger --prune-merged consults; never the real one.
        "XDG_STATE_HOME": str(tmp_path / "state"),
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(tmp_path)
    return dict(os.environ)


def _git(cwd: Path, *args: str, days_ago: int = 0) -> str:
    env = dict(os.environ)
    if days_ago:
        stamp = f"@{int(time.time()) - days_ago * DAY} +0000"
        env.update(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _commit(cwd: Path, name: str, days_ago: int = 0) -> None:
    (cwd / name).write_text(f"{name}\n", encoding="utf-8")
    _git(cwd, "add", name)
    _git(cwd, "commit", "-q", "-m", f"add {name}", days_ago=days_ago)


def _branch_with(main: Path, branch: str, *files: str, days_ago: int = 0) -> None:
    _git(main, "checkout", "-q", "-b", branch)
    for name in files:
        _commit(main, name, days_ago=days_ago)
    _git(main, "checkout", "-q", "main")


def _ledger() -> Path:
    return Path(os.environ["XDG_STATE_HOME"]) / "agy-learn" / "reviews.jsonl"


def _pin_plan(path: Path, *, reviewed: bool = True) -> str:
    """Pin PLAN_ID in the worktree's git-ignored mise.local.toml, as worktree:new does."""
    plan_id = f"plan-{path.name}"
    (path / "mise.local.toml").write_text(
        f'[env]\nPLAN_ID = "{plan_id}"\n', encoding="utf-8"
    )
    if reviewed:
        _ledger().parent.mkdir(parents=True, exist_ok=True)
        with _ledger().open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "plan_id": plan_id,
                        "outcome": "applied",
                        "timestamp_unix_ns": 1,
                    }
                )
                + "\n"
            )
    return plan_id


def _merged_worktree(main: Path, branch: str, path: Path, *, push: bool = True) -> None:
    """A worktree on *branch* with one commit, merged into main (and origin/main) with a merge commit."""
    _git(main, "worktree", "add", "-q", "-b", branch, str(path))
    _commit(path, f"{path.name}.txt")
    _pin_plan(path)
    _git(main, "merge", "-q", "--no-ff", "-m", f"merge {branch}", branch)
    if push:
        _git(main, "push", "-q", "origin", "main")


def _branches(main: Path) -> set[str]:
    return set(
        _git(
            main, "for-each-ref", "--format=%(refname:short)", "refs/heads"
        ).splitlines()
    )


def _shipkit_audit_json(repo: Path, *, base: str | None = None) -> list[dict]:
    cmd = ["shipkit", "--json", "worktree", "audit", "--repo", str(repo)]
    if base:
        cmd.extend(["--base", base])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return json.loads(proc.stdout)["data"]["entries"]


def _shipkit_audit_cli(
    *args: str, cwd: Path | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["shipkit", "worktree", "audit", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def fixture_repo(tmp_path: Path, git_env: dict[str, str]) -> dict[str, Path]:
    origin = tmp_path / "origin.git"
    main = tmp_path / "repo"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "init", "-q", "-b", "main", str(main))
    _git(main, "remote", "add", "origin", str(origin))
    (main / ".gitignore").write_text(".planning/\nmise.local.toml\n", encoding="utf-8")
    _commit(main, "README")
    _git(main, "add", ".gitignore")
    _git(main, "commit", "-q", "-m", "ignore plans")
    _git(main, "push", "-q", "-u", "origin", "main")
    _git(main, "remote", "set-head", "origin", "main")

    wt = {
        name: tmp_path / f"repo-{name}"
        for name in ("merged", "dirty", "fresh", "stale")
    }
    _git(main, "worktree", "add", "-q", "-b", "wt/merged", str(wt["merged"]))
    _commit(wt["merged"], "merged.txt")
    (wt["merged"] / ".planning" / "plan-merged").mkdir(parents=True)
    (wt["merged"] / ".planning" / "plan-merged" / "task_plan.md").write_text(
        "# plan\n", encoding="utf-8"
    )
    _pin_plan(wt["merged"])
    _git(main, "worktree", "add", "-q", "-b", "wt/dirty", str(wt["dirty"]))
    _commit(wt["dirty"], "dirty.txt")
    _pin_plan(wt["dirty"])
    _branch_with(main, "merged-no-wt", "nowt.txt")
    for branch in ("wt/merged", "wt/dirty", "merged-no-wt"):
        _git(main, "merge", "-q", "--no-ff", "-m", f"merge {branch}", branch)
    (wt["dirty"] / "scratch.txt").write_text("unsaved\n", encoding="utf-8")
    _git(main, "worktree", "add", "-q", "-b", "wt/fresh", str(wt["fresh"]))
    _branch_with(main, "squashed", "sq1.txt", "sq2.txt")
    _git(main, "merge", "-q", "--squash", "squashed")
    _git(main, "commit", "-q", "-m", "squash squashed")
    _branch_with(main, "picked", "picked.txt")
    _git(main, "cherry-pick", "-x", "picked")
    _git(main, "push", "-q", "origin", "main")
    _branch_with(main, "gone", "gone.txt", days_ago=5)
    _git(main, "push", "-q", "-u", "origin", "gone")
    _git(main, "push", "-q", "origin", "--delete", "gone")
    _branch_with(main, "pushed", "pushed.txt")
    _git(main, "push", "-q", "-u", "origin", "pushed")
    _branch_with(main, "behind", "behind1.txt", "behind2.txt")
    _git(main, "push", "-q", "-u", "origin", "behind")
    _git(main, "branch", "-q", "-f", "behind", "behind~1")
    _git(main, "worktree", "add", "-q", "-b", "wt/stale", str(wt["stale"]))
    _commit(wt["stale"], "stale.txt", days_ago=10)
    _branch_with(main, "recent-local", "recent.txt")
    return {"main": main, "origin": origin, **wt}


EXPECTED = {
    "main": "base",
    "wt/merged": "merged",
    "wt/dirty": "merged",
    "merged-no-wt": "merged",
    "wt/fresh": "no-commits",
    "squashed": "squash-merged",
    "picked": "squash-merged",
    "gone": "upstream-gone",
    "pushed": "pushed",
    "behind": "behind",
    "wt/stale": "local-only",
    "recent-local": "local-only",
}


def test_audit_classifies_every_branch_and_worktree(
    fixture_repo: dict[str, Path],
) -> None:
    entries = _shipkit_audit_json(fixture_repo["main"])
    by_branch = {e.get("branch"): e for e in entries}
    assert {b: e["status"] for b, e in by_branch.items()} == EXPECTED
    assert by_branch["squashed"]["detail"].startswith("squash of 2 commit(s)")
    assert "cherry-picked" in by_branch["picked"]["detail"]
    assert by_branch["wt/stale"]["local_only"] == 1
    assert by_branch["wt/stale"]["age_days"] > 9
    assert (
        Path(by_branch["wt/merged"]["worktree"]).resolve()
        == fixture_repo["merged"].resolve()
    )
    assert by_branch["merged-no-wt"].get("worktree") is None
    assert by_branch["wt/dirty"]["dirty"] is True
    assert by_branch["wt/merged"]["dirty"] is False


def test_detached_worktree_gets_its_own_entry(
    fixture_repo: dict[str, Path], tmp_path: Path
) -> None:
    detached = tmp_path / "repo-detached"
    _git(
        fixture_repo["main"], "worktree", "add", "-q", "--detach", str(detached), "gone"
    )
    entries = [
        e for e in _shipkit_audit_json(fixture_repo["main"]) if e.get("branch") is None
    ]
    assert len(entries) == 1
    assert entries[0]["status"] == "local-only"
    assert Path(entries[0]["worktree"]).resolve() == detached.resolve()


def test_default_run_deletes_nothing(fixture_repo: dict[str, Path]) -> None:
    before = _git(fixture_repo["main"], "for-each-ref", "refs/heads")
    trees = _git(fixture_repo["main"], "worktree", "list", "--porcelain")
    proc = _shipkit_audit_cli("--repo", str(fixture_repo["main"]))
    assert proc.returncode == 0, proc.stderr
    assert "nothing deleted" in proc.stdout
    for branch, status in EXPECTED.items():
        assert any(
            line.startswith(status) and f" {branch} " in line
            for line in proc.stdout.splitlines()
        ), (branch, proc.stdout)
    assert _git(fixture_repo["main"], "for-each-ref", "refs/heads") == before
    assert _git(fixture_repo["main"], "worktree", "list", "--porcelain") == trees


def test_prune_merged_removes_only_clean_merged_entries(
    fixture_repo: dict[str, Path],
) -> None:
    main = fixture_repo["main"]
    proc = _shipkit_audit_cli("--repo", str(main), "--prune-merged")
    assert proc.returncode == 0, proc.stderr
    branches = _branches(main)
    assert branches == set(EXPECTED) - {"wt/merged"}
    assert (
        "kept: merged-no-wt: merged (not pruned: needs owner approval)" in proc.stdout
    )
    assert not fixture_repo["merged"].exists()
    assert fixture_repo["dirty"].is_dir() and fixture_repo["fresh"].is_dir()
    assert "wt/dirty: worktree has uncommitted or untracked files" in proc.stdout
    assert (main / ".planning" / "plan-merged" / "task_plan.md").is_file()


def test_prune_never_removes_the_current_worktree(
    fixture_repo: dict[str, Path],
) -> None:
    proc = _shipkit_audit_cli(
        "--repo",
        str(fixture_repo["main"]),
        "--prune-merged",
        cwd=fixture_repo["merged"],
    )
    assert proc.returncode == 0, proc.stderr
    assert fixture_repo["merged"].is_dir()
    assert "wt/merged" in _git(fixture_repo["main"], "branch", "--list", "wt/merged")


def test_doctor_warns_on_stale_local_only_and_never_fails(
    fixture_repo: dict[str, Path],
) -> None:
    proc = _shipkit_audit_cli(
        "--repo", str(fixture_repo["main"]), "--doctor", "--stale-days", "3"
    )
    assert proc.returncode == 0, proc.stderr
    warnings = sorted(
        line for line in proc.stdout.splitlines() if line.startswith("WARNING")
    )
    assert len(warnings) == 2, proc.stdout
    assert "worktree-stale: gone:" in warnings[0]
    assert "1 commit(s) on no remote (upstream origin/gone was deleted)" in warnings[0]
    assert "wt/stale" in warnings[1] and "1 commit(s) on no remote" in warnings[1]
    assert "recent-local" not in proc.stdout
    assert "2 unpushed branch(es) older than 3 days" in proc.stdout


def test_doctor_outside_a_repo_is_a_skip(
    git_env: dict[str, str], tmp_path: Path
) -> None:
    proc = _shipkit_audit_cli(
        "--doctor",
        "--repo",
        str(tmp_path),
        env={**git_env, "GIT_CEILING_DIRECTORIES": str(tmp_path.parent)},
    )
    assert proc.returncode == 0, proc.stderr
    assert "worktree-stale: skipped" in proc.stdout


def test_doctor_never_fails_on_timeouts(fixture_repo: dict[str, Path]) -> None:
    proc = _shipkit_audit_cli(
        "--repo",
        str(fixture_repo["main"]),
        "--doctor",
        "--stale-days",
        "3",
        "--budget",
        "0",
    )
    assert proc.returncode == 0, proc.stderr
    assert "worktree-stale: skipped (TimeoutError" in proc.stdout


def test_prune_keeps_worktrees_with_no_work_of_their_own(
    fixture_repo: dict[str, Path], tmp_path: Path
) -> None:
    main = fixture_repo["main"]
    detached = tmp_path / "repo-detached-main"
    synced = tmp_path / "repo-synced"
    _git(main, "worktree", "add", "-q", "--detach", str(detached), "main")
    _git(main, "worktree", "add", "-q", "-b", "wt/synced", str(synced), "main~2")
    _git(synced, "merge", "-q", "--ff-only", "main")
    _git(synced, "pull", "-q", "--ff-only", "origin", "main")
    assert len(_git(main, "reflog", "show", "refs/heads/wt/synced").splitlines()) > 1
    entries = _shipkit_audit_json(main)
    by_tree = {
        Path(str(e["worktree"])).resolve(): e["status"]
        for e in entries
        if e.get("worktree")
    }
    assert by_tree[detached.resolve()] == "no-commits"
    assert by_tree[synced.resolve()] == "no-commits"
    assert _shipkit_audit_cli("--repo", str(main), "--prune-merged").returncode == 0
    assert detached.is_dir() and synced.is_dir()
    assert "wt/synced" in _branches(main)


def test_prune_merged_when_the_merge_is_only_on_origin_main(
    fixture_repo: dict[str, Path], tmp_path: Path
) -> None:
    main = fixture_repo["main"]
    wt = tmp_path / "repo-remote"
    _git(main, "worktree", "add", "-q", "-b", "wt/remote", str(wt))
    _commit(wt, "remote.txt")
    _pin_plan(wt)
    _git(wt, "push", "-q", "origin", "HEAD:refs/heads/wt/remote")
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(fixture_repo["origin"]), str(other))
    _git(other, "merge", "-q", "--no-ff", "-m", "merge PR", "origin/wt/remote")
    _git(other, "push", "-q", "origin", "main")
    _git(main, "fetch", "-q", "origin")
    tip = _git(main, "rev-parse", "wt/remote")
    assert _git(main, "branch", "--contains", tip, "--list", "main") == ""
    entry = next(e for e in _shipkit_audit_json(main) if e["branch"] == "wt/remote")
    assert (entry["status"], entry["merged_into"]) == (
        "merged",
        "refs/remotes/origin/main",
    )
    proc = _shipkit_audit_cli("--repo", str(main), "--prune-merged")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not wt.exists()
    assert "wt/remote" not in _branches(main)


def test_prune_keeps_locked_and_missing_worktrees(
    fixture_repo: dict[str, Path], tmp_path: Path
) -> None:
    main = fixture_repo["main"]
    locked = tmp_path / "repo-locked"
    missing = tmp_path / "repo-missing"
    _merged_worktree(main, "wt/locked", locked)
    _merged_worktree(main, "wt/missing", missing)
    _git(main, "worktree", "lock", str(locked))
    shutil.rmtree(missing)
    proc = _shipkit_audit_cli("--repo", str(main), "--prune-merged")
    assert proc.returncode == 0, proc.stderr
    assert "kept: wt/locked: worktree is locked" in proc.stdout
    assert "kept: wt/missing: worktree directory is missing" in proc.stdout
    assert locked.is_dir()
    assert {"wt/locked", "wt/missing"} <= _branches(main)


def test_prune_failure_exits_1_and_branch_names_do_not(
    fixture_repo: dict[str, Path], tmp_path: Path
) -> None:
    main = fixture_repo["main"]
    failed_wt = tmp_path / "repo-failed-experiment"
    _merged_worktree(main, "wt/failed-experiment", failed_wt)
    (failed_wt / "scratch.txt").write_text("unsaved\n", encoding="utf-8")
    assert _shipkit_audit_cli("--repo", str(main)).returncode == 0
    keep_proc = _shipkit_audit_cli("--repo", str(main), "--prune-merged")
    assert keep_proc.returncode == 0
    assert "kept: wt/failed-experiment: worktree has uncommitted" in keep_proc.stdout
    _merged_worktree(main, "wt/merged-again", tmp_path / "repo-merged-again")
    lock = Path(_git(main, "rev-parse", "--git-common-dir"))
    lock = (
        main / lock if not lock.is_absolute() else lock
    ) / "refs/heads/wt/merged-again.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("", encoding="utf-8")
    fail_proc = _shipkit_audit_cli("--repo", str(main), "--prune-merged")
    assert fail_proc.returncode == 1
    assert "failed: wt/merged-again: deleting the branch failed" in fail_proc.stdout
    assert "wt/merged-again" in _branches(main)


def test_prune_keeps_a_worktree_whose_plan_has_no_learn_review(
    fixture_repo: dict[str, Path],
) -> None:
    main = fixture_repo["main"]
    (fixture_repo["merged"] / "mise.local.toml").write_text(
        '[env]\nPLAN_ID = "plan-merged"\n', encoding="utf-8"
    )
    ledger = _ledger()
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(
        json.dumps(
            {
                "plan_id": "plan-merged",
                "outcome": "owing_learn",
                "timestamp_unix_ns": 1,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    proc = _shipkit_audit_cli("--repo", str(main), "--prune-merged")
    assert proc.returncode == 0
    assert (
        "kept: wt/merged: PLAN_ID plan-merged has no recorded post-task-learn review"
        in proc.stdout
    )
    assert fixture_repo["merged"].is_dir() and "wt/merged" in _branches(main)
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "plan_id": "plan-merged",
                    "outcome": "applied",
                    "timestamp_unix_ns": 2,
                }
            )
            + "\n"
        )
    assert _shipkit_audit_cli("--repo", str(main), "--prune-merged").returncode == 0
    assert not fixture_repo["merged"].exists() and "wt/merged" not in _branches(main)


def test_prune_merged_rejects_base(fixture_repo: dict[str, Path]) -> None:
    main = fixture_repo["main"]
    before = _branches(main)
    proc = _shipkit_audit_cli("--repo", str(main), "--base", "main", "--prune-merged")
    assert proc.returncode == 2
    assert "--base cannot be combined with --prune-merged" in proc.stderr
    assert _branches(main) == before and fixture_repo["merged"].is_dir()


def test_prune_reports_non_wt_merged_branches_only(
    fixture_repo: dict[str, Path], tmp_path: Path
) -> None:
    main = fixture_repo["main"]
    agent = tmp_path / "repo-agent-x"
    _merged_worktree(main, "agent/x", agent)
    outside = tmp_path / "elsewhere" / "repo-outside"
    outside.parent.mkdir()
    _merged_worktree(main, "wt/outside", outside)
    wrong_name = tmp_path / "repo-other-name"
    _merged_worktree(main, "wt/named", wrong_name)
    detached = tmp_path / "repo-detached-merged"
    _git(main, "worktree", "add", "-q", "--detach", str(detached), "wt/merged")
    before = _branches(main)
    proc = _shipkit_audit_cli("--repo", str(main), "--prune-merged")
    assert proc.returncode == 0
    assert "kept: agent/x: merged (not pruned: needs owner approval)" in proc.stdout
    assert "kept: wt/outside: merged (not pruned: needs owner approval)" in proc.stdout
    assert "kept: wt/named: merged (not pruned: needs owner approval)" in proc.stdout
    for path in (agent, outside, wrong_name, detached):
        assert path.is_dir(), path
    assert {"agent/x", "wt/outside", "wt/named"} <= _branches(main)
    assert "agent/x" in before


def test_prune_keeps_stacked_fresh_branch_and_missing_plan_id(
    fixture_repo: dict[str, Path], tmp_path: Path
) -> None:
    main = fixture_repo["main"]
    _merged_worktree(main, "wt/base-merged", tmp_path / "repo-base-merged")
    stacked = tmp_path / "repo-stacked"
    _git(
        main,
        "worktree",
        "add",
        "-q",
        "-b",
        "wt/stacked",
        str(stacked),
        "wt/base-merged",
    )
    _pin_plan(stacked, reviewed=False)
    bare = tmp_path / "repo-bare"
    _git(main, "worktree", "add", "-q", "-b", "wt/bare", str(bare), "wt/base-merged")
    entries = {e["branch"]: e for e in _shipkit_audit_json(main)}
    assert entries["wt/stacked"]["status"] == "merged"
    proc = _shipkit_audit_cli("--repo", str(main), "--prune-merged")
    assert proc.returncode == 0
    assert "kept: wt/stacked: PLAN_ID plan-repo-stacked has no recorded" in proc.stdout
    assert "kept: wt/bare: worktree pins no PLAN_ID" in proc.stdout
    assert stacked.is_dir() and bare.is_dir()
    assert {"wt/stacked", "wt/bare"} <= _branches(main)
    assert not (tmp_path / "repo-base-merged").exists()


def test_prune_requires_the_merge_on_origin_main(
    fixture_repo: dict[str, Path], tmp_path: Path
) -> None:
    main = fixture_repo["main"]
    local = tmp_path / "repo-local-only-merge"
    _merged_worktree(main, "wt/local-only-merge", local, push=False)
    proc = _shipkit_audit_cli("--repo", str(main), "--prune-merged")
    assert proc.returncode == 0
    assert (
        "kept: wt/local-only-merge: not merged into refs/remotes/origin/main"
        in proc.stdout
    )
    assert local.is_dir() and "wt/local-only-merge" in _branches(main)


def test_explicit_base(fixture_repo: dict[str, Path]) -> None:
    main = fixture_repo["main"]
    by_branch = {e["branch"]: e for e in _shipkit_audit_json(main, base="pushed")}
    assert by_branch["pushed"]["status"] == "base"
    assert by_branch["main"]["status"] == "no-commits"
    assert by_branch["merged-no-wt"]["merged_into"] == "pushed"
    assert (
        _shipkit_audit_cli("--repo", str(main), "--base", "no-such-ref").returncode == 2
    )


def test_repo_without_a_remote(tmp_path: Path, git_env: dict[str, str]) -> None:
    repo = tmp_path / "solo"
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    _commit(repo, "README")
    _branch_with(repo, "merged", "m.txt")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "merged")
    _branch_with(repo, "work", "w1.txt", "w2.txt")
    by_branch = {e["branch"]: e for e in _shipkit_audit_json(repo)}
    assert {b: e["status"] for b, e in by_branch.items()} == {
        "main": "base",
        "merged": "merged",
        "work": "local-only",
    }
    assert by_branch["work"]["local_only"] == 2


def test_master_without_remote_head(tmp_path: Path, git_env: dict[str, str]) -> None:
    origin = tmp_path / "origin.git"
    repo = tmp_path / "legacy"
    _git(tmp_path, "init", "-q", "--bare", "-b", "master", str(origin))
    _git(tmp_path, "init", "-q", "-b", "master", str(repo))
    _git(repo, "remote", "add", "origin", str(origin))
    _commit(repo, "README")
    _git(repo, "push", "-q", "-u", "origin", "master")
    _git(repo, "checkout", "-q", "-b", "topic")
    _commit(repo, "t.txt")
    _git(repo, "checkout", "-q", "master")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge topic", "topic")
    _git(repo, "push", "-q", "origin", "master")
    by_branch = {e["branch"]: e["status"] for e in _shipkit_audit_json(repo)}
    assert by_branch == {"master": "base", "topic": "merged"}


@pytest.mark.parametrize("flag", ["false", "true"])
def test_task_flag_wiring(fixture_repo: dict[str, Path], flag: str) -> None:
    """Run the task's real shell body: --prune-merged only when mise passes usage_prune_merged=true."""
    run = tomllib.loads((REPO_ROOT / "mise.toml").read_text(encoding="utf-8"))["tasks"][
        "worktree:audit"
    ]["run"]
    env = {
        **os.environ,
        "usage_repo": str(fixture_repo["main"]),
        "usage_prune_merged": flag,
    }
    result = subprocess.run(
        ["sh", "-c", run.replace("{{ config_root }}", str(REPO_ROOT))],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert fixture_repo["merged"].exists() == (flag == "false")
