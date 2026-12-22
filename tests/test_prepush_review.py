"""Pre-push review step (tasks/py/prepush_review.py): proof that Codex read the diff, base resolution, the P0/P1 block,
the tree-keyed receipt, the round cap and the unavailable-reviewer path. A fake `codex` replays a real log; the repos are real."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from fake_codex_review import LOG
from tasks_py_loader import load_module

pr = load_module("prepush_review")
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}
HOOK_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")


def git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if k not in HOOK_VARS} | GIT_ENV
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
        env=env,
        stdin=subprocess.DEVNULL,
    ).stdout.strip()


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    for var in HOOK_VARS:
        monkeypatch.delenv(var, raising=False)
    for key, val in GIT_ENV.items():
        monkeypatch.setenv(key, val)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "a.py").write_text("print(1)\n")
    git(root, "add", "a.py")
    git(root, "commit", "-q", "-m", "base")
    git(root, "checkout", "-q", "-b", "wt/demo")
    (root / "a.py").write_text("print(2)\n")
    git(root, "commit", "-q", "-am", "change")
    return root


def fake_codex(tmp_path: Path, plan: list, name: str = "fakecodex") -> Path:
    """Call N replays plan[N-1] (a dict, see fake_codex_review.play), prints it (a string) or fails (['fail', rc, stderr])."""
    d = tmp_path / name
    d.mkdir(exist_ok=True)
    (d / "plan.json").write_text(json.dumps(plan))
    script = d / "codex"
    script.write_text(
        f"""#!/usr/bin/env python3
import json, pathlib, sys
d = pathlib.Path({str(d)!r})
n = int((d / "count").read_text()) + 1 if (d / "count").exists() else 1
(d / "count").write_text(str(n))
(d / "argv").write_text(" ".join(sys.argv[1:]))
plan = json.loads((d / "plan.json").read_text())
item = plan[min(n, len(plan)) - 1]
if isinstance(item, dict):
    sys.path.insert(0, {str(Path(__file__).parent)!r})
    from fake_codex_review import play
    sys.exit(play(**item))
elif isinstance(item, list):
    sys.stderr.write(item[2])
    sys.exit(item[1])
else:
    sys.stdout.write(item)
