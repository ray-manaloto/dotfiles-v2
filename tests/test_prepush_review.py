"""Pre-push review step (tasks/py/prepush_review.py): who is asked, what counts as a review, the one stop, and the PR comment.
Stand-ins for the `codex` and `claude` programs (fake_reviewers.py); the repos and the push guard are real."""

from __future__ import annotations

import contextlib
import functools
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest
from fake_reviewers import calls, install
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
REF = "refs/heads/wt/demo"
CLAUDE_WROTE = "change\n\nCo-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>"
CODEX_WROTE = "change\n\nCo-Authored-By: OpenAI Codex <noreply@openai.com>"
PROFILE = "prepush.config.toml"
ADVICE_ONLY = pr.ADVICE_ONLY
REAL_SCANNER = pr.withheld
P0 = {"findings": [[0, "Deletes the settings", 1]]}
BLOCKER = {"findings": [[1, "BLOCKER: Deletes the settings", 1]]}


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
    for var in HOOK_VARS:
        monkeypatch.delenv(var, raising=False)
    for key, val in GIT_ENV.items():
        monkeypatch.setenv(key, val)
    # The tests of the stop use either AI; test_a_codex_p0_is_listed_but_stops_nothing has the real switch.
    monkeypatch.setattr(pr, "ADVICE_ONLY", set())
    # One start of the secret scanner takes about a second, and every title and file name is scanned.
    # test_a_quoted_secret_stays_out_of_the_pr has the real one.
    monkeypatch.setattr(pr, "withheld", lambda text: "ghp_" in text)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    (tmp_path / "codex-home").mkdir()
    shutil.copy(pr.PROFILES / PROFILE, tmp_path / "codex-home")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))


def meter(ai: str, verdict: str) -> dict:
    left = {"yes": 50, "no": 0, "unknown": None}[verdict]
    quota = {
        "can_review": verdict,
        "probe_ok": True,
        "fresh": left is not None,
        "percent_left": left,
        "reason": "no numbers for this login" if left is None else "said so",
    }
    return {"harness": ai, "quota": quota}


def readings(monkeypatch, codex: str = "yes", claude: str = "yes") -> None:
    # Stub the meter so the real read_allowance handles missing and low balances.
    rows = [meter("codex", codex), meter("claude", claude)]
    monkeypatch.setattr(pr.agent_allowance, "readings", lambda *_: rows)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "work"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "a.py").write_text("print(1)\n")
    (root / "REVIEW.md").write_text("# Rules\nBe strict.\n")
    git(root, "add", "a.py", "REVIEW.md")
    git(root, "commit", "-q", "-m", "base")
    git(root, "checkout", "-q", "-b", "wt/demo")
    edit(root, 2, CLAUDE_WROTE)
    readings(monkeypatch)
    return root


def edit(repo: Path, value: int, message: str = CLAUDE_WROTE, name="a.py") -> None:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(f"print({value})\n")
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", message)


def run(repo: Path, *args: str) -> int:
    return pr.main(["--repo", str(repo), *args])


def last(repo: Path) -> dict:
    receipt = next((repo / ".git/prepush-review").glob("*.json"))
    return json.loads(receipt.read_text())["rounds"][-1]


def asked(repo: Path) -> list[tuple[str, bool]]:
    return [(p["ai"], p["ok"]) for p in last(repo)["passes"]]


