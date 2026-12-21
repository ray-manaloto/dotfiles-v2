"""lib/stream_state.py: stream states derived from worktree facts, and the typed-roster drift rule.

Fixtures model 2026-12-06: wt/vm-rc at a head with Stage 1, Stage 2 and the local-gate receipt, its PR head one commit
behind, and the roster line "HOLD; new head <sha> needs gates"."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "unix/home/.config/mise/lib"))
import stream_state as ss  # noqa: E402

GIT_ENV = {
    "PATH": "/usr/bin:/bin",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "HK": "0",
}
NOW = 2_000_000_000 * 1_000_000_000
HOUR = 3600 * 1_000_000_000


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True
    ).stdout.strip()


def runner_for(prs: list[dict] | None, merged: list[dict] | None = None):
    """git runs for real; `gh pr list --state open` answers `prs`, `--state merged` answers `merged` (default none)."""

    def runner(argv):
        argv = list(argv)
        if argv[0] == "git":
            proc = subprocess.run(
                argv, env=GIT_ENV, capture_output=True, text=True, check=False
            )
            return proc.returncode, proc.stdout
        if argv[:3] == ["gh", "pr", "list"]:
            if prs is None:
                return 1, ""
            if argv[argv.index("--state") + 1] != "merged":
                fields = argv[argv.index("--json") + 1].split(",")
                return 0, json.dumps(
                    [{k: row[k] for k in fields if k in row} for row in prs]
                )
            rows = [
                r
                for r in merged or []
                if r["headRefName"] == argv[argv.index("--head") + 1]
                and r.get("baseRefName", "main") == argv[argv.index("--base") + 1]
            ]
            return 0, json.dumps(rows)
        raise AssertionError(f"unexpected command {argv}")

    return runner


REPORT = ".planning/p/reviews/stage1.md"


def write_report(wt: Path, head: str) -> str:
    """A Stage 1 report naming `head`, git-ignored like the real .planning/; returns its sha256."""
    import hashlib

    common = Path(git(wt, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    exclude = common / "info/exclude"
    if ".planning/" not in (exclude.read_text() if exclude.exists() else ""):
        exclude.parent.mkdir(exist_ok=True)
        with exclude.open("a") as fh:
            fh.write(".planning/\n")
    report = wt / REPORT
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(f"# Stage 1\n\nhead {head}\n")
    return hashlib.sha256(report.read_bytes()).hexdigest()


def record(
    common: Path,
    head: str,
    tree: str,
    wt: Path,
    *,
    stage2: bool = True,
    at: int = NOW - 2 * HOUR,
) -> None:
    path = common / ss.RECEIPT_FILENAME
    data = json.loads(path.read_text()) if path.exists() else {"receipts": {}}
    entry = {
        "commit_sha": head,
        "tree_sha": tree,
        "recorded_at_unix_ns": at,
        "review_report": {"path": REPORT, "sha256": write_report(wt, head)},
    }
    if stage2:
        entry["verification"] = {
            "verified_at_unix_ns": at + 1,
            "verified_at": "20261206T000000.000000001+0000",
            "proof": "observed the refusal",
            "commands": [{"command": "true", "exit_code": 0}],
        }
    data["receipts"][head] = entry
    path.write_text(json.dumps(data))


def build_repo(tmp_path: Path) -> dict:
    main = tmp_path / "repo"
    main.mkdir()
    git(main, "init", "-q", "-b", "main")
    (main / "f").write_text("x\n")
    git(main, "add", "f")
    git(main, "commit", "-q", "-m", "one")
    git(main, "remote", "add", "origin", "https://github.com/ray-manaloto/demo.git")
    git(main, "update-ref", "refs/remotes/origin/main", "HEAD")
    wt = tmp_path / "repo-vm-rc"
    git(main, "worktree", "add", "-q", "-b", "wt/vm-rc", str(wt))
    (wt / "g").write_text("pushed\n")
    git(wt, "add", "g")
    git(wt, "commit", "-q", "-m", "pushed head")
    pr_head = git(wt, "rev-parse", "HEAD")
    (wt / "g").write_text("fixed\n")
    git(wt, "commit", "-q", "-am", "fix")
    head = git(wt, "rev-parse", "HEAD")
    tree = git(wt, "rev-parse", "HEAD^{tree}")
    common = Path(git(wt, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    record(common, head, tree, wt)
    gate = Path(
        git(wt, "rev-parse", "--path-format=absolute", "--git-path", ss.GATE_RECEIPT)
    )
    gate.write_text(head + "\n")
    prs = [
        {
            "number": 607,
            "headRefName": "wt/vm-rc",
            "headRefOid": pr_head,
            "baseRefName": "main",
        }
    ]
    return {
        "main": main,
        "wt": wt,
        "head": head,
        "tree": tree,
        "pr_head": pr_head,
        "common": common,
        "prs": prs,
    }


@pytest.fixture
def repo(tmp_path: Path) -> dict:
    return build_repo(tmp_path)


def facts_of(repo: dict) -> dict:
    facts, err = ss.collect(runner_for(repo["prs"]), repo["main"])
    assert not err
    (only,) = facts
    return only


def test_finished_unshipped_with_stale_pr(repo: dict) -> None:
    f = facts_of(repo)
    assert (f["slug"], f["stage1"], f["stage2"], f["gate"], f["clean"]) == (
        "vm-rc",
        True,
        True,
        True,
        True,
    )
    assert ss.derive("vm-rc", f, [], []) == "finished-unshipped"
    assert ss.finished_waiting([f], [], NOW) == [f]


def test_pr_already_at_head_is_not_unshipped(repo: dict) -> None:
    repo["prs"][0]["headRefOid"] = repo["head"]
    assert ss.derive("vm-rc", facts_of(repo), [], []) == "none"


def test_missing_stage2_dirty_tree_or_merged_is_not_finished(repo: dict) -> None:
    record(repo["common"], repo["head"], repo["tree"], repo["wt"], stage2=False)
    assert ss.derive("vm-rc", facts_of(repo), ["vm-rc"], []) == "staged"
    record(repo["common"], repo["head"], repo["tree"], repo["wt"])
    (repo["wt"] / "scratch").write_text("wip\n")
    assert not ss.is_finished_unshipped(facts_of(repo))
    (repo["wt"] / "scratch").unlink()
    git(repo["main"], "update-ref", "refs/remotes/origin/main", repo["head"])
    assert not ss.is_finished_unshipped(facts_of(repo))


def test_live_session_wins_and_recent_finish_waits(repo: dict) -> None:
    f = facts_of(repo)
    assert ss.derive("vm-rc", f, [], [("other", str(repo["wt"] / "sub"))]) == "launched"
    assert ss.finished_waiting([f], [("vm-rc", "/elsewhere")], NOW) == []
    assert ss.finished_waiting([f], [], f["finished_ns"] + HOUR // 2) == []
    assert ss.finished_waiting([f], [], NOW, exclude="vm-rc") == []


def test_queue_states_and_gh_failure(repo: dict) -> None:
    assert ss.derive("new-slug", None, ["new-slug"], []) == "queued"
    assert ss.derive("new-slug", None, [], []) == "none"
    facts, err = ss.collect(runner_for(None), repo["main"])
    assert (facts, err) == (
        [],
        "cannot list open PRs (`gh pr list` failed or hit its limit)",
    )
    full = [
        {"number": n, "headRefName": f"wt/s{n}", "headRefOid": "0"}
        for n in range(ss.PR_LIMIT)
    ]
    assert (
        ss.open_prs(runner_for(full), "https://github.com/ray-manaloto/demo.git")
        is None
    )


ROSTER = """\
| stream | PR | state |
|---|---|---|
| vm:rc | #607 | HOLD; new head {head} needs gates |
| container:trash | #608 | queued |
| decisions-findable | none | RUNNING |
| guest-tool-state | - | pr:ship running (a note, no claim) |
"""


def test_typed_hold_against_finished_head_is_drift(repo: dict) -> None:
    rows = ss.parse_roster(ROSTER.format(head=repo["head"][:8]))
    assert [(r["slug"], r["line"]) for r in rows] == [
        ("vm-rc", 3),
        ("container-trash", 4),
        ("decisions-findable", 5),
        ("guest-tool-state", 6),
    ]
    f = facts_of(repo)
    why = ss.drift(rows[0], ss.derive("vm-rc", f, [], []), f)
    assert (
        why.startswith("typed 'HOLD; new head") and "derived finished-unshipped" in why
    )
    assert "gate receipt at HEAD" in why and "PR #607 head" in why


def test_needs_gates_against_gate_receipt_is_drift_even_without_stage_receipts(
    repo: dict,
) -> None:
    """Today's vm-rc: its Stage receipts were evicted, but the typed "needs gates" still contradicts the gate receipt."""
    (repo["common"] / ss.RECEIPT_FILENAME).unlink()
    f = facts_of(repo)
    rows = ss.parse_roster(ROSTER.format(head=repo["head"][:8]))
    assert "local-gate receipt is at HEAD" in ss.drift(
        rows[0], ss.derive("vm-rc", f, [], []), f
    )


