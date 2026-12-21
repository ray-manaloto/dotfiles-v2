"""Pre-push review step (tasks/py/prepush_review.py): parsing, base resolution, the P0/P1 block, the tree-keyed
receipt, the round cap and the unavailable-reviewer path. A fake `codex` script stands in for the CLI; the repos are real."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from native_review_fixture import CLEAN, EXAMPLE, P1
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
HOOK_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")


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
    for key in list(os.environ):
        if key in HOOK_VARS or key.startswith(("XDG_", "GIT_CONFIG_")):
            monkeypatch.delenv(key)
    for key in ("HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        (tmp_path / key).mkdir()
        monkeypatch.setenv(key, str(tmp_path / key))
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
    writer = Path(__file__).with_name("native_review_fixture.py")
    d = tmp_path / name
    d.mkdir(exist_ok=True)
    (d / "plan.json").write_text(json.dumps(plan))
    script = d / "codex"
    script.write_text(
        f"""#!/usr/bin/env python3
import json, pathlib, sys, time
d = pathlib.Path({str(d)!r})
n = int((d / "count").read_text()) + 1 if (d / "count").exists() else 1
(d / "count").write_text(str(n))
(d / "argv").write_text(" ".join(sys.argv[1:]))
plan = json.loads((d / "plan.json").read_text())
item = plan[min(n, len(plan)) - 1]
if item == "sleep":
    time.sleep(30)
elif isinstance(item, str):
    sys.stdout.write(item)
else:
    import runpy
    sys.exit(runpy.run_path({str(writer)!r})["review"](item))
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


P2 = dict(P1, priority=2, title="Odd name")


def test_base_is_resolved_in_one_place(tmp_path):
    assert pr.resolve_base(tmp_path, "release") == "release"
    assert pr.resolve_base(tmp_path, "") == "main"
    (tmp_path / ".shipkit.toml").write_text('[ship]\nbase_branch = "trunk"\n')
    assert pr.resolve_base(tmp_path, "") == "trunk"
    assert pr.resolve_base(tmp_path, "x") == "x"


def test_p1_blocks_and_the_review_runs_against_the_resolved_base_sha(
    repo, tmp_path, capsys
):
    codex = fake_codex(tmp_path, [EXAMPLE])
    assert run(repo, codex) == 3
    captured = capsys.readouterr()
    assert (
        "[P1] tax.py:2 Handle empty inputs" in captured.out
        and "BLOCKED" in captured.err
    )
    assert (
        codex.parent / "argv"
    ).read_text() == f"exec review --json --base {git(repo, 'rev-parse', 'main')}"


def test_p2_and_p3_are_recorded_and_printed_but_do_not_block(repo, tmp_path, capsys):
    codex = fake_codex(
        tmp_path, [dict(EXAMPLE, findings=[P2, dict(P2, priority=3, title="Typo")])]
    )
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
    codex = fake_codex(tmp_path, [EXAMPLE])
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


NULL_QUOTA = dict(_mode="quota", _output=None)


@pytest.mark.parametrize(
    "reply",
    [[1, "Quota exceeded"], [1, "HTTP 429"], [1, "Rate limit reached"], NULL_QUOTA],
)
def test_only_terminal_depletion_is_advisory(repo, tmp_path, capsys, reply):
    codex = fake_codex(tmp_path, [reply, CLEAN])
    assert run(repo, codex) == 0
    assert "advisory under D3/D24" in capsys.readouterr().out
    rec = _recs(repo)[0]
    assert rec["status"] == "not_reviewed" and "round" not in rec
    assert rec["reason"] == pr.QUOTA_REASON and not rec["findings"]
    assert run(repo, codex) == 0 and _recs(repo)[0]["round"] == 1


def test_incomplete_retries_cannot_clear_findings(repo, tmp_path):
    bad = dict(EXAMPLE, findings=[P1, {}])
    codex = fake_codex(tmp_path, [bad, bad, [1, "Not logged in"], NULL_QUOTA, CLEAN])
    for _ in range(4):
        assert run(repo, codex) == 3
        (rec,) = _recs(repo)
        assert [f["priority"] for f in rec["findings"]] == ["P1"]
        assert rec["status"] == "not_reviewed" and "round" not in rec
    assert run(repo, codex) == 0 and _recs(repo)[0]["round"] == 1


def test_missing_codex_and_timeout_refuse_without_spending_a_round(
    repo, tmp_path, capsys, monkeypatch
):
    assert run(repo, tmp_path / "nope") == 2
    assert "codex is not installed" in capsys.readouterr().err
    monkeypatch.setattr(pr, "TIMEOUT_S", 1)
    assert run(repo, fake_codex(tmp_path, ["sleep"])) == 2
    assert "timeout" in capsys.readouterr().err
    good = fake_codex(tmp_path, [CLEAN], "good")
    assert run(repo, good) == 0
    rounds = json.loads(
        next((repo / ".git" / "prepush-review").glob("*.json")).read_text()
    )["rounds"]
    assert [r["status"] for r in rounds] == ["reviewed"] and rounds[0]["round"] == 1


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