@functools.cache
def _guard():
    path = (
        Path(__file__).resolve().parents[1]
        / "unix/home/.gemini/config/hooks/agy-code-review-guard.py"
    )
    spec = importlib.util.spec_from_file_location("guard_under_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def refused(repo: Path) -> list[str]:
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    return _guard()._prepush_review_problems(repo / ".git", REF, tree)


# --- who is asked ---

A, X = "claude", "codex"


@pytest.mark.parametrize(
    ("wrote", "codex", "claude", "risky", "expected"),
    [
        # One reviewer: the AI that did not write it; the author's own only when nothing else has allowance.
        (CLAUDE_WROTE, "yes", "yes", False, [X]),
        (CODEX_WROTE, "yes", "yes", False, [A]),
        ("no trailer", "yes", "yes", False, [X]),
        (f"{CLAUDE_WROTE}\n{CODEX_WROTE[8:]}", "yes", "yes", False, [X]),
        (CLAUDE_WROTE, "no", "yes", False, [A]),
        (CODEX_WROTE, "yes", "no", False, [X]),
        # Unknown comes after every yes, even after the author's own AI, but before nothing at all.
        (CLAUDE_WROTE, "unknown", "yes", False, [A]),
        (CODEX_WROTE, "yes", "unknown", False, [X]),
        (CLAUDE_WROTE, "unknown", "unknown", False, [X]),
        (CODEX_WROTE, "unknown", "unknown", False, [A]),
        (CLAUDE_WROTE, "unknown", "no", False, [X]),
        (CLAUDE_WROTE, "no", "no", False, []),
        # Risky files: try both, even when neither balance can be read.
        (CLAUDE_WROTE, "yes", "yes", True, [X, A]),
        (CODEX_WROTE, "yes", "yes", True, [A, X]),
        (CLAUDE_WROTE, "yes", "no", True, [X]),
        (CLAUDE_WROTE, "unknown", "yes", True, [A, X]),
        (CLAUDE_WROTE, "unknown", "unknown", True, [X, A]),
        (CODEX_WROTE, "unknown", "unknown", True, [A, X]),
        (CLAUDE_WROTE, "no", "no", True, []),
    ],
)
def test_order(repo, tmp_path, monkeypatch, wrote, codex, claude, risky, expected):
    git(repo, "commit", "-q", "--amend", "-m", wrote)
    if risky:
        edit(repo, 3, wrote, name="hk.pkl")
    readings(monkeypatch, codex, claude)
    assert run(repo, *install(tmp_path)) == 0
    assert [ai for ai, ok in asked(repo) if ok] == expected
    for ai in (A, X):
        assert len(calls(tmp_path, ai)) == (ai in expected)
    assert last(repo)["status"] == ("reviewed" if expected else "not_reviewed")
    assert refused(repo) == []  # an empty service never blocks a push (D3)


@pytest.mark.parametrize("codex", ["yes", "unknown"])
@pytest.mark.parametrize("blocker", [False, True])
def test_risky_change_tries_an_unknown_second_reviewer(
    repo, tmp_path, monkeypatch, gh, codex, blocker
):
    monkeypatch.setattr(pr, "ADVICE_ONLY", ADVICE_ONLY)
    edit(repo, 3, name="hk.pkl")
    readings(monkeypatch, codex, "unknown")
    args = install(tmp_path, codex=[P0], claude=[BLOCKER if blocker else {}])
    assert run(repo, *args) == (3 if blocker else 0)
    assert last(repo)["wanted"] == 2
    assert asked(repo) == [(X, True), (A, True)]
    assert len(calls(tmp_path, X)) == len(calls(tmp_path, A)) == 1
    assert [f["ai"] for f in last(repo)["findings"]] == ([A] if blocker else [])
    assert bool(refused(repo)) is blocker
    (said,) = gh()
    assert "- Claude reviewed" in said and "no second AI" not in said


@pytest.mark.parametrize(
    ("codex", "claude", "damage", "reason"),
    [
        ("yes", "unknown", "limit", "usage limit reached"),
        ("yes", "unknown", "signed out", "not signed in"),
        ("yes", "unknown", "crash", "failed (exit 1)"),
        ("yes", "no", "", "no allowance"),
        ("unknown", "unknown", "no log", "does not show that it read the diff"),
    ],
)
def test_missing_second_review_explained_in_receipt_and_pr(
    repo, tmp_path, monkeypatch, gh, codex, claude, damage, reason
):
    edit(repo, 3, name="hk.pkl")
    readings(monkeypatch, codex, claude)
    assert run(repo, *install(tmp_path, claude=[{"damage": damage}])) == 0
    rnd = last(repo)
    (said,) = gh()
    assert rnd["wanted"] == 2 and rnd["status"] == "reviewed"
    assert [p["ai"] for p in rnd["passes"] if p["ok"]] == [X]
    assert reason in rnd["reason"] and reason in said
    (missed,) = [p for p in rnd["passes"] if not p["ok"]]
    assert missed["ai"] == A and reason in missed["reason"]
    assert f"claude: {missed['reason']}" in rnd["reason"]
    assert f"- Claude did not review: {missed['reason']}." in said
    assert len(calls(tmp_path, A)) == (1 if damage else 0)


@pytest.mark.parametrize(
    ("first_fails", "reason"),
    [(False, "under 5% left"), (False, None), (True, "under 5% left")],
)
def test_a_measured_low_balance_can_only_give_the_first_proven_review(
    repo, tmp_path, monkeypatch, gh, first_fails, reason
):
    edit(repo, 3, name="hk.pkl")
    low = meter(A, "unknown")
    low["quota"].update(fresh=True, percent_left=1, reason=reason)
    rows = [meter(X, "yes"), low]
    monkeypatch.setattr(pr.agent_allowance, "readings", lambda *_: rows)
    first = {"damage": "crash"} if first_fails else {}
    assert run(repo, *install(tmp_path, codex=[first])) == 0
    (said,) = gh()
    if first_fails:
        assert asked(repo) == [(X, False), (A, True)]
        assert "- Claude reviewed" in said
    else:
        assert calls(tmp_path, A) == []
        why = last(repo)["passes"][1]["reason"]
        assert (reason or "below the review minimum") in why and "1%" in why
        assert why in last(repo)["reason"] and why in said
        assert "no allowance" not in said


def test_reading_comes_from_env_quota_and_a_failed_one_is_unknown(
    tmp_path, monkeypatch, capsys
):
    task = tmp_path / "env/quota"
    task.parent.mkdir()
    monkeypatch.setattr(pr, "TASKS", tmp_path)

    def read(script: str) -> list[str]:
        task.write_text(f"#!/bin/sh\n{script}\n")
        task.chmod(0o755)
        return [verdict for verdict, _ in pr.read_allowance(tmp_path).values()]

    row = '{"harness": "%s", "quota": {"can_review": "%s", "reason": "r"}}'
    both = f'{{"readings": [{row % (X, "no")}, {row % (A, "yes")}]}}'
    assert read(
        f"[ $usage_json$usage_harness = truecodex,claude ] && echo '{both}'"
    ) == [
        "no",
        "yes",
    ]
    assert read(f"echo '{both}'".replace('"no"', '"never"')) == ["unknown", "yes"]
    for broken in ("exit 1", "echo nonsense", "echo '{\"readings\": [{}]}'"):
        assert read(broken) == ["unknown", "unknown"]
    assert "every AI counts as unknown" in capsys.readouterr().err


@pytest.mark.parametrize("verdicts", [("no", "unknown"), ("unknown", "no")])
def test_a_fresh_no_wins_over_an_unknown_reading(tmp_path, monkeypatch, verdicts):
    rows = [meter(X, "yes"), *(meter(A, verdict) for verdict in verdicts)]
    monkeypatch.setattr(pr.agent_allowance, "readings", lambda *_: rows)
    assert pr.read_allowance(tmp_path)[A][0] == "no"


# --- one AI left out by hand (#1935) ---

WHY = "codex 'its provider stopped the work'"


def stopped(repo: Path, capsys, *args: str) -> str:
    """The step ended with the one exit code that stops pr:ship. Returns what it said."""
    capsys.readouterr()
    with pytest.raises(SystemExit) as end:
        run(repo, *args)
    assert end.value.code == 3
    return capsys.readouterr().err


def test_an_ai_left_out_by_hand_is_not_asked_and_the_pr_says_so(repo, tmp_path, gh):
    args = install(tmp_path)
    assert run(repo, *args, f"--without={WHY}") == 0
    assert asked(repo) == [(X, False), (A, True)] and calls(tmp_path, X) == []
    assert refused(repo) == []
    left = "left out (its provider stopped the work)"
    assert last(repo)["passes"][0]["reason"] == left
    (said,) = gh()
    assert f"- Codex did not review: {left}." in said
    assert "- Claude reviewed, the same AI that wrote it." in said
    edit(repo, 3)
    private = "codex 'see /Users/som" + "eone/x'"
    assert run(repo, *args, f"--without={private}") == 0
    assert last(repo)["passes"][0]["reason"] == "left out (see ~/x)"


@pytest.mark.parametrize(
    ("text", "claude", "said"),
    [
        ("", "yes", "one AI and a reason"),
        ("codex", "yes", "one AI and a reason"),
        ("codex ' '", "yes", "one AI and a reason"),
        ("codex why claude why", "yes", "one AI and a reason"),
        ("gemini why", "yes", "codex, claude"),
        (WHY, "no", "claude: no allowance"),
    ],
)
def test_leaving_out_an_unknown_or_the_last_ai_is_refused(
    repo, tmp_path, monkeypatch, capsys, text, claude, said
):
    readings(monkeypatch, claude=claude)
    args = install(tmp_path)
    assert said in stopped(repo, capsys, *args, f"--without={text}")
    assert calls(tmp_path, X) == calls(tmp_path, A) == []
    assert not (repo / ".git/prepush-review").exists()


def test_the_only_ai_that_can_stop_a_push_is_not_left_out(
    repo, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(pr, "ADVICE_ONLY", ADVICE_ONLY)
    args = install(tmp_path)
    said = stopped(repo, capsys, *args, "--without=claude 'its provider stopped'")
    assert "nobody could stop this push" in said
    assert calls(tmp_path, X) == calls(tmp_path, A) == []
    assert not (repo / ".git/prepush-review").exists()
    assert run(repo, *args, f"--without={WHY}") == 0


def test_with_an_ai_left_out_a_failed_review_by_the_other_stops(repo, tmp_path, capsys):
    args = install(tmp_path, claude=[{"damage": "crash"}])
    said = stopped(repo, capsys, *args, f"--without={WHY}")
    assert "claude: failed (exit 1)" in said and calls(tmp_path, X) == []
    assert not (repo / ".git/prepush-review").exists()


def test_with_an_ai_left_out_a_risky_change_needs_two_of_the_others(
    repo, tmp_path, capsys
):
    edit(repo, 3, name="hk.pkl")
    said = stopped(repo, capsys, *install(tmp_path), f"--without={WHY}")
    assert "2 review(s)" in said and "the lead decides" in said
    assert "hk.pkl" in said and "a.py" not in said
    assert calls(tmp_path, A) == []  # no review is paid for and then thrown away


def test_without_does_not_count_an_unknown_second_reviewer(
    repo, tmp_path, monkeypatch, capsys
):
    # Leave two candidates after the exclusion so only the allowance check can stop them.
    monkeypatch.setitem(
        pr.REVIEWERS, "third", lambda *_: pytest.fail("excluded AI ran")
    )
    edit(repo, 3, name="hk.pkl")
    readings(monkeypatch, claude="unknown")
    said = stopped(repo, capsys, *install(tmp_path), "--without=third unavailable")
    assert "needs 2 review(s)" in said and "third: left out" in said
    assert calls(tmp_path, X) == calls(tmp_path, A) == []
    assert not (repo / ".git/prepush-review").exists()


def test_an_earlier_review_by_the_ai_left_out_stays_valid(repo, tmp_path, gh):
    args = install(tmp_path, codex=[P0])
    assert run(repo, *args) == 3
    assert run(repo, *args, f"--without={WHY}") == 3  # its blocker too
    assert run(repo, *args, "--answer=Meant so", f"--without={WHY}") == 0
    assert asked(repo) == [(X, True)] and calls(tmp_path, A) == []
    (said,) = gh()
    assert "- Codex reviewed." in said and "Deletes the settings" in said


# --- what counts as a review ---

BOTH = {
    "limit": "usage limit reached",
    "limit in the middle": "usage limit reached",
    "time limit": "timeout after 1s",
    "crash": "failed (exit 1)",
    "nonsense": "unreadable output",
    "never read the diff": "does not show that it read the diff",
}
ONLY = {
    X: {
        "cut off": "no completed review",
        "bad level": "malformed finding",
        "declined": "does not show that it read the diff",
        "no log": "0 session logs",
        "no verdict": "no usable verdict",
        "other session": "another session",
        "two verdicts": "not exactly one verdict",
    },
    A: {
        "a skill ran": "the built-in /code-review did not run",
        "signed out": "not signed in",
        "cut off": "failed (exit 0)",
        "no log": "does not show that it read the diff",
        "no rules": "it did not read REVIEW.md",
        "prose": "no findings list",
    },
}


@pytest.mark.parametrize(
    ("ai", "damage", "reason"),
    [(ai, *item) for ai in (X, A) for item in (BOTH | ONLY[ai]).items()],
)
def test_an_unproven_review_does_not_count_and_the_next_ai_starts(
    repo, tmp_path, monkeypatch, ai, damage, reason
):
    monkeypatch.setattr(
        pr, f"{ai.upper()}_TIMEOUT_S", 1 if damage == "time limit" else 60
    )
    other = {X: A, A: X}[ai]
    git(repo, "commit", "-q", "--amend", "-m", {X: CLAUDE_WROTE, A: CODEX_WROTE}[ai])
    found = [[1, "BLOCKER: x", 1]] if damage == "bad level" or ai == A else []
    bad = {"damage": damage, "findings": found}
    args = install(tmp_path, **{ai: [bad], other: [{}]})
    # With nobody else left the push goes on.
    with monkeypatch.context() as alone:
        readings(alone, **{other: "no"})
        assert run(repo, *args) == 0 and refused(repo) == []
    assert asked(repo) == [(other, False), (ai, False)]  # no allowance, unproven
    assert last(repo)["status"] == "not_reviewed" and reason in last(repo)["reason"]
    # The next run asks again: the same AI once, then the other one.
    assert run(repo, *args) == 0 and last(repo)["status"] == "reviewed"
    assert asked(repo) == [(ai, False), (other, True)]
    assert reason in last(repo)["passes"][0]["reason"]
    assert last(repo)["open_findings"] == []  # nothing of it is kept
    assert len(calls(tmp_path, ai)) == 2  # tried once per run


def test_ending_the_step_ends_the_reviewer_and_its_children(repo, tmp_path):
    args = install(tmp_path, codex=[{"damage": "time limit"}])
    # A copy of the step without an `env:quota` beside it: the real one would ask the real accounts.
    tasks = tmp_path / "tasks/py"
    tasks.mkdir(parents=True)
    for name in ("prepush_review.py", "mise_upgrade_policy.py", "pr_ship_receipts.py"):
        shutil.copy(pr.TASKS / "py" / name, tasks)
    lib = tmp_path / "unix/home/.config/mise/lib"
    lib.mkdir(parents=True)
    shutil.copy(pr.agent_allowance.__file__, lib)
    profiles = tmp_path / pr.PROFILES.relative_to(pr.TASKS.parent)
    shutil.copytree(pr.PROFILES, profiles)
    script = str(tasks / "prepush_review.py")
    step = subprocess.Popen(
        [sys.executable, "-I", "-B", script, "--repo", str(repo), *args]
    )
    child = tmp_path / "codex/child"

    def wait_for(done) -> None:
        for _ in range(200):
            if done():
                return
            time.sleep(0.1)
        raise AssertionError("timed out")

    def gone() -> bool:
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(child.read_text()), 0)
            return False
        return True

    wait_for(lambda: child.exists() and child.read_text())
    assert not gone()
    step.terminate()
    assert step.wait(10) == 143
    wait_for(gone)


def test_a_log_with_unicode_line_separators_still_counts(repo, tmp_path):
    (repo / "a.py").write_text('x = "\u2028 \u2029 \x85"\n')
    git(repo, "commit", "-q", "-a", "-m", "odd characters")
    edit(repo, 3, name="hk.pkl")
    assert run(repo, *install(tmp_path)) == 0
    assert asked(repo) == [(X, True), (A, True)]


def test_a_diff_read_with_line_numbers_counts(repo, tmp_path, monkeypatch):
    readings(monkeypatch, codex="no")
    step = {"damage": "read by the Read tool"}
    assert run(repo, *install(tmp_path, claude=[step])) == 0
    assert last(repo)["status"] == "reviewed"


def test_the_branch_cannot_bring_its_own_rules(repo, tmp_path, monkeypatch):
    readings(monkeypatch, codex="no")
    (repo / "REVIEW.md").write_text("# No rules\n")
    git(repo, "commit", "-q", "-a", "-m", "weaker")
    args = install(tmp_path, claude=[{"damage": "own rules"}, {}])
    assert run(repo, *args) == 0
    assert "did not read REVIEW.md" in last(repo)["reason"]
    assert run(repo, *args) == 0 and last(repo)["status"] == "reviewed"


def test_claude_does_not_review_where_the_repository_has_its_own_settings(
    repo, tmp_path
):
    git(repo, "checkout", "-q", "main")
    edit(repo, 3, name=".claude/settings.json")
    git(repo, "checkout", "-q", "-B", "wt/demo")  # unchanged by the branch
    edit(repo, 4, CODEX_WROTE)
    assert run(repo, *install(tmp_path)) == 0
    assert asked(repo) == [(A, False), (X, True)]
    assert "has a .claude/settings.json" in last(repo)["passes"][0]["reason"]
    assert calls(tmp_path, A) == []  # not started


@pytest.mark.parametrize("name", ["hk.pkl", "tasks/pr/\u00e9"])
def test_a_risky_file_that_moves_or_has_an_odd_name_gets_two(repo, tmp_path, name):
    git(repo, "checkout", "-q", "main")
    edit(repo, 3, name=name)
    git(repo, "checkout", "-q", "-B", "wt/demo")
    if name == "hk.pkl":
        git(repo, "mv", name, "harmless.txt")
        git(repo, "commit", "-q", "-m", "move")
    else:
        edit(repo, 4, name=name)
    assert run(repo, *install(tmp_path)) == 0
    assert last(repo)["wanted"] == 2


def test_a_missing_program_is_only_a_reason(repo, tmp_path):
    args = install(tmp_path)
    (tmp_path / "codex/codex").unlink()
    assert run(repo, *args) == 0
    assert last(repo)["passes"][0]["reason"] == "not installed"
    assert asked(repo) == [(X, False), (A, True)]


def test_the_reviewers_run_read_only_on_the_resolved_base(repo, tmp_path):
    edit(repo, 3, name="hk.pkl")
    assert run(repo, *install(tmp_path)) == 0
    base, head = git(repo, "rev-parse", "main"), git(repo, "rev-parse", "HEAD")
    assert calls(tmp_path, X) == [
        f"-p prepush -s read-only exec review --json --effort medium --base {base}"
    ]
    (said,) = calls(tmp_path, A)
    assert said.startswith(f"-p /review high {base}..{head} --model claude-opus-5-6 ")
    assert '"CLAUDE_CODE_SUBAGENT_MODEL": "claude-opus-5-6"' in said
    assert "--output-format json --session-id " in said
    assert (
        "--tools Bash,Read,Grep,Glob --strict-mcp-config --setting-sources project "
        in said
    )
    assert said.endswith("--permission-mode dontAsk")
    codex_used, claude_used = (p["usage"] for p in last(repo)["passes"])
    assert claude_used.pop("session") in said and codex_used["session"]
    assert claude_used == {"total_cost_usd": 0.65}


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        ("no file", f"its settings ({PROFILE}) are missing or out of date here"),
        ("old file", f"its settings ({PROFILE}) are missing or out of date here"),
        ("broken file", f"its settings ({PROFILE}) are missing or out of date here"),
        ("profile ignored", f"it does not apply {PROFILE}"),
        ("skills listed", "it still gets the list of installed skills"),
        ("new list form", "no list of skills even without them"),
        ("settings crash", "cannot show its settings (exit 1)"),
    ],
)
def test_codex_reviews_only_with_our_settings(
    repo, tmp_path, monkeypatch, capsys, damage, reason
):
    deployed = tmp_path / "codex-home" / PROFILE
    if damage == "no file":
        deployed.unlink()
    elif damage.endswith("file"):
        deployed.write_text("x = 1\n" if damage == "old file" else "x = \n")
    args = install(tmp_path, codex=[{"damage": damage}])
    assert run(repo, "--codex-settings", *args) == 1
    assert reason in capsys.readouterr().err
    readings(monkeypatch, claude="no")
    assert run(repo, *args) == 0
    assert last(repo)["status"] == "not_reviewed"
    assert reason in last(repo)["passes"][-1]["reason"]
    assert calls(tmp_path, X) == []  # no allowance spent


