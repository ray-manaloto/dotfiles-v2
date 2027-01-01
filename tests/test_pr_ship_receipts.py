"""pr:ship receipt gates: empty plan Errors table (4a) and receipts recorded for an ancestor of HEAD (4c).

Each test builds a throwaway repo with a local bare origin and records real receipts with the real guard,
so a red here is the same red `pr:ship` shows.
"""

from __future__ import annotations

import json
import os
import runpy
import shutil
import subprocess
import sys
import time
from contextlib import chdir
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from proc_group import run_in_group
from stage1_research import ALTITUDE, REUSE, research
from tasks_py_loader import load_module

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "unix/home/.gemini/config/hooks/agy-code-review-guard.py"
HELPER = ROOT / "tasks/py/pr_ship_receipts.py"
PLAN = "demo-plan"
EMPTY_TABLE = "## Errors Encountered\n| Error | Resolution |\n|-------|------------|\n"


# Git exports these to hooks (hk pre-commit/pre-push); inherited, they redirect every fixture git call
# onto the real repository.
GIT_HOOK_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
UNCACHED_TEST_ENV = (
    "CI",
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
    "DOTFILES_PR_BASE",
    "DOTFILES_TRUSTED_ROOT",
    "DOTFILES_PREPUSH_REVIEW",  # pr:ship exports it, and its own gates run this suite
    "SHIPKIT_BASE",
    "PYTEST_ADDOPTS",
    "PYTEST_PLUGINS",
    "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    "PYTEST_XDIST_AUTO_NUM_WORKERS",
    "UV_WORKING_DIR",
    "HK_CONFIG_DIR",
    "HK_SKIP_STEP",
    "HK_SKIP_STEPS",
    "HK_SKIP_HOOK",
    "HK_SKIP_HOOKS",
    "HK_EXCLUDE",
    "HK_FILE",
)