def test_matching_and_note_rows_are_not_drift() -> None:
    rows = ss.parse_roster(ROSTER.format(head="779cfb4b"))
    assert ss.drift(rows[1], "staged", None) == ""
    assert ss.drift(rows[1], "none", None) == "typed 'queued' but derived none"
    assert ss.drift(rows[2], "launched", None) == ""
    assert ss.drift(rows[3], "none", None) == ""


def test_roster_path_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(ss.ROSTER_ENV, str(tmp_path / "r.md"))
    assert ss.roster_path() == tmp_path / "r.md"
    monkeypatch.delenv(ss.ROSTER_ENV)
    assert ss.roster_path().parts[-3:] == ("dotfiles-v2", "agent-streams", "roster.md")


def _doctor():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "doctor_checks", REPO / "tasks/py/doctor_checks.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_doctor_row_fails_on_drift_and_warns_without_a_roster(
    repo: dict, tmp_path: Path
) -> None:
    dc = _doctor()
    queue = repo["main"] / "unix/home/.config/mise/assets/agent-streams/queue.json"
    queue.parent.mkdir(parents=True)
    queue.write_text('{"queued": []}')
    git(repo["main"], "add", str(queue))
    git(repo["main"], "commit", "-q", "-m", "queue")
    git(repo["main"], "update-ref", "refs/remotes/origin/main", "HEAD")
    queue.write_text(
        '{"queued": [{"slug": "container-trash"}]}'
    )  # uncommitted: never read
    roster = tmp_path / "roster.md"
    roster.write_text(ROSTER.format(head=repo["head"][:8]))
    errors, warns, _ = dc.check_roster_state_drift(
        repo["main"], roster, runner_for(repo["prs"]), []
    )
    assert warns == []
    assert (
        len(errors) == 3
    )  # vm-rc HOLD vs finished; container-trash queued but not committed; RUNNING with no tab
    assert errors[0].startswith("roster-state-drift: roster.md:3 vm-rc: typed 'HOLD;")
    roster.write_text("| stream | state |\n|---|---|\n| vm-rc | finished-unshipped |\n")
    assert (
        dc.check_roster_state_drift(repo["main"], roster, runner_for(repo["prs"]), [])[
            0
        ]
        == []
    )
    errors, warns, _ = dc.check_roster_state_drift(
        repo["main"], tmp_path / "none.md", runner_for(repo["prs"]), []
    )
    assert errors == [] and "no typed roster" in warns[0]
    errors, warns, _ = dc.check_roster_state_drift(
        repo["main"], roster, runner_for(None), []
    )
    assert errors == [] and "cannot list open PRs" in warns[0]


