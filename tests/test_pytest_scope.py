"""Which tests the shipping gates run for a commit (tasks/py/pytest_scope.py), on throwaway repositories."""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest
from tasks_py_loader import load_module

scope = load_module("pytest_scope")
MAIN = "refs/remotes/origin/main"


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.git("init", "-q", "-b", "wt/demo")
        self.git("config", "color.ui", "always")
        files = dict.fromkeys(scope.GUEST, "")
        files |= {
            scope.CI_PROOF: "",
            scope.CI_WORKFLOW: "",
            "tasks/demo/ship": "",
            "tasks/py/demo_tool.py": "",
            "settings.toml": "",
            "tests/test_by_path.py": "x = 'tasks/demo/ship'",
            "tests/test_by_task.py": "x = 'mise run demo:ship'",
            "tests/test_by_module.py": "load_module('demo_tool')",
            "tests/deep/settings_test.py": "x = 'settings.toml'",
            "tests/test_unrelated.py": "x = 'my_demo_tool_2'",
            "tests/helper.py": "x = 'demo_tool'",
        }
        self.head = self.commit(files)
        self.git("update-ref", MAIN, "HEAD")

    def git(self, *args: str) -> str:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
        return subprocess.run(
            ["git", *identity, "-c", "core.hooksPath=/dev/null", *args],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, files: Mapping[str, str | None]) -> str:
        for name, text in files.items():
            path = self.root / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text + "\n")
            self.git("add", "-A", "--", name)
        self.git("commit", "-q", "-m", "change")
        self.head = self.git("rev-parse", "HEAD")
        return self.head

    def extra(self, base: str = "main") -> set[str]:
        _, modules = scope.focus(self.root, self.head, base)
        assert modules == sorted(set(modules) | scope.GUEST)
        return set(modules) - scope.GUEST


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Repo:
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "CI"):
        monkeypatch.delenv(name, raising=False)
    return Repo(tmp_path)


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        ("tasks/demo/ship", {"tests/test_by_path.py", "tests/test_by_task.py"}),
        ("tasks/py/demo_tool.py", {"tests/test_by_module.py"}),
        ("settings.toml", {"tests/deep/settings_test.py"}),
        ("tests/test_unrelated.py", {"tests/test_unrelated.py"}),
        ("tests/test_new.py", {"tests/test_new.py"}),
    ],
)
def test_a_change_selects_the_tests_that_name_it(repo, changed, expected) -> None:
    repo.commit({changed: "changed"})
    assert repo.extra() == expected


def test_a_deleted_file_still_selects_its_tests_and_a_deleted_test_is_not_run(repo):
    repo.commit({"tasks/py/demo_tool.py": None, "tests/test_unrelated.py": None})
    assert repo.extra() == {"tests/test_by_module.py"}


def test_a_change_that_no_test_names_still_runs_the_guest_modules(repo) -> None:
    repo.commit({"assets/logo.svg": "changed"})
    assert repo.extra() == set()


@pytest.mark.parametrize(
    ("files", "base", "reason"),
    [
        ({scope.CI_WORKFLOW: "changed"}, "main", "changes .github/workflows/ci.yml"),
        ({scope.CI_PROOF: "changed"}, "main", "changes tasks/py/ci_test_proof.py"),
        ({scope.CI_PROOF: None}, "main", "this branch does not yet test the exact"),
        ({"tests/test_offload.py": None}, "main", "test_offload.py must always run"),
        ({"ROADMAP.md": "x", "README.md": "y"}, "main", "documentation change"),
        ({"settings.toml": "x"}, "release", "does not test pull requests to"),
        ({"settings.toml": "x"}, "wt/unknown", "git merge-base failed"),
    ],
)
def test_a_commit_that_github_does_not_cover_needs_the_full_suite(
    repo, files, base, reason
) -> None:
    repo.commit(files)
    with pytest.raises(scope.FullRun, match=reason):
        scope.focus(repo.root, repo.head, base)


def test_the_target_must_already_test_the_exact_commit(repo) -> None:
    """A branch that brings the proof itself, or that main does not have yet, runs everything here."""
    repo.commit({scope.CI_PROOF: None})
    repo.git("update-ref", MAIN, "HEAD")
    repo.commit({"settings.toml": "changed", scope.CI_PROOF: "back"})
    with pytest.raises(scope.FullRun, match="origin/main does not yet test"):
        scope.focus(repo.root, repo.head, "main")


def test_an_unchanged_commit_is_not_an_empty_success(repo) -> None:
    with pytest.raises(scope.FullRun, match="changes no file"):
        scope.focus(repo.root, repo.head, "main")


def test_an_upper_layer_is_compared_with_its_parent(repo) -> None:
    parent = repo.commit({"settings.toml": "parent"})
    repo.git("update-ref", "refs/remotes/origin/wt/parent", parent)
    repo.commit({"tasks/py/demo_tool.py": "changed"})
    assert repo.extra("wt/parent") == {"tests/test_by_module.py"}
    assert repo.extra("origin/main") == {
        "tests/test_by_module.py",
        "tests/deep/settings_test.py",
    }


def test_a_focused_receipt_holds_for_one_commit_base_and_list(repo, monkeypatch):
    receipt = repo.root / ".git" / scope.GATES_RECEIPT
    old_main = repo.head
    head = repo.commit({"settings.toml": "changed"})

    def holds(sha: str = head, base: str = "main") -> bool:
        return scope.qualifies(repo.root, receipt, sha, base)

    assert not holds()
    stamp = scope.stamp(head, *scope.focus(repo.root, head, "main"))
    receipt.write_text(stamp)
    assert holds()
    assert not holds(base="wt/parent")
    assert not holds(sha=old_main)
    receipt.write_text(head + "\n")
    assert not holds()
    receipt.write_text(f"{head} {old_main} {'0' * 64}\n")
    assert not holds()
    receipt.write_text(stamp)
    monkeypatch.setenv("CI", "true")
    assert not holds()
    monkeypatch.delenv("CI")
    repo.git("update-ref", MAIN, head)
    assert not holds()
    assert not holds(sha=repo.commit({"settings.toml": "again"}))