def _env(tmp_path: Path) -> dict[str, str]:
    inherited = {
        k: v
        for k, v in os.environ.items()
        if k not in GIT_HOOK_VARS
        and k not in UNCACHED_TEST_ENV
        and not k.startswith(("DOTFILES_GATE_", "XDG_"))
    }
    return {
        **inherited,
        "HK": "0",
        "PLAN_ID": PLAN,
        # The suite fixtures replace uv with a counter. Never compete for a real gate lane.
        "DOTFILES_GATE_NO_AUTO_SLOT": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "HOME": str(tmp_path / "home"),
        "CLAUDE_CONFIG_DIR": str(tmp_path / "claude"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "XDG_RUNTIME_DIR": str(tmp_path / "runtime"),
        "XDG_CONFIG_DIRS": str(tmp_path / "config-dirs"),
        "XDG_DATA_DIRS": str(tmp_path / "data-dirs"),
    }


class Repo:
    def __init__(self, tmp_path: Path, seed: Repo | None = None) -> None:
        self.env = _env(tmp_path)
        self.origin = tmp_path / "origin.git"
        self.work = tmp_path / "work"
        if seed is not None:
            # Tests push to the bare repo as well as changing the working copy.
            shutil.copytree(seed.origin, self.origin, symlinks=True)
            shutil.copytree(seed.work, self.work, symlinks=True)
            self.git("remote", "set-url", "origin", str(self.origin))
            return
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", "main", str(self.origin)],
            check=True,
            env=self.env,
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

    def report(
        self,
        head: str,
        fix_sha: str | None,
        name: str = "stage1.md",
        *,
        file: str = "f.txt",
    ) -> str:
        findings = []
        if fix_sha:
            findings.append(
                {"id": "F1", "severity": "medium", "title": "off by one", "disposition": "fixed",
                 "sha": fix_sha, "file": file}
            )  # fmt: skip
        block = {
            "schema": "dotfiles-v2/stage1-findings/1",
            "head": head,
            "reviewer": "test",
            "research": research(),
            "verification_altitude": ALTITUDE,
            "reuse": REUSE,
            "rounds": [{"round": 1, "findings": findings}],
        }
        rel = f".planning/{PLAN}/reviews/{name}"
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

    def gate(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["python3", "-I", "-B", str(HELPER), "--repo", str(self.work), *args],
            capture_output=True, text=True, env=self.env, check=False,
        )  # fmt: skip


@pytest.fixture(scope="module")
def repo_seed(tmp_path_factory: pytest.TempPathFactory) -> Repo:
    return Repo(tmp_path_factory.mktemp("ship-history"))


@pytest.fixture
def repo(tmp_path: Path, repo_seed: Repo) -> Repo:
    return Repo(tmp_path, repo_seed)


LEARN_LINE = "- [x] post-task-learn rev-demo | no new proposals"


def seed_learn(env, root, **changes):
    state = Path(env["XDG_STATE_HOME"]) / "agy-learn"
    state.mkdir(parents=True, exist_ok=True)
    row = {
        "review_id": "rev-demo",
        "plan_id": PLAN,
        "repo_root": str(root),
        "worktree_slug": "demo",
        "timestamp_unix_ns": time.time_ns(),
        "outcome": "no_new_proposals",
        "survivor_count": 0,
        "proposal_ids": [],
    }
    with (state / "reviews.jsonl").open("a") as reviews:
        row.update(changes)
        row.setdefault(
            "plan_key", str(root / ".planning" / row["plan_id"] / "task_plan.md")
        )
        reviews.write(json.dumps(row) + "\n")


def test_learn_line_covers_all_proposals_in_this_checkout(tmp_path, monkeypatch):
    check = load_module("pr_ship_receipts").require_learn_checklist
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("PLAN_ID", "different-plan")
    (tmp_path / "mise.local.toml").write_text(f'[env]\nPLAN_ID = "{PLAN}"\n')
    view = {"commits": [{"committedDate": "2026-01-01T00:00:00Z"}]}
    seed_learn(os.environ, tmp_path, plan_id="different-plan")
    seed_learn(os.environ, tmp_path, timestamp_unix_ns=1)
    seed_learn(os.environ, tmp_path, outcome="owing_learn")
    seed_learn(os.environ, tmp_path / "another")
    with pytest.raises(ValueError, match="finished review"):
        check(tmp_path, dict(view, body=LEARN_LINE))
    seed_learn(
        os.environ,
        tmp_path,
        review_id="rev-before",
        timestamp_unix_ns=1_770_000_000_000_000_000,
    )
    seed_learn(
        os.environ,
        tmp_path,
        outcome="proposed",
        survivor_count=3,
        proposal_ids=["prop-a", "prop-b", "prop-c"],
    )
    line = "- [x] post-task-learn rev-demo | prop-a applied here | prop-b queued | prop-c declined - already fixed"
    check(tmp_path, dict(view, body=f"## Changes\r\n\r\n{line}\r\n"))
    for bad in (
        LEARN_LINE.replace("rev-demo", "rev-before"),
        LEARN_LINE,
        line.replace("prop-a applied here | ", ""),
        line.replace("prop-b", "prop-a"),
        line.replace("prop-b", "prop-other"),
        line.replace(" - already fixed", ""),
        line.replace("[x]", "[ ]"),
        f"<!--\n{line}\n-->",
        f"~~~markdown\n{line}\n~~~",
        f"{line}\n{line}",
    ):
        with pytest.raises(ValueError):
            check(tmp_path, dict(view, body=bad))
    seed_learn(os.environ, tmp_path, review_id="rev-later")
    seed_learn(os.environ, tmp_path / "another", review_id="rev-other")
    with pytest.raises(ValueError, match="missing proposal"):
        check(
            tmp_path, dict(view, body="- [x] post-task-learn rev-later | prop-b queued")
        )
    check(tmp_path, dict(view, body=line.replace("rev-demo", "rev-later")))
    seed_learn(os.environ, tmp_path, outcome="applied", survivor_count=1)
    with pytest.raises(ValueError, match="surviving proposal ID"):
        check(tmp_path, dict(view, body=line))
    (tmp_path / "agy-learn/reviews.jsonl").write_text("{")
    with pytest.raises(ValueError, match="cannot read"):
        check(tmp_path, dict(view, body=line))


def test_count_only_review_needs_a_later_complete_addendum(tmp_path, monkeypatch):
    check = load_module("pr_ship_receipts").require_learn_checklist
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("PLAN_ID", PLAN)
    view = {
        "commits": [{"committedDate": "2026-01-01T00:00:00Z"}],
        "body": "- [x] post-task-learn rev-fixed | prop-a applied here | prop-b queued",
    }
    seed_learn(os.environ, tmp_path, outcome="proposed", proposal_ids=["prop-a"])
    seed_learn(os.environ, tmp_path, outcome="applied", survivor_count=2)
    correction = dict(
        review_id="rev-fixed", outcome="applied", proposal_ids=["prop-a", "prop-b"]
    )
    seed_learn(os.environ, tmp_path / "other", **correction)
    seed_learn(
        os.environ, tmp_path, timestamp_unix_ns=1_770_000_000_000_000_000, **correction
    )
    seed_learn(os.environ, tmp_path, outcome="proposed", proposal_ids=["prop-b"])
    seed_learn(os.environ, tmp_path, review_id="rev-empty")
    with pytest.raises(ValueError, match="surviving proposal ID"):
        check(tmp_path, view)

    seed_learn(os.environ, tmp_path, **correction)
    check(tmp_path, view)
    with pytest.raises(ValueError, match="missing proposal dispositions for prop-a"):
        check(
            tmp_path,
            dict(view, body=view["body"].replace(" prop-a applied here |", "")),
        )


@pytest.mark.parametrize(
    ("source", "elapsed", "ready"),
    [
        ("missing", None, False),
        ("agy", None, True),
        ("agy-no-sha", None, False),
        ("agy-short-sha", None, False),
        ("agy-short-path", None, False),
        ("agy-legacy", None, False),
        ("agy-pending", None, False),
        ("agy-merge", None, False),
        ("agy-unreviewed", None, False),
        ("claude", None, True),
        ("shell", None, True),
        ("missing-line", None, False),
        ("existing-missing-line", None, False),
        ("stage1", None, False),
        ("stage1", 1800, False),
        ("stage1", 1801, True),
        ("no-ai", None, True),
        ("no-ai-late-failure", None, True),
    ],
)
def test_ship_creates_draft_and_promotes_only_reviewed_head(
    repo, tmp_path, source, elapsed, ready
):
    repo.env["CODEX_THREAD_ID"] = (
        ""
        if source in {"claude", "shell"} or "missing-line" in source
        else "test-codex"
    )
    repo.env["CODEX_SESSION_ID"] = ""
    head = repo.commit("README.md", "reviewed content")
    repo.plan(EMPTY_TABLE)
    if source != "missing" and not source.startswith("no-ai"):
        report = Path(repo.report(head, None))
        if source.startswith("agy"):
            suffix = head[:8] if source in {"agy-short-path", "agy-legacy"} else head
            pool_report = report.with_name(f"agy-stage1-{suffix}.md")
            (repo.work / report).rename(repo.work / pool_report)
            report = pool_report
            if source != "agy-pending":
                queue = Path(repo.env["HOME"]) / "dev/tmp/agy-review-queue"
                queue.mkdir(parents=True)
                (queue / f"demo-{head[:8]}.result.json").write_text(
                    json.dumps(
                        {
                            "verdict": "PASS",
                            **(
                                {}
                                if source in {"agy-no-sha", "agy-legacy"}
                                else {
                                    "sha": head[:8]
                                    if source == "agy-short-sha"
                                    else head
                                }
                            ),
                            "report": str(repo.work / report),
                        }
                    )
                )
        if source in {"agy-merge", "agy-unreviewed"}:
            reviewed = head
            if source == "agy-merge":
                repo.git("switch", "main")
                repo.commit("base.txt", "upstream change")
                repo.git("push", "origin", "main")
                repo.git("switch", "wt/demo")
                repo.git("merge", "--no-edit", "origin/main")
                head = repo.git("rev-parse", "HEAD")
            else:
                head = repo.commit("README.md", "unreviewed change")
            path = repo.work / report
            path.write_text(path.read_text().replace(reviewed, head))
        summary = (
            "round 1 clean"
            if elapsed is None
            else f"review:stage1 fallback: agy request unclaimed for {elapsed} seconds"
        )
        repo.guard("--record", "--review-report", str(report), "--summary", summary)
    # tasks/pr/ship runs the pre-push reviewers from PATH; stubs keep the test from starting a billed live review.
    started = tmp_path / "reviewers.log"
    for reviewer in ("codex", "claude"):
        (tmp_path / reviewer).write_text(
            f'#!/bin/sh\necho x >> "{started}"\nexit 1\n', encoding="utf-8"
        )
        (tmp_path / reviewer).chmod(0o755)
    calls = tmp_path / "gh.log"
    gh = tmp_path / "gh"
    if not source.startswith("no-ai"):
        seed_learn(repo.env, repo.work)
    view = {
        "state": "OPEN",
        "commits": [{"committedDate": "2026-01-01T00:00:00Z"}],
        "body": ""
        if "missing-line" in source or source.startswith("no-ai")
        else LEARN_LINE,
        "headRefName": "wt/demo",
        "headRefOid": head,
        "baseRefName": "main",
        "autoMergeRequest": None,
        "isDraft": source != "existing-missing-line",
        "isCrossRepository": False,
        "url": "https://github.com/org/repo/pull/9",
        "comments": [],
    }
    said = tmp_path / "comment.md"
    gh.write_text(
        "#!/bin/sh\n"
        + f'echo "$*" >> "{calls}"\n'
        + f'if [ "$2" = comment ]; then cat > "{said}"; fi\n'
        + f"""if [ "$2" = view ]; then echo '{json.dumps(view)}'; fi\n"""
    )
    gh.chmod(0o755)
    shipkit = tmp_path / "shipkit"
    shipkit.write_text("""#!/bin/sh
set -eu
if [ "$3" = --help ]; then echo --allow-docs-only-skips; exit 0; fi
gh pr create -R org/repo --base main --head wt/demo --title test --body-file body
gh pr view 9 -R org/repo --json state,url,headRefName,baseRefName,headRefOid,autoMergeRequest
echo READY
""")
    if source == "no-ai-late-failure":
        shipkit.write_text(shipkit.read_text() + "exit 5\n")
        repo.git("update-ref", "refs/remotes/origin/wt/demo", head)
    shipkit.chmod(0o755)
    result = subprocess.run(
        [str(ROOT / "tasks/pr/ship")],
        cwd=repo.work,
        env={
            **repo.env,
            "CLAUDECODE": "1" if source == "claude" else "",
            "PATH": f"{tmp_path}:{repo.env['PATH']}",
            "DOTFILES_SHIPKIT_BIN": str(shipkit),
            **({"usage_no_ai": "quota is empty"} if source.startswith("no-ai") else {}),
        },
        text=True,
        capture_output=True,
    )
    commands = calls.read_text().splitlines()
    if "missing-line" in source:
        assert "post-task-learn" in result.stderr and "READY" not in result.stdout
    assert started.exists() is not source.startswith("no-ai")
    if ready:
        origin = repo.git("remote", "get-url", "origin")
        assert commands.pop() == f"pr comment wt/demo -R {origin} --body-file -"
        assert commands.pop().startswith(f"pr view wt/demo -R {origin} ")
        note = said.read_text()
        assert head in note and "**Not reviewed" in note
        assert note.endswith(": quota is empty\n") is source.startswith("no-ai")
    assert commands[0].startswith("pr create ") and "--draft" in commands[0].split()
    assert commands[1].startswith("pr view ")
    assert commands[2:] == (["pr ready 9 -R org/repo"] if ready else [])
    late = 5 if source == "no-ai-late-failure" else 0
    assert result.returncode == (late if ready else 4), result.stderr


def test_ship_stops_for_a_blocker_and_for_no_other_review_result(repo, tmp_path):
    from fake_reviewers import install

    repo.env.update(CODEX_THREAD_ID="", CODEX_SESSION_ID="")
    repo.env["CODEX_HOME"] = str(tmp_path / "codex-home")
    profiles = ROOT / "unix/home/.config/mise/assets/codex/profiles"
    (tmp_path / "codex-home").mkdir()
    shutil.copy(profiles / "prepush.config.toml", tmp_path / "codex-home")
    head = repo.commit("a.py", "print(2)\n")
    repo.plan(EMPTY_TABLE)
    report = repo.report(head, None)
    repo.guard("--record", "--review-report", report, "--summary", "clean")
    store = repo.work / ".git/prepush-review"
    store.mkdir()
    stale = store / f"no-ai-{head}.json"
    stale.write_text(json.dumps({"commit": head, "reason": "quota is empty"}))
    pushed = tmp_path / "pushed"
    shipkit = tmp_path / "shipkit"
    shipkit.write_text(
        '#!/bin/sh\n[ "$3" = --help ] && exec echo --allow-docs-only-skips\n'
        f'echo "gate=${{DOTFILES_PREPUSH_REVIEW:-off}}" > "{pushed}"\n'
    )
    shipkit.chmod(0o755)
    blocker = {"findings": [[1, "BLOCKER: Deletes the settings", 1]]}
    install(tmp_path / "ai", codex=[{"damage": "limit"}], claude=[blocker])

    def ship(**env: str) -> tuple[int, str, str]:
        pushed.unlink(missing_ok=True)
        path = f"{tmp_path}/ai/codex:{tmp_path}/ai/claude:{repo.env['PATH']}"
        done = subprocess.run(
            [str(ROOT / "tasks/pr/ship")],
            cwd=repo.work,
            env={**repo.env, "PATH": path, "DOTFILES_SHIPKIT_BIN": str(shipkit), **env},
            text=True,
            capture_output=True,
            timeout=120,
        )
        went = pushed.read_text().strip() if pushed.exists() else "stopped"
        return done.returncode, went, done.stderr

    assert ship()[:2] == (3, "stopped")
    assert not stale.exists()  # this ship reviews the commit, so the old waiver is gone
    # The answer cannot be saved, so the step breaks: the blocker is still open.
    store.chmod(0o500)
    rc, went, err = ship(usage_blocker_answer="--force is meant")
    store.chmod(0o755)
    assert (rc, went) == (3, "stopped")
    assert "PermissionError" in err and "STOPPED by 1 blocker" in err
    assert ship(usage_blocker_answer="--force is meant")[1] == "gate=1"
    # A review step that breaks: no receipt can be written. A blocker stops all the same.
    (receipt,) = store.glob("*.json")
    receipt.unlink()
    receipt.mkdir()
    assert ship()[:2] == (3, "stopped")
    install(tmp_path / "ai")
    _, went, err = ship()
    assert went == "gate=off" and "the review step failed (exit 1)" in err
    # An AI left out by hand (#1935): a refusal stops before the push; the name and the reason get to the receipt.
    receipt.rmdir()
    for bad in ("", "claude why"):
        assert ship(usage_without=bad)[:2] == (3, "stopped")
    both = ship(usage_without="codex why", usage_no_ai="quota is empty")
    assert both[:2] == (1, "stopped") and "cannot go with it" in both[2]
    assert not stale.exists()  # refused before the waiver is written
    assert ship(usage_without="codex 'it'\\''s \"stopped\"'")[1] == "gate=1"
    (rnd,) = json.loads(receipt.read_text())["rounds"]
    assert [(p["ai"], p["ok"]) for p in rnd["passes"]] == [
        ("codex", False),
        ("claude", True),
    ]
    assert rnd["passes"][0]["reason"] == 'left out (it\'s "stopped")'


@pytest.mark.parametrize(
    ("depleted", "engine", "record_head", "accepted"),
    [
        ({"agy": "2026-12-03T22:50:00Z"}, "codex", "current", True),
        ({"codex": None}, "agy", "current", True),
        ({"agy": None, "codex": None}, "claude", "current", True),
        ({"agy": None}, "claude", "current", False),
        ({"codex": None}, "codex", "current", False),
        ({"agy": None}, "codex", "stale", False),
        ({"agy": None}, "unspecified", "current", False),
        ({"agy": "unknown"}, "codex", "current", False),
        ({}, "claude", "current", False),
    ],
)
def test_promotion_checks_depletion_record_and_review_engine(
    repo, depleted, engine, record_head, accepted
):
    head = repo.commit("README.md", "reviewed")
    repo.plan(EMPTY_TABLE)
    report = repo.report(head, None)
    path = repo.work / report
    path.write_text(
        path.read_text().replace('"reviewer": "test"', f'"reviewer": "{engine}"')
    )
    repo.guard("--record", "--review-report", report, "--summary", "quota reroute")
    queue = Path(repo.env["HOME"]) / "dev/tmp/agy-review-queue"
    queue.mkdir(parents=True)
    (queue / f"demo-{head[:8]}.result.json").write_text(
        json.dumps(
            {
                "sha": head if record_head == "current" else "0" * 40,
                "verdict": "REROUTED",
                "reason": "quota-depleted",
                "depleted": depleted,
            }
        )
    )
    repo.env["CODEX_THREAD_ID"] = "test-codex"
    result = repo.gate("--draft-receipt")
    assert result.returncode == (0 if accepted else 4), result.stderr


@pytest.mark.parametrize("route", ["timeout", "quota"])
@pytest.mark.parametrize("damage", ["none", "digest", "missing", "provenance"])
def test_merge_revalidates_fallback_receipt(repo, route, damage):
    head = repo.commit("README.md", "reviewed")
    repo.plan(EMPTY_TABLE)
    report = repo.report(head, None)
    path = repo.work / report
    path.write_text(
        path.read_text().replace('"reviewer": "test"', '"reviewer": "codex"')
    )
    repo.env["CODEX_THREAD_ID"] = "requester"
    summary = "independent review"
    if route == "timeout":
        elapsed = 1800 if damage == "provenance" else 1801
        summary = f"review:stage1 fallback: agy request unclaimed for {elapsed} seconds"
    else:
        # A fallback reviewer can record the verdict from a separate shell.
        repo.env.pop("CODEX_THREAD_ID")
        repo.env.pop("CODEX_SESSION_ID", None)
        queue = Path(repo.env["HOME"]) / "dev/tmp/agy-review-queue"
        queue.mkdir(parents=True)
        reroute = queue / f"demo-{head[:8]}.result.json"
        reroute.write_text(
            json.dumps(
                {
                    "sha": head,
                    "verdict": "REROUTED",
                    "reason": "quota-depleted",
                    "depleted": {"agy": None},
                }
            )
        )
    repo.guard("--record", "--review-report", report, "--summary", summary)
    if damage == "digest":
        path.write_text(path.read_text() + "changed after recording")
    elif damage == "missing":
        path.unlink()
    # The merger can be running outside the requesting harness.
    elif route == "quota" and damage == "provenance":
        reroute.unlink()
    repo.env.pop("CODEX_THREAD_ID", None)
    repo.env.pop("CODEX_SESSION_ID", None)
    result = repo.gate("--merge-receipt", head)
    assert result.returncode == (0 if damage == "none" else 4), result.stderr


@pytest.mark.parametrize("change", ["missing", "changed"])
def test_merge_requires_quota_record_accepted_at_promotion(repo, tmp_path, change):
    head = repo.commit("README.md", "reviewed")
    repo.plan(EMPTY_TABLE)
    report = repo.report(head, None)
    path = repo.work / report
    path.write_text(
        path.read_text().replace('"reviewer": "test"', '"reviewer": "codex"')
    )
    repo.env.pop("CODEX_THREAD_ID", None)
    repo.env.pop("CODEX_SESSION_ID", None)
    repo.guard("--record", "--review-report", report, "--summary", "independent review")
    queue = Path(repo.env["HOME"]) / "dev/tmp/agy-review-queue"
    queue.mkdir(parents=True)
    reroute = queue / f"demo-{head[:8]}.result.json"
    reroute.write_text(
        json.dumps(
            {
                "verdict": "REROUTED",
                "sha": head,
                "reason": "quota-depleted",
                "depleted": {"agy": None},
            }
        )
    )
    assert repo.gate("--draft-receipt").returncode == 0
    assert repo.gate("--merge-receipt", head).returncode == 0
    # This docs-only PR has Stage 1 alone. Bind the reroute to the original
    # review even after a necessary main merge, at promotion and at finish.
    _push_main_ahead(repo, tmp_path)
    repo.git("merge", "-q", "-m", "merge main", "origin/main")
    head = repo.git("rev-parse", "HEAD")
    assert repo.gate("--draft-receipt").returncode == 0
    assert repo.gate("--merge-receipt", head).returncode == 0
    if change == "missing":
        reroute.unlink()
    else:
        reroute.write_text(
            reroute.read_text().replace("null", '"2026-12-08T10:14:03Z"')
        )
    assert repo.gate("--merge-receipt", head).returncode == 4


def test_legacy_independent_named_engine_receipt_can_promote_and_merge(repo):
    head = repo.commit("README.md", "reviewed")
    repo.plan(EMPTY_TABLE)
    report = repo.report(head, None)
    path = repo.work / report
    path.write_text(
        path.read_text().replace('"reviewer": "test"', '"reviewer": "claude"')
    )
    repo.env.pop("CODEX_THREAD_ID", None)
    repo.env.pop("CODEX_SESSION_ID", None)
    repo.guard("--record", "--review-report", report, "--summary", "independent review")
    ledger = repo.work / ".git/agy-code-review-receipt.json"
    data = json.loads(ledger.read_text())
    del data["receipts"][head]["review_report"]["pool_requested"]
    ledger.write_text(json.dumps(data))
    assert repo.gate("--draft-receipt").returncode == 0
    assert repo.gate("--merge-receipt", head).returncode == 0


@pytest.fixture
def gate_tools(repo: Repo, tmp_path: Path):
    tools = tmp_path / "tools"
    tools.mkdir()
    hk = tools / "hk"
    hk.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$PWD" >> "$HK_CWD_LOG"\n'
        'case " $* " in\n'
        '  *" config get exclude --json "*) printf "%s\\n" "${HK_EXCLUDES:-[]}" ;;\n'
        '  *" config get skip_hooks --json "*) printf "%s\\n" "${HK_SKIP_HOOKS_JSON:-[]}" ;;\n'
        '  *" --plan "*) if [ -n "$HK_MUTATE_ON_PLAN" ]; then printf changed > "$HK_MUTATE_ON_PLAN"; fi; cat "$HK_PLAN_FIXTURE" ;;\n'
        '  *) cat "$JUNIT_FIXTURE" > "$4" ;;\n'
        "esac\n"
    )
    doctor = tools / "mise"
    doctor.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$PWD" >> "$DOCTOR_CWD_LOG"\n'
        'test "$DOTFILES_DOCTOR_SCOPE" = repo && test "$DOCTOR_RESULT" = pass\n'
    )
    for tool in (hk, doctor):
        tool.chmod(0o755)
    junit = tmp_path / "hk-fixture.xml"
    plan = tmp_path / "hk-plan.json"
    env_plan = {
        "hook": "check",
        "runType": "check",
        "steps": [
            {"name": "ruff", "status": "included", "reasons": []},
            {"name": "pytest", "status": "included", "reasons": []},
        ],
    }
    plan.write_text(json.dumps(env_plan))
    env = {
        **repo.env,
        "PATH": f"{tools}:{repo.env['PATH']}",
        "JUNIT_FIXTURE": str(junit),
        "HK_PLAN_FIXTURE": str(plan),
        "HK_EXCLUDES": "[]",
        "HK_CWD_LOG": str(tmp_path / "hk-cwd"),
        "DOCTOR_CWD_LOG": str(tmp_path / "doctor-cwd"),
        "DOCTOR_RESULT": "fail",
        "CI": "",
    }
    env.pop("HK")
    script = str(ROOT / "tasks/py/local_gate_receipt.py")

    def run(mode: str, refs: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["python3", "-I", "-B", script, mode],
            cwd=repo.work,
            env=env,
            text=True,
            capture_output=True,
            input=refs,
            check=False,
        )

    def call(mode: str, refs: str = "") -> int:
        # Exercise the real entry point without a fresh interpreter per status check.
        # Keep suite (which can exec) and diagnostics in their own processes.
        if mode not in {"run", "check", "push"}:
            return run(mode, refs).returncode
        with (
            chdir(repo.work),
            patch.dict(os.environ, env, clear=True),
            patch.object(sys, "argv", [script, mode]),
            patch.object(sys, "stdin", StringIO(refs)),
            pytest.raises(SystemExit) as stopped,
        ):
            runpy.run_path(script, run_name="__main__")
        code = stopped.value.code
        if isinstance(code, int):
            return code
        return 0 if code is None else 1  # sys.exit("diagnostic") exits with 1.

    uv = tools / "uv"
    count = tmp_path / "pytest-runs"
    env["SUITE_LOG"] = str(count)
    uv.write_text(
        '#!/bin/sh\ntest -z "$DOTFILES_PR_BASE$SHIPKIT_BASE" || exit 9\necho run >> "$SUITE_LOG"\n'
    )
    uv.chmod(0o755)
    return run, call, env, count, junit, plan, env_plan, tools