"""
    )
    script.chmod(0o755)
    return script


def count(codex: Path) -> int:
    f = codex.parent / "count"
    return int(f.read_text()) if f.exists() else 0


def run(repo: Path, codex: Path | str, *extra: str) -> int:
    return pr.main(["--repo", str(repo), "--codex-bin", str(codex), *extra])


def edit(repo: Path, text: str) -> None:
    (repo / "a.py").write_text(text)
    git(repo, "commit", "-q", "-am", "edit")


P1 = {"findings": [[1, "Fails open on empty input", 3]]}
CLEAN: dict = {}


def test_base_is_resolved_in_one_place(tmp_path):
    assert pr.resolve_base(tmp_path, "release") == "release"
    assert pr.resolve_base(tmp_path, "") == "main"
    (tmp_path / ".shipkit.toml").write_text('[ship]\nbase_branch = "trunk"\n')
    assert pr.resolve_base(tmp_path, "") == "trunk"
    assert pr.resolve_base(tmp_path, "x") == "x"


def test_p1_blocks_and_the_review_runs_against_the_resolved_base_sha(
    repo, tmp_path, capsys
):
    codex = fake_codex(tmp_path, [P1])
    assert run(repo, codex) == 3
    captured = capsys.readouterr()
    assert (
        "[P1] a.py:3 Fails open on empty input" in captured.out
        and "BLOCKED" in captured.err
    )
    assert (
        codex.parent / "argv"
    ).read_text() == f"exec review --json --base {git(repo, 'rev-parse', 'main')}"


def test_p2_and_p3_are_recorded_and_printed_but_do_not_block(repo, tmp_path, capsys):
    codex = fake_codex(tmp_path, [{"findings": [[2, "Odd name", 1], [3, "Typo", 2]]}])
    assert run(repo, codex) == 0
    out = capsys.readouterr().out
    assert (
        "0 P0, 0 P1, 1 P2, 1 P3" in out
        and "list every finding in the READY report" in out
    )


def test_receipt_is_keyed_to_the_tree(repo, tmp_path):
    codex = fake_codex(tmp_path, [CLEAN])
    assert run(repo, codex) == 0 and count(codex) == 1
    git(repo, "commit", "-q", "--amend", "-m", "reworded")
    git(repo, "commit", "-q", "--allow-empty", "-m", "empty")
    assert (
        run(repo, codex) == 0 and count(codex) == 1
    )  # message-only: same tree, same receipt
    edit(repo, "print(3)\n")
    assert run(repo, codex) == 0 and count(codex) == 2  # content change: a new round


def test_a_blocked_tree_stays_blocked_without_a_new_review(repo, tmp_path):
    codex = fake_codex(tmp_path, [P1])
    assert run(repo, codex) == 3 and run(repo, codex) == 3
    assert count(codex) == 1


def test_fourth_tree_is_cap_reached_without_a_review_and_does_not_block(
    repo, tmp_path, capsys
):
    codex = fake_codex(tmp_path, [CLEAN])
    for i in range(3):
        assert run(repo, codex) == 0
        edit(repo, f"print({10 + i})\n")
    assert run(repo, codex) == 0
    assert "escalate to the lead" in capsys.readouterr().out
    assert count(codex) == 3
    rounds = json.loads(
        next((repo / ".git" / "prepush-review").glob("*.json")).read_text()
    )["rounds"]
    assert rounds[-1]["status"] == "cap-reached"


def test_uncommitted_tracked_edits_are_refused_before_codex_runs(
    repo, tmp_path, capsys
):
    codex = fake_codex(tmp_path, [CLEAN])
    (repo / "a.py").write_text("print(9)\n")
    assert run(repo, codex) == 2 and count(codex) == 0
    assert "uncommitted" in capsys.readouterr().err


def test_an_unresolvable_base_is_not_reviewed_and_not_blocking(repo, tmp_path, capsys):
    assert run(repo, fake_codex(tmp_path, [CLEAN]), "--base", "nope") == 0
    assert "not reviewed: cannot resolve base" in capsys.readouterr().out


@pytest.mark.parametrize("blocked", [False, True])
def test_the_base_moving_does_not_void_the_receipt(repo, tmp_path, blocked):
    codex = fake_codex(tmp_path, [P1 if blocked else CLEAN])
    expected = 3 if blocked else 0
    assert run(repo, codex) == expected and count(codex) == 1
    git(repo, "checkout", "-q", "main")
    (repo / "other.txt").write_text("x\n")
    git(repo, "add", "other.txt")
    git(repo, "commit", "-q", "-m", "main moves")
    git(repo, "checkout", "-q", "wt/demo")
    assert run(repo, codex) == expected and count(codex) == 1
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    git(repo, "merge", "-q", "-m", "needed merge", "origin/main")
    assert run(repo, codex) == expected and count(codex) == 1
    assert len([r for r in _recs(repo) if r["status"] == "reviewed"]) == 1
    problems = _guard()._prepush_review_problems(
        repo / ".git",
        "refs/heads/wt/demo",
        git(repo, "rev-parse", "HEAD^{tree}"),
        root=repo,
        head=git(repo, "rev-parse", "HEAD"),
    )
    assert bool(problems) is blocked
    if blocked:
        assert "open P0/P1" in problems[0]


def test_push_rejects_a_matching_tree_if_the_base_is_unreadable(repo, tmp_path):
    assert run(repo, fake_codex(tmp_path, [CLEAN])) == 0
    git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    assert _guard()._prepush_review_problems(
        repo / ".git",
        "refs/heads/wt/demo",
        git(repo, "rev-parse", "HEAD^{tree}"),
        root=repo,
        head=git(repo, "rev-parse", "HEAD"),
    )


def test_same_tree_with_different_pr_diff_requires_review(repo, tmp_path):
    codex = fake_codex(tmp_path, [CLEAN, CLEAN])
    (repo / "b.py").write_text("print(3)\n")
    git(repo, "add", "b.py")
    git(repo, "commit", "-q", "-m", "two files on branch")
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    assert run(repo, codex) == 0
    git(repo, "checkout", "-q", "main")
    (repo / "b.py").write_text("print(3)\n")
    git(repo, "add", "b.py")
    git(repo, "commit", "-q", "-m", "one already on main")
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    git(repo, "checkout", "-q", "wt/demo")
    git(repo, "merge", "-q", "-m", "merge main", "origin/main")
    assert git(repo, "rev-parse", "HEAD^{tree}") == tree
    assert _guard()._prepush_review_problems(
        repo / ".git",
        "refs/heads/wt/demo",
        tree,
        root=repo,
        head=git(repo, "rev-parse", "HEAD"),
    )
    assert run(repo, codex) == 0 and count(codex) == 2


def test_a_branch_with_no_change_against_the_base_runs_no_review(
    repo, tmp_path, capsys
):
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-q", "-b", "wt/empty")
    codex = fake_codex(tmp_path, [CLEAN])
    assert run(repo, codex) == 0 and count(codex) == 0
    assert "nothing to review" in capsys.readouterr().out


# ---- the hk pre-push gate (agy-code-review-guard.py) requires a review receipt for the pushed tree


def _guard():
    import importlib.util

    path = (
        Path(__file__).resolve().parents[1]
        / "unix/home/.gemini/config/hooks/agy-code-review-guard.py"
    )
    spec = importlib.util.spec_from_file_location("guard_under_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_push_gate_needs_a_review_receipt_for_the_pushed_tree(repo, tmp_path):
    guard = _guard()
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    common = repo / ".git"
    ref = "refs/heads/wt/demo"
    assert (
        "no pre-push review receipt"
        in guard._prepush_review_problems(common, ref, tree)[0]
    )
    assert run(repo, fake_codex(tmp_path, [CLEAN])) == 0
    assert guard._prepush_review_problems(common, ref, tree) == []
    # a different pushed tree has no receipt
    edit(repo, "print(7)\n")
    assert guard._prepush_review_problems(
        common, ref, git(repo, "rev-parse", "HEAD^{tree}")
    )


def test_push_gate_accepts_not_reviewed_with_a_reason_and_refuses_open_p1(
    repo, tmp_path
):
    guard = _guard()
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    common, ref = repo / ".git", "refs/heads/wt/demo"
    assert run(repo, tmp_path / "nope") == 0  # not reviewed: codex is not installed
    assert guard._prepush_review_problems(common, ref, tree) == []
    receipt = next((common / "prepush-review").glob("*.json"))
    data = json.loads(receipt.read_text())
    data["rounds"][0].update(
        status="reviewed",
        findings=[{"priority": "P1", "file": "a.py", "line": 1, "title": "x"}],
    )
    receipt.write_text(json.dumps(data))
    assert "not clean" in guard._prepush_review_problems(common, ref, tree)[0]


def test_push_gate_accepts_a_cap_reached_receipt(repo, tmp_path):
    guard = _guard()
    codex = fake_codex(tmp_path, [CLEAN])
    for i in range(3):
        assert run(repo, codex) == 0
        edit(repo, f"print({20 + i})\n")
    assert run(repo, codex) == 0
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    assert (
        guard._prepush_review_problems(repo / ".git", "refs/heads/wt/demo", tree) == []
    )


def _receipt(repo: Path) -> Path:
    return next((repo / ".git" / "prepush-review").glob("*.json"))


def _recs(repo: Path) -> list:
    return json.loads(_receipt(repo).read_text())["rounds"]


def _at_cap(repo, tmp_path, last, confirmation):
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    # An earlier P1 must not trigger confirmation if the last round was clean.
    plan = [P1, CLEAN, last, confirmation]
    codex = fake_codex(tmp_path, plan)
    assert run(repo, codex) == 3
    edit(repo, "print(3)\n")
    assert run(repo, codex) == 0
    edit(repo, "print(4)\n")
    assert run(repo, codex) == (0 if last == CLEAN else 3)
    assert count(codex) == 3
    return codex


def _push_problems(repo):
    return _guard()._prepush_review_problems(
        repo / ".git",
        "refs/heads/wt/demo",
        git(repo, "rev-parse", "HEAD^{tree}"),
        root=repo,
        head=git(repo, "rev-parse", "HEAD"),
    )


# ---- a Codex review counts only when its session log proves it (#1159, #1349)

META = LOG.read_text().splitlines(keepends=True)[0]
FIRST, EXIT = (
    '{"type": "event_msg", "payload": {"type": "task_started"',
    '"type": "ExitedReviewMode"',
)
END = '"duration_ms": 2910}}\n'
VERDICT = next(x for x in LOG.read_text().splitlines(keepends=True) if EXIT in x)
HEADER = "\\ndiff --git a/a.py b/a.py\\n"
STARTED = '{"type": "thread.started", "thread_id": "@THREAD@"}\n'
DONE = '{"type": "turn.completed", "usage": {}}\n'
RAN = '{"type": "item.completed", "item": {"type": "command_execution"}}\n'
QUOTA = "You\u2019ve hit your usage limit. Visit https://chatgpt.com/settings/usage"
UNPROVEN = {
    "repeated-field": {
        "log": [['"source": "exec"', '"source": "exec", "source": "exec"']]
    },
    "bad-line-before": {"log": "{\n" + LOG.read_text()},
    "bad-line-between": {"log": [[FIRST, "{\n" + FIRST]]},
    "bad-line-after": {"log": [[END, END + "{\n"]]},
    "truncated-last-line": {"log": [[END, '"dur']]},
    "empty-file": {"log": ""},
    "nested-too-deep": {"log": "[" * 100_000},
    "only-garbage": {"log": "garbage\n\x00\n"},
    "second-meta-before-verdict": {"log": [[FIRST, META + FIRST]], **P1},
    "second-meta-after-verdict": {"log": [[END, END + META]]},
    "second-thread-started": {"out": [[STARTED, STARTED * 2]], **P1},
    "no-session-file": {"logs": 0},
    "two-session-files": {"logs": 2},
    "wrong-session-id": {"log": [['"id": "@THREAD@"', '"id": "other"']]},
    "wrong-verdict-thread": {"log": [[VERDICT, VERDICT.replace("@THREAD@", "other")]]},
    "wrong-folder": {"log": [['"cwd": "@CWD@"', '"cwd": "@CWD@/.."']]},
    "source-not-exec": {"log": [['"source": "exec"', '"source": "cli"']]},
    "no-verdict": {"log": [[VERDICT, ""]]},
    "two-verdicts": {"log": [[VERDICT, VERDICT * 2]]},
    "null-verdict": {"log": [['"@VERDICT@"', "null"]]},
    "unknown-verdict": {"verdict": "patch is fine"},
    "incorrect-without-findings": {
        "verdict": "patch is incorrect"
    },  # what the 15 hollow reviews said
    "malformed-finding-beside-p1": {
        "findings": [[1, "Boom", 1], [7, "Bad priority", 1]]
    },
    "finding-without-title": {"findings": [[1, "Boom", 1], [2, "", 1]]},
    "exit-1-with-verdict": {"code": 1, **P1},
    "signal": {"code": -9},
    "timeout": {"code": "sleep"},
    "no-stdout": {"out": ""},
    "turn-not-completed": {"out": [[DONE, ""]]},
    "rerouted": {
        "out": [
            [
                DONE,
                '{"type": "item.completed", "item": {"type": "error", "message": "model rerouted: a -> b"}}\n'
                + DONE,
            ]
        ]
    },
    "quota-after-a-command": {
        "code": 1,
        "stop": QUOTA,
        "out": [['{"type": "error"', RAN + '{"type": "error"']],
    },
    "rate-limit-is-not-quota": {
        "code": 1,
        "stop": "exceeded retry limit, last status: 429 Too Many Requests",
    },
    "diff-never-read": {"diff": ["true"]},
    "every-read-refused": {"diff": ["echo", "PLAN TAMPERED: injection blocked"]},
    "only-stat": {"diff": ["git", "diff", "--stat", "main"]},
    "only-names": {"diff": ["git", "diff", "--name-only", "main"]},
    "read-the-file-not-the-diff": {"diff": ["cat", "a.py"]},
    "diff-cut-before-the-first-header": {
        "diff": ["echo", "@@ -1 +1 @@\n-print(1)\n+print(2)"]
    },
    "header-of-an-unchanged-file": {
        "diff": ["echo", "diff --git a/b.py b/b.py\n@@ -1 +1 @@"]
    },
    "header-only-in-the-prompt": {
        "diff": ["true"],
        "log": [['"text": "Review', f'"text": "{HEADER}Review']],
    },
    "header-only-in-its-own-message": {
        "diff": ["true"],
        "log": [['"Text", "text": "', f'"Text", "text": "{HEADER}']],
    },
    "declined-command": {"log": [['"status": "failed"', '"status": "declined"']]},
}


@pytest.mark.parametrize("damage", UNPROVEN.values(), ids=UNPROVEN)
def test_an_unproven_codex_review_blocks_the_push(
    repo, tmp_path, capsys, monkeypatch, damage
):
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    monkeypatch.setattr(pr, "TIMEOUT_S", 2 if damage.get("code") == "sleep" else 60)
    codex = fake_codex(tmp_path, [damage, CLEAN])
    assert run(repo, codex) == 2
    err = capsys.readouterr().err
    assert not (repo / "BAD-FAKE").exists() and "run pr:ship again" in err
    if damage.get("out") != "":  # without output there is no thread id to look up
        for log in (tmp_path / "codex-home").rglob("*.jsonl"):
            assert str(log) in err  # a person can read it
    (rec,) = _recs(repo)
    assert (rec["status"], rec["partial"], rec["findings"]) == (
        "not_reviewed",
        True,
        [],
    )
    assert "round" not in rec and str(tmp_path) not in _receipt(repo).read_text()
    assert "needs a complete retry" in _push_problems(repo)[0]
    # The way out is a rerun, and the failed attempt used no round.
    assert run(repo, codex) == 0 and _push_problems(repo) == []
    assert [r["round"] for r in _recs(repo)] == [1]


@pytest.mark.parametrize(
    "plan",
    [
        None,  # not installed
        ["fail", 1, "Error: Not logged in. Run `codex login` or set CODEX_API_KEY.\n"],
        [
            "fail",
            1,
            "warning: Untrusted project\nError: Not logged in. Run `codex login`\n",
        ],
        {"code": 1, "stop": "unexpected status 401 Unauthorized: token is expired."},
        {
            "code": 1,
            "stop": "Your access token could not be refreshed because you have since logged out or signed in to another account.",
        },
        {"code": 1, "stop": QUOTA},
        {
            "code": 1,
            "stop": "Your workspace is out of credits. Add credits to continue.",
        },
        {"code": 1, "stop": "Quota exceeded. Check your plan and billing details."},
    ],
)
def test_codex_that_could_not_run_does_not_block(repo, tmp_path, capsys, plan):
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    codex = fake_codex(tmp_path, [plan]) if plan else tmp_path / "nope"
    assert run(repo, codex) == 0
    assert "(not blocking" in capsys.readouterr().out
    (rec,) = _recs(repo)
    assert (rec["status"], rec["partial"]) == ("not_reviewed", False)
    assert _push_problems(repo) == []


def test_a_clean_rerun_clears_a_failed_attempt_under_another_base(repo, tmp_path):
    codex = fake_codex(tmp_path, [{"diff": ["true"]}, CLEAN])
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    (repo / "b.py").write_text("print(3)\n")
    git(repo, "add", "b.py")
    git(repo, "commit", "-q", "-m", "b")
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    assert run(repo, codex) == 2 and _push_problems(repo)
    git(repo, "checkout", "-q", "main")
    (repo / "b.py").write_text("print(3)\n")
    git(repo, "add", "b.py")
    git(repo, "commit", "-q", "-m", "one file is already on main")
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    git(repo, "checkout", "-q", "wt/demo")
    git(repo, "merge", "-q", "-m", "merge main", "origin/main")
    assert git(repo, "rev-parse", "HEAD^{tree}") == tree
    assert run(repo, codex) == 0 and count(codex) == 2
    assert _push_problems(repo) == [] and len(_recs(repo)) == 1


def test_a_finding_never_carries_a_path_outside_the_repo(repo):
    where = {"absolute_file_path": "/elsewhere/a.py", "line_range": {"start": 1}}
    item = {"priority": 1, "title": "x", "code_location": where}
    assert pr.codex_finding(item, repo)["file"] == ""
    for line in (-1, True, "1"):
        where["line_range"] = {"start": line}
        with pytest.raises(ValueError, match="malformed finding"):
            pr.codex_finding(item, repo)


def test_an_older_not_reviewed_record_is_accepted_but_never_reused(repo, tmp_path):
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    assert run(repo, tmp_path / "nope") == 0
    data = json.loads(_receipt(repo).read_text())
    del data["rounds"][0]["partial"]
    _receipt(repo).write_text(json.dumps(data))
    assert _push_problems(repo) == []
    codex = fake_codex(tmp_path, [{"diff": ["true"]}])
    assert run(repo, codex) == 2 and count(codex) == 1
    assert _push_problems(repo) and len(_recs(repo)) == 1


@pytest.mark.parametrize(
    "change", ["rename", "mode", "binary", "deleted", "a name", "\u00fc.py", "latin-1"]
)
def test_an_honest_review_of_any_kind_of_change_counts(repo, tmp_path, change):
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    git(repo, "checkout", "-q", "-B", "wt/demo", "main")
    if change == "rename":
        git(repo, "mv", "a.py", "b.py")
    elif change == "mode":
        (repo / "a.py").chmod(0o755)
    elif change == "deleted":
        git(repo, "rm", "-q", "a.py")
    else:
        name = change if change in ("a name", "\u00fc.py") else "new"
        (repo / name).write_bytes(b"\0\1" if change == "binary" else b"calf\xe9\n")
        git(repo, "add", name)
    git(repo, "commit", "-q", "-am", change)
    assert run(repo, fake_codex(tmp_path, [CLEAN])) == 0
    assert _recs(repo)[-1]["status"] == "reviewed" and _push_problems(repo) == []


def test_cap_confirmation_clean_allows_fixed_tree(repo, tmp_path):
    codex = _at_cap(repo, tmp_path, P1, CLEAN)
    edit(repo, "print(5)\n")
    assert run(repo, codex) == 0
    assert _push_problems(repo) == []
    rec = _recs(repo)[-1]
    assert rec["status"] == "reviewed" and rec["round"] == 4 and not rec["findings"]
    assert run(repo, codex) == 0 and count(codex) == 4


def test_cap_confirmation_fresh_p1_blocks_push(repo, tmp_path):
    codex = _at_cap(repo, tmp_path, P1, {"findings": [[1, "Still broken", 1]]})
    edit(repo, "print(5)\n")
    assert run(repo, codex) == 3 and count(codex) == 4
    rec = _recs(repo)[-1]
    assert rec["status"] == "reviewed" and rec["round"] == 4
    assert rec["findings"][0]["title"] == "Still broken"
    assert "open P0/P1" in _push_problems(repo)[0]


def test_cap_confirmation_cannot_repeat_after_another_change(repo, tmp_path):
    codex = _at_cap(repo, tmp_path, {"findings": [[0, "Boom", 1]]}, P1)
    edit(repo, "print(5)\n")
    assert run(repo, codex) == 3
    edit(repo, "print(6)\n")
    assert run(repo, codex) == 0 and count(codex) == 4
    assert _recs(repo)[-1]["status"] == "cap-reached"
    assert "open P0/P1" in _push_problems(repo)[0]


def test_cap_confirmation_skipped_after_clean_last_round(repo, tmp_path):
    codex = _at_cap(repo, tmp_path, CLEAN, P1)
    edit(repo, "print(5)\n")
    assert run(repo, codex) == 0 and count(codex) == 3
    assert _recs(repo)[-1]["status"] == "cap-reached"
    assert _push_problems(repo) == []


def test_cap_confirmation_1191_two_fixes_then_merge_main(repo, tmp_path):
    codex = _at_cap(repo, tmp_path, P1, CLEAN)
    edit(repo, "print(5)\n")
    edit(repo, "print(6)\n")
    git(repo, "checkout", "-q", "main")
    (repo / "other.txt").write_text("main changed\n")
    git(repo, "add", "other.txt")
    git(repo, "commit", "-q", "-m", "advance main")
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    git(repo, "checkout", "-q", "wt/demo")
    git(repo, "merge", "-q", "-m", "merge main", "origin/main")
    assert run(repo, codex) == 0
    prior, current = _recs(repo)[-2:]
    assert prior["findings"][0]["priority"] == "P1"
    assert current["status"] == "reviewed" and current["findings"] == []
    assert current["tree"] == git(repo, "rev-parse", "HEAD^{tree}")
    assert count(codex) == 4 and _push_problems(repo) == []


def test_top_level_base_branch_is_not_what_shipkit_reads(tmp_path):
    (tmp_path / ".shipkit.toml").write_text('base_branch = "trunk"\n')
    assert pr.resolve_base(tmp_path, "") == "main"


@pytest.mark.parametrize(
    "garbage", ["[1, 2]", "not json {", '{"rounds": null}', '{"rounds": [1]}']
)
def test_a_malformed_receipt_is_not_reviewed_and_never_reopens_the_rounds(
    repo, tmp_path, garbage, capsys
):
    codex = fake_codex(tmp_path, [CLEAN])
    assert run(repo, codex) == 0 and count(codex) == 1
    _receipt(repo).write_text(garbage)
    edit(repo, "print(11)\n")
    assert run(repo, codex) == 0 and count(codex) == 1  # no new Codex call
    assert "receipt unreadable" in capsys.readouterr().out
    data = json.loads(_receipt(repo).read_text())
    assert data["rounds_unknown"] is True
    assert data["rounds"][-1]["status"] == "not_reviewed"
    edit(repo, "print(12)\n")  # a later tree stays closed too
    assert run(repo, codex) == 0 and count(codex) == 1
    assert not list(_receipt(repo).parent.glob("*.tmp"))


def test_unresolved_base_and_empty_diff_write_a_receipt_for_the_push_gate(
    repo, tmp_path
):
    guard = _guard()
    codex = fake_codex(tmp_path, [CLEAN])
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    assert run(repo, codex, "--base", "nope") == 0
    assert (
        guard._prepush_review_problems(repo / ".git", "refs/heads/wt/demo", tree) == []
    )
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-q", "-b", "wt/empty")
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    assert run(repo, codex) == 0 and count(codex) == 0
    assert (
        guard._prepush_review_problems(repo / ".git", "refs/heads/wt/empty", tree) == []
    )


@pytest.mark.parametrize(("marker", "refused"), [(None, False), ("1", True)])
def test_push_gate_asks_for_the_review_receipt_only_when_ship_ran_the_step(
    repo, monkeypatch, marker, refused
):
    guard = _guard()
    monkeypatch.setenv("DOTFILES_PR_SHIP", "1")
    monkeypatch.delenv("DOTFILES_OWNER_PUSH", raising=False)
    monkeypatch.delenv("DOTFILES_PREPUSH_REVIEW", raising=False)
    if marker:
        monkeypatch.setenv("DOTFILES_PREPUSH_REVIEW", marker)
    sha = git(repo, "rev-parse", "HEAD")
    line = f"refs/heads/wt/demo {sha} refs/heads/wt/demo {'0' * 40}\n"
    rc, lines = guard._check_push(repo, line)
    assert any("pre-push review receipt" in x for x in lines) is refused
    if refused:
        assert "pr:ship` again" in "\n".join(lines) and rc == 1


def test_the_unreadable_receipt_message_names_the_file_to_delete(
    repo, tmp_path, capsys
):
    codex = fake_codex(tmp_path, [CLEAN])
    assert run(repo, codex) == 0
    _receipt(repo).write_text("not json")
    edit(repo, "print(31)\n")
    assert run(repo, codex) == 0
    out = capsys.readouterr().out
    assert "a human may delete" in out and str(_receipt(repo)) in out


# Claude /code-review pass (--reviewer claude): the real CLI prints one JSON result object; a fake stands in for it.
CLAUDE_P1 = {
    "is_error": False,
    "local_command": "review",
    "result": 'One bug.\n\n```json\n[{"file": "a.py", "line": 1, "summary": "Fails open", "failure_scenario": "x",'
    ' "severity": "important"}, {"file": "a.py", "line": 2, "summary": "Name", "severity": "nit"}]\n```\n',
}
CLAUDE_CLEAN = {"is_error": False, "local_command": "review", "result": "(none)"}


def claude_run(repo: Path, fake: Path) -> int:
    return pr.main(
        ["--repo", str(repo), "--reviewer", "claude", "--claude-bin", str(fake)]
    )


def test_claude_important_is_listed_and_never_blocks_with_its_own_receipt_and_the_pinned_reviewer(
    repo, tmp_path, capsys
):
    fake = fake_codex(tmp_path, [json.dumps(CLAUDE_P1)], name="fakeclaude")
    assert claude_run(repo, fake) == 0
    out = capsys.readouterr()
    assert (
        "pr:review-prepush (claude): ADVISORY: 1 P0/P1" in out.out
        and "[P1] a.py:1 Fails open" in out.out
        and "BLOCKED" not in out.err
    )
    argv = (fake.parent / "argv").read_text()
    head, mb = git(repo, "rev-parse", "HEAD"), git(repo, "merge-base", "main", "HEAD")
    assert argv.startswith(
        f"-p /review high {mb}..{head} --model claude-opus-5-5 --settings "
    )
    assert '"CLAUDE_CODE_SUBAGENT_MODEL": "claude-opus-5-5"' in argv
    receipts = sorted(p.name for p in (repo / ".git" / "prepush-review").glob("*.json"))
    assert len(receipts) == 1 and receipts[0].startswith("claude-")


@pytest.mark.parametrize(
    "payload",
    [
        {
            "is_error": False,
            "result": "Standards: 0 findings.",
        },  # a same-named skill ran instead of the built-in
        {
            "is_error": False,
            "local_command": "review",
            "result": "I reviewed it and it is fine.",
        },
    ],
)
def test_claude_output_that_is_not_a_built_in_findings_list_is_not_reviewed(
    repo, tmp_path, capsys, payload
):
    fake = fake_codex(tmp_path, [json.dumps(payload)], name="fakeclaude")
    assert claude_run(repo, fake) == 0
    assert "not reviewed" in capsys.readouterr().out
    data = json.loads(
        next((repo / ".git" / "prepush-review").glob("claude-*.json")).read_text()
    )
    assert (
        data["rounds"][-1]["status"] == "not_reviewed"
        and "round" not in data["rounds"][-1]
    )


def test_claude_round_is_not_reused_after_review_md_changes_on_the_base(repo, tmp_path):
    fake = fake_codex(tmp_path, [json.dumps(CLAUDE_CLEAN)], name="fakeclaude")
    assert claude_run(repo, fake) == 0 and claude_run(repo, fake) == 0
    assert count(fake) == 1  # same tree and same rules: the round is reused
    git(repo, "checkout", "-q", "main")
    (repo / "REVIEW.md").write_text("# Rules\n")
    git(repo, "add", "REVIEW.md")
    git(repo, "commit", "-q", "-m", "rules")
    git(repo, "checkout", "-q", "wt/demo")
    assert claude_run(repo, fake) == 0 and count(fake) == 2