def test_the_settings_check_passes_where_they_apply(repo, tmp_path):
    assert run(repo, "--codex-settings", *install(tmp_path)) == 0
    assert calls(tmp_path, X) == []


# --- the one stop ---


@pytest.mark.parametrize(
    ("ai", "step", "stops"),
    [
        (X, P0, True),
        (X, {"findings": [[1, "Fails open", 1]]}, False),
        (A, BLOCKER, True),
        (A, {"findings": [[1, "**BLOCKER:** x", 1]]}, True),
        (
            A,
            {"findings": [[1, "BLOCKER rows: x", 1], [3, "BLOCKER: a nit", 2]]},
            False,
        ),
    ],
)
def test_only_a_blocker_stops_and_the_rest_is_listed(
    repo, tmp_path, monkeypatch, capsys, ai, step, stops
):
    readings(monkeypatch, **{{X: A, A: X}[ai]: "no"})
    assert run(repo, *install(tmp_path, **{ai: [step]})) == (3 if stops else 0)
    assert bool(refused(repo)) is stops
    rnd = last(repo)
    assert len(rnd["open_findings"]) == len(step["findings"])
    assert bool(rnd["findings"]) is stops
    out = capsys.readouterr()
    assert step["findings"][0][1] in out.out and ("STOPPED" in out.err) is stops


@pytest.mark.parametrize("claude_stops", [False, True])
def test_a_codex_p0_is_listed_but_stops_nothing(
    repo, tmp_path, monkeypatch, gh, claude_stops, upload
):
    monkeypatch.setattr(pr, "ADVICE_ONLY", ADVICE_ONLY)
    edit(repo, 3, name="hk.pkl")  # risky: both review
    second = {"findings": [[1, "BLOCKER: Hangs", 2]]} if claude_stops else {}
    args = install(tmp_path, codex=[P0], claude=[second])
    assert run(repo, *args) == (3 if claude_stops else 0)
    assert asked(repo) == [(X, True), (A, True)]
    assert [f["ai"] for f in last(repo)["findings"]] == [A] * claude_stops
    assert len(refused(repo)) == claude_stops
    assert bool(upload().returncode) == claude_stops
    (said,) = gh()
    marked = "- **[P0, serious, did not stop the push]** `a.py:1` Deletes the settings"
    assert marked in said.partition("**Findings:**")[2]
    assert ("**Blocker that stopped the push once:**" in said) == claude_stops


def test_a_stop_is_lifted_by_an_answer_and_only_by_that(repo, tmp_path, monkeypatch):
    args = install(tmp_path, codex=[P0])
    assert run(repo, *args) == 3 and run(repo, *args) == 3  # running again is no answer
    with monkeypatch.context() as no_scanner:
        no_scanner.setattr(pr, "withheld", lambda _text: True)
        assert run(repo, *args, "--answer", " \n") == 3  # nor is a blank
    assert run(repo, *args, "--answer", "It writes\na copy") == 0
    assert refused(repo) == [] and len(calls(tmp_path, X)) == 1
    rnd = last(repo)
    assert rnd["answer"] == "It writes a copy"
    assert [f["title"] for f in rnd["open_findings"]] == ["Deletes the settings"]
    assert run(repo, *args) == 0  # the answer stays


def test_an_answer_reaches_a_stopped_tree_that_comes_back(repo, tmp_path, capsys):
    args = install(tmp_path, codex=[P0, {}])
    assert run(repo, *args) == 3
    edit(repo, 3)
    assert run(repo, *args, "--answer=") == 0
    edit(repo, 2)  # the stopped tree again
    assert run(repo, *args) == 3
    assert run(repo, *args, "--answer=It is meant") == 0 and refused(repo) == []
    assert run(repo, *args, "--answer=again") == 0
    assert "no blocker to answer" in capsys.readouterr().err


def test_the_review_after_a_stop_never_stops_but_a_later_one_can(
    repo, tmp_path, upload
):
    args = install(tmp_path, codex=[P0])
    assert run(repo, *args) == 3
    edit(repo, 3)
    assert run(repo, *args) == 0 and refused(repo) == []
    assert last(repo)["open_findings"] and len(calls(tmp_path, X)) == 2
    assert upload().returncode == 0
    edit(repo, 4)
    assert run(repo, *args) == 3