def test_stage2_mirrors_the_guard(repo: dict) -> None:
    guard = (
        REPO / "unix/home/.gemini/config/hooks/agy-code-review-guard.py"
    ).read_text()
    assert f"MIN_PROOF_LEN = {ss.MIN_PROOF_LEN}\n" in guard
    path = repo["common"] / ss.RECEIPT_FILENAME
    data = json.loads(path.read_text())
    ver = data["receipts"][repo["head"]]["verification"]
    ver["proof"] = "ok"
    path.write_text(json.dumps(data))
    assert facts_of(repo)["stage2"] is False  # a proof under 15 chars is no Stage 2
    ver.update(
        proof="observed the refusal",
        commands=[],
        evidence="read the doctor output line",
    )
    path.write_text(json.dumps(data))
    assert (
        facts_of(repo)["stage2"] is False
    )  # evidence alone does not push (--check-push)


def test_stage1_needs_the_unchanged_report_naming_head(repo: dict) -> None:
    assert facts_of(repo)["stage1"] is True
    report = repo["wt"] / REPORT
    report.write_text(report.read_text() + "edited after --record\n")
    assert facts_of(repo)["stage1"] is False  # sha256 changed
    report.unlink()
    assert facts_of(repo)["stage1"] is False  # missing


def test_missing_base_ref_fails_closed(repo: dict) -> None:
    git(repo["main"], "update-ref", "-d", "refs/remotes/origin/main")
    facts, err = ss.collect(runner_for(repo["prs"]), repo["main"])
    assert facts == [] and "refs/remotes/origin/main is missing" in err


