"""pr:ship receipt gates: empty plan Errors table (4a) and receipts recorded for an ancestor of HEAD (4c).

Each test builds a throwaway repo with a local bare origin and records real receipts with the real guard,
so a red here is the same red `pr:ship` shows.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from stage1_research import research
from tasks_py_loader import load_module

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "unix/home/.gemini/config/hooks/agy-code-review-guard.py"
HELPER = ROOT / "tasks/py/pr_ship_receipts.py"
PLAN = "demo-plan"
EMPTY_TABLE = "## Errors Encountered\n| Error | Resolution |\n|-------|------------|\n"


def _env(tmp_path: Path) -> dict[str, str]:
    return {
        **os.environ,
        "HK": "0",
        "PLAN_ID": PLAN,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "HOME": str(tmp_path / "home"),
    }


class Repo:
    def __init__(self, tmp_path: Path) -> None:
        self.env = _env(tmp_path)
        self.origin = tmp_path / "origin.git"
        self.work = tmp_path / "work"
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True
        )
        subprocess.run(
            ["git", "init", "-q", "-b", "main", str(self.work)],
            check=True,
            env=self.env,
        )
        (self.work / ".gitignore").write_text(".planning/\n")
        (self.work / "README.md").write_text("x\n")
        self.git("add", ".gitignore", "README.md")
        self.git("commit", "-q", "-m", "base")
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-q", "-b", "wt/demo")

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.work), *args],
            check=True,
            capture_output=True,
            text=True,
            env=self.env,
        ).stdout.strip()

    def commit(self, name: str, text: str) -> str:
        (self.work / name).write_text(text)
        self.git("add", name)
        self.git("commit", "-q", "-m", f"change {name}")
        return self.git("rev-parse", "HEAD")

    def plan(self, errors: str) -> None:
        plan = self.work / f".planning/{PLAN}"
        (plan / "reviews").mkdir(parents=True, exist_ok=True)
        (plan / "task_plan.md").write_text(f"# Plan\n\n### Phase 1\n\n{errors}")

    def report(self, head: str, fix_sha: str | None) -> str:
        findings = []
        if fix_sha:
            findings.append(
                {"id": "F1", "severity": "medium", "title": "off by one", "disposition": "fixed",
                 "sha": fix_sha, "file": "f.txt"}
            )  # fmt: skip
        block = {
            "schema": "dotfiles-v2/stage1-findings/1",
            "head": head,
            "reviewer": "test",
            "research": research(),
            "rounds": [{"round": 1, "findings": findings}],
        }
        rel = f".planning/{PLAN}/reviews/stage1.md"
        (self.work / rel).write_text(
            f"# review\n\n```json stage1-findings\n{json.dumps(block, indent=2)}\n```\n"
        )
        return rel

    def guard(self, *args: str) -> None:
        proc = subprocess.run(
            ["python3", "-I", "-B", str(GUARD), "--repo", str(self.work), *args],
            capture_output=True, text=True, env=self.env, check=False,
        )  # fmt: skip
        assert proc.returncode == 0, proc.stdout + proc.stderr

    def record(self, head: str, fix_sha: str | None) -> None:
        self.guard(
            "--record",
            "--review-report",
            self.report(head, fix_sha),
            "--summary",
            "round 1 clean",
        )
        self.guard(
            "--verify",
            "--run",
            "test -f f.txt",
            "--proof",
            "f.txt exists at the recorded head",
        )

    def gate(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["python3", "-I", "-B", str(HELPER), "--repo", str(self.work)],
            capture_output=True, text=True, env=self.env, check=False,
        )  # fmt: skip


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def test_fixed_medium_with_empty_errors_table_is_refused_then_passes(
    repo: Repo,
) -> None:
    repo.commit("f.txt", "1\n")
    fix = repo.commit("f.txt", "2\n")
    repo.plan(EMPTY_TABLE)
    repo.record(fix, fix)
    red = repo.gate()
    assert red.returncode == 1, red.stderr
    assert f".planning/{PLAN}/task_plan.md" in red.stderr
    assert "empty `## Errors Encountered` table" in red.stderr
    assert "medium" in red.stderr and "Add one row" in red.stderr
    repo.plan(EMPTY_TABLE + "| medium F1: off by one | fixed in " + fix[:7] + " |\n")
    green = repo.gate()
    assert green.returncode == 0, green.stderr


def test_clean_first_round_review_with_empty_table_passes(repo: Repo) -> None:
    head = repo.commit("f.txt", "1\n")
    repo.plan(EMPTY_TABLE)
    repo.record(head, None)
    assert repo.gate().returncode == 0


def test_many_fix_commits_with_empty_table_is_refused(repo: Repo) -> None:
    for i in range(5):
        head = repo.commit("f.txt", f"{i}\n")
    repo.plan(EMPTY_TABLE)
    repo.record(head, None)
    red = repo.gate()
    assert red.returncode == 1 and "commits after its first" in red.stderr, red.stderr


def test_receipt_for_ancestor_after_merge_prints_rerecord_commands(
    repo: Repo, tmp_path: Path
) -> None:
    head = repo.commit("f.txt", "1\n")
    repo.plan(EMPTY_TABLE + "| medium F1 | fixed in head |\n")
    repo.record(head, head)  # the reviewed head is also the cited fix commit
    assert repo.gate().returncode == 0
    # origin/main moves; merge it into the branch (never rebase).
    other = tmp_path / "other"
    subprocess.run(
        ["git", "clone", "-q", str(repo.origin), str(other)], check=True, env=repo.env
    )
    (other / "g.txt").write_text("g\n")
    for args in (
        ["add", "g.txt"],
        ["commit", "-q", "-m", "main moves"],
        ["push", "-q", "origin", "main"],
    ):
        subprocess.run(["git", "-C", str(other), *args], check=True, env=repo.env)
    repo.git("fetch", "-q", "origin")
    repo.git("merge", "-q", "--no-ff", "-m", "merge origin/main", "origin/main")
    new_head = repo.git("rev-parse", "HEAD")
    red = repo.gate()
    assert red.returncode == 1, red.stderr
    assert "ancestor of HEAD" in red.stderr
    lines = red.stderr.splitlines()
    cmd = lines[
        next(i for i, ln in enumerate(lines) if "bump the stage1 head" in ln) + 1
    ].strip()
    assert new_head in cmd
    assert (
        "--record --review-report" in red.stderr
        and "--summary 'round 1 clean'" in red.stderr
    )
    assert "--verify --run 'test -f f.txt'" in red.stderr  # recorded run command reused
    # Green: do what it says.
    rel = f".planning/{PLAN}/reviews/stage1.md"
    report = repo.work / rel
    subprocess.run(
        ["bash", "-c", cmd], cwd=repo.work, check=True
    )  # the printed command, verbatim
    bumped = json.loads(
        report.read_text().split("```json stage1-findings\n")[1].split("```")[0]
    )
    assert bumped["head"] == new_head
    assert (
        bumped["rounds"][0]["findings"][0]["sha"] == head
    )  # the fix sha is left alone
    repo.guard("--record", "--review-report", rel, "--summary", "round 1 clean")
    stage1_only = repo.gate()
    assert (
        stage1_only.returncode == 1
        and "Stage 2 receipt was recorded for ancestor" in stage1_only.stderr
    )
    repo.guard(
        "--verify", "--run", "test -f f.txt", "--proof", "f.txt exists at the new head"
    )
    assert repo.gate().returncode == 0


def test_table_parser_and_ancestor_free_repo_pass() -> None:
    mod = load_module("pr_ship_receipts")
    assert mod.errors_table_rows("## Errors Encountered\n| a | b |\n|---|---|\n") == 0
    assert (
        mod.errors_table_rows(
            "## Errors Encountered\n| a | b |\n|---|---|\n| x | y |\n"
        )
        == 1
    )
    assert (
        mod.errors_table_rows("## Errors Encountered\n| a | b |\n|---|---|\n|  |  |\n")
        == 0
    )
    assert mod.errors_table_rows("# nothing\n") is None
    sub = "## Errors Encountered\n| a | b |\n|---|---|\n### Sub\n| x | y |\n"
    assert mod.errors_table_rows(sub) == 1  # a ### sub-heading does not end the section


OTHER_PLAN = "other-plan"


def test_rerecord_hint_names_this_worktrees_plan_not_the_newest_receipt(
    repo: Repo, tmp_path: Path
) -> None:
    """Two worktrees share one common dir; the other plan's receipt is recorded last and lands on main."""
    head = repo.commit("f.txt", "1\n")
    repo.plan(EMPTY_TABLE + "| medium F1 | fixed in head |\n")
    repo.record(head, head)
    other = tmp_path / "other-wt"
    repo.git("worktree", "add", "-q", "-b", "wt/other", str(other), "origin/main")
    other_env = {**repo.env, "PLAN_ID": OTHER_PLAN}

    def run_other(*args: str) -> str:
        return subprocess.run(
            list(args), cwd=other, check=True, capture_output=True, text=True, env=other_env
        ).stdout.strip()  # fmt: skip

    (other / "o.txt").write_text("o\n")
    run_other("git", "add", "o.txt")
    run_other("git", "commit", "-q", "-m", "other change")
    other_head = run_other("git", "rev-parse", "HEAD")
    (other / f".planning/{OTHER_PLAN}/reviews").mkdir(parents=True)
    block = {
        "schema": "dotfiles-v2/stage1-findings/1",
        "head": other_head,
        "reviewer": "test",
        "research": research(),
        "rounds": [{"round": 1, "findings": []}],
    }
    report = f".planning/{OTHER_PLAN}/reviews/stage1.md"
    (other / report).write_text(
        f"# review\n\n```json stage1-findings\n{json.dumps(block, indent=2)}\n```\n"
    )
    guard = ["python3", "-I", "-B", str(GUARD), "--repo", str(other)]
    run_other(*guard, "--record", "--review-report", report, "--summary", "other done")
    run_other(
        *guard, "--verify", "--run", "test -f o.txt", "--proof", "o.txt exists here"
    )
    run_other(
        "git", "push", "-q", "origin", "wt/other:main"
    )  # the other branch lands on main
    repo.git("fetch", "-q", "origin")
    repo.git("merge", "-q", "--no-ff", "-m", "merge origin/main", "origin/main")
    red = repo.gate()
    assert red.returncode == 1, red.stderr
    assert f".planning/{PLAN}/reviews/stage1.md" in red.stderr, red.stderr
    assert OTHER_PLAN not in red.stderr and other_head[:7] not in red.stderr, red.stderr