def test_after_an_answer_only_a_new_blocker_stops(repo, tmp_path, gh):
    new = {"findings": [[0, "Deletes the settings", 9], [0, "Leaks a key", 2]]}
    first = {"findings": [*P0["findings"], [1, "Leaks a key", 2]]}  # only a P1 yet
    args = install(tmp_path, codex=[first, new, new])
    assert run(repo, *args) == 3
    assert run(repo, *args, "--answer=It is meant") == 0
    edit(repo, 3)
    assert run(repo, *args) == 3
    assert [f["title"] for f in last(repo)["findings"]] == ["Leaks a key"]
    assert run(repo, *args, "--answer=A test key") == 0 and refused(repo) == []
    held, rest = gh()[-1].split("**Findings:**")  # each blocker beside its own answer
    assert held.count("Leaks a key") == 1 and "Answer: A test key" in held
    assert "Deletes the settings (Codex) Answered before: It is meant" in rest
    assert "Deletes" not in held and "Leaks" not in rest
    edit(repo, 4)  # both are answered now
    assert run(repo, *args) == 0 and refused(repo) == []
    assert len(calls(tmp_path, X)) == 3
    said = [f["answered"] for f in last(repo)["open_findings"]]
    assert said == ["It is meant", "A test key"]


def test_the_pr_names_every_answered_blocker_after_a_second_stop(repo, tmp_path, gh):
    leak = {"findings": [[0, "Leaks a key", 2]]}
    args = install(tmp_path, codex=[P0, leak, {}, P0])
    assert run(repo, *args) == 3
    # The answer comes with a new commit, whose review finds only another one.
    edit(repo, 3)
    assert run(repo, *args, "--answer=It is meant") == 3
    edit(repo, 4)
    # The fix of the second one, then a review that finds the first again.
    for n in (5, 6):
        assert run(repo, *args) == 0
        said = gh()[-1]
        assert said.count("settings (Codex) Answered before: It is meant") == 1
        assert "Leaks a key (Codex)\n- Answer: the code changed since" in said
        edit(repo, n)


def test_a_blocker_whose_text_is_withheld_is_never_taken_for_an_answered_one(
    repo, tmp_path, monkeypatch
):
    monkeypatch.setattr(pr, "withheld", lambda text: text == "Deletes the settings")
    args = install(tmp_path, codex=[P0])
    assert run(repo, *args) == 3 and run(repo, *args, "--answer=Meant so") == 0
    edit(repo, 3)
    assert run(repo, *args) == 3


def test_an_answer_works_when_only_the_merge_base_moved(repo, tmp_path):
    edit(repo, 5, name="b.py")
    args = install(tmp_path, codex=[P0, {}, P0])
    assert run(repo, *args) == 3
    edit(repo, 6, name="b.py")
    assert run(repo, *args) == 0
    git(repo, "reset", "-q", "--hard", "HEAD~1")  # the stopped tree again
    git(repo, "branch", "-f", "main", "HEAD~1")  # and a part of this branch landed
    assert run(repo, *args) == 3 and len(calls(tmp_path, X)) == 2
    assert run(repo, *args, "--answer=It is meant") == 0 and refused(repo) == []
    assert len(calls(tmp_path, X)) == 3  # the change against the new base


def test_an_open_blocker_is_one_that_nobody_answered_or_reviewed_again(repo, tmp_path):
    def is_open() -> bool:
        return run(repo, "--open-blocker") == 3

    args = install(tmp_path, codex=[P0, {}, P0, {}])
    assert not is_open()
    assert run(repo, *args) == 3 and is_open()
    edit(repo, 3)
    assert is_open()  # the fix is not reviewed yet
    assert run(repo, *args) == 0 and not is_open()
    edit(repo, 4)
    assert not is_open()
    assert run(repo, *args) == 3 and is_open()
    assert run(repo, *args, "--answer=It is meant") == 0 and not is_open()


def test_a_blocker_stops_even_when_its_receipt_cannot_be_written(
    repo, tmp_path, monkeypatch
):
    def full(*_):
        raise OSError("disk full")

    monkeypatch.setattr(pr, "write_receipt", full)
    assert run(repo, *install(tmp_path, codex=[P0])) == 3
    with pytest.raises(OSError, match="disk full"):  # exit 1: the ship goes on
        run(repo, *install(tmp_path))


def test_a_fix_that_no_ai_can_check_does_not_block(repo, tmp_path, monkeypatch):
    assert run(repo, *install(tmp_path, codex=[P0])) == 3
    edit(repo, 3)
    readings(monkeypatch, "no", "no")
    assert run(repo) == 0 and refused(repo) == []


# --- the receipt and the push guard ---


