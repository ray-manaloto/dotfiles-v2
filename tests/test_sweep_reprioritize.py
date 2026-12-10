"""sweep:reprioritize briefs, headless runs and fail-open skips."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
from tasks_py_loader import load_module

reprioritize = load_module("sweep_reprioritize")

PLAN_ID = "2026-12-08-test"


class FakeRun:
    """Stand-in for the module's run() seam."""

    def __init__(self, handlers):
        self.handlers = handlers
        self.calls = []

    def __call__(self, argv, cwd=None, timeout=None, input=None):
        self.calls.append(list(argv))
        for matcher, response in self.handlers:
            if matcher(argv):
                if isinstance(response, Exception):
                    raise response
                return response
        return subprocess.CompletedProcess(argv, 0, "", "")


def completed(code=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


def fake_which(names):
    return lambda name: f"/fake/{name}" if name in names else None


def stamp(monkeypatch):
    monkeypatch.setattr(
        reprioritize, "git_trees", lambda repo: {"unix/home/.agents": "tree"}
    )
    monkeypatch.setattr(reprioritize, "opencode_version", lambda: "opencode v9.9.9")


def worktree_handler(root):
    return (
        lambda argv: argv[:2] == ["git", "worktree"],
        completed(
            stdout=(
                f"worktree {root}\n"
                "branch refs/heads/wt/toolchain-sweep\n"
                f"HEAD {'a' * 40}\n"
            )
        ),
    )


def opencode_handler(response):
    return (lambda argv: argv[:2] == ["/fake/opencode", "run"], response)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    plan = root / ".planning" / PLAN_ID
    plan.mkdir(parents=True)
    (plan / "task_plan.md").write_text(
        "# Task Plan\n\n"
        "### Phase 2: Build the tasks\n"
        "- [ ] write files\n"
        "- **Status:** in_progress\n\n"
        "### Phase 3: Gates\n"
        "- **Status:** pending\n"
    )
    return root


def brief_argv(repo, *extra):
    return ["--repo", str(repo), "--plan-id", PLAN_ID, "--no-anchor", *extra]


def test_default_prints_both_briefs_and_writes_nothing(repo, capsys, monkeypatch):
    stamp(monkeypatch)
    fake = FakeRun(
        [
            worktree_handler(repo),
            (
                lambda argv: argv[:2] == ["/fake/gh", "pr"],
                completed(
                    stdout=json.dumps(
                        [
                            {
                                "number": 680,
                                "title": "fix filters",
                                "headRefName": "wt/fix",
                                "isDraft": False,
                                "updatedAt": "2026-12-08",
                            }
                        ]
                    )
                ),
            ),
        ]
    )
    monkeypatch.setattr(reprioritize, "run", fake)
    monkeypatch.setattr(reprioritize, "which", fake_which({"gh"}))
    code = reprioritize.main(brief_argv(repo, "--egm-rev", "egm-test"))
    assert code == 0
    out = capsys.readouterr().out
    assert "harness_rev:" in out
    assert "EGM reprioritization brief: egm-design (hostile)" in out
    assert "egm-implementation-readiness" in out
    assert "[V]" in out
    assert "[S]" in out
    assert "[U]" in out
    assert "Research checked:" in out
    assert "#680 fix filters" in out
    assert "Phase 2: Build the tasks" in out
    assert "[U] mission anchor skipped (--no-anchor)" in out
    assert not (repo / ".planning" / PLAN_ID / "reviews").exists()


def test_no_gh_degrades_to_u_notes(repo, capsys, monkeypatch):
    stamp(monkeypatch)
    monkeypatch.setattr(reprioritize, "run", FakeRun([worktree_handler(repo)]))
    monkeypatch.setattr(reprioritize, "which", fake_which(set()))
    assert reprioritize.main(brief_argv(repo, "--egm-rev", "x")) == 0
    out = capsys.readouterr().out
    assert "[U] gh is not on PATH: open PRs unknown" in out


def test_missing_task_plan_degrades(repo, capsys, monkeypatch):
    stamp(monkeypatch)
    (repo / ".planning" / PLAN_ID / "task_plan.md").unlink()
    monkeypatch.setattr(reprioritize, "run", FakeRun([worktree_handler(repo)]))
    monkeypatch.setattr(reprioritize, "which", fake_which(set()))
    assert reprioritize.main(brief_argv(repo, "--egm-rev", "x")) == 0
    assert "[U] task_plan.md not found" in capsys.readouterr().out


def test_run_writes_stamped_report(repo, capsys, monkeypatch):
    stamp(monkeypatch)
    fake = FakeRun(
        [
            worktree_handler(repo),
            opencode_handler(completed(stdout="Reorder: python before jsts.\n")),
        ]
    )
    monkeypatch.setattr(reprioritize, "run", fake)
    monkeypatch.setattr(reprioritize, "which", fake_which({"opencode"}))
    code = reprioritize.main(brief_argv(repo, "--egm-rev", "x", "--run"))
    assert code == 0
    reports = list((repo / ".planning" / PLAN_ID / "reviews").glob("reprioritize-*.md"))
    assert len(reports) == 1
    text = reports[0].read_text()
    assert "harness_rev:" in text
    assert "Research checked:" in text
    assert "Status: completed" in text
    assert "Reorder: python before jsts." in text
    assert "report written to" in capsys.readouterr().out


def test_rate_limit_is_a_recorded_skip(repo, capsys, monkeypatch):
    stamp(monkeypatch)
    fake = FakeRun(
        [
            worktree_handler(repo),
            opencode_handler(completed(1, stderr="429 Too Many Requests")),
        ]
    )
    monkeypatch.setattr(reprioritize, "run", fake)
    monkeypatch.setattr(reprioritize, "which", fake_which({"opencode"}))
    assert reprioritize.main(brief_argv(repo, "--egm-rev", "x", "--run")) == 0
    report = next((repo / ".planning" / PLAN_ID / "reviews").glob("reprioritize-*.md"))
    text = report.read_text()
    assert "Status: skipped (rate-limited (429; free-tier daily limit))" in text
    assert "429 Too Many Requests" in text
    assert "skipped (rate-limited" in capsys.readouterr().out


def test_model_missing_is_a_recorded_skip(repo, capsys, monkeypatch):
    stamp(monkeypatch)
    fake = FakeRun(
        [
            worktree_handler(repo),
            opencode_handler(completed(1, stderr="unknown model opencode/nope#max")),
        ]
    )
    monkeypatch.setattr(reprioritize, "run", fake)
    monkeypatch.setattr(reprioritize, "which", fake_which({"opencode"}))
    assert reprioritize.main(brief_argv(repo, "--egm-rev", "x", "--run")) == 0
    report = next((repo / ".planning" / PLAN_ID / "reviews").glob("reprioritize-*.md"))
    assert "Status: skipped (model missing or unknown)" in report.read_text()


def test_timeout_is_a_recorded_skip(repo, capsys, monkeypatch):
    stamp(monkeypatch)
    fake = FakeRun(
        [
            worktree_handler(repo),
            opencode_handler(subprocess.TimeoutExpired(["opencode"], 900)),
        ]
    )
    monkeypatch.setattr(reprioritize, "run", fake)
    monkeypatch.setattr(reprioritize, "which", fake_which({"opencode"}))
    assert reprioritize.main(brief_argv(repo, "--egm-rev", "x", "--run")) == 0
    report = next((repo / ".planning" / PLAN_ID / "reviews").glob("reprioritize-*.md"))
    assert "Status: skipped (timeout after 900s)" in report.read_text()


def test_single_readiness_critic(repo, capsys, monkeypatch):
    stamp(monkeypatch)
    monkeypatch.setattr(reprioritize, "run", FakeRun([worktree_handler(repo)]))
    monkeypatch.setattr(reprioritize, "which", fake_which(set()))
    assert (
        reprioritize.main(brief_argv(repo, "--egm-rev", "x", "--critics", "readiness"))
        == 0
    )
    out = capsys.readouterr().out
    assert "egm-implementation-readiness" in out
    assert "egm-design (hostile)" not in out


def test_run_requires_plan_id(repo, capsys, monkeypatch):
    monkeypatch.delenv("PLAN_ID", raising=False)
    code = reprioritize.main(["--repo", str(repo), "--run", "--no-anchor"])
    assert code == 2
    assert "--run needs --plan-id or PLAN_ID" in capsys.readouterr().err


def test_json_brief_payload(repo, capsys, monkeypatch):
    stamp(monkeypatch)
    monkeypatch.setattr(reprioritize, "run", FakeRun([worktree_handler(repo)]))
    monkeypatch.setattr(reprioritize, "which", fake_which(set()))
    code = reprioritize.main(brief_argv(repo, "--egm-rev", "egm-x", "--json"))
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "dotfiles-v2/sweep-reprioritize/1"
    assert payload["stamp"]["egm_rev"] == "egm-x"
    assert set(payload["briefs"]) == {"design", "readiness"}


def test_harness_rev_changes_with_egm_revision(monkeypatch):
    monkeypatch.setattr(reprioritize, "git_trees", lambda repo: {"a": "b"})
    monkeypatch.setattr(reprioritize, "opencode_version", lambda: "v")
    first, parts = reprioritize.harness_rev(Path("/tmp"), "egm-one")
    second, _ = reprioritize.harness_rev(Path("/tmp"), "egm-two")
    assert first != second
    assert parts["egm_rev"] == "egm-one"


def test_mission_anchor_reports_green(monkeypatch):
    monkeypatch.setattr(reprioritize, "which", fake_which({"mise"}))
    monkeypatch.setattr(
        reprioritize,
        "run",
        FakeRun(
            [
                (
                    lambda argv: argv[:2] == ["/fake/mise", "run"],
                    completed(stdout="ready table"),
                )
            ]
        ),
    )
    assert reprioritize.mission_anchor(Path("/tmp"), 10, True) == [
        "[V] mission anchor green: ready:table --deep exited 0"
    ]


def _issue_handler(repo_name, payload):
    def matches(argv):
        return (
            argv[:3] == ["/fake/gh", "issue", "list"]
            and argv[argv.index("-R") + 1] == repo_name
        )

    return (matches, completed(stdout=json.dumps(payload)))


def test_issue_backlog_table_and_disposition_prompts(repo, capsys, monkeypatch):
    stamp(monkeypatch)
    fake = FakeRun(
        [
            worktree_handler(repo),
            _issue_handler(
                "ray-manaloto/dotfiles-v2",
                [
                    {
                        "number": 123,
                        "title": "stale | pipe title",
                        "labels": [{"name": "bug"}, {"name": "sweep"}],
                        "updatedAt": "2026-11-01T00:00:00Z",
                    }
                ],
            ),
            _issue_handler(
                "ray-manaloto/shipkit",
                [
                    {
                        "number": 23,
                        "title": "land the protocol change",
                        "labels": ["enhancement"],
                        "updatedAt": "2026-12-01T00:00:00Z",
                    }
                ],
            ),
            (
                lambda argv: argv[:3] == ["/fake/gh", "issue", "list"],
                completed(1, stderr="HTTP 404: Not Found"),
            ),
        ]
    )
    monkeypatch.setattr(reprioritize, "run", fake)
    monkeypatch.setattr(reprioritize, "which", fake_which({"gh"}))
    assert reprioritize.main(brief_argv(repo, "--egm-rev", "x")) == 0
    out = capsys.readouterr().out
    assert "### Open issue backlog" in out
    assert "| Issue | Title | Labels | Age |" in out
    assert "ray-manaloto/dotfiles-v2#123" in out
    assert "stale / pipe title" in out
    assert "bug, sweep" in out
    assert re.search(r"\|\s*\d+d\s*\|", out)
    assert "ray-manaloto/shipkit#23" in out
    assert "enhancement" in out
    assert "[U] ray-manaloto/hk-config: gh issue list failed:" in out
    assert "superseded by in-flight or landed work (duplicate-work risk)" in out
    assert "no current stream covers (lost-work risk)" in out
    assert "keep / close-superseded / needs-work, with evidence" in out
    issue_calls = [
        call for call in fake.calls if call[:3] == ["/fake/gh", "issue", "list"]
    ]
    assert issue_calls
    assert all("200" in call for call in issue_calls)
    assert {call[call.index("-R") + 1] for call in issue_calls} == set(
        reprioritize.ISSUE_REPOS
    )


def test_issue_backlog_without_gh_degrades(repo, monkeypatch):
    monkeypatch.setattr(reprioritize, "which", fake_which(set()))
    lines = reprioritize.open_issues(repo)
    assert len(lines) == 1
    assert lines[0].startswith("[U] gh is not on PATH: open issue backlog unknown")
    assert "ray-manaloto/dotfiles-v2" in lines[0]


def test_unique_report_path_is_deterministic_with_fixed_inputs(tmp_path):
    moment = reprioritize.datetime(2026, 12, 8, 15, 0, 0, tzinfo=reprioritize.UTC)
    first = reprioritize.unique_report_path(
        tmp_path, moment=moment, pid=4242, suffix_ns=111
    )
    second = reprioritize.unique_report_path(
        tmp_path, moment=moment, pid=4242, suffix_ns=112
    )
    assert first.name == "reprioritize-20261208T150000Z-4242-111.md"
    assert second.name == "reprioritize-20261208T150000Z-4242-112.md"
    assert first != second


def test_run_twice_same_second_writes_two_reports(repo, capsys, monkeypatch):
    stamp(monkeypatch)
    fixed = reprioritize.datetime(2026, 12, 8, 15, 0, 0, tzinfo=reprioritize.UTC)
    real_path = reprioritize.unique_report_path
    ticks = iter(range(111, 200))
    monkeypatch.setattr(
        reprioritize,
        "unique_report_path",
        lambda reviews: real_path(
            reviews, moment=fixed, pid=4242, suffix_ns=next(ticks)
        ),
    )
    fake = FakeRun(
        [
            worktree_handler(repo),
            opencode_handler(completed(stdout="Reorder nothing.\n")),
        ]
    )
    monkeypatch.setattr(reprioritize, "run", fake)
    monkeypatch.setattr(reprioritize, "which", fake_which({"opencode"}))
    assert reprioritize.main(brief_argv(repo, "--egm-rev", "x", "--run")) == 0
    assert reprioritize.main(brief_argv(repo, "--egm-rev", "x", "--run")) == 0
    reports = sorted(
        (repo / ".planning" / PLAN_ID / "reviews").glob("reprioritize-*.md")
    )
    assert [report.name for report in reports] == [
        "reprioritize-20261208T150000Z-4242-111.md",
        "reprioritize-20261208T150000Z-4242-112.md",
    ]


@pytest.mark.parametrize(
    "status_line",
    [
        "**Status:** in_progress",
        "- **Status:** in_progress",
        "- [in_progress]",
        "[in_progress]",
    ],
)
def test_running_pieces_status_forms(tmp_path, status_line):
    plan = tmp_path / "task_plan.md"
    plan.write_text(f"### Phase 1: Work\n- [ ] step\n{status_line}\n")
    assert reprioritize.running_pieces(plan) == ["Phase 1: Work"]


def test_empty_gh_stdout_is_a_named_failure(repo, capsys, monkeypatch):
    stamp(monkeypatch)
    fake = FakeRun(
        [
            worktree_handler(repo),
            (lambda argv: argv[:2] == ["/fake/gh", "pr"], completed(0, stdout="")),
            (
                lambda argv: argv[:3] == ["/fake/gh", "issue", "list"],
                completed(0, stdout=""),
            ),
        ]
    )
    monkeypatch.setattr(reprioritize, "run", fake)
    monkeypatch.setattr(reprioritize, "which", fake_which({"gh"}))
    assert reprioritize.main(brief_argv(repo, "--egm-rev", "x")) == 0
    out = capsys.readouterr().out
    assert "[U] gh pr list returned no output" in out
    assert "[V] no open PRs" not in out
    assert "[U] ray-manaloto/dotfiles-v2: gh issue list returned no output" in out


def test_plan_id_traversal_is_rejected(repo, capsys, monkeypatch):
    monkeypatch.delenv("PLAN_ID", raising=False)
    code = reprioritize.main(
        ["--repo", str(repo), "--plan-id", "../escape", "--no-anchor"]
    )
    assert code == 2
    assert "invalid plan id" in capsys.readouterr().err
    assert not (repo.parent / "escape").exists()