def test_sanctioned_preflight_requires_learning_even_without_local_gates(
    repo, monkeypatch, capsys
):
    proof = load_module("pr_ship_receipts")
    repo.commit(".mode", "autonomous\n")
    monkeypatch.setenv("PLAN_ID", PLAN)
    monkeypatch.setenv("XDG_STATE_HOME", repo.env["XDG_STATE_HOME"])
    monkeypatch.setattr(sys, "argv", [str(HELPER), "--repo", str(repo.work)])
    monkeypatch.setattr(proof, "worktree_plan_error", lambda root: None)
    # A previous owner run on this head cannot stand in for the agent's review.
    monkeypatch.setattr(proof, "_no_ai_waiver", lambda common, head: True)
    assert proof.main() == 1
    assert "post-task-learn" in capsys.readouterr().err
    seed_learn(repo.env, repo.work)
    assert proof.main() == 0


def test_learning_preflight_with_only_origin_master(repo, monkeypatch):
    proof = load_module("pr_ship_receipts")
    monkeypatch.setenv("PLAN_ID", PLAN)
    monkeypatch.setenv("XDG_STATE_HOME", repo.env["XDG_STATE_HOME"])
    repo.git("update-ref", "refs/remotes/origin/master", "HEAD")
    repo.git("update-ref", "-d", "refs/remotes/origin/main")
    repo.commit("work", "change")
    seed_learn(repo.env, repo.work)
    proof.require_gate_review(repo.work, "main")
    with pytest.raises(ValueError, match="wt/missing"):
        proof.require_gate_review(repo.work, "wt/missing")


@pytest.mark.parametrize("mode", ["run", "remote"])
def test_sanctioned_gate_reads_exported_checker(repo, gate_tools, tmp_path, mode):
    run, _, env, count, *_ = gate_tools
    repo.commit(".mode", "autonomous\n")
    export = tmp_path / "export"
    helpers = export / "tasks/py"
    helpers.mkdir(parents=True)
    (helpers / "pr_ship_receipts.py").write_text(
        "def worktree_plan_error(root): return None\n"
        'def require_gate_review(root, base): raise ValueError("from trusted export")\n'
    )
    env["DOTFILES_TRUSTED_ROOT"] = str(export)
    refused = run(mode)
    assert refused.returncode == 1 and "from trusted export" in refused.stderr
    assert not count.exists()


@pytest.mark.parametrize("mode", ["run", "remote"])
def test_sanctioned_gate_with_legacy_export_only_reuses_exact_receipt(
    repo, gate_tools, tmp_path, mode
):
    run, _, env, count, *_ = gate_tools
    head = repo.commit(".mode", "autonomous\n")
    export = tmp_path / "export"
    helpers = export / "tasks/py"
    helpers.mkdir(parents=True)
    # The previous origin/main exports gate_source but neither learning function.
    (helpers / "pr_ship_receipts.py").write_text(
        f"import runpy\ngate_source = runpy.run_path({str(HELPER)!r})['gate_source']\n"
    )
    env["DOTFILES_TRUSTED_ROOT"] = str(export)
    receipt = repo.work / ".git/dotfiles-local-gates-v2"
    receipt.write_text(repo.git("rev-parse", "HEAD^") + "\n")
    refused = run(mode)
    assert refused.returncode == 1 and "mise run pr:ship-gates" in refused.stderr
    assert "Traceback" not in refused.stderr
    receipt.write_text(head + "\n")
    assert run(mode).returncode == 0
    env["HK_SKIP_STEP"] = "pytest"
    assert run(mode).returncode != 0
    assert not count.exists()


def test_learning_preflight_uses_the_target_branch(repo, monkeypatch):
    proof = load_module("pr_ship_receipts")
    monkeypatch.setenv("PLAN_ID", PLAN)
    monkeypatch.setenv("XDG_STATE_HOME", repo.env["XDG_STATE_HOME"])
    repo.commit("work", "reviewed")
    seed_learn(repo.env, repo.work, timestamp_unix_ns=1)
    seed_learn(repo.env, repo.work / "another")
    with pytest.raises(ValueError, match="finished review"):
        proof.require_gate_review(repo.work, "main")
    stamp = int(repo.git("log", "-1", "--format=%ct")) * 1_000_000_000
    seed_learn(repo.env, repo.work, timestamp_unix_ns=stamp)
    for base in ("main", "origin/main", "refs/remotes/origin/main"):
        proof.require_gate_review(repo.work, base)
    repo.git("update-ref", "refs/remotes/origin/wt/parent", "HEAD")
    with pytest.raises(ValueError, match="need a commit"):
        proof.require_gate_review(repo.work, "wt/parent")


@pytest.mark.parametrize("mode", ["run", "remote"])
def test_missing_worktree_plan_stops_before_local_or_remote_gates(
    repo, gate_tools, mode
):
    run, _, _, count, *_ = gate_tools
    repo.commit(".mode", "autonomous\n")
    refused = run(mode)
    assert refused.returncode == 1 and "plan" in refused.stderr.lower(), refused.stderr
    assert not count.exists()


@pytest.mark.parametrize("mode", ["check", "push", "run"])
def test_empty_hk_plan_cannot_reuse_local_gates(repo, gate_tools, mode):
    run, _, _, _, _, plan, env_plan, _ = gate_tools
    head = repo.git("rev-parse", "HEAD")
    (repo.work / ".git/dotfiles-local-gates-v2").write_text(head + "\n")
    refs = f"refs/heads/demo {head} refs/heads/demo {head}\n"
    env_plan["steps"][0].update(
        status="skipped", reasons=[{"kind": "condition_true"}, {"kind": "no_files"}]
    )
    plan.write_text(json.dumps(env_plan))
    assert run(mode, refs).returncode == 0

    plan.write_text(json.dumps({**env_plan, "steps": []}))
    refused = run(mode, refs)
    assert refused.returncode != 0
    assert "hk check --all --plan --json" in refused.stderr


def test_unreadable_hk_plan_names_the_diagnostic(repo, gate_tools):
    _, _, env, _, _, plan, env_plan, _ = gate_tools
    validate = load_module("local_gate_receipt").validate_hk_plan
    ruff, suite = env_plan["steps"]
    invalid_steps = [
        None,
        [ruff],
        [suite, suite],
        [suite, None],
        [suite, dict(ruff, name=" ")],
        [suite, dict(ruff, status="unknown")],
        [suite, dict(ruff, reasons=None)],
        [suite, dict(ruff, status="skipped", reasons=[])],
        [suite, dict(ruff, status="skipped", reasons=[{"kind": []}])],
        [suite, dict(ruff, status="skipped", reasons=[{"kind": "unknown"}])],
        [suite, dict(ruff, reasons=[{"kind": "config_exclude"}])],
    ]
    for payload in [b"{", b"\xff", b"null", b"{}"] + [
        json.dumps({**env_plan, "steps": steps}).encode() for steps in invalid_steps
    ]:
        plan.write_bytes(payload)
        with pytest.raises(SystemExit, match="hk check --all --plan --json"):
            validate(env, repo.work)
    plan.unlink()  # The plan command itself fails.
    with pytest.raises(SystemExit, match="hk check --all --plan --json"):
        validate(env, repo.work)