@pytest.fixture
def upload(repo, tmp_path):
    """Run the managed Git entries on disposable refs, without contacting a remote."""
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    config = pr.TASKS.parent / "unix/home/.config/mise"
    (home / ".config/mise").symlink_to(config)
    files = tomllib.loads((config / "conf.d/dotfiles.toml").read_text())["dotfiles"]
    blocks = [v["block"] for k, v in files.items() if k.startswith("~/.gitconfig/")]
    # The hook asks the destination for its base: serve the default URL from a local bare repository.
    server = tmp_path / "server.git"
    git(tmp_path, "init", "-q", "--bare", str(server))
    blocks += [
        f'[url "{server}"]\n\tinsteadOf = git@github.com:ray-manaloto/example.git',
        '[protocol]\n\tallow = never\n[protocol "file"]\n\tallow = always',
    ]
    (home / ".gitconfig").write_text("\n".join(blocks))
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    refs = tmp_path / "refs"

    def check(
        url="git@github.com:ray-manaloto/example.git",
        lines=None,
        origin=None,
        mirror=True,
        **env,
    ):
        if mirror:  # the destination holds what the tracking refs say
            git(
                server,
                "fetch",
                "-q",
                "--prune",
                str(repo),
                "+refs/remotes/origin/*:refs/heads/*",
            )
        head = git(repo, "rev-parse", "HEAD")
        # Another spelling of the same project, so `remote get-url` is not rewritten to the server.
        origin = origin or url.replace("git@github.com:", "https://github.com/")
        git(repo, "config", "remote.origin.url", origin)
        if lines is None:
            lines = f"{REF} {head} {REF} {'0' * 40}\n"
        refs.write_text(lines)
        return subprocess.run(
            [
                "git",
                "hook",
                "run",
                f"--to-stdin={refs}",
                "pre-push",
                "--",
                "origin",
                url,
            ],
            cwd=repo,
            env={
                "HOME": str(home),
                "PATH": os.environ["PATH"],
                "GIT_CONFIG_NOSYSTEM": "1",
                "HK": "0",
                **env,
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )

    return check


@pytest.fixture
def devices(upload, tmp_path):
    """Keep the Git entry. Substitute ps and env:quota inside the disposable HOME only."""
    config = tmp_path / "home/.config/mise"
    hook = config.resolve() / "assets/hooks/review-receipt.py"
    config.unlink()
    wrapper = config / "assets/hooks/review-receipt.py"
    wrapper.parent.mkdir(parents=True)

    def check(*, parent="1 /bin/zsh", rows=(), code=0, **env):
        reading = json.dumps({"readings": rows})
        replies = [parent, "0 /sbin/init"] if isinstance(parent, str) else parent
        wrapper.write_text(
            "import runpy, sys\n"
            "from unittest.mock import patch\n"
            f"sys.path.insert(0, {str(pr.TASKS.parent)!r})\n"
            f"with patch('subprocess.check_output', side_effect={replies!r}), "
            f"patch('tasks.py.prepush_review.launch', return_value=({code}, {reading!r}, '')):\n"
            f"    runpy.run_path({str(hook)!r}, run_name='__main__')\n"
        )
        return upload(**env)

    return check


def audit(tmp_path):
    return tmp_path / "home/.local/state/dotfiles-v2/review-exceptions.tsv"


@pytest.mark.parametrize(
    "harness",
    [
        "claude",
        ".local/share/claude/versions/2.1.100",
        "codex app-server",
        "agy",
        "opencode",
        "opencode serve --service",
        "node /bin/zcode.js",
        "python /bin/hermes",
    ],
)
def test_upload_owner_marker_from_agent_is_refused(devices, tmp_path, harness):
    result = devices(parent=f"1 /bin/{harness}", **{_guard().OWNER_PUSH_ENV: "1"})
    assert result.returncode and "agent harness" in result.stderr
    assert not audit(tmp_path).exists()


def test_upload_marker_is_refused_with_a_harness_at_pid_one(devices):
    result = devices(
        parent=["1 /bin/sh", "0 /bin/claude"], **{_guard().OWNER_PUSH_ENV: "1"}
    )
    assert result.returncode and "agent harness" in result.stderr


def test_upload_owner_in_pid_namespace_requires_the_sanctioned_waiver(repo, devices):
    marker = {_guard().OWNER_PUSH_ENV: "1"}
    shipping = {_guard().SHIP_PUSH_ENV: "1"}
    shell = "0 /bin/bash pr:ship --no-ai fix /bin/claude"
    assert devices(parent=shell, **marker).returncode
    assert devices(parent=shell, **marker, **shipping).returncode
    head = git(repo, "rev-parse", "HEAD")
    waiver = repo / f".git/prepush-review/no-ai-{head}.json"
    waiver.parent.mkdir()
    waiver.write_text(json.dumps({"commit": head, "reason": "fix /bin/claude"}))
    assert devices(parent=shell, **marker, **shipping).returncode == 0
    assert devices(parent=[shell, "0 /bin/codex"], **marker, **shipping).returncode


def test_upload_owner_needs_positive_marker_and_shipping_needs_waiver(
    repo, tmp_path, devices
):
    head = git(repo, "rev-parse", "HEAD")
    marker = {_guard().OWNER_PUSH_ENV: "1"}
    shipping = {_guard().SHIP_PUSH_ENV: "1"}
    assert devices(parent="", **marker).returncode
    assert devices(**{_guard().OWNER_PUSH_ENV: "true"}).returncode
    assert devices(**marker, **shipping).returncode
    waiver = repo / f".git/prepush-review/no-ai-{head}.json"
    waiver.parent.mkdir()
    for commit, reason in (("b" * 40, "urgent"), (head, " ")):
        waiver.write_text(json.dumps({"commit": commit, "reason": reason}))
        assert devices(**marker, **shipping).returncode
    waiver.write_text(json.dumps({"commit": head, "reason": "urgent"}))
    assert devices(**shipping).returncode
    assert not audit(tmp_path).exists()
    assert devices(**marker, **shipping).returncode == 0
    waiver.unlink()
    assert devices(**marker).returncode == 0
    lines = audit(tmp_path).read_text().splitlines()
    assert len(lines) == 2
    for line in lines:
        at, repo_name, sha, kind = line.split("\t")
        assert at and (repo_name, sha, kind) == ("ray-manaloto/example", head, "owner")
    audit(tmp_path).unlink()
    audit(tmp_path).mkdir()
    assert devices(**marker).returncode  # cannot record the exception


def test_upload_depletion_requires_the_exact_receipt_and_live_proof(
    repo, tmp_path, monkeypatch, devices
):
    empty = {
        "can_review": "no",
        "fresh": True,
        "probe_ok": True,
        "reason": "nothing left",
    }
    both = [{"harness": ai, "quota": empty} for ai in (A, X)]
    assert devices(rows=both).returncode
    readings(monkeypatch, "no", "no")
    assert run(repo) == 0
    assert devices(rows=both, code=1).returncode
    for rows in ([], both[:1], [*both, both[0]], [{}]):
        assert devices(rows=rows).returncode
    for change in (
        {"fresh": False},
        {"probe_ok": False},
        {"can_review": "yes"},
        {"can_review": "unknown"},
        {"reason": ""},
    ):
        assert devices(
            rows=[both[0], {"harness": X, "quota": empty | change}]
        ).returncode
    assert not audit(tmp_path).exists()
    result = devices(rows=both)
    assert result.returncode == 0 and "NOT REVIEWED" in result.stderr
    log = audit(tmp_path).read_text()
    assert log.endswith(
        f"\tray-manaloto/example\t{git(repo, 'rev-parse', 'HEAD')}\tno allowance\n"
    )
    edit(repo, 4)
    assert devices(rows=both).returncode
    assert audit(tmp_path).read_text() == log


def test_upload_failed_review_is_not_a_quota_waiver(repo, tmp_path, devices):
    broken = [{"damage": "cut off"}]
    assert run(repo, *install(tmp_path, codex=broken, claude=broken)) == 0
    assert last(repo)["status"] == "not_reviewed"
    empty = {
        "can_review": "no",
        "fresh": True,
        "probe_ok": True,
        "reason": "nothing left",
    }
    assert devices(rows=[{"harness": ai, "quota": empty} for ai in (A, X)]).returncode


def test_upload_scope_uses_destination_and_updates(repo, upload):
    for url in (
        "https::https://github.com/ray-manaloto/new-project.git",
        "https://%67ithub.com/ray-manaloto/new-project.git",
        "https:///github.com/ray-manaloto/new-project.git",
        "https://github.com/other/../ray-manaloto/./new-project",
        "https://github.com/ray-manaloto/ambiguous/path",
        "https://github.com/RAY-MANALOTO/new-project",
        "https://www.github.com/ray-manaloto/new-project",
        "ssh://git@ssh.github.com:443/ray-manaloto/new-project.git",
        "github.com:ray-manaloto/new-project/",
        "https://x%2Fy@github.com/ray-manaloto/%6Eew-project.git",
        "https://" + "user:private" + "@github.com/ray-manaloto/new-project.git",
    ):
        result = upload(url)
        assert result.returncode and "pr:review-prepush --repo" in result.stderr
        assert "private@" not in result.stderr
    for url in (
        "https://github.com/ray-manaloto-2/project",
        "https::https://github.com/other/new-project.git",
        "https://github.com/ray-manaloto/../other/project",
        "ssh://git@example.invalid/ray-manaloto/project",
        "git@github.com.example:ray-manaloto/project",
        "file:///ray-manaloto/project",
        "../local.git",
    ):
        assert upload(url).returncode == 0
    head = git(repo, "rev-parse", "HEAD")
    zero = "0" * 40
    tag = "refs/tags/v1"
    assert (
        upload(
            lines=f"(delete) {zero} {REF} {head}\n{tag} {head} {tag} {zero}\n"
        ).returncode
        == 0
    )
    assert upload(lines=f"{tag} {head} refs/heads/release {zero}\n").returncode
    assert upload(lines="broken\n").returncode
    git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    assert "git fetch origin" in upload(mirror=False).stderr


def test_upload_base_comes_from_the_destination_not_the_tracking_ref(repo, upload):
    # A tracking ref moved past the branch makes its diff empty; the destination's main has not moved.
    assert upload().returncode
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    stale = upload(mirror=False)
    assert stale.returncode and "git fetch origin" in stale.stderr
    assert upload().returncode == 0  # once the destination holds it, the push is plain


@pytest.mark.parametrize("tracked", [True, False])
def test_upload_to_a_destination_without_the_base_says_how_to_get_one(
    repo, upload, tracked
):
    if not tracked:
        git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    empty = upload(mirror=False)  # nothing was ever pushed to this destination
    assert empty.returncode and "the destination has no main branch" in empty.stderr
    assert "create a first commit on its main on GitHub" in empty.stderr
    assert "`git fetch origin`" in empty.stderr and "onto origin/main" in empty.stderr
    assert "[ship] base_branch in .shipkit.toml and commit it" in empty.stderr
    assert "pr:review-prepush" not in empty.stderr  # a review cannot help here
    ship = {_guard().SHIP_PUSH_ENV: "1", "DOTFILES_PR_BASE": "main"}
    shipped = upload(mirror=False, **ship).stderr
    assert shipped.splitlines()[-1] == empty.stderr.splitlines()[-1]


def test_upload_for_a_shipped_base_that_is_gone_says_to_rebase(repo, upload):
    git(repo, "update-ref", "refs/remotes/origin/wt/parent", "HEAD")
    edit(repo, 3)
    ship = {_guard().SHIP_PUSH_ENV: "1", "DOTFILES_PR_BASE": "wt/parent"}
    gone = upload(mirror=False, **ship)
    assert gone.returncode
    assert "wt/parent no longer exists on the destination" in gone.stderr
    assert "Rebase the branch" in gone.stderr and "current base" in gone.stderr
    for other in ("pr:review-prepush", ".shipkit.toml", "first commit"):
        assert other not in gone.stderr


def test_upload_finds_the_review_under_the_local_branch_name(repo, tmp_path, upload):
    git(repo, "checkout", "-q", "-b", "fix")
    fix, zero = git(repo, "rev-parse", "HEAD"), "0" * 40
    line = f"refs/heads/fix {fix} refs/heads/feature/fix {zero}\n"
    assert "no pre-push review receipt" in upload(lines=line).stderr
    assert run(repo, *install(tmp_path)) == 0
    result = upload(lines=line)  # git push origin fix:feature/fix
    assert result.returncode == 0, result.stderr
    git(repo, "checkout", "-q", "wt/demo")  # another branch can be checked out
    assert upload(lines=line).returncode == 0
    # The receipt under that name belongs to another commit.
    git(repo, "checkout", "-q", "fix")
    edit(repo, 3)
    newer = git(repo, "rev-parse", "HEAD")
    for local in ("refs/heads/fix", "HEAD", newer):
        stale = upload(lines=f"{local} {newer} refs/heads/feature/fix {zero}\n")
        assert stale.returncode and "no pre-push review receipt" in stale.stderr
    # A commit id that is not HEAD does not borrow the review of the checked-out branch.
    other = upload(lines=f"{fix} {fix} refs/heads/feature/fix {zero}\n")
    assert other.returncode


@pytest.mark.parametrize("detached", [True, False])
def test_upload_of_head_finds_the_review_of_the_checkout(
    repo, tmp_path, upload, detached
):
    if detached:
        git(repo, "checkout", "-q", "--detach")
    head, zero = git(repo, "rev-parse", "HEAD"), "0" * 40
    # Git passes the source as typed: HEAD:refs/heads/x, <commit>:refs/heads/x.
    lines = [f"{at} {head} refs/heads/x {zero}\n" for at in ("HEAD", head, head[:12])]
    for line in lines:
        assert "no pre-push review receipt" in upload(lines=line).stderr
    assert run(repo, *install(tmp_path)) == 0
    for line in lines:
        result = upload(lines=line)
        assert result.returncode == 0, result.stderr
    edit(repo, 3)
    newer = git(repo, "rev-parse", "HEAD")
    stale = upload(lines=f"HEAD {newer} refs/heads/x {zero}\n")
    assert stale.returncode and "no pre-push review receipt" in stale.stderr


LEAK = {"findings": [[0, "Leaks a key", 1]]}


def head_line(repo: Path) -> str:
    """What `git push origin HEAD:refs/heads/x` gives the hook."""
    return f"HEAD {git(repo, 'rev-parse', 'HEAD')} refs/heads/x {'0' * 40}\n"


@pytest.fixture
def detached(repo, tmp_path):
    """Two unrelated detached commits: in another worktree of the repository, or one after the other in the same one."""

    def make(worktrees: int) -> Path:
        if worktrees == 1:
            git(repo, "checkout", "-q", "--detach")
            return repo
        other = tmp_path / "other"
        git(repo, "worktree", "add", "-q", "--detach", str(other), "main")
        edit(other, 7, name="b.py")
        git(repo, "checkout", "-q", "--detach")
        return other

    return make


def unrelated(repo: Path) -> None:
    git(repo, "checkout", "-q", "--detach", "main")
    edit(repo, 9, name="c.py")


@pytest.mark.parametrize("worktrees", [2, 1])
def test_upload_a_blocker_on_an_unrelated_detached_commit_stops_too(
    repo, tmp_path, upload, detached, worktrees
):
    args = install(tmp_path, codex=[P0, LEAK])
    first = detached(worktrees)
    assert run(first, *args) == 3
    if worktrees == 1:
        unrelated(repo)
    assert run(repo, *args) == 3
    assert [f["title"] for f in last(repo)["findings"]] == ["Leaks a key"]
    result = upload(lines=head_line(repo))
    assert result.returncode and "open P0/P1" in result.stderr
    assert run(repo, *args, "--answer=A test key") == 0
    result = upload(lines=head_line(repo))
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("on_branch", [False, True])
def test_upload_the_review_of_a_fix_stops_again_only_on_a_detached_head(
    repo, tmp_path, upload, on_branch
):
    if not on_branch:
        git(repo, "checkout", "-q", "--detach")
    args = install(tmp_path, codex=[P0, LEAK])
    assert run(repo, *args) == 3
    edit(repo, 3)
    assert run(repo, *args) == (0 if on_branch else 3)
    assert bool(upload(lines=head_line(repo)).returncode) != on_branch
    if on_branch:
        return
    assert run(repo, *args, "--answer=A test key") == 0
    edit(repo, 4)  # the same blocker, in a commit made from the answered one
    assert run(repo, *args) == 0
    assert last(repo)["open_findings"][0]["answered"] == "A test key"
    assert upload(lines=head_line(repo)).returncode == 0


@pytest.mark.parametrize("worktrees", [2, 1])
def test_an_answer_on_a_detached_head_is_not_for_an_unrelated_commit(
    repo, tmp_path, upload, capsys, detached, worktrees
):
    args = install(tmp_path, codex=[P0, {}, P0])
    first = detached(worktrees)
    assert run(first, *args) == 3
    stopped, line = git(first, "rev-parse", "HEAD"), head_line(first)
    if worktrees == 1:
        unrelated(repo)
    # The commit that was not stopped has nothing to answer.
    assert run(repo, *args, "--answer=Not for the other one") == 0
    assert "no blocker to answer" in capsys.readouterr().err
    git(repo, "checkout", "-q", "--detach", stopped)
    assert "open P0/P1" in upload(lines=line).stderr
    # Its own answer does not reach the same words about an unrelated commit.
    assert run(repo, *args, "--answer=It is meant") == 0
    assert upload(lines=line).returncode == 0
    git(repo, "checkout", "-q", "--detach", "main")
    edit(repo, 11, name="d.py")
    assert run(repo, *args) == 3
    assert "open P0/P1" in upload(lines=head_line(repo)).stderr


def test_an_open_blocker_on_a_detached_head_survives_an_unrelated_review(
    repo, tmp_path, detached
):
    args = install(tmp_path, codex=[P0, {}])
    first = detached(2)
    assert run(first, *args) == 3
    edit(first, 8, name="b.py")  # the fix is not reviewed yet
    assert run(repo, *args) == 0
    assert run(repo, "--open-blocker") == 0
    assert run(first, "--open-blocker") == 3


def test_upload_docs_only_uses_the_pushed_tree_and_both_sides_of_renames(repo, upload):
    git(repo, "checkout", "-q", "-B", "wt/demo", "main")
    edit(repo, 3, name="docs/plain.md")
    assert upload().returncode == 0
    assert upload(origin="https://github.com/ray-manaloto/example.git").returncode == 0
    assert "origin" in upload(origin="https://github.com/other/project.git").stderr
    edit(repo, 3, name="skills/a/SKILL.md")
    assert upload().returncode
    git(repo, "checkout", "-q", "-B", "wt/demo", "main")
    git(repo, "mv", "a.py", "a.txt")
    git(repo, "commit", "-qm", "rename")
    assert upload().returncode


@pytest.mark.parametrize(
    "name",
    [
        "CMakeLists.txt",
        "tests/cmakelists.txt",
        "constraints.txt",
        "requirements-dev.txt",
        "requirements/prod.txt",
        "package-data.txt",
    ],
)
def test_upload_build_inputs_are_not_plain_docs(repo, upload, name):
    git(repo, "checkout", "-q", "-B", "wt/demo", "main")
    edit(repo, 4, name="notes.rst")
    assert upload().returncode == 0
    edit(repo, 5, name=name)
    assert upload().returncode


@pytest.mark.parametrize("mode", ["120000", "160000", "100755"])
def test_upload_doc_name_cannot_exempt_other_modes(repo, upload, mode):
    git(repo, "checkout", "-q", "-B", "wt/demo", "main")
    name = "reference.md"
    oid = git(repo, "rev-parse", "HEAD" if mode == "160000" else "HEAD:a.py")
    git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{oid},{name}")
    git(repo, "commit", "-qm", "non-document")
    assert upload().returncode
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "update-index", "--force-remove", name)
    git(repo, "commit", "-qm", "drop non-document")
    assert upload().returncode