def test_canary_seam_needs_the_canary_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    dc = _doctor()
    tree = tmp_path / "tests/fixtures/doctor-canaries/roster-state-drift/tree"
    stray = tmp_path / "checkout"
    shutil.copytree(
        REPO / "tests/fixtures/doctor-canaries/roster-state-drift/tree", stray
    )
    shutil.copytree(
        REPO / "tests/fixtures/doctor-canaries/roster-state-drift/tree", tree
    )
    monkeypatch.delenv("DOTFILES_DOCTOR_CANARY", raising=False)
    monkeypatch.setenv("CI", "1")
    assert (
        dc.check_roster_state_drift(tree)[0] == []
    )  # no flag: the recorded facts are ignored
    monkeypatch.setenv("DOTFILES_DOCTOR_CANARY", "1")
    assert "derived finished-unshipped" in dc.check_roster_state_drift(tree)[0][0]
    assert (
        dc.check_roster_state_drift(stray)[0] == []
    )  # outside the canary fixtures the flag is ignored


def test_fork_rows_are_dropped_and_duplicate_branches_are_unknown(repo: dict) -> None:
    origin = "https://github.com/ray-manaloto/demo.git"
    fork = {
        "number": 9,
        "headRefName": "wt/vm-rc",
        "headRefOid": repo["head"],
        "isCrossRepository": True,
    }
    prs = ss.open_prs(runner_for([*repo["prs"], fork]), origin)
    assert prs == {"wt/vm-rc": {"number": 607, "head": repo["pr_head"], "base": "main"}}
    twin = {"number": 8, "headRefName": "wt/vm-rc", "headRefOid": "1" * 40}
    assert ss.open_prs(runner_for([*repo["prs"], twin]), origin) is None


def test_a_merged_pr_head_is_shipped_even_with_a_stale_base(repo: dict) -> None:
    merged = [{"number": 607, "headRefName": "wt/vm-rc", "headRefOid": repo["head"]}]
    facts, err = ss.collect(runner_for([], merged), repo["main"])
    assert not err and facts[0]["on_base"] is True
    assert ss.derive("vm-rc", facts[0], [], []) == "none"


def test_head_moving_during_status_is_not_clean(repo: dict) -> None:
    real = runner_for(repo["prs"])
    calls = {"n": 0}

    def racing(argv):
        argv = list(argv)
        if argv[3:5] == ["rev-parse", "HEAD"] and len(argv) == 5:
            calls["n"] += 1
            return 0, "f" * 40 + "\n"  # the second HEAD read sees a new commit
        return real(argv)

    facts, _ = ss.collect(racing, repo["main"])
    assert calls["n"] == 1 and facts[0]["clean"] is False


def _pin_pr_elsewhere(repo: dict) -> list[dict]:
    """Open PRs where wt/vm-rc's own PR is gone and another branch's PR points at HEAD."""
    return [{"number": 700, "headRefName": "wt/renamed", "headRefOid": repo["head"]}]


def test_an_open_pr_at_head_on_another_branch_means_shipped(repo: dict) -> None:
    facts, err = ss.collect(runner_for(_pin_pr_elsewhere(repo)), repo["main"])
    assert not err and ss.is_finished_unshipped(facts[0]) is False