def test_empty_codex_output_is_not_a_clean_review(repo, tmp_path, capsys):
    assert run(repo, fake_codex(tmp_path, [""])) == 2
    assert "no JSONL" in capsys.readouterr().err


def test_the_base_moving_does_not_void_the_receipt(repo, tmp_path):
    codex = fake_codex(tmp_path, [CLEAN])
    assert run(repo, codex) == 0 and count(codex) == 1
    git(repo, "checkout", "-q", "main")
    (repo / "other.txt").write_text("x\n")
    git(repo, "add", "other.txt")
    git(repo, "commit", "-q", "-m", "main moves")
    git(repo, "checkout", "-q", "wt/demo")
    assert run(repo, codex) == 0 and count(codex) == 1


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
    assert run(repo, fake_codex(tmp_path, [[1, "Quota exceeded"]])) == 0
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


CORRUPT = ("bad-session", "bad-stdout", "bad-prefix")
BAD_MODES = (*CORRUPT, "nonzero", "incomplete", "rerouted", "quota")
UNBOUND = ("missing", "duplicate", "wrong-thread", "wrong-repo")
BAD_PATH = dict(
    P1, code_location=dict(P1["code_location"], absolute_file_path="tax.py")
)
RAW = Path(__file__).parent / "fixtures" / "prepush_review_codex_raw.txt"


@pytest.mark.parametrize(
    ("reply", "kept"),
    [
        *[(dict(CLEAN, _mode=m), []) for m in BAD_MODES + UNBOUND],
        *[(dict(EXAMPLE, _mode=m), ["P1"]) for m in BAD_MODES],
        *[(dict(EXAMPLE, _mode=m), []) for m in ("wrong-thread", "wrong-repo")],
        ("I cannot review this change.", []),
        ("  - [P1] quoted example — a.py:1\n", []),
        ("Reviewer failed to output a response.", []),
        ("1. [P1] Example — a.py:3\n- **[P2] Other** — a.py:4", []),
        (RAW.read_text(), []),
        ("ERROR: HTTP 429 Too Many Requests", []),
        (dict(_output=None), []),
        (dict(CLEAN, overall_correctness=""), []),
        (dict(CLEAN, overall_correctness="patch is incorrect"), []),
        (dict(CLEAN, findings={}), []),
        (dict(CLEAN, findings=[{}]), []),
        (dict(CLEAN, findings=[P2, {}]), ["P2"]),
        (dict(CLEAN, findings=[P1, {}]), ["P1"]),
        (dict(EXAMPLE, findings=[BAD_PATH, P1, P2]), ["P1", "P2"]),
        (dict(EXAMPLE, overall_correctness=""), ["P1"]),
        *[
            (dict(CLEAN, findings=[dict(P1, priority=p)]), [])
            for p in (False, "1", -1, 4, 1.0)
        ],
        ([-15, "quota exceeded"], []),
        ([1, "ERROR: Disk quota exceeded"], []),
        ([1, "401 Unauthorized: check quota"], []),
        ([1, "failed at line 429"], []),
        ([1, "HTTP 429\nERROR: permission denied"], []),
    ],
)
def test_incomplete_attempt_keeps_findings_without_a_round(
    repo, tmp_path, reply, kept, capsys
):
    codex = fake_codex(tmp_path, [reply, CLEAN])
    assert run(repo, codex) == (3 if "P1" in kept else 2)
    (failed,) = _recs(repo)
    assert failed["status"] == "not_reviewed" and "round" not in failed
    captured = capsys.readouterr()
    assert failed["reason"] and failed["reason"] in captured.err
    assert [f["priority"] for f in failed["findings"]] == kept
    assert all(f"[{label}]" in captured.out for label in kept)
    assert not list(_receipt(repo).parent.glob("*.raw.txt"))
    assert run(repo, codex) == 0 and _recs(repo)[0]["round"] == 1


@pytest.mark.parametrize("priority", [0, 1])
def test_priority_overrides_positive_verdict_and_quota_prose(repo, tmp_path, priority):
    finding = dict(P1, title="Crash", body="See [P2] in notes.", priority=priority)
    reply = dict(CLEAN, findings=[finding], overall_explanation="HTTP 429")
    assert run(repo, fake_codex(tmp_path, [reply])) == 3
    rec = _recs(repo)[0]
    assert rec["round"] == 1 and rec["findings"] == [
        dict(priority=f"P{priority}", title="Crash", file="tax.py", line=2)
    ]
    assert str(repo) not in _receipt(repo).read_text()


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