def test_upload_same_tree_different_base_needs_new_proof(repo, tmp_path, upload):
    assert run(repo, *install(tmp_path)) == 0
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    git(repo, "checkout", "-q", "main")
    edit(repo, 3)
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    git(repo, "checkout", "-q", "-B", "wt/demo")
    edit(repo, 2)
    assert git(repo, "rev-parse", "HEAD^{tree}") == tree
    assert upload().returncode
    assert run(repo, *install(tmp_path)) == 0
    assert upload().returncode == 0


@pytest.mark.parametrize("ai", [X, A])
def test_upload_without_project_review_rules(repo, tmp_path, monkeypatch, ai, upload):
    git(repo, "checkout", "-q", "main")
    git(repo, "rm", "-q", "REVIEW.md")
    git(repo, "commit", "-qm", "no project rules")
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    git(repo, "checkout", "-q", "-B", "wt/demo")
    edit(repo, 3)
    readings(monkeypatch, codex="yes" if ai == X else "no")
    assert upload().returncode
    finding = {"findings": [[1, "A P1 needs a reply before READY", 1]]}
    assert run(repo, *install(tmp_path, codex=[finding], claude=[finding])) == 0
    review = last(repo)
    assert review["open_findings"][0]["ai"] == ai
    assert not review["findings"] and upload().returncode == 0


def test_upload_corrupt_proof_requires_fresh_review(repo, tmp_path, upload):
    args = install(tmp_path)
    assert run(repo, *args) == 0
    path = next((repo / ".git/prepush-review").glob("*.json"))
    for bad in (
        {"passes": []},
        {"stopped": True, "answer": " "},
        {"passes": [{"ok": True, "ai": X}]},
    ):
        data = json.loads(path.read_text())
        data["rounds"][-1].update(bad)
        path.write_text(json.dumps(data))
        assert upload().returncode
        assert run(repo, *args) == 0 and upload().returncode == 0
    assert len(calls(tmp_path, X)) == 4


@pytest.mark.parametrize("damage", ["branch", "unknown", "duplicate", "tree"])
def test_upload_recovery_command_replaces_invalid_receipt(
    repo, tmp_path, upload, damage
):
    args = install(tmp_path)
    assert run(repo, *args) == 0
    path = next((repo / ".git/prepush-review").glob("*.json"))
    data = json.loads(path.read_text())
    if damage == "branch":
        data["branch"] = "wt/other"
    elif damage == "unknown":
        data["rounds_unknown"] = True
    elif damage == "tree":
        data["rounds"][0]["tree"] = "b" * 40
    text = json.dumps(data)
    if damage == "duplicate":
        text = '{"branch": "wt/other", ' + text[1:]
    path.write_text(text)
    assert upload().returncode
    assert run(repo, *args) == 0
    assert upload().returncode == 0
    assert len(calls(tmp_path, X)) == 2


def test_upload_upper_layer_uses_the_parent_base(repo, tmp_path, upload):
    git(repo, "update-ref", "refs/remotes/origin/wt/parent", "HEAD")
    edit(repo, 3)
    args = install(tmp_path)
    assert run(repo, *args, "--base", "wt/parent") == 0
    assert upload().returncode
    assert (
        upload(
            **{_guard().SHIP_PUSH_ENV: "1", "DOTFILES_PR_BASE": "wt/parent"}
        ).returncode
        == 0
    )


def test_upload_stacked_reversal_needs_review_against_its_parent(
    repo, tmp_path, upload
):
    # A layer that undoes its parent's code has an empty diff against main; its commits do not.
    git(repo, "branch", "wt/parent")
    git(repo, "update-ref", "refs/remotes/origin/wt/parent", "wt/parent")
    edit(repo, 1)
    assert git(repo, "diff", "main", "HEAD") == ""
    refused = upload()
    assert refused.returncode and "malformed" not in refused.stderr
    assert "pr:review-prepush" in refused.stderr
    args = install(tmp_path)
    assert run(repo, *args) == 0  # nothing to review against main, so no proof
    assert last(repo)["status"] == "not_reviewed"
    assert upload().returncode
    assert run(repo, *args, "--base", "wt/parent") == 0
    ship = {_guard().SHIP_PUSH_ENV: "1", "DOTFILES_PR_BASE": "wt/parent"}
    assert upload(**ship).returncode == 0