def test_a_merge_older_than_any_page_is_found_by_branch(repo: dict) -> None:
    """The merged check asks for this branch's merged PRs into main, so no global page can truncate it."""
    merged = [{"number": 1, "headRefName": "wt/vm-rc", "headRefOid": repo["head"]}]
    facts, err = ss.collect(runner_for([], merged), repo["main"])
    assert not err and facts[0]["on_base"] is True


def test_a_pr_merged_into_a_non_main_base_is_not_shipped(repo: dict) -> None:
    merged = [
        {
            "number": 2,
            "headRefName": "wt/vm-rc",
            "headRefOid": repo["head"],
            "baseRefName": "wt/parent",
        }
    ]
    facts, err = ss.collect(runner_for([], merged), repo["main"])
    assert not err and facts[0]["on_base"] is False
    assert ss.is_finished_unshipped(facts[0])


def test_a_failed_worktree_read_is_an_error_not_nothing_waiting(repo: dict) -> None:
    real = runner_for([])

    def broken(argv):
        argv = list(argv)
        if argv[-1:] == ["--untracked-files=all"]:
            return 128, ""
        return real(argv)

    facts, err = ss.collect(broken, repo["main"])
    assert facts == [] and "git status" in err and str(repo["wt"]) in err


def test_a_corrupt_receipt_store_is_an_error(repo: dict) -> None:
    (repo["common"] / ss.RECEIPT_FILENAME).write_text("{not json")
    facts, err = ss.collect(runner_for([]), repo["main"])
    assert facts == [] and ss.RECEIPT_FILENAME in err
    (repo["common"] / ss.RECEIPT_FILENAME).unlink()
    facts, err = ss.collect(runner_for([]), repo["main"])
    assert not err and facts[0]["stage1"] is False


def test_stage2_needs_the_verified_at_string_the_guard_needs(repo: dict) -> None:
    path = repo["common"] / ss.RECEIPT_FILENAME
    data = json.loads(path.read_text())
    del data["receipts"][repo["head"]]["verification"]["verified_at"]
    path.write_text(json.dumps(data))
    assert facts_of(repo)["stage2"] is False


def test_a_future_finish_time_counts_as_waiting(repo: dict) -> None:
    facts, _ = ss.collect(runner_for([]), repo["main"])
    facts[0]["finished_ns"] = NOW + HOUR
    assert ss.finished_waiting(facts, [], NOW) == facts


@pytest.mark.parametrize(
    ("origin", "repo_name"),
    [
        ("https://github.com/a/b.git", "a/b"),
        ("git@github.com:a/b.git", "a/b"),
        ("ssh://git@github.com/a/b", "a/b"),
        ("https://notgithub.com/a/b.git", None),
        ("https://github.example.com/a/b.git", None),
        ("https://evil.example/github.com/a/b.git", None),
    ],
)
def test_origin_host_must_be_github(origin: str, repo_name: str | None) -> None:
    match = ss.GH_REPO.search(origin)
    assert (match.group("repo") if match else None) == repo_name


def test_roster_header_may_be_emphasised() -> None:
    rows = ss.parse_roster("| **Stream** | `State` |\n|---|---|\n| vm-rc | HOLD |\n")
    assert [r["slug"] for r in rows] == ["vm-rc"]


def test_a_worktree_whose_directory_is_gone_is_skipped_not_an_error(
    repo: dict, tmp_path: Path
) -> None:
    import shutil

    gone = tmp_path / "repo-gone"
    git(repo["main"], "worktree", "add", "-q", "-b", "wt/gone", str(gone))
    shutil.rmtree(gone)
    facts, err = ss.collect(runner_for(repo["prs"]), repo["main"])
    assert not err and [f["branch"] for f in facts] == ["wt/vm-rc"]


def test_a_prunable_worktree_whose_directory_remains_is_an_error(
    repo: dict, tmp_path: Path
) -> None:
    kept = tmp_path / "repo-kept"
    git(repo["main"], "worktree", "add", "-q", "-b", "wt/kept", str(kept))
    (kept / ".git").unlink()
    facts, err = ss.collect(runner_for(repo["prs"]), repo["main"])
    assert facts == [] and str(kept) in err
