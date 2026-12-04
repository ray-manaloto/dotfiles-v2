"""container:sync --project fast-forwards /project only when that cannot lose work."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from test_container_up_preflight import REPO_ROOT

SCRIPT = REPO_ROOT / "tasks/lib/project-checkout-ff.sh"
ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
}


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args],
        env=ENV,
        text=True,
        capture_output=True,
        check=True,
    )
    return done.stdout.strip()


def commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name)
    git(repo, "add", name)
    git(repo, "commit", "-qm", name)
    return git(repo, "rev-parse", "HEAD")


class Fixture:
    """origin plus a /project clone one commit behind origin/main (the stale case)."""

    def __init__(self, root: Path) -> None:
        self.origin = root / "origin"
        self.project = root / "project"
        subprocess.run(
            ["git", "init", "-q", "-b", "main", str(self.origin)], env=ENV, check=True
        )
        self.base = commit(self.origin, "base")
        subprocess.run(
            ["git", "clone", "-q", str(self.origin), str(self.project)],
            env=ENV,
            check=True,
        )
        self.tip = commit(self.origin, "upstream")

    def run(self) -> tuple[str, str]:
        done = subprocess.run(
            ["bash", str(SCRIPT), str(self.project)],
            env=ENV,
            text=True,
            capture_output=True,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.strip(), git(self.project, "rev-parse", "HEAD")


@pytest.fixture
def fx(tmp_path: Path) -> Fixture:
    return Fixture(tmp_path)


def test_behind_and_clean_fast_forwards(fx: Fixture) -> None:
    out, head = fx.run()
    assert head == fx.tip
    assert out == (
        f"project checkout: fast-forwarded main {fx.base[:12]} -> {fx.tip[:12]} (1 commits)"
    )


def test_already_current(fx: Fixture) -> None:
    fx.run()
    out, head = fx.run()
    assert head == fx.tip
    assert out == f"project checkout: already current at {fx.tip[:12]}"


def test_dirty_tracked_file_is_skipped(fx: Fixture) -> None:
    (fx.project / "base").write_text("edited")
    out, head = fx.run()
    assert out == "project checkout: skipped: dirty (1 files)"
    assert head == fx.base
    assert (fx.project / "base").read_text() == "edited"


def test_untracked_files_count_as_dirty(fx: Fixture) -> None:
    for name in ("a", "b", "c"):
        (fx.project / name).write_text(name)
    out, head = fx.run()
    assert out == "project checkout: skipped: dirty (3 files)"
    assert head == fx.base


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_edits_hidden_by_index_flags_are_skipped(fx: Fixture, flag: str) -> None:
    git(fx.project, "update-index", flag, "base")
    (fx.project / "base").write_text("local edit")
    out, head = fx.run()
    assert out == (
        "project checkout: skipped: 1 files hidden from status "
        "(assume-unchanged or skip-worktree)"
    )
    assert head == fx.base
    assert (fx.project / "base").read_text() == "local edit"


def test_dirty_submodule_hidden_by_ignore_all_is_skipped(
    fx: Fixture, tmp_path: Path
) -> None:
    sub = tmp_path / "sub"
    subprocess.run(["git", "init", "-q", "-b", "main", str(sub)], env=ENV, check=True)
    commit(sub, "s")
    git(
        fx.project,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(sub),
        "vendor",
    )
    git(fx.project, "commit", "-qm", "add submodule")
    git(fx.project, "config", "-f", ".gitmodules", "submodule.vendor.ignore", "all")
    git(fx.project, "commit", "-qam", "ignore submodule changes")
    base = git(fx.project, "rev-parse", "HEAD")
    # Make origin contain the project's commits, so the project is behind and not ahead.
    git(fx.origin, "pull", "-q", "--no-rebase", "--no-edit", str(fx.project), "main")
    (fx.project / "vendor/s").write_text("local edit in the submodule")
    out, head = fx.run()
    assert out == "project checkout: skipped: dirty (1 files)"
    assert head == base
    assert (fx.project / "vendor/s").read_text() == "local edit in the submodule"


def test_fetch_does_not_create_tags_or_prune(fx: Fixture) -> None:
    git(fx.origin, "tag", "v1", fx.tip)
    out, _ = fx.run()
    assert out.startswith("project checkout: fast-forwarded main ")
    assert git(fx.project, "tag", "--list") == ""


def test_ahead_is_skipped(fx: Fixture) -> None:
    git(fx.project, "pull", "-q", "--ff-only")
    mine = commit(fx.project, "mine")
    commit(fx.origin, "later")
    out, head = fx.run()
    assert out == "project checkout: skipped: 1 ahead, 1 behind"
    assert head == mine


def test_ahead_only_is_skipped(fx: Fixture) -> None:
    git(fx.project, "pull", "-q", "--ff-only")
    mine = commit(fx.project, "mine")
    out, head = fx.run()
    assert out == "project checkout: skipped: 1 ahead, 0 behind"
    assert head == mine


def test_diverged_is_skipped(fx: Fixture) -> None:
    mine = commit(fx.project, "mine")
    out, head = fx.run()
    assert out == "project checkout: skipped: 1 ahead, 1 behind"
    assert head == mine


def test_other_branch_is_skipped(fx: Fixture) -> None:
    git(fx.project, "checkout", "-qb", "feat-x")
    out, head = fx.run()
    assert out == "project checkout: skipped: on branch feat-x"
    assert head == fx.base
    assert git(fx.project, "branch", "--show-current") == "feat-x"


def test_detached_head_is_skipped(fx: Fixture) -> None:
    git(fx.project, "checkout", "-q", "--detach")
    out, head = fx.run()
    assert out == "project checkout: skipped: on detached HEAD"
    assert head == fx.base


def test_mid_rebase_is_skipped(fx: Fixture) -> None:
    gitdir = Path(git(fx.project, "rev-parse", "--absolute-git-dir"))
    (gitdir / "rebase-merge").mkdir()
    out, head = fx.run()
    assert out == "project checkout: skipped: rebase-merge in progress"
    assert head == fx.base


@pytest.mark.parametrize("marker", ["MERGE_HEAD", "CHERRY_PICK_HEAD"])
def test_in_progress_operation_is_skipped(fx: Fixture, marker: str) -> None:
    gitdir = Path(git(fx.project, "rev-parse", "--absolute-git-dir"))
    (gitdir / marker).write_text(fx.base + "\n")
    out, head = fx.run()
    assert out == f"project checkout: skipped: {marker} in progress"
    assert head == fx.base


def test_ignored_file_in_the_way_is_skipped(fx: Fixture) -> None:
    (fx.origin / "secret.env").write_text("tracked upstream")
    git(fx.origin, "add", "secret.env")
    git(fx.origin, "commit", "-qm", "track secret.env")
    (fx.project / ".git/info/exclude").write_text("secret.env\n")
    (fx.project / "secret.env").write_text("local")
    out, head = fx.run()
    assert out.startswith("project checkout: skipped: git refused the fast-forward: ")
    assert "secret.env" in out
    assert head == fx.base
    assert (fx.project / "secret.env").read_text() == "local"


def test_fetch_failure_is_reported_not_fatal(fx: Fixture) -> None:
    git(fx.project, "remote", "set-url", "origin", str(fx.origin) + "-gone")
    out, head = fx.run()
    assert (
        out
        == f"project checkout: skipped: fetch origin failed (still at {fx.base[:12]})"
    )
    assert head == fx.base


def test_remote_main_deleted_is_not_fast_forwarded_from_a_stale_tracking_ref(
    fx: Fixture,
) -> None:
    git(fx.origin, "branch", "-m", "main", "gone")
    out, head = fx.run()
    assert out == (
        f"project checkout: skipped: fetch origin failed (still at {fx.base[:12]})"
    )
    assert head == fx.base


def test_local_ref_named_like_the_tracking_ref_does_not_shadow_it(
    fx: Fixture,
) -> None:
    git(fx.project, "branch", "origin/main", fx.base)
    git(fx.project, "tag", "origin/main", fx.base)
    out, head = fx.run()
    assert out.startswith("project checkout: fast-forwarded main ")
    assert head == fx.tip


def test_sync_runs_the_step_after_bootstrap() -> None:
    sync = (REPO_ROOT / "tasks/container/sync").read_text()
    assert "project-checkout-ff.sh" in sync
    assert sync.index("project-checkout-ff.sh") > sync.index(
        'floor_only=false bootstrap_phase2 "${workspace_sha}"'
    )