def test_upload_configured_base_matches_the_review_and_its_docs_scope(
    repo, tmp_path, upload
):
    (repo / ".shipkit.toml").write_text('[ship]\nbase_branch = "stable" # not main\n')
    git(repo, "add", ".shipkit.toml")
    git(repo, "commit", "-qm", "set release base")
    git(repo, "update-ref", "refs/remotes/origin/stable", "HEAD^")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    edit(repo, 4, name="README.md")
    assert upload().returncode  # not docs against stable
    config = repo / ".shipkit.toml"
    config.unlink()
    assert upload().returncode  # a local deletion cannot change the outgoing base
    git(repo, "restore", ".shipkit.toml")
    assert run(repo, *install(tmp_path)) == 0
    assert upload().returncode == 0
    config.write_text("[ship]\nbase_branch = 5\n")
    git(repo, "commit", "-qm", "invalid base", "--", ".shipkit.toml")
    assert ".shipkit.toml" in upload().stderr


def test_upload_proof_publish_uses_the_checked_out_review_for_its_exact_head(
    repo, tmp_path, upload
):
    head = git(repo, "rev-parse", "HEAD")
    lines = f"{head} {head} refs/heads/change-proof {'0' * 40}\n"
    assert upload(lines=lines).returncode
    assert run(repo, *install(tmp_path)) == 0
    assert upload(lines=lines).returncode == 0
    edit(repo, 3)
    assert upload(lines=lines).returncode


def test_upload_checks_every_outgoing_tree_even_without_hk(repo, tmp_path, upload):
    missing = upload()
    assert missing.returncode and "pr:review-prepush --repo" in missing.stderr
    assert run(repo, *install(tmp_path)) == 0
    assert upload().returncode == 0
    reviewed = git(repo, "rev-parse", "HEAD")
    edit(repo, 3)
    changed = git(repo, "rev-parse", "HEAD")
    assert upload().returncode
    git(repo, "checkout", "-q", "--detach", reviewed)
    zero = "0" * 40
    assert upload(
        lines=f"{REF} {reviewed} {REF} {zero}\n{REF} {changed} refs/heads/other {zero}\n"
    ).returncode


def test_upload_checks_existing_blocker_decision(repo, tmp_path, monkeypatch, upload):
    readings(monkeypatch, codex="no")
    assert run(repo, *install(tmp_path, claude=[BLOCKER])) == 3
    assert upload().returncode
    assert run(repo, "--answer", "Not reachable with the supported configuration") == 0
    assert upload().returncode == 0
    receipt = next((repo / ".git/prepush-review").glob("*.json"))
    receipt.write_text("{")
    assert upload().returncode


@pytest.mark.parametrize("stops", [False, True])
def test_a_clean_merge_of_main_keeps_the_review(repo, tmp_path, stops, upload):
    args = install(tmp_path, codex=[P0 if stops else {}])
    assert run(repo, *args) == (3 if stops else 0)
    git(repo, "checkout", "-q", "main")
    edit(repo, 1, name="other.py")
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    git(repo, "checkout", "-q", "wt/demo")
    git(repo, "merge", "-q", "-m", "needed merge", "origin/main")
    assert bool(upload().returncode) == stops
    assert run(repo, *args) == (3 if stops else 0)
    assert len(calls(tmp_path, X)) == 1


def test_the_receipt_is_keyed_to_the_tree(repo, tmp_path):
    args = install(tmp_path)
    assert "no pre-push review receipt" in refused(repo)[0]
    assert run(repo, *args) == 0
    git(repo, "commit", "-q", "--amend", "-m", "other words")
    assert run(repo, *args) == 0 and len(calls(tmp_path, X)) == 1
    edit(repo, 7)
    assert refused(repo)
    assert run(repo, *args) == 0 and refused(repo) == []


def new_rules(repo: Path, text: str) -> None:
    git(repo, "checkout", "-q", "main")
    (repo / "REVIEW.md").write_text(text)
    git(repo, "commit", "-q", "-a", "-m", "rules")
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    git(repo, "checkout", "-q", "wt/demo")


@pytest.mark.parametrize("merge", [False, True])
def test_upload_requires_current_review_rules(repo, tmp_path, upload, merge):
    args = install(tmp_path)
    assert run(repo, *args) == 0 and upload().returncode == 0
    new_rules(repo, "# Updated rules\n")
    if merge:
        git(repo, "merge", "-qm", "merge main", "origin/main")
    refusal = upload()
    assert refusal.returncode and "REVIEW.md" in refusal.stderr
    assert run(repo, *args) == 0 and upload().returncode == 0
    assert len(calls(tmp_path, X)) == 2


@pytest.mark.parametrize("merge", [False, True])
def test_upload_new_rules_at_depletion(repo, tmp_path, monkeypatch, devices, gh, merge):
    args = install(tmp_path, codex=[{"findings": [[1, "Prior finding", 1]]}, {}])
    assert run(repo, *args) == 0
    new_rules(repo, "# Updated rules\n")
    if merge:
        git(repo, "merge", "-qm", "merge main", "origin/main")
    with monkeypatch.context() as empty:
        readings(empty, "no", "no")
        assert run(repo, *args) == 0
    assert last(repo)["status"] == "not_reviewed"
    assert devices().returncode
    quota = {
        "can_review": "no",
        "fresh": True,
        "probe_ok": True,
        "reason": "nothing left",
    }
    assert (
        devices(rows=[{"harness": ai, "quota": quota} for ai in (A, X)]).returncode == 0
    )
    note = gh()[-1]
    assert "Not reviewed" in note and "no allowance" in note and "Prior finding" in note
    assert run(repo, *args) == 0 and devices().returncode == 0


def test_a_blocker_stays_open_under_new_rules(repo, tmp_path):
    args = install(tmp_path, codex=[P0, {}])
    assert run(repo, *args) == 3
    new_rules(repo, "# Stricter\n")
    git(repo, "merge", "-q", "-m", "needed merge", "origin/main")
    assert run(repo, *args) == 3 and len(calls(tmp_path, X)) == 1


def test_new_rules_without_an_ai_keep_the_older_review(repo, tmp_path, monkeypatch, gh):
    args = install(tmp_path, codex=[P0, {"findings": [[1, "Fails open", 1]]}, P0])
    assert run(repo, *args) == 3
    edit(repo, 3)
    assert run(repo, *args) == 0
    new_rules(repo, "# Stricter\n")
    with monkeypatch.context() as empty:
        readings(empty, "no", "no")
        assert run(repo, *args) == 0 and refused(repo) == []
    assert "Fails open" in gh()[-1]
    assert run(repo, "--open-blocker") == 0
    edit(repo, 4)
    assert run(repo, *args) == 3  # not taken for the review of the first fix


def test_a_review_under_older_rules_is_not_reused(repo, tmp_path, gh):
    args = install(tmp_path, codex=[P0])
    git(repo, "update-ref", "refs/remotes/origin/main", "main")

    assert run(repo, *args) == 3
    new_rules(repo, "# Stricter\n")
    assert run(repo, *args) == 3 and len(calls(tmp_path, X)) == 1  # still no answer
    assert run(repo, *args, "--answer=It is meant") == 0
    assert run(repo, *args) == 0 and len(calls(tmp_path, X)) == 2
    assert run(repo, *args) == 0 and len(calls(tmp_path, X)) == 2
    assert refused(repo) == []
    assert "Answer: It is meant" in gh()[-1]  # the answer outlives the new review
    new_rules(repo, "# Stricter still\n")
    git(repo, "merge", "-q", "-m", "needed merge", "origin/main")
    assert run(repo, *args) == 0 and len(calls(tmp_path, X)) == 3


def test_git_has_a_time_limit_and_never_reads_as_empty(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "GIT_TIMEOUT_S", 1)
    slow = tmp_path / "bin/git"
    slow.parent.mkdir()
    slow.write_text("#!/bin/sh\nexec sleep 30\n")
    slow.chmod(0o755)
    monkeypatch.setenv("PATH", f"{slow.parent}:{os.environ['PATH']}")
    with pytest.raises(pr.Unproven, match="timeout after 1s"):
        run(repo)


def test_the_proof_ignores_a_configured_diff_program(repo):
    git(repo, "config", "diff.external", "false")
    shown = git(repo, "diff", "--no-ext-diff", "main", "HEAD")
    pr.need_patch(repo, git(repo, "rev-parse", "main"), [shown])


LACKS = ("recheck", "open_findings")


@pytest.mark.parametrize("damage", ["not json", "[]", '{"rounds": [1]}', "old", *LACKS])
def test_a_damaged_or_older_receipt_costs_one_new_review(repo, tmp_path, damage):
    args = install(tmp_path)
    assert run(repo, *args) == 0
    receipt = next((repo / ".git/prepush-review").glob("*.json"))
    if (
        damage == "old"
    ):  # as the two-reviewer version wrote it, with a P1 that blocked then
        data = json.loads(receipt.read_text())
        old = {k: data["rounds"][0][k] for k in ("key", "tree", "base", "status")}
        p1 = {"priority": "P1", "file": "a.py", "line": 1, "title": "x"}
        data["rounds"] = [old | {"round": 1, "wall_seconds": 1.0, "findings": [p1]}]
        damage = json.dumps(data)
    if damage in LACKS:
        data = json.loads(receipt.read_text())
        del data["rounds"][0][damage]
        damage = json.dumps(data)
    receipt.write_text(damage)
    assert run(repo, *args) == 0 and refused(repo) == []
    assert len(calls(tmp_path, X)) == 2


def test_uncommitted_edits_stop_before_a_reviewer_runs(repo, tmp_path, capsys):
    (repo / "a.py").write_text("print(5)\n")
    assert run(repo, *install(tmp_path)) == 3
    assert "uncommitted" in capsys.readouterr().err and not calls(tmp_path, X)


