"""rollout_verify: which checkout HEADs prove a rollout, and how `mise ls --missing` output is counted."""

from __future__ import annotations

import subprocess
from pathlib import Path

from tasks_py_loader import load_module

rv = load_module("rollout_verify")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "co"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "c1")
    c1 = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "c2")
    c2 = _git(repo, "rev-parse", "HEAD")
    return repo, c1, c2


def test_head_equal_to_the_synced_sha_passes(tmp_path: Path) -> None:
    repo, _c1, c2 = _repo(tmp_path)
    assert rv.check_head(repo, c2)[0]


def test_a_pushed_descendant_of_the_pin_passes_and_says_why(tmp_path: Path) -> None:
    # pc:sync and vm:sync stay put past the pin on origin/main's lineage.
    repo, c1, c2 = _repo(tmp_path)
    _git(repo, "update-ref", "refs/remotes/origin/main", c2)
    ok, detail = rv.check_head(repo, c1)
    assert ok and "pushed descendant" in detail


def test_an_unpushed_or_unrelated_head_fails(tmp_path: Path) -> None:
    repo, c1, c2 = _repo(tmp_path)
    _git(repo, "update-ref", "refs/remotes/origin/main", c1)  # c2 is local only
    ok, detail = rv.check_head(repo, c1)
    assert not ok and f"is not the synced sha {c1[:12]}" in detail
    _git(repo, "update-ref", "refs/remotes/origin/main", c2)
    assert not rv.check_head(repo, "f" * 40)[0]


def test_missing_tool_rows_are_counted_without_the_header() -> None:
    assert rv.count_missing("") == 0
    assert rv.count_missing("Tool  Version  Source\n") == 0
    assert rv.count_missing("Tool Version\nnode 24.1.0 ~/.config/mise\n\nuv 0.9\n") == 2
    assert rv.count_missing("node 24.1.0 (missing)\n") == 1


def test_lazy_tool_rows_are_not_counted() -> None:
    # mise 2026.12.14 lists an uninstalled lazy tool in `ls --missing` as `<version> (lazy)`.
    lazy = (
        "npm:@tobilu/qmd  2.9.0 (lazy)  ~/.config/mise/config.container.toml  2.9.0\n"
    )
    assert rv.count_missing(lazy) == 0
    assert rv.count_missing(lazy + "jq  2.0 (missing)  /home/lazy/x  2.0\n") == 1


def test_a_modified_tracked_file_fails_the_head_check(tmp_path: Path) -> None:
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "f.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "f.txt"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-qm",
            "c",
        ],
        check=True,
    )
    sha = subprocess.run(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    (tmp_path / "untracked.txt").write_text("x")  # untracked files never fail it
    assert rv.check_head(tmp_path, sha)[0]
    (tmp_path / "f.txt").write_text("b\n")
    ok, detail = rv.check_head(tmp_path, sha)
    assert not ok and "1 modified tracked file(s): f.txt" in detail