def test_local_gates_require_full_pytest_doctor_and_clean_exact_commit(
    repo: Repo, tmp_path: Path, gate_tools
) -> None:
    run, call, env, count, junit, plan, env_plan, tools = gate_tools
    assert call("suite") == 0 and call("suite") == 0
    assert count.read_text().splitlines() == ["run"]
    assert call("check") != 0
    env["PYTEST_ADDOPTS"] = "-k selected"
    assert call("suite") == 0
    env.pop("PYTEST_ADDOPTS")
    assert count.read_text().splitlines() == ["run", "run"]
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    assert call("suite") == 0
    env.pop("PYTEST_DISABLE_PLUGIN_AUTOLOAD")
    assert count.read_text().splitlines() == ["run", "run", "run"]

    case = '<testsuite><testcase name="pytest" classname="hk.check">{}</testcase></testsuite>'
    junit.write_text(case.format("<skipped/>"))
    assert call("run") != 0 and call("check") != 0
    junit.write_text(case.format(""))
    assert call("run") != 0 and call("check") != 0
    skipped_plan = {
        **env_plan,
        "steps": [
            {
                "name": "ruff",
                "status": "skipped",
                "reasons": [
                    {
                        "kind": "config_exclude",
                        "detail": "disabled via skip configuration",
                    }
                ],
            },
            {"name": "pytest", "status": "included", "reasons": []},
        ],
    }
    env["DOCTOR_RESULT"] = "pass"
    plan.write_text(json.dumps(skipped_plan))
    excluded_plan = run("run")
    assert excluded_plan.returncode != 0
    assert "hk plan excludes required checks ruff" in excluded_plan.stderr
    assert call("check") != 0
    plan.write_text(json.dumps(env_plan))
    plan.write_text(
        json.dumps(
            {
                **env_plan,
                "steps": [
                    {
                        "name": "ruff",
                        "status": "skipped",
                        "reasons": [
                            {"kind": "condition_false", "detail": "not applicable"}
                        ],
                    },
                    env_plan["steps"][1],
                ],
            }
        )
    )
    # hk's ordinary condition-based skip is intentional and must remain eligible.
    assert call("run") == 0 and call("check") == 0
    assert set(Path(env["HK_CWD_LOG"]).read_text().splitlines()) == {str(repo.work)}
    assert set(Path(env["DOCTOR_CWD_LOG"]).read_text().splitlines()) == {str(repo.work)}
    plan.write_text(json.dumps(env_plan))
    gates_receipt = Path(
        repo.git(
            "rev-parse",
            "--path-format=absolute",
            "--git-path",
            "dotfiles-local-gates-v2",
        )
    )
    mutation = repo.work / "changed-during-plan.txt"
    env["HK_MUTATE_ON_PLAN"] = str(mutation)
    changed_during_plan = subprocess.run(
        [
            "python3",
            "-I",
            "-B",
            str(ROOT / "tasks/py/local_gate_receipt.py"),
            "run",
        ],
        cwd=repo.work,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert changed_during_plan.returncode != 0
    assert "Worktree or HEAD changed" in changed_during_plan.stderr
    assert mutation.exists()
    mutation.unlink()
    env.pop("HK_MUTATE_ON_PLAN")
    gates_receipt.unlink()
    env["HK_SKIP_STEPS"] = "ruff"
    assert call("run") != 0 and call("check") != 0
    env.pop("HK_SKIP_STEPS")
    assert call("run") == 0 and call("check") == 0
    env["DOCTOR_RESULT"] = "fail"
    assert call("run") == 0
    head = repo.git("rev-parse", "HEAD")
    assert call("push", f"refs/heads/demo {head} refs/heads/demo {head}\n") == 0
    assert call("push", "") != 0 and call("push", "malformed\n") != 0

    # Effective file exclusions invalidate receipts even when hk still lists each step as included.
    env["HK_EXCLUDES"] = '["one.py"]'
    excluded_files = run("run")
    assert excluded_files.returncode != 0
    assert "effective exclude setting filters files" in excluded_files.stderr
    assert call("check") != 0
    assert call("push", f"refs/heads/demo {head} refs/heads/demo {head}\n") != 0
    env["HK_EXCLUDES"] = "[]"

    # A doctor-rejected ignored override added after qualification cannot reuse the cached receipt.
    (repo.work / ".git/info/exclude").write_text("hk.local.pkl\n")
    (repo.work / "hk.local.pkl").write_text("local override\n")
    assert repo.git("status", "--porcelain") == ""
    shadowed = run("run")
    assert shadowed.returncode != 0
    assert "hk.local.pkl overrides hk.pkl" in shadowed.stderr
    assert call("check") != 0
    assert call("push", f"refs/heads/demo {head} refs/heads/demo {head}\n") != 0
    (repo.work / "hk.local.pkl").unlink()
    assert call("check") == 0

    user_hk = tmp_path / "user-hk.json"
    pkl = tools / "pkl"
    pkl.write_text('#!/bin/sh\ncat "$HK_USER_CONFIG_RESULT"\n')
    pkl.chmod(0o755)
    user_config_dir = Path(repo.env["HOME"]) / "hk-config"
    user_config_dir.mkdir(parents=True)
    (user_config_dir / "config.pkl").write_text("fixture\n")
    env["HK_CONFIG_DIR"] = str(user_config_dir)
    env["HK_USER_CONFIG_RESULT"] = str(user_hk)
    for config, expected in (
        ('{"env":{"UNSAFE":"1"}}', "sets env"),
        ('{"defaults":{"exclude":"one.py"}}', "sets defaults"),
    ):
        user_hk.write_text(config)
        invalidated = run("check")
        assert invalidated.returncode != 0
        assert expected in invalidated.stderr
    assert call("push", f"refs/heads/demo {head} refs/heads/demo {head}\n") != 0
    (user_config_dir / "config.pkl").unlink()
    env.pop("HK_CONFIG_DIR")
    env.pop("HK_USER_CONFIG_RESULT")
    assert call("check") == 0

    # The whole check hook, hidden index flags and shadowing local files invalidate every reuse path.
    env["HK_SKIP_HOOKS_JSON"] = '["check"]'
    disabled_hook = run("run")
    assert disabled_hook.returncode != 0
    assert "skip_hooks" in disabled_hook.stderr
    assert call("check") != 0
    env["HK_SKIP_HOOKS_JSON"] = "[]"
    assert call("check") == 0
    repo.git("update-index", "--assume-unchanged", "README.md")
    assert call("check") != 0 and call("suite") == 0
    assert "hidden from status" in run("run").stderr
    repo.git("update-index", "--no-assume-unchanged", "README.md")
    assert call("check") == 0
    (repo.work / "mise.local.toml").write_text('[doctor.checks.shadow]\nrun = "true"\n')
    assert repo.git("status", "--porcelain", "--ignored").count("mise.local.toml") == 1
    (repo.work / ".git/info/exclude").write_text("hk.local.pkl\nmise.local.toml\n")
    assert call("check") != 0
    (repo.work / "mise.local.toml").write_text('[tasks.shadow]\nrun = "true"\n')
    assert call("check") != 0
    (repo.work / "mise.local.toml").write_text('[env]\nPLAN_ID = "demo-plan"\n')
    assert call("check") == 0
    (repo.work / "mise.local.toml").unlink()
    runs_before = len(count.read_text().splitlines())
    for ignored in ("pytest.ini", "conftest.py"):
        (repo.work / ".git/info/exclude").write_text(f"hk.local.pkl\n{ignored}\n")
        (repo.work / ignored).write_text("[pytest]\naddopts = -k nothing\n")
        gates_receipt.with_name("dotfiles-local-pytest-v2").unlink(missing_ok=True)
        assert call("suite") == 0 and call("suite") == 0
        (repo.work / ignored).unlink()
    assert len(count.read_text().splitlines()) == runs_before + 4
    gates_receipt.with_name("dotfiles-local-pytest-v2").unlink(missing_ok=True)
    env["UV_ENV_FILE"] = str(tmp_path / "uv.env")
    assert call("suite") == 0 and call("suite") == 0
    assert len(count.read_text().splitlines()) == runs_before + 6
    env.pop("UV_ENV_FILE")
    other = tmp_path / "other-checkout"
    other.mkdir()
    repo.git("-C", str(other), "init", "-q")
    env["GIT_DIR"] = str(other / ".git")
    env["GIT_WORK_TREE"] = str(other)
    assert (
        call("check") == 0
    )  # callback binds to its working directory, not the caller's Git variables
    env.pop("GIT_DIR")
    env.pop("GIT_WORK_TREE")

    env["CI"] = "true"
    assert call("check") != 0
    env["CI"] = ""
    assert call("check") == 0
    untracked = repo.work / "new-untracked.txt"
    untracked.write_text("untracked\n")
    assert call("check") != 0
    untracked.unlink()
    assert call("check") == 0
    repo.commit("new-head.txt", "new head\n")
    assert call("check") != 0


def test_focused_gates_run_the_fitting_tests_and_never_the_full_receipt(
    repo: Repo, tmp_path: Path, gate_tools
) -> None:
    run, call, env, count, junit, _, _, tools = gate_tools
    scope = load_module("pytest_scope")
    env["DOCTOR_RESULT"] = "pass"
    junit.write_text(
        '<testsuite><testcase name="pytest" classname="hk.check"/></testsuite>'
    )
    # Let the hk stand-in run the real pytest step, and record what pytest was asked to run.
    (tools / "hk").rename(tools / "hk-answers")
    (tools / "hk").write_text(
        "#!/bin/sh\n"
        'case " $* " in *" --junit-xml "*) '
        f'python3 -I -B "{ROOT}/tasks/py/local_gate_receipt.py" suite || exit 1 ;; esac\n'
        'exec hk-answers "$@"\n'
    )
    (tools / "hk").chmod(0o755)
    (tools / "uv").write_text(
        '#!/bin/sh\ntest -z "$DOTFILES_PYTEST_BASIS$DOTFILES_GATE_FULL" || exit 9\n'
        'echo "$*" >> "$SUITE_LOG"\n'
        'case " $* " in\n'
        '  *" -m macos_host --collect-only "*) echo tests/test_two.py::test_mac ;;\n'
        '  *" -m macos_host "*) for last; do :; done\n'
        '    echo "<testsuite><testcase name=\'test_mac\'>$MAC_CASE</testcase></testsuite>" > "$last" ;;\n'
        'esac\nexit "${UV_RC:-0}"\n'
    )
    fitting, other = "tests/test_one.py", "tests/test_two.py"
    for name in (*scope.GUEST, scope.CI_PROOF, fitting, other):
        path = repo.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("one.py\n" if name == fitting else "\n")
        repo.git("add", name)
    repo.git("commit", "-q", "-m", "tests")
    repo.git("push", "-q", "origin", "HEAD:main")
    head = repo.commit("one.py", "changed\n")
    git_dir = repo.work / ".git"
    full = [git_dir / f"dotfiles-local-{leg}-v2" for leg in ("gates", "pytest")]
    focused = [git_dir / scope.GATES_RECEIPT, git_dir / scope.SUITE_RECEIPT]

    env["UV_RC"] = "1"
    assert call("run") != 0 and call("check") != 0
    assert not any(path.exists() for path in full + focused)
    env["UV_RC"] = "0"
    count.unlink()

    # Exercise automatic admission on the resolved modules. A request for
    # a full lock would fail because its directory is an ordinary file.
    env.update(
        DOTFILES_GATE_NO_AUTO_SLOT="0",
        DOTFILES_GATE_TEST_HOOKS="1",
        DOTFILES_GATE_SLOTS_DIR=str(tmp_path / "lanes"),
        DOTFILES_GATE_FULL_DIR=str(junit),
        DOTFILES_GATE_MAX_WAIT="0",
        DOTFILES_GATE_PSI_CPU="1",
        DOTFILES_GATE_PSI_MEM="1",
        DOTFILES_GATE_MEM_AVAILABLE="50",
        DOTFILES_GATE_DISK_USED="10",
        DOTFILES_GATE_MEMPRESSURE="1",
        DOTFILES_GATE_CPU_AVAILABLE="50",
    )
    passed = run("run")
    env["DOTFILES_GATE_NO_AUTO_SLOT"] = "1"
    assert passed.returncode == 0, passed.stderr
    fits = f"1 modules fit the change, {len(scope.GUEST)} always run here"
    assert fits in passed.stdout
    assert f"focused pytest and repo doctor passed for {head}" in passed.stdout
    ran = count.read_text().split()
    assert {word for word in ran if word.startswith("tests/")} == {
        *scope.GUEST,
        fitting,
    }
    assert all(path.exists() for path in focused)
    assert not any(path.exists() for path in full)

    assert call("run") == 0 and call("check") == 0
    # On a real Mac the Mac-only leg calls pytest too.
    runs = [x for x in count.read_text().splitlines() if "-m macos_host" not in x]
    assert len(runs) == 1
    task, main = "refs/heads/wt/demo", "refs/heads/main"
    assert call("push", f"{task} {head} {task} {'0' * 40}\n") == 0
    assert call("push", f"{task} {head} {main} {'0' * 40}\n") != 0
    env["DOTFILES_PR_BASE"] = "wt/other"
    assert call("check") != 0
    env.pop("DOTFILES_PR_BASE")

    # CI has no Mac: there a focused run also owes the Mac-only tests, and their failure leaves no receipt.
    script = ROOT / "tasks/py/local_gate_receipt.py"
    as_mac = (
        "import runpy, sys; sys.platform = 'darwin'; "
        f"sys.argv = [{str(script)!r}, 'run']; runpy.run_path(sys.argv[0], run_name='__main__')"
    )
    for case, ok in (("<failure/>", False), ("", True)):
        for path in focused:
            path.unlink(missing_ok=True)
        mac = subprocess.run(
            ["python3", "-I", "-B", "-c", as_mac],
            cwd=repo.work,
            env={**env, "MAC_CASE": case},
            text=True,
            capture_output=True,
            check=False,
        )
        assert (mac.returncode == 0) == ok, mac.stderr
        assert focused[0].exists() == ok
    assert "macos_host leg: 1 tests" in mac.stdout

    # A pass of the focused tests never answers for the whole suite.
    assert call("suite") == 0
    assert not count.read_text().splitlines()[-1].count("tests/")
    assert full[1].read_text() == head + "\n" and not full[0].exists()
    for path in (*focused, full[1]):
        path.unlink()
    env["DOTFILES_GATE_FULL"] = "1"
    forced = run("run")
    assert forced.returncode == 0 and "requested with --full" in forced.stdout
    assert not count.read_text().splitlines()[-1].count("tests/")
    assert all(path.exists() for path in full)
    assert not any(path.exists() for path in focused)
    env.pop("DOTFILES_GATE_FULL")
    repo.commit("one.py", "again\n")
    assert call("check") != 0


def test_suite_arguments_run_uncached_and_are_forwarded(
    repo: Repo, tmp_path: Path
) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    count = tmp_path / "uv-args"
    uv = tools / "uv"
    uv.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$@" > "$SUITE_LOG"\n'
        'printf "%s\\n" "$PWD" >> "$SUITE_CWD_LOG"\n'
    )
    uv.chmod(0o755)
    env = {
        **repo.env,
        "PATH": f"{tools}:{repo.env['PATH']}",
        "SUITE_LOG": str(count),
        "SUITE_CWD_LOG": str(tmp_path / "uv-cwd"),
    }
    proc = subprocess.run(
        [
            "python3",
            "-I",
            "-B",
            str(ROOT / "tasks/py/local_gate_receipt.py"),
            "suite",
            "tests/test_gate_slot.py",
            "-k",
            "grant",
        ],
        cwd=repo.work,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert Path(env["SUITE_CWD_LOG"]).read_text().splitlines() == [str(repo.work)]
    assert count.read_text().splitlines() == [
        "run",
        "--offline",
        "--locked",
        "pytest",
        "-c",
        "pyproject.toml",
        "-n",
        "auto",
        "--dist",
        "worksteal",
        "tests/test_gate_slot.py",
        "-k",
        "grant",
    ]
    receipt = Path(
        repo.git(
            "rev-parse",
            "--path-format=absolute",
            "--git-path",
            "dotfiles-local-pytest-v2",
        )
    )
    assert not receipt.exists()
    env["UV_WORKING_DIR"] = str(repo.work / "tests")
    proc = run_in_group(
        ["python3", "-I", "-B", str(ROOT / "tasks/py/local_gate_receipt.py"), "suite"],
        cwd=repo.work,
        env=env,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert Path(env["SUITE_CWD_LOG"]).read_text().splitlines() == [
        str(repo.work),
        str(repo.work),
    ]
    assert count.read_text().splitlines() == [
        "run",
        "--offline",
        "--locked",
        "pytest",
        "-c",
        "pyproject.toml",
        "-n",
        "auto",
        "--dist",
        "worksteal",
    ]
    assert not receipt.exists()


def test_suite_falls_back_when_git_cache_is_unwritable(
    repo: Repo, tmp_path: Path
) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    count = tmp_path / "pytest-runs"
    uv = tools / "uv"
    uv.write_text(
        '#!/bin/sh\necho run >> "$SUITE_LOG"\nprintf "%s\\n" "$PWD" >> "$SUITE_CWD_LOG"\n'
    )
    uv.chmod(0o755)
    git = tools / "git"
    git.write_text(
        "#!/bin/sh\n"
        'case " $* " in\n'
        '  *" --git-path dotfiles-local-gates-v2 "*) printf "%s\\n" "$GIT_CACHE_PATH" ;;\n'
        '  *) exec "$REAL_GIT" "$@" ;;\n'
        "esac\n"
    )
    git.chmod(0o755)
    env = {
        **repo.env,
        "PATH": f"{tools}:{repo.env['PATH']}",
        "REAL_GIT": shutil.which("git") or "git",
        "GIT_CACHE_PATH": str(
            tmp_path / "read-only-metadata" / "dotfiles-local-gates-v2"
        ),
        "SUITE_LOG": str(count),
        "SUITE_CWD_LOG": str(tmp_path / "uv-cwd"),
    }
    proc = run_in_group(
        ["python3", "-I", "-B", str(ROOT / "tasks/py/local_gate_receipt.py"), "suite"],
        cwd=repo.work,
        env=env,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert count.read_text().splitlines() == ["run"]
    assert Path(env["SUITE_CWD_LOG"]).read_text().splitlines() == [str(repo.work)]


def test_suite_succeeds_when_receipt_write_fails_after_pytest(
    repo: Repo, tmp_path: Path
) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    count = tmp_path / "pytest-runs"
    uv = tools / "uv"
    uv.write_text('#!/bin/sh\necho run >> "$SUITE_LOG"\nchmod 555 "$CACHE_DIR"\n')
    uv.chmod(0o755)
    git = tools / "git"
    git.write_text(
        "#!/bin/sh\n"
        'case " $* " in\n'
        '  *" --git-path dotfiles-local-gates-v2 "*) printf "%s\\n" "$GIT_CACHE_PATH" ;;\n'
        '  *) exec "$REAL_GIT" "$@" ;;\n'
        "esac\n"
    )
    git.chmod(0o755)
    env = {
        **repo.env,
        "PATH": f"{tools}:{repo.env['PATH']}",
        "REAL_GIT": shutil.which("git") or "git",
        "GIT_CACHE_PATH": str(cache_dir / "dotfiles-local-gates-v2"),
        "CACHE_DIR": str(cache_dir),
        "SUITE_LOG": str(count),
    }
    try:
        proc = run_in_group(
            [
                "python3",
                "-I",
                "-B",
                str(ROOT / "tasks/py/local_gate_receipt.py"),
                "suite",
            ],
            cwd=repo.work,
            env=env,
        )
    finally:
        cache_dir.chmod(0o755)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert count.read_text().splitlines() == ["run"]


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


def test_errors_table_still_required_for_docs_review_after_merge(repo, tmp_path):
    repo.env.update(
        DOTFILES_TRUSTED_ROOT=str(ROOT), CODEX_THREAD_ID="", CODEX_SESSION_ID=""
    )
    fix = repo.commit("guide.md", "fix docs\n")
    repo.plan(EMPTY_TABLE)
    repo.guard(
        "--record",
        "--review-report",
        repo.report(fix, fix, file="guide.md"),
        "--summary",
        "docs review",
    )
    assert "medium" in repo.gate().stderr
    _push_main_ahead(repo, tmp_path)
    repo.git("merge", "-q", "-m", "merge main", "origin/main")
    assert repo.gate("--draft-receipt").returncode == 0
    assert "medium" in repo.gate().stderr
    repo.plan(EMPTY_TABLE + "| F1 | corrected |\n")
    assert repo.gate().returncode == 0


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


@pytest.mark.parametrize(
    ("base", "expected"),
    [("wt/parent", 0), ("main", 1), ("wt/missing", 2), ("wt/demo", 2)],
)
def test_stack_base_excludes_parent_work(repo: Repo, base: str, expected: int) -> None:
    for i in range(5):
        repo.commit("parent.txt", str(i))
    repo.git("push", "-q", "origin", "HEAD:refs/heads/wt/parent")
    head = repo.commit("f.txt", "upper")
    repo.plan(EMPTY_TABLE)
    repo.record(head, None)
    result = repo.gate("--base", base)
    assert result.returncode == expected, result.stderr


def test_behind_mergeable_enqueues_the_ready_head(repo, tmp_path, gate_tools):
    """Run both task entry points with local doubles for Shipkit, GitHub and costly gate commands."""
    from test_pr_finish import NO_NEW, env_for, finish, git, make_fx

    f = make_fx(tmp_path / "finish", branch_change=True)
    repo.work = f.wt
    repo.env.update(PLAN_ID="PID", CODEX_THREAD_ID="", CODEX_SESSION_ID="")
    repo.plan(EMPTY_TABLE)
    report = f.wt / ".planning/PID/reviews/stage1.md"
    (f.wt / repo.report(f.sha, None)).rename(report)
    repo.guard(
        "--record",
        "--review-report",
        str(report.relative_to(f.wt)),
        "--summary",
        "reviewed",
    )
    repo.guard(
        "--verify",
        "--run",
        "test -f work.py",
        "--proof",
        "verified work.py on the reviewed branch",
    )
    _, call, env, count, junit, *_ = gate_tools
    junit.write_text(
        '<testsuite><testcase name="pytest" classname="hk.check"/></testsuite>'
    )
    env.update(DOCTOR_RESULT="pass", PLAN_ID="PID")
    assert call("suite") == call("run") == 0
    (f.main / "upstream").write_text("main moved\n")
    git(f.main, "add", "upstream")
    git(f.main, "commit", "-q", "-m", "main moves")
    git(f.main, "update-ref", "refs/remotes/origin/main", "HEAD")
    view = json.loads((f.fx / "view.json").read_text())
    f.put(
        "view.json",
        dict(
            view,
            mergeStateStatus="BEHIND",
            body=LEARN_LINE,
            isDraft=True,
            autoMergeRequest=None,
            url="https://github.com/o/r/pull/9",
            comments=[],
        ),
    )
    tree = git(f.main, "merge-tree", "--write-tree", "main", f.sha)
    merged = git(
        f.main, "commit-tree", tree, "-p", "main", "-p", f.sha, "-m", "queue result"
    )
    f.put("view_merged.json", dict(view, state="MERGED", mergeCommit={"oid": merged}))
    for file, state in (("graphql.json", "OPEN"), ("queued-result.json", "MERGED")):
        node = {"isMergeQueueEnabled": True, "headRefOid": f.sha, "state": state}
        f.put(file, {"data": {"repository": {"pullRequest": node}}})
    shipkit = f.bin / "shipkit"
    shipkit.write_text(
        '#!/bin/sh\nset -eu\nif [ "$3" = --help ]; then echo --allow-docs-only-skips; exit 0; fi\n'
        'python3 -I -B "$GATE_HELPER" run\n'
        "gh pr view 9 -R o/r --json state,headRefOid\n"
        'echo "READY $(git rev-parse HEAD)"\n'
    )
    codex = f.bin / "codex"
    codex.write_text("#!/bin/sh\necho 'The patch looks correct.'\n")
    for tool in (shipkit, codex):
        tool.chmod(0o755)
    (f.bin / "claude").symlink_to(codex)  # no billed live Claude review from a test
    env.update(
        PATH=f"{env['PATH'].split(os.pathsep)[0]}:{f.bin}:{repo.env['PATH']}",
        DOTFILES_SHIPKIT_BIN=str(shipkit),
        GATE_HELPER=str(HELPER.with_name("local_gate_receipt.py")),
        CODEX_THREAD_ID="",
        CODEX_SESSION_ID="",
    )
    env["XDG_STATE_HOME"] = str(f.state)
    # Between the two commits in make_fx. Shipping and landing must agree on this review.
    seed_learn(
        env,
        f.wt,
        plan_id="PID",
        worktree_slug="fixture",
        timestamp_unix_ns=1_767_268_800_000_000_000,
    )
    shipped = subprocess.run(
        [str(ROOT / "tasks/pr/ship")], cwd=f.wt, env=env, text=True, capture_output=True
    )
    assert shipped.returncode == 0 and f"READY {f.sha}" in shipped.stdout, (
        shipped.stderr
    )
    assert "gh pr ready 9" in f.log()
    result = finish(f, *NO_NEW, env=env_for(f, HOME=repo.env["HOME"]))
    assert result.returncode == 0, result.stderr
    assert "learn:record-review" not in f.log() and "pr:land" in f.log()
    assert f"gh pr merge 9 -R o/r --merge --match-head-commit {f.sha}\n" in f.log()
    assert (
        "merged by the queue" in result.stdout
        and git(f.wt, "rev-parse", "HEAD") == f.sha
    )
    assert git(f.main, "rev-parse", "HEAD") == merged
    assert count.read_text().splitlines() == ["run"]
    assert len(Path(env["DOCTOR_CWD_LOG"]).read_text().splitlines()) == 1


def _verify_merged_tree(repo):
    repo.guard(
        "--verify",
        "--run",
        "test -f g.txt",
        "--proof",
        "observed the file from main on the merged tree",
    )


@pytest.mark.parametrize("merge", [False, True], ids=["behind", "main-merge"])
def test_one_gate_through_ship_and_finish(repo, tmp_path, gate_tools, merge):
    run, call, env, count, junit, *_ = gate_tools
    junit.write_text(
        '<testsuite><testcase name="pytest" classname="hk.check"/></testsuite>'
    )
    env["DOCTOR_RESULT"] = "pass"
    repo.commit("work.py", "changed = True\n")
    source = repo.commit("f.txt", "1\n")
    repo.plan(EMPTY_TABLE)
    repo.env.update(
        DOTFILES_TRUSTED_ROOT=str(ROOT), CODEX_THREAD_ID="", CODEX_SESSION_ID=""
    )
    repo.record(source, None)
    assert call("suite") == call("run") == 0
    _push_main_ahead(repo, tmp_path)
    if merge:
        repo.git("merge", "-q", "--no-ff", "-m", "needed merge", "origin/main")
    head = repo.git("rev-parse", "HEAD")
    assert (source != head) == merge
    if merge:
        assert "Stage 2" in repo.gate().stderr
        _verify_merged_tree(repo)
    assert call("suite") == call("run") == 0
    assert count.read_text().splitlines() == ["run"]
    assert len(Path(env["DOCTOR_CWD_LOG"]).read_text().splitlines()) == 1
    refs = f"refs/heads/wt/demo {head} refs/heads/wt/demo {source}\n"
    env["DOTFILES_PR_BASE"] = "main"
    assert call("push", refs) == 0
    assert call("push", refs.replace(head, "a" * 40)) != 0
    for args in ((), ("--draft-receipt",), ("--merge-receipt", head)):
        result = repo.gate(*args)
        assert result.returncode == 0, result.stderr
    assert repo.gate("--merge-receipt", "a" * 40).returncode != 0
    if merge:
        assert source in run("check").stdout
        assert call("push", refs.replace("wt/demo", "wt/another")) != 0
        env["DOTFILES_PR_BASE"] = "wt/parent"
        assert call("check") != 0
        assert call("suite") == 0
        assert count.read_text().splitlines() == ["run", "run"]
        env.pop("DOTFILES_PR_BASE")
        repo.git("update-ref", "refs/remotes/origin/wt/parent", "origin/main")
        assert repo.gate("--draft-receipt", "--base", "wt/parent").returncode != 0
        (repo.work / ".planning/.active_plan").write_text("another-plan")
        assert repo.gate("--merge-receipt", head).returncode != 0
        (repo.work / ".planning/.active_plan").write_text(PLAN)
        (repo.work / f".planning/{PLAN}/reviews/stage1.md").write_text("changed")
        assert repo.gate("--merge-receipt", head).returncode != 0
    repo.commit("f.txt", "2\n")
    assert call("check") != 0
    assert repo.gate("--draft-receipt").returncode != 0


@pytest.mark.parametrize(
    ("name", "rerun_suite"),
    [
        ("hk.pkl", True),
        ("rumdl.toml", False),
        ("docs/links.md", True),
        ("docs/pc-machine-bootstrap.md", True),
        ("README.md", True),
        ("tasks/py/schema_first_ast.py", True),
        ("unix/home/.config/mise/lib/mise_config_files.py", True),
        ("unix/home/.gemini/config/hooks/agy-code-review-guard.py", True),
        ("schemas/example.schema.json", True),
        ("uv.lock", True),
        ("unix/home/.config/mise/conf.d/doctor-gh.toml", True),
        ("unix/home/.config/mise/config.toml", True),
    ],
)
def test_main_changes_gate_inputs_only(repo, gate_tools, name, rerun_suite):
    _, call, env, count, junit, *_ = gate_tools
    junit.write_text(
        '<testsuite><testcase name="pytest" classname="hk.check"/></testsuite>'
    )
    env["DOCTOR_RESULT"] = "pass"
    source = repo.commit("f.txt", "1\n")
    repo.plan(EMPTY_TABLE)
    repo.record(source, None)
    assert call("suite") == call("run") == 0
    for path in ("independent.txt", name):
        repo.git("checkout", "-q", "main")
        (repo.work / path).parent.mkdir(parents=True, exist_ok=True)
        main = repo.commit(path, "new input\n")
        repo.git("update-ref", "refs/remotes/origin/main", main)
        repo.git("checkout", "-q", "wt/demo")
        repo.git("merge", "-q", "-m", "merge main", "origin/main")
        head = repo.git("rev-parse", "HEAD")
        assert repo.gate("--merge-receipt", head).returncode == 0
        assert (call("check") == 0) == (path == "independent.txt")
    assert call("suite") == call("run") == 0
    assert len(count.read_text().splitlines()) == (2 if rerun_suite else 1)
    assert len(Path(env["DOCTOR_CWD_LOG"]).read_text().splitlines()) == 2
    assert call("check") == 0


@pytest.mark.parametrize(
    "change", ["_typos.toml", "tests/test_notes.py", "symlink", "mode", "case"]
)
def test_gate_definition_changes_or_symlinks_do_not_inherit_text_exemption(
    repo, tmp_path, change
):
    proof = load_module("pr_ship_receipts")
    if change == "mode":
        base = repo.commit("notes.txt", "text\n")
        repo.git("update-ref", "refs/heads/main", base)
    name = {"symlink": "code.py", "mode": "code.py", "case": "NOTES.txt"}.get(
        change, change
    )
    (repo.work / name).parent.mkdir(parents=True, exist_ok=True)
    source = repo.commit(name, "# New rules on the PR\n")
    repo.git("checkout", "-q", "main")
    if change == "symlink":
        (repo.work / "notes.txt").symlink_to("README.md")
        repo.git("add", "notes.txt")
        repo.git("commit", "-q", "-m", "symlink on main")
    elif change == "mode":
        (repo.work / "notes.txt").chmod(0o755)
        repo.git("add", "--chmod=+x", "notes.txt")
        repo.git("commit", "-q", "-m", "executable on main")
    else:
        repo.commit("notes.txt", "New notes on main\n")
    repo.git("update-ref", "refs/remotes/origin/main", "HEAD")
    repo.git("checkout", "-q", "wt/demo")
    # The merged tree can contain two spellings even on a case-insensitive host.
    tree = repo.git("merge-tree", "--write-tree", source, "origin/main")
    head = repo.git(
        "commit-tree", tree, "-p", source, "-p", "origin/main", "-m", "merge main"
    )
    repo.git("update-ref", "HEAD", head)
    assert next(proof.main_merge_sources(repo.work, head))[0] == source
    for leg in ("gates", "pytest"):
        receipt = tmp_path / f"dotfiles-local-{leg}-v2"
        receipt.write_text(source + "\n")
        assert not proof.gate_source(repo.work, receipt, head)


def test_a_text_target_removed_on_main_needs_the_link_check(repo, tmp_path):
    proof = load_module("pr_ship_receipts")
    base = repo.commit("notes.txt", "notes\n")
    repo.git("update-ref", "refs/heads/main", base)
    source = repo.commit("README.md", "[Notes](notes.txt)\n")
    receipt = tmp_path / "dotfiles-local-gates-v2"
    receipt.write_text(source + "\n")
    repo.git("checkout", "-q", "main")
    repo.git("mv", "notes.txt", "moved.txt")
    repo.git("commit", "-q", "-m", "rename notes")
    repo.git("update-ref", "refs/remotes/origin/main", "HEAD")
    repo.git("checkout", "-q", "wt/demo")
    repo.git("merge", "-q", "-m", "merge main", "origin/main")
    head = repo.git("rev-parse", "HEAD")
    assert list(proof.main_merge_sources(repo.work, head)) == [(source, base)]
    assert not proof.gate_source(repo.work, receipt, head)


def test_merged_receipt_uses_target_plan_and_git_directory(repo, tmp_path):
    repo.commit("work.py", "value = True\n")
    source = repo.commit("f.txt", "reviewed\n")
    repo.plan(EMPTY_TABLE)
    repo.record(source, None)
    _push_main_ahead(repo, tmp_path)
    repo.git("merge", "-q", "-m", "merge main", "origin/main")
    head = repo.git("rev-parse", "HEAD")
    (repo.work / ".git/info/exclude").write_text("mise.local.toml\n")
    (repo.work / "mise.local.toml").write_text(
        f"""[tools]
PLAN_ID = "other"
[env]
PLAN_ID = '{PLAN}' # the pin
"""
    )
    repo.env.update(PLAN_ID="stale", DOTFILES_TRUSTED_ROOT=str(ROOT))
    _verify_merged_tree(repo)
    assert repo.gate().returncode == 0
    (repo.work / "mise.local.toml").write_text("[tools]\n")
    (repo.work / ".planning/.active_plan").write_text(PLAN)
    assert repo.gate("--merge-receipt", head).returncode == 0
    (repo.work / "mise.local.toml").write_text("[env\nPLAN_ID = broken")
    assert repo.gate("--merge-receipt", head).returncode != 0
    (repo.work / "mise.local.toml").write_text("[tools]\n")
    repo.env.update(GIT_DIR=str(repo.origin), GIT_WORK_TREE=str(tmp_path / "other"))
    assert repo.gate("--merge-receipt", head).returncode == 0


def test_unverified_code_and_incomplete_intermediate_review_block_push(repo, tmp_path):
    repo.env.update(
        DOTFILES_TRUSTED_ROOT=str(ROOT), CODEX_THREAD_ID="", CODEX_SESSION_ID=""
    )
    repo.commit("work.py", "value = True\n")
    source = repo.commit("f.txt", "reviewed\n")
    repo.plan(EMPTY_TABLE)
    repo.record(source, None)
    _push_main_ahead(repo, tmp_path)
    repo.git("merge", "-q", "-m", "merge main", "origin/main")
    middle = repo.git("rev-parse", "HEAD")
    _verify_merged_tree(repo)
    assert repo.gate().returncode == 0
    pending = repo.report(middle, None, "pending.md")
    repo.guard(
        "--record", "--review-report", pending, "--summary", "pending verification"
    )
    (tmp_path / "next").mkdir()
    _push_main_ahead(repo, tmp_path / "next")
    repo.git("merge", "-q", "-m", "merge main again", "origin/main")
    assert repo.gate().returncode == 1


@pytest.mark.parametrize("change", ["mode", "gitlink", "path"])
def test_main_merge_compares_full_raw_git_records(repo, tmp_path, change):
    proof = load_module("pr_ship_receipts")
    base = repo.git("rev-parse", "HEAD")
    name = "one\tline\nand another"
    link = repo.commit(name, "unchanged bytes\n")
    repo.git("update-index", "--add", "--cacheinfo", f"160000,{base},module")
    repo.git("commit", "-q", "-m", "add gitlink")
    source = repo.git("rev-parse", "HEAD")
    tree = repo.git("rev-parse", "HEAD^{tree}")
    receipt = tmp_path / "dotfiles-local-gates-v2"
    receipt.write_text(source + "\n")
    review = {"key": f"{tree}:{base}", "status": "reviewed"}
    _push_main_ahead(repo, tmp_path)
    repo.git("merge", "-q", "-m", "merge main", "origin/main")
    head = repo.git("rev-parse", "HEAD")
    assert proof.gate_source(repo.work, receipt, head) == source
    assert proof.prior_review(repo.work, head, [review]) == review

    # Same parents, with an extra edit in the merge commit itself.
    if change == "mode":
        repo.git("update-index", "--chmod=+x", name)
    elif change == "gitlink":
        repo.git("update-index", "--cacheinfo", f"160000,{link},module")
    else:
        repo.git("mv", name, "one\tline\ndifferent ending")
    repo.git("commit", "-q", "--amend", "--no-edit")
    changed = repo.git("rev-parse", "HEAD")
    assert not proof.gate_source(repo.work, receipt, changed)
    assert proof.prior_review(repo.work, changed, [review]) is None


def test_guard_and_streamed_guest_verify_the_main_merge(
    repo, tmp_path, gate_tools, monkeypatch
):
    from fake_reviewers import install
    from test_prepush_review import _guard, run

    _, _, env, *_ = gate_tools
    for key, value in repo.env.items():
        if key.startswith("XDG_") or key in ("PLAN_ID", "HOME", "CLAUDE_CONFIG_DIR"):
            monkeypatch.setenv(key, value)
    for key in (*GIT_HOOK_VARS, "DOTFILES_OWNER_PUSH", "AGY_DISABLE_CODE_REVIEW_GUARD"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DOTFILES_PR_BASE", "main")
    monkeypatch.setenv("DOTFILES_PR_SHIP", "1")
    monkeypatch.setenv("DOTFILES_PREPUSH_REVIEW", "1")
    repo.commit("work.py", "value = True\n")
    source = repo.commit("f.txt", "reviewed\n")
    repo.plan(EMPTY_TABLE)
    repo.record(source, None)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    assert run(repo.work, *install(tmp_path / "ai")) == 0
    _push_main_ahead(repo, tmp_path)
    repo.git("merge", "-q", "-m", "merge main", "origin/main")
    head = repo.git("rev-parse", "HEAD")
    repo.git("update-ref", "refs/remotes/origin/wt/parent", "origin/main")

    def transport(_argv, **kwargs):
        # Run the real streamed checker against our fixture. The mise executable is a local stub.
        kwargs.update(env=env, cwd=repo.work)
        return subprocess.run(["sh", "-s"], **kwargs)

    guest = load_module("pr_finish_guest").Guest("vm", ROOT, "o/r", runner=transport)
    guest.path = str(repo.work)
    assert guest.facts(head, PLAN, True)["receipt"] == ""
    assert guest.facts(head, PLAN, False)["no_ai"] == ""
    assert repo.gate("--record-no-ai", "quota is empty").returncode == 0
    waived = guest.facts(head, PLAN, False)["no_ai"]
    assert json.loads(waived)["reason"] == "quota is empty"
    (repo.work / f".git/prepush-review/no-ai-{head}.json").unlink()
    assert guest.facts(head, PLAN, True, "wt/parent")["receipt"]
    guard = _guard()
    refs = f"refs/heads/wt/demo {head} refs/heads/wt/demo {source}\n"
    rc, lines = guard._check_push(repo.work, refs)
    assert rc and "Stage 2" in " ".join(lines)
    assert (
        guard._check_command("git push origin HEAD", repo.work).get("decision")
        == "deny"
    )
    _verify_merged_tree(repo)
    for prefix in ("shipkit pr ship", "mise run pr:ship"):
        assert guard._check_command(prefix, repo.work).get("decision") != "deny"
        for option in ("--base wt/parent", "--base=wt/parent"):
            assert (
                guard._check_command(f"{prefix} {option}", repo.work).get("decision")
                == "deny"
            )
    with monkeypatch.context() as upper:
        upper.setenv("DOTFILES_PR_BASE", "wt/parent")
        assert guard._check_push(repo.work, refs)[0] != 0
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        "\n".join(
            json.dumps(row)
            for row in [
                {"type": "USER_INPUT", "content": "Make the change"},
                {
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {
                            "name": "run_command",
                            "args": {"CommandLine": "git commit -m work"},
                        }
                    ],
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [],
                    "content": "Done. Tests passed, exit 0.",
                },
            ]
        )
    )
    payload = {
        "cwd": str(repo.work),
        "terminationReason": "NO_TOOL_CALL",
        "fullyIdle": True,
        "transcriptPath": str(transcript),
    }
    for damaged in (False, True):
        if damaged:
            (repo.work / f".planning/{PLAN}/reviews/stage1.md").write_text("changed")
        command = guard._check_command("git push origin HEAD", repo.work)
        assert (command.get("decision") == "deny") is damaged
        assert bool(guard._run_stop_hook(payload)) is damaged
        rc, lines = guard._check_push(repo.work, refs)
        assert bool(rc) is damaged, lines


def test_no_ai_record_covers_only_its_own_commit(repo):
    head = repo.commit("f.txt", "one\n")
    assert repo.gate("--merge-receipt", head).returncode == 4
    assert repo.gate("--record-no-ai", " \n").returncode == 4
    assert repo.gate("--record-no-ai", "quota  is empty").returncode == 0
    assert repo.gate("--draft-receipt").returncode == 0
    assert repo.gate("--merge-receipt", head).returncode == 0
    after = repo.commit("f.txt", "two\n")
    assert repo.gate("--draft-receipt").returncode == 4
    assert repo.gate("--merge-receipt", after).returncode == 4
    record = repo.work / f".git/prepush-review/no-ai-{after}.json"
    for broken in ("", "[]", '{"reason": "x"}'):
        record.write_text(broken)
        refused = repo.gate("--draft-receipt")
        assert refused.returncode == 4 and "unreadable --no-ai record" in refused.stderr


def test_retention_protects_the_original_review_through_consecutive_merges(
    repo, tmp_path
):
    from test_prepush_review import _guard

    guard = _guard()
    repo.commit("work.py", "value = True\n")
    source = repo.commit("f.txt", "reviewed\n")
    repo.plan(EMPTY_TABLE)
    repo.record(source, None)
    common = repo.work / ".git"
    records = guard._load_receipts(common)
    for index in range(2):
        other = tmp_path / str(index)
        other.mkdir()
        _push_main_ahead(repo, other)
        repo.git("merge", "-q", "-m", "merge main", "origin/main")
    head = repo.git("rev-parse", "HEAD")
    repo.git("update-ref", "refs/remotes/origin/wt/demo", head)
    assert repo.gate("--merge-receipt", head).returncode == 0

    # The local branch advances while the remote PR still waits at the merge.
    after = repo.commit("work.py", "value = False\n")
    fillers = [f"{i:040x}" for i in range(40)]
    records.update({sha: {"commit_sha": sha, "tree_sha": "t"} for sha in fillers})
    guard._write_receipts(common, fillers[-1], records)
    stored = guard._load_receipts(common)
    assert (
        source in stored
        and head not in stored
        and len(stored) == guard.MAX_STORED_RECEIPTS
    )
    assert repo.gate("--merge-receipt", after).returncode == 4

    # With no tip relying on the old review, it is once again evictable.
    repo.git("update-ref", "refs/remotes/origin/wt/demo", after)
    new = "f" * 40
    stored[new] = {"commit_sha": new, "tree_sha": "t"}
    guard._write_receipts(common, new, stored)
    assert source not in guard._load_receipts(common)


def test_ready_check_distinguishes_a_proven_merge_from_missing_evidence(repo, tmp_path):
    source = repo.commit("f.txt", "reviewed\n")
    repo.plan(EMPTY_TABLE)
    repo.record(source, None)
    _push_main_ahead(repo, tmp_path)
    repo.git("merge", "-q", "-m", "merge main", "origin/main")
    head = repo.git("rev-parse", "HEAD")
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\ncat "$READY_ROWS"\n')
    gh.chmod(0o755)
    rows = tmp_path / "ready.json"
    repo.env.update(PATH=f"{tmp_path}:{repo.env['PATH']}", READY_ROWS=str(rows))
    repo.env.pop("DOTFILES_DOCTOR_SCOPE", None)
    repo.env.pop("DOTFILES_DOCTOR_CANARY", None)
    row = {
        "number": 7,
        "headRefName": "wt/demo",
        "headRefOid": head,
        "isDraft": False,
        "isCrossRepository": False,
        "baseRefName": "main",
    }

    def warnings(*prs):
        rows.write_text(json.dumps(prs))
        result = repo.gate("--ready-pr-receipts")
        assert result.returncode == 0, result.stderr
        return [line for line in result.stdout.splitlines() if "WARN" in line]

    assert not warnings(row)
    other = dict(row, headRefOid="b" * 40)
    assert not warnings(dict(other, isDraft=True), dict(other, isCrossRepository=True))
    assert "#7 wt/demo" in warnings(other)[0]
    assert warnings(dict(row, baseRefName="wt/parent"))
    (repo.work / f".planning/{PLAN}/reviews/stage1.md").write_text("changed")
    assert warnings(row)
    assert warnings(*([dict(row, isDraft=True)] * 500))[0].startswith(
        "WARN ready-pr-receipts: 500"
    )
    repo.record(head, None)
    stacked = dict(row, baseRefName="wt/parent")
    assert not warnings(row, stacked)
    report = repo.work / f".planning/{PLAN}/reviews/stage1.md"
    report.write_text("edited after review")
    assert len(warnings(row, stacked)) == 2
    report.unlink()
    assert "#7 wt/demo" in warnings(row)[0]
    ledger = repo.work / ".git/agy-code-review-receipt.json"
    ledger.write_text(json.dumps({"receipts": {head: None}}))
    invalid = warnings(row, dict(other, number=8))
    assert (
        len(invalid) == 2 and "#7 wt/demo" in invalid[0] and "#8 wt/demo" in invalid[1]
    )
    (repo.work / ".git/agy-code-review-receipt.json").write_text("malformed")
    assert "cannot read" in warnings(row)[0]


def test_pool_and_verification_stay_bound_to_original_head(repo, tmp_path):
    source = repo.commit("work.py", "value = 1\n")
    repo.plan(EMPTY_TABLE)
    repo.env["CODEX_THREAD_ID"] = "review-requester"
    path = Path(repo.report(source, None))
    report = path.with_name(f"agy-stage1-{source}.md")
    (repo.work / path).rename(repo.work / report)
    queue = Path(repo.env["HOME"]) / "dev/tmp/agy-review-queue"
    queue.mkdir(parents=True)
    result = queue / f"demo-{source[:8]}.result.json"
    record = {"sha": source, "verdict": "PASS", "report": str(report)}
    result.write_text(json.dumps(record))
    repo.guard("--record", "--review-report", str(report), "--summary", "reviewed")
    repo.guard(
        "--verify",
        "--run",
        "test -f work.py",
        "--proof",
        "observed work.py on the branch",
    )
    _push_main_ahead(repo, tmp_path)
    repo.git("merge", "-q", "-m", "merge main", "origin/main")
    head = repo.git("rev-parse", "HEAD")
    assert repo.gate("--draft-receipt").returncode == 0
    assert repo.gate("--merge-receipt", head).returncode == 0
    result.write_text(json.dumps(dict(record, sha=head)))
    assert repo.gate("--merge-receipt", head).returncode != 0
    result.write_text(json.dumps(record))
    ledger = repo.work / ".git/agy-code-review-receipt.json"
    entries = json.loads(ledger.read_bytes())
    assert list(entries["receipts"]) == [source]
    entries["receipts"][source]["verification"]["verified_at_unix_ns"] = 1
    ledger.write_text(json.dumps(entries))
    assert repo.gate("--draft-receipt").returncode != 0


def test_stage2_uses_the_merged_tree_and_keeps_the_original_review(repo):
    repo.env.update(
        DOTFILES_TRUSTED_ROOT=str(ROOT), CODEX_THREAD_ID="", CODEX_SESSION_ID=""
    )
    repo.commit("work.py", "changed = True\n")
    source = repo.commit("f.txt", "1\n")
    repo.plan(EMPTY_TABLE)
    repo.record(source, None)
    ledger = repo.work / ".git/agy-code-review-receipt.json"

    def read():
        return json.loads(ledger.read_bytes())["receipts"]

    original = read()[source]
    # A new commit with no tree change does not require another behavioral check.
    repo.git("checkout", "-q", "main")
    repo.git("commit", "-q", "--allow-empty", "-m", "same tree")
    repo.git("update-ref", "refs/remotes/origin/main", "HEAD")
    repo.git("checkout", "-q", "wt/demo")
    repo.git("merge", "-q", "-m", "merge unchanged main", "origin/main")
    assert repo.gate().returncode == 0
    for i in range(2):
        repo.git("checkout", "-q", "main")
        main = repo.commit("g.txt", f"{i}\n")
        repo.git("update-ref", "refs/remotes/origin/main", main)
        repo.git("checkout", "-q", "wt/demo")
        repo.git("merge", "-q", "-m", "merge updated main", "origin/main")
        refused = repo.gate()
        assert refused.returncode and "Stage 2" in refused.stderr
        assert "fresh review round" not in refused.stderr
        _verify_merged_tree(repo)
        assert repo.gate().returncode == 0
        entries = read()
        assert list(entries) == [source]
        merged = entries[source].pop("merged_verification")
        assert merged["tree_sha"] == repo.git("rev-parse", "HEAD^{tree}")
        assert merged["commit_sha"] == repo.git("rev-parse", "HEAD")
        assert entries[source] == original
    verified = ledger.read_bytes()
    for damage in (
        {"commit_sha": source},
        {"commands": [{"exit_code": 1}]},
        {"verified_at_unix_ns": 1},
    ):
        entries[source]["merged_verification"] = {**merged, **damage}
        ledger.write_text(json.dumps({"receipts": entries}))
        assert repo.gate().returncode != 0
    ledger.write_bytes(verified)
    assert repo.gate().returncode == 0


@pytest.mark.parametrize("mode_only", [False, True])
def test_clean_merge_changing_pr_bytes_needs_fresh_evidence(
    repo, gate_tools, mode_only
):
    _, call, env, _, junit, *_ = gate_tools
    junit.write_text(
        '<testsuite><testcase name="pytest" classname="hk.check"/></testsuite>'
    )
    env["DOCTOR_RESULT"] = "pass"
    base = "start\n" + "context\n" * 10 + "end\n"
    original = repo.commit("f.txt", base)
    repo.git("update-ref", "refs/remotes/origin/main", original)
    head = repo.commit("f.txt", base.replace("start", "branch"))
    repo.plan(EMPTY_TABLE)
    repo.record(head, None)
    assert call("suite") == call("run") == 0
    repo.git("checkout", "-q", "-b", "upstream", original)
    if mode_only:
        (repo.work / "f.txt").chmod(0o755)
        repo.git("add", "--chmod=+x", "f.txt")
        repo.git("commit", "-q", "-m", "change only the mode on main")
        main = repo.git("rev-parse", "HEAD")
    else:
        main = repo.commit("f.txt", base.replace("end", "main"))
    repo.git("update-ref", "refs/remotes/origin/main", main)
    repo.git("checkout", "-q", "wt/demo")
    repo.git("merge", "-q", "--no-ff", "-m", "automerge", main)
    assert call("check") != 0
    assert repo.gate("--draft-receipt").returncode != 0
    merged = repo.git("rev-parse", "HEAD")
    assert repo.gate("--merge-receipt", merged).returncode != 0
    prior = {
        "key": f"{repo.git('rev-parse', head + '^{tree}')}:{original}",
        "status": "reviewed",
    }
    assert (
        load_module("pr_ship_receipts").prior_review(repo.work, merged, [prior]) is None
    )
    assert "fresh review round is required" in repo.gate().stderr


def test_original_report_and_errors_survive_until_new_stage1(repo, tmp_path):
    repo.env["DOTFILES_TRUSTED_ROOT"] = str(ROOT)
    repo.commit("work.py", "changed = True\n")
    head = repo.commit("f.txt", "1\n")
    repo.plan(EMPTY_TABLE + "| medium F1 | fixed in head |\n")
    repo.record(head, head)
    report = repo.work / f".planning/{PLAN}/reviews/stage1.md"
    original = report.read_bytes()
    _push_main_ahead(repo, tmp_path)
    repo.git("merge", "-q", "--no-ff", "-m", "merge origin/main", "origin/main")
    new_head = repo.git("rev-parse", "HEAD")
    _verify_merged_tree(repo)
    assert repo.gate().returncode == 0
    assert report.read_bytes() == original
    repo.plan(EMPTY_TABLE)
    assert "medium" in repo.gate().stderr
    report.write_bytes(original + b"changed")
    denied = repo.gate()
    assert denied.returncode == 1 and "Do not relabel" in denied.stderr
    report.write_bytes(original)
    repo.guard(
        "--record",
        "--review-report",
        repo.report(new_head, None),
        "--summary",
        "new review",
    )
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


def test_merge_uses_this_worktrees_plan_not_the_newest_receipt(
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
        "verification_altitude": ALTITUDE,
        "reuse": REUSE,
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
    repo.env["DOTFILES_TRUSTED_ROOT"] = str(ROOT)
    readback = repo.gate("--merge-receipt", repo.git("rev-parse", "HEAD"))
    assert readback.returncode == 0, readback.stderr
    (repo.work / f".planning/{PLAN}/reviews/stage1.md").unlink()
    assert repo.gate("--merge-receipt", repo.git("rev-parse", "HEAD")).returncode != 0


def _push_main_ahead(repo: Repo, tmp_path: Path) -> None:
    other = tmp_path / "other"
    subprocess.run(
        ["git", "clone", "-q", str(repo.origin), str(other)], check=True, env=repo.env
    )
    with (other / "g.txt").open("a") as notes:
        notes.write("g\n")
    for args in (
        ["add", "g.txt"],
        ["commit", "-q", "-m", "main moves"],
        ["push", "-q", "origin", "main"],
    ):
        subprocess.run(["git", "-C", str(other), *args], check=True, env=repo.env)
    repo.git("fetch", "-q", "origin")


def test_code_commits_after_review_never_get_a_head_bump_hint(repo: Repo) -> None:
    """#264 F1: a perl head-bump after ordinary code commits forges a reviewed head onto unreviewed code."""
    head = repo.commit("f.txt", "1\n")
    repo.plan(EMPTY_TABLE + "| medium F1 | fixed in head |\n")
    repo.record(head, head)
    assert repo.gate().returncode == 0
    new_file = repo.commit("sneaky.txt", "unreviewed\n")
    red = repo.gate()
    assert red.returncode == 1, red.stderr
    assert (
        "perl" not in red.stderr
        and "--record" not in red.stderr.split("Run, in order")[0]
    )
    assert "fresh review round is required" in red.stderr
    assert new_file[:7] in red.stderr and "bump" not in red.stderr.replace(
        "no head-bump", ""
    )


def test_code_commit_plus_merge_still_needs_a_fresh_review(
    repo: Repo, tmp_path: Path
) -> None:
    head = repo.commit("f.txt", "1\n")
    repo.plan(EMPTY_TABLE + "| medium F1 | fixed in head |\n")
    repo.record(head, head)
    repo.commit("sneaky.txt", "unreviewed\n")
    _push_main_ahead(repo, tmp_path)
    repo.git("merge", "-q", "--no-ff", "-m", "merge origin/main", "origin/main")
    red = repo.gate()
    assert red.returncode == 1 and "perl" not in red.stderr
    assert "fresh review round is required" in red.stderr


def test_merge_with_conflict_resolution_needs_a_fresh_review(
    repo: Repo, tmp_path: Path
) -> None:
    """An evil merge carries its own unreviewed change, so it is not merge-only."""
    head = repo.commit("f.txt", "1\n")
    repo.plan(EMPTY_TABLE + "| medium F1 | fixed in head |\n")
    repo.record(head, head)
    other = tmp_path / "other"
    subprocess.run(
        ["git", "clone", "-q", str(repo.origin), str(other)], check=True, env=repo.env
    )
    (other / "README.md").write_text("main side\n")
    for args in (
        ["add", "README.md"],
        ["commit", "-q", "-m", "m"],
        ["push", "-q", "origin", "main"],
    ):
        subprocess.run(["git", "-C", str(other), *args], check=True, env=repo.env)
    (repo.work / "README.md").write_text("branch side\n")
    repo.git("add", "README.md")
    repo.git("commit", "-q", "-m", "branch edit")
    repo.git("fetch", "-q", "origin")
    # Re-record at the branch edit so the only delta left is the merge itself.
    repo.record(repo.git("rev-parse", "HEAD"), None)
    merge = subprocess.run(
        ["git", "-C", str(repo.work), "merge", "-q", "--no-ff", "-m", "merge", "origin/main"],
        env=repo.env, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert merge.returncode != 0  # README.md conflicts
    (repo.work / "README.md").write_text("resolved with extra unreviewed code\n")
    repo.git("add", "README.md")
    repo.git("commit", "-q", "--no-edit")
    red = repo.gate()
    assert red.returncode == 1 and "perl" not in red.stderr
    assert "fresh review round is required" in red.stderr


def test_plan_id_is_read_from_the_env_table_of_mise_local_toml(tmp_path: Path) -> None:
    """#270 F1: single quotes, trailing comments and keys outside [env] are real TOML."""
    mod = load_module("pr_ship_receipts")
    cases = {
        "[env]\nPLAN_ID = 'single-quoted'\n": "single-quoted",
        '[env]\nPLAN_ID = "with-comment"  # trailing\n': "with-comment",
        '[tools]\nPLAN_ID = "wrong-table"\n[env]\nPLAN_ID = "right-table"\n': "right-table",
        '[other]\nPLAN_ID = "outside-env"\n': "from-environment",
        '# PLAN_ID = "commented-out"\n[env]\n': "from-environment",
        "[env\nPLAN_ID = broken": "from-environment",
    }
    old = os.environ.get("PLAN_ID")
    os.environ["PLAN_ID"] = "from-environment"
    try:
        for text, want in cases.items():
            root = tmp_path / str(abs(hash(text)))
            root.mkdir()
            (root / "mise.local.toml").write_text(text)
            assert mod.worktree_plan_id(root) == want, text
    finally:
        if old is None:
            del os.environ["PLAN_ID"]
        else:
            os.environ["PLAN_ID"] = old


def test_fixture_env_strips_git_hook_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#264 F2: GIT_DIR & co inherited from a git hook must not leak into the fixture repos."""
    for var in GIT_HOOK_VARS:
        monkeypatch.setenv(var, str(tmp_path / "poison"))
    repo = Repo(tmp_path)
    assert not set(GIT_HOOK_VARS) & set(repo.env)
    assert repo.commit(
        "f.txt", "1\n"
    )  # a leaked GIT_DIR would fail or hit the wrong repo


def test_conflict_resolved_by_taking_one_parent_needs_a_fresh_review(
    repo: Repo, tmp_path: Path
) -> None:
    """OpenAI #273 F1: `git show --cc` is empty when a conflict is resolved to one parent's file."""
    head = repo.commit("f.txt", "1\n")
    repo.plan(EMPTY_TABLE + "| medium F1 | fixed in head |\n")
    repo.record(head, head)
    other = tmp_path / "other"
    subprocess.run(
        ["git", "clone", "-q", str(repo.origin), str(other)], check=True, env=repo.env
    )
    (other / "README.md").write_text("main side\n")
    for args in (
        ["add", "README.md"],
        ["commit", "-q", "-m", "m"],
        ["push", "-q", "origin", "main"],
    ):
        subprocess.run(["git", "-C", str(other), *args], check=True, env=repo.env)
    (repo.work / "README.md").write_text("branch side\n")
    repo.git("add", "README.md")
    repo.git("commit", "-q", "-m", "branch edit")
    repo.git("fetch", "-q", "origin")
    repo.record(repo.git("rev-parse", "HEAD"), None)
    merge = subprocess.run(
        ["git", "-C", str(repo.work), "merge", "-q", "--no-ff", "-m", "merge", "origin/main"],
        env=repo.env, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert merge.returncode != 0
    (repo.work / "README.md").write_text("branch side\n")  # take our side wholesale
    repo.git("add", "README.md")
    repo.git("commit", "-q", "--no-edit")
    assert repo.git("show", "--cc", "--format=", "HEAD") == ""  # the blind spot
    red = repo.gate()
    assert red.returncode == 1 and "perl" not in red.stderr
    assert "fresh review round is required" in red.stderr


def test_merge_of_a_non_main_branch_needs_a_fresh_review(repo: Repo) -> None:
    """OpenAI #273 F2: a merge whose second parent is not on origin/main is never merge-only."""
    side = repo.commit("s.txt", "s\n")
    head = repo.commit("f.txt", "1\n")
    repo.plan(EMPTY_TABLE + "| medium F1 | fixed in head |\n")
    repo.record(head, head)
    tree = repo.git("rev-parse", f"{head}^{{tree}}")
    merge = repo.git("commit-tree", tree, "-p", head, "-p", side, "-m", "side merge")
    repo.git("reset", "-q", "--hard", merge)
    red = repo.gate()
    assert red.returncode == 1 and "perl" not in red.stderr
    assert "fresh review round is required" in red.stderr


def test_fresh_review_instructions_re_review_the_committed_fixes() -> None:
    """OpenAI #273 F3: fixes made after the review must themselves be reviewed before recording."""
    mod = load_module("pr_ship_receipts")
    text = "\n".join(mod.fresh_review_lines("b" * 40, "a" * 40, ["c" * 40]))
    assert "commit the fixes, then review that exact commit again" in text


def test_unreadable_delta_is_reported_as_unknown_not_as_one_commit() -> None:
    """CodeRabbit #273: the fail-closed sentinel must not print as a truncated commit."""
    mod = load_module("pr_ship_receipts")
    text = "\n".join(mod.fresh_review_lines("b" * 40, "a" * 40, ["<unknown>"]))
    assert "could not list" in text and "<unknown" not in text
    assert "fresh review round is required" in text


def test_unreviewed_commit_that_later_lands_on_origin_main_still_counts(
    repo: Repo,
) -> None:
    """OpenAI #273 round 3 F1: reachable-from-origin/main must not hide a branch commit."""
    head = repo.commit("f.txt", "1\n")
    repo.plan(EMPTY_TABLE + "| medium F1 | fixed in head |\n")
    repo.record(head, head)
    unreviewed = repo.commit("g.txt", "unreviewed\n")
    repo.git("push", "-q", "origin", "HEAD:main")  # lands on main, HEAD == origin/main
    repo.git("fetch", "-q", "origin")
    mod = load_module("pr_ship_receipts")
    assert mod.unreviewed_commits(repo.work, head, unreviewed) == [unreviewed]
    assert mod.unreviewed_commits(repo.work, unreviewed, head) == ["<unknown>"]


def test_push_check_runs_the_trusted_guard_not_the_callers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under dotfiles-sanctioned the receipt check must not execute an edited guard from the shipped worktree."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("pr_ship_receipts_under_test", HELPER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    caller, trusted = tmp_path / "caller", tmp_path / "trusted"
    for root, verdict in ((caller, 1), (trusted, 0)):
        guard = root / mod.GUARD_REL
        guard.parent.mkdir(parents=True)
        guard.write_text(f"import sys\nsys.exit({verdict})\n")
    assert mod.push_would_pass(caller, "wt/x", "a" * 40, "main") is False
    monkeypatch.setenv("DOTFILES_TRUSTED_ROOT", str(trusted))
    assert mod.push_would_pass(caller, "wt/x", "a" * 40, "main") is True