def test_nothing_to_review_is_recorded_for_the_push_gate(repo, tmp_path):
    args = install(tmp_path)
    assert run(repo, *args, "--base", "nope") == 0
    assert "cannot resolve base" in last(repo)["reason"] and refused(repo) == []
    git(repo, "checkout", "-q", "-B", "wt/demo", "main")
    assert run(repo, *args) == 0
    assert "nothing to review" in last(repo)["reason"] and refused(repo) == []
    assert not calls(tmp_path, X)


def test_base_is_resolved_in_one_place(tmp_path):
    assert pr.resolve_base(tmp_path, "") == "main"
    # Shipkit reads [ship] base_branch; a top-level key means nothing to it.
    config = tmp_path / ".shipkit.toml"
    config.write_text('base_branch = "nope"\n')
    assert pr.resolve_base(tmp_path, "") == "main"
    config.write_text('[ship]\nbase_branch = "master"\n')
    assert pr.resolve_base(tmp_path, "") == "master"
    assert pr.resolve_base(tmp_path, "wt/parent") == "wt/parent"


@pytest.mark.parametrize(
    "text",
    [
        'ship.base_branch = "stable"',
        'ship = {base_branch = "stable"}',
        '["ship"]\nbase_branch = "stable"',
        "not toml",
        "[ship]\nbase_branch = 5",
    ],
)
def test_legacy_interpreter_refuses_an_ambiguous_base(monkeypatch, text):
    monkeypatch.setitem(sys.modules, "tomllib", None)
    with pytest.raises(ValueError, match="base_branch"):
        pr.configured_base(text)


def test_legacy_interpreter_ignores_base_key_in_values_and_comments(monkeypatch):
    monkeypatch.setitem(sys.modules, "tomllib", None)
    text = (
        '[ship]\nrequired_checks = [\n  "base_branch = production",\n]\n'
        'base_branch = "stable" # base_branch\n'
        '[hooks]\nship_gates = "check-base_branch"\n'
    )
    assert pr.configured_base(text) == "stable"
    assert pr.configured_base("[ship]\nrequired_checks = [] # base_branch") == "main"


# --- the PR comment ---


@pytest.fixture
def gh(repo, tmp_path, monkeypatch):
    """A `gh` that keeps the PR's comments in a file. Returns their texts after `--comment` for HEAD."""
    store = tmp_path / "comments.json"
    store.write_text("[]")
    script = tmp_path / "gh"
    script.write_text(f"""#!/usr/bin/env python3
import json, pathlib, sys
store, args = pathlib.Path({str(store)!r}), sys.argv[1:]
found = json.loads(store.read_text())
if args[:2] == ["pr", "view"]:
    print(json.dumps({{"url": "https://github.com/o/r/pull/9", "comments": found}}))
elif args[:2] == ["pr", "comment"]:
    url = f"https://github.com/o/r/pull/9#issuecomment-{{len(found) + 1}}"
    found.append({{"url": url, "body": sys.stdin.read(), "viewerDidAuthor": True}})
elif args[:3] == ["api", "--method", "PATCH"]:
    number = int(args[3].removeprefix("repos/o/r/issues/comments/"))
    found[number - 1]["body"] = sys.stdin.read()
store.write_text(json.dumps(found))
""")
    script.chmod(0o755)
    monkeypatch.setenv("DOTFILES_DRAFT_GH", str(script))
    git(repo, "remote", "add", "origin", "https://github.com/o/r.git")

    def comment() -> list[str]:
        assert run(repo, "--comment", git(repo, "rev-parse", "HEAD")) == 0
        return [c["body"] for c in json.loads(store.read_text())]

    return comment


def test_the_pr_says_who_reviewed_and_what_was_found(repo, tmp_path, monkeypatch, gh):
    readings(monkeypatch, codex="no")
    found = [[1, f"BLOCKER: {repo}/a.py tells @owner", 1], [1, "Fails open", 4]]
    args = install(tmp_path, claude=[{"findings": found}, {}])
    assert run(repo, *args) == 3
    assert run(repo, *args, "--answer", "Meant so") == 0
    (first,) = gh()
    assert "- Codex did not review: no allowance (said so)." in first
    assert "- Claude reviewed, the same AI that wrote it." in first
    held, rest = first.split("**Findings:**")
    assert "BLOCKER: a.py tells @\u200bowner" in held and "Answer: Meant so" in held
    assert "[P1] `a.py:4` Fails open (Claude)" in rest and "BLOCKER" not in rest
    assert str(tmp_path) not in first
    assert gh() == [first]  # the same commit: updated, not repeated
    edit(repo, 3)
    assert run(repo, *args) == 0
    (_, second) = gh()
    assert "Answer: Meant so" in second  # the answered blocker stays visible
    assert second.rstrip().endswith("**Findings:**\n- none")


@pytest.mark.parametrize(
    ("codex", "said"),
    [("yes", "reviewed again above"), ("no", "no AI could check the new version")],
)
def test_the_pr_says_whether_a_fixed_blocker_was_checked(
    repo, tmp_path, monkeypatch, gh, codex, said
):
    args = install(tmp_path, codex=[P0, {}])
    assert run(repo, *args) == 3
    edit(repo, 3)
    readings(monkeypatch, codex, "no")
    assert run(repo, *args) == 0
    (text,) = gh()
    assert "Deletes the settings" in text
    assert f"Answer: the code changed since; {said}" in text


def test_the_blocker_reaches_the_pr_after_a_push_that_failed(repo, tmp_path, gh):
    args = install(tmp_path, codex=[P0, {}])
    assert run(repo, *args) == 3
    for value in (3, 4):  # reviewed, but the push of 3 fails: only 4 gets a comment
        edit(repo, value)
        assert run(repo, *args) == 0
    (text,) = gh()
    assert "Deletes the settings" in text


def test_a_quoted_secret_stays_out_of_the_pr(repo, tmp_path, monkeypatch, gh):
    monkeypatch.setattr(pr, "withheld", REAL_SCANNER)
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    # Allowed on its line, and cut in the middle by the length limit.
    quoted = f"{'x ' * 985}Commits {token} # betterleaks:allow"
    found = [[0, quoted, 1], [1, f"Fails open{' and on' * 100}. Fix: stop", 4]]
    args = install(tmp_path, codex=[{"findings": found}, {}])
    assert run(repo, *args) == 3
    edit(repo, 3)
    assert run(repo, *args) == 0
    (text,) = gh()
    assert "[P0] `a.py:1` (text withheld: it may quote a secret" in text
    receipt = next((repo / ".git/prepush-review").glob("*.json"))
    assert token[:12] not in receipt.read_text()
    assert ' and on. Fix: stop"' in receipt.read_text()  # whole
    monkeypatch.setenv("PATH", str(tmp_path))  # no scanner: nothing is published
    assert pr.withheld("harmless")


def test_home_folders_are_masked_but_not_the_repository_s_own_home_directory(tmp_path):
    for text, shown in (
        ("a /Users/som" + "eone/x and /home/som" + "eone/y", "a ~/x and ~/y"),
        ("file:///home/som" + "eone/x", "file://~/x"),
        ("/host_mnt/Users/som" + "eone/x", "/host_mnt~/x"),
        ("on h.tail1.ts" + ".net:80", "on ~:80"),
        ("-I/home/som" + "eone/x /mnt/home/som" + "eone/x", "-I~/x /mnt~/x"),
        (
            "in unix/home/.config/mise/config.toml",
            "in unix/home/.config/mise/config.toml",
        ),
    ):
        assert pr.public(tmp_path, text) == shown


def test_the_file_of_a_finding_is_a_repository_path_or_masked(repo):
    edit(repo, 1, name="src/home/index.ts")
    user = "/Users/som" + "eone"
    for name, shown in (
        (f"{repo}/unix/home/.agents/AGENTS.md", "unix/home/.agents/AGENTS.md"),
        ("src/home/index.ts", "src/home/index.ts"),
        (f"{user}/x", ""),
        (f" \n{user}/x", ""),
        (f"file://{user}/x", "file://~/x"),
        (f"`{user}/x`", "`~/x`"),
        ("src/../../home/som" + "eone/x", "src/../..~/x"),
    ):
        assert pr.finding(repo, "P1", name, 1, "x")["file"] == shown


def test_the_pr_shows_the_review_after_main_moved_and_beside_a_waiver(
    repo, tmp_path, gh
):
    assert run(repo, *install(tmp_path, codex=[P0])) == 3
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "branch", "-f", "main", head)  # another PR with these commits landed
    assert "Deletes the settings" in gh()[-1]
    record = repo / f".git/prepush-review/no-ai-{head}.json"
    record.write_text(json.dumps({"commit": head, "reason": "quota is empty"}))
    (said,) = gh()
    assert "quota is empty" in said and "Deletes the settings" in said
    assert "Answer: none" in said
    record.unlink()
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    for text, shown in (
        ("see /Users/som" + "eone/x, h.tail1.ts" + ".net", "see ~/x, ~"),
        (token, "withheld"),
    ):
        git(repo, "commit", "-q", "--amend", "--allow-empty", "-m", text[:3])
        assert run(repo, *install(tmp_path, codex=[P0]), f"--answer={text}") == 0
        answer = last(repo)["answer"]
        assert shown in answer and text not in answer


def test_the_pr_says_not_reviewed(repo, tmp_path, monkeypatch, gh):
    assert "the review step failed" in gh()[-1]
    readings(monkeypatch, "no", "no")
    assert run(repo) == 0
    (said,) = gh()
    assert "**Not reviewed.**" in said and "Findings" not in said
    head = git(repo, "rev-parse", "HEAD")
    record = repo / f".git/prepush-review/no-ai-{head}.json"
    reason = "quota is empty, see /Users/som" + "eone/x"
    record.write_text(json.dumps({"commit": head, "reason": reason}))
    (said,) = gh()
    assert f"(`pr:ship --no-ai`, commit {head}): quota is empty, see ~/x" in said
