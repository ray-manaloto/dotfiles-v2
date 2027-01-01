"""rollout_verify: which checkout HEADs prove a rollout, and how `mise ls --missing` output is counted."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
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


def _installs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repair: str) -> Path:
    """Two tools with their `global` links, a lazy and a `path:` one, and a `mise` whose `install` runs `repair`."""
    installs = tmp_path / "installs"
    rows: dict[str, list[dict[str, object]]] = {
        "lazy": [{"install_path": str(installs / "lazy/1"), "installed": False}],
        "path:tool": [{"install_path": str(tmp_path / "own/tool"), "installed": True}],
    }
    for tool in ("jq", "python"):
        # Two selected versions: the link may lead to either one.
        for version in ("1", "2"):
            (installs / tool / version).mkdir(parents=True)
        rows[tool] = [
            {"install_path": str(installs / tool / v), "installed": True}
            for v in ("1", "2")
        ]
        (installs / tool / "global").symlink_to("./2")
    (tmp_path / "ls.json").write_text(json.dumps(rows))
    fake = tmp_path / "bin/mise"
    fake.parent.mkdir()
    fake.write_text(
        f"""#!/bin/sh
echo "$*" >>'{tmp_path}/calls'
case "$*" in
*" ls --current --json") cat '{tmp_path}/ls.json' ;;
*" install") cd '{installs}' && {repair} ;;
esac
"""
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path))
    return installs


def test_present_global_links_pass_without_an_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installs(tmp_path, monkeypatch, "false")
    ok, detail = rv.check_links()
    assert ok and "REPAIRED" not in detail
    assert "install" not in (tmp_path / "calls").read_text()


@pytest.mark.parametrize("damage", ["removed", "dangling", "unselected"])
def test_a_lost_global_link_is_repaired_once_and_named(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    damage: str,
) -> None:
    repair = "ln -sfn ./1 jq/global && echo 'WARN hook failed' >&2"
    installs = _installs(tmp_path, monkeypatch, repair)
    link = installs / "jq/global"
    link.unlink()
    if damage != "removed":
        link.symlink_to("./0")
    if damage == "unselected":
        (installs / "jq/0").mkdir()
    ok, detail = rv.check_links()
    assert ok and "REPAIRED" in detail and "1 tool(s): jq." in detail
    assert (tmp_path / "calls").read_text().count(" install\n") == 1
    assert "WARN hook failed" in capsys.readouterr().err


def test_a_link_the_install_does_not_restore_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installs = _installs(tmp_path, monkeypatch, "echo no network >&2; exit 7")
    (installs / "python/global").unlink()
    ok, detail = rv.check_links()
    assert not ok
    assert "python" in detail and "rc=7" in detail and "no network" in detail


def test_a_failed_repair_install_fails_although_the_link_is_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repair = "ln -s ./1 jq/global && echo no network >&2; exit 7"
    installs = _installs(tmp_path, monkeypatch, repair)
    (installs / "jq/global").unlink()
    ok, detail = rv.check_links()
    assert (installs / "jq/global").is_symlink()
    assert not ok and "REPAIRED" not in detail
    assert "jq" in detail and "rc=7" in detail and "no network" in detail


def test_a_tool_that_the_repair_leaves_uninstalled_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installs = _installs(tmp_path, monkeypatch, "cp ../after.json ../ls.json")
    rows = json.loads((tmp_path / "ls.json").read_text())
    for version in rows["jq"]:
        version["installed"] = False
    (tmp_path / "after.json").write_text(json.dumps(rows))
    (installs / "jq/global").unlink()
    ok, detail = rv.check_links()
    assert not ok and "REPAIRED" not in detail
    assert "1 tool(s): jq;" in detail


def test_an_installs_folder_that_holds_none_of_the_tools_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Skipping the tools outside the folder must not turn into skipping every tool.
    _installs(tmp_path, monkeypatch, "true")
    monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path / "elsewhere"))
    with pytest.raises(ValueError, match="no installed tool is below"):
        rv.check_links()


@pytest.mark.parametrize("listing", ["{}", "mise: no config", '{"jq": [{}]}'])
def test_an_unreadable_tool_list_fails_the_rollout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    listing: str,
) -> None:
    _installs(tmp_path, monkeypatch, "true")
    (tmp_path / "ls.json").write_text(listing)
    for name in ("check_head", "check_dotfiles", "check_tools"):
        monkeypatch.setattr(rv, name, lambda *_a: (True, "fine"))
    assert rv.main(["--root", str(tmp_path), "--sha", "0" * 40]) == 1
    assert "FAIL rollout-verify links: could not run" in capsys.readouterr().out
