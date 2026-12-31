"""mise_cache_owner: foreign-owned mise cache entries are reported with their fix, not failed (#1118)."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import mise_cache_owner as owner


def _denied(path: str, wording: str = "failed to remove") -> str:
    """mise's error chain for an entry it could not remove, colored as on a terminal."""
    return (
        f"Error:\n   0: \x1b[91m{wording}: {path}\x1b[0m\n"
        "   1: \x1b[91mPermission denied (os error 13)\x1b[0m\n"
    )


def test_blocked_paths_reads_every_mise_removal_wording(tmp_path: Path) -> None:
    for wording in (
        "failed to remove",
        "failed rm",
        "failed to remove_dir",
        "failed to remove symlink",
    ):
        assert owner.blocked_paths(_denied("~/c/a b/1.0", wording), tmp_path) == [
            tmp_path / "c" / "a b" / "1.0"
        ], wording
    assert owner.blocked_paths("failed to read: /x\n", tmp_path) == []


def _tree(tmp_path: Path, n: int) -> Path:
    cache = tmp_path / "cache"
    for i in range(n):
        (cache / f"tool{i}").mkdir(parents=True)
    return cache


def test_every_entry_of_another_uid_is_listed_and_capped_in_the_note(
    tmp_path: Path,
) -> None:
    cache = _tree(tmp_path, 4)
    other = os.getuid() + 1
    found, errors = owner.foreign_entries(cache, other)
    assert not errors and len(found) == 5 and found[0] == cache
    note = owner.foreign_note(cache, other) or ""
    assert note.startswith(f"5 entries in {cache} are owned by another user (")
    assert " and 2 more)" in note
    assert note.endswith(f'sudo chown -R "$(id -un)" {cache}')
    assert owner.foreign_note(cache, os.getuid()) is None


def test_cache_path_parse_takes_only_a_successful_absolute_last_line() -> None:
    assert owner.parse_cache_path(0, "noise\n/x/mise\n") == Path("/x/mise")
    assert owner.parse_cache_path(1, "/x/mise\n") is None
    assert owner.parse_cache_path(0, "") is None
    assert owner.parse_cache_path(0, "relative/mise\n") is None


def test_prune_failure_settles_only_for_foreign_entries_and_its_own_step(
    tmp_path: Path,
) -> None:
    cache = _tree(tmp_path, 1)
    other = os.getuid() + 1
    # mise shows HOME as "~": the blocked entry is expanded against it before the ownership match.
    denied = _denied("~/cache/tool0")
    failures = ["mise prune: exit 1", "mise cache prune: exit 1"]
    note = owner.settle_prune_failure(
        failures, "mise cache prune", denied, cache, other, tmp_path
    )
    assert note and failures == ["mise prune: exit 1"]
    # Another failure output, no foreign entry, an unknown cache, another step's failure last, a Permission denied
    # on an entry no foreign entry explains, or one that names no entry: it stays.
    for out, cache_arg, uid, last in (
        (
            "mise ERROR timed out waiting for lock",
            cache,
            other,
            "mise cache prune: exit 1",
        ),
        (denied, cache, os.getuid(), "mise cache prune: exit 1"),
        (denied, None, other, "mise cache prune: exit 1"),
        (denied, cache, other, "mise reshim: exit 1"),
        (
            _denied(str(tmp_path / "elsewhere" / "x")),
            cache,
            other,
            "mise cache prune: exit 1",
        ),
        ("Permission denied (os error 13)\n", cache, other, "mise cache prune: exit 1"),
    ):
        failures = [last]
        assert (
            owner.settle_prune_failure(
                failures, "mise cache prune", out, cache_arg, uid, tmp_path
            )
            is None
        )
        assert failures == [last]


def test_a_foreign_entry_explains_a_blocked_removal_only_as_it_its_content_or_its_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache"
    (cache / "a" / "b").mkdir(parents=True)
    (cache / "c").mkdir()

    for foreign, blocked, explained in (
        (cache / "a", cache / "a", True),  # the entry itself
        (cache / "a" / "b", cache / "a", True),  # inside it
        (cache / "a", cache / "a" / "b", True),  # the directory that holds it
        (cache / "c", cache / "a", False),  # a sibling
        (cache / "a" / "b", cache / "c", False),
    ):
        monkeypatch.setattr(
            owner, "foreign_entries", lambda root, uid, f=foreign: ([f], [])
        )
        got = owner.foreign_note(cache, 0, _denied(str(blocked)))
        assert (got is not None) is explained, (foreign, blocked)


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A cache in which a name says what the scan meets: root-* has another owner, gone-* vanished, broken-* cannot be read.

    No test can give a file to another user without root."""
    real_lstat, real_scandir = Path.lstat, os.scandir

    def meet(path: object) -> None:
        name = os.path.basename(str(path))
        if name.startswith("gone-"):
            raise FileNotFoundError(2, "No such file or directory", str(path))
        if name.startswith("broken-"):
            raise OSError(5, "Input/output error", str(path))

    def lstat(path: Path) -> os.stat_result:
        info = real_lstat(path)
        if path.is_relative_to(root):
            if not path.name.endswith("-inside"):
                meet(path)
            if path.name.startswith("root-"):
                return os.stat_result((*info[:4], os.getuid() + 1, *info[5:]))
        return info

    def scandir(path: str):
        meet(path)
        return real_scandir(path)

    root = tmp_path / "mise"
    (root / "npm").mkdir(parents=True)
    (root / "npm/file").touch()
    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return root


@pytest.mark.parametrize(
    ("made", "message"),
    [
        ("npm/root-dir/", "1 entries in "),
        ("npm/root-file", "1 entries in "),
        ("npm/root-two\nlines", "/npm/root-two?lines)"),
        ("npm/broken-file", "Input/output error"),
        ("npm/broken-inside/", "Input/output error"),
        ("npm/gone-file", ""),
        ("npm/gone-inside/", ""),
    ],
)
def test_the_row_shows_what_the_last_pass_found(
    cache: Path, made: str, message: str
) -> None:
    path = cache / made
    path.mkdir() if made.endswith("/") else path.touch()
    fault = owner.make_pass(cache)
    assert message in fault and bool(fault) is bool(message)
    assert ("sudo chown -R" in fault) is ("root-" in made)
    level, line = owner.doctor_row(cache)
    assert level == ("FAIL" if message else "OK") and fault in line
    # The command stands once and last, so a copy to the end of the line runs.
    assert not message or (line.count(owner.PASS) == 1 and line.endswith(owner.PASS))
    # The row does not look by itself: it changes with the next pass.
    path.rmdir() if made.endswith("/") else path.unlink()
    assert owner.doctor_row(cache) == (level, line)
    assert owner.make_pass(cache) == ""
    assert owner.doctor_row(cache)[0] == "OK"


def test_a_name_that_is_not_utf8_is_recorded(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # macOS refuses to create such a file, so the scan only reports one.
    name = Path(os.fsdecode(b"/c/\xff\xc3\xa9"))
    monkeypatch.setattr(owner, "foreign_entries", lambda root, uid: ([name], []))
    assert "(first: /c/\\xff\u00e9)" in owner.make_pass(cache)
    assert "(first: /c/\\xff\u00e9)" in owner.doctor_row(cache)[1]


@pytest.mark.parametrize(
    ("hours", "level"), [(0.1, "OK"), (35.9, "OK"), (36.1, "FAIL"), (-1, "FAIL")]
)
def test_the_row_fails_on_an_old_pass(cache: Path, hours: float, level: str) -> None:
    owner.make_pass(cache)
    _age(cache, hours)
    assert owner.doctor_row(cache)[0] == level


def _age(cache: Path, hours: float) -> None:
    then = time.time() - hours * 3600
    os.utime(owner.last_pass(cache)[0], (then, then))


@pytest.mark.parametrize(("guest", "level"), [(True, "FAIL"), (False, "WARN")])
def test_without_a_record_a_host_waits_and_a_guest_fails(
    cache: Path, monkeypatch: pytest.MonkeyPatch, guest: bool, level: str
) -> None:
    monkeypatch.setattr(os.path, "exists", lambda path: guest and path == "/.dockerenv")
    assert owner.doctor_row(cache) == (
        level,
        f"no pass over {cache} is recorded; run {owner.PASS}",
    )


def test_a_pass_keeps_the_time_it_began(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = iter((1000.0, 1300.0, 1300.0))
    monkeypatch.setattr(owner.time, "time", lambda: next(clock))
    owner.make_pass(cache)
    assert owner.last_pass(cache)[1:] == (1000.0, "")


def _main(monkeypatch: pytest.MonkeyPatch, *flags: str) -> int:
    monkeypatch.setattr(sys, "argv", ["mise_cache_owner.py", *flags])
    return owner.main()


def test_a_pass_runs_when_it_is_due(
    cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MISE_CACHE_DIR", str(cache))
    monkeypatch.setenv("HOME", str(cache.parent))
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)

    def made(*flags: str) -> str:
        assert _main(monkeypatch, *flags) == 0
        return capsys.readouterr().out

    assert made().startswith("OK  mise-cache-writable: ")
    assert made() == ""
    for hours, due in ((11.9, False), (12.1, True), (-1, True)):
        _age(cache, hours)
        assert (made() != "") is due, hours
    assert made("--full") != ""
    # A foreign entry that comes in between shows with the next pass, and then every pass is due until it is gone.
    (cache / "npm/root-file").touch()
    assert made() == ""
    assert made("--full").startswith("WARN  mise-cache-writable: ")
    assert _main(monkeypatch, "--check") == 1
    assert "root-file" in capsys.readouterr().err
    assert "root-file" in made()
    (cache / "npm/root-file").unlink()
    assert made().startswith("OK  ") and made() == ""


def test_a_folder_that_appears_after_the_pass_is_no_fault_in_a_guest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("MISE_CACHE_DIR", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(os.path, "exists", lambda path: path == "/.dockerenv")
    assert _main(monkeypatch, "--check") == 0  # no folder, nothing to say
    assert capsys.readouterr().out == ""
    assert _main(monkeypatch) == 0
    capsys.readouterr()
    late = tmp_path / ".cache/mise"
    late.mkdir(parents=True)
    assert _main(monkeypatch, "--check") == 0
    assert f"{late.resolve()} was clean" in capsys.readouterr().out


@pytest.mark.skipif(os.getuid() == 0, reason="root writes and reads every folder")
def test_a_folder_that_cannot_be_reached_is_no_green_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("MISE_CACHE_DIR", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".cache/mise").mkdir(parents=True)
    (tmp_path / ".cache").chmod(0)
    try:
        assert _main(monkeypatch) == 0
        assert "ownership is unproven" in capsys.readouterr().out
        assert _main(monkeypatch, "--check") == 1
        assert "Permission denied" in capsys.readouterr().err
    finally:
        (tmp_path / ".cache").chmod(0o700)


@pytest.mark.skipif(os.getuid() == 0, reason="root writes and reads every folder")
def test_the_command_looks_at_every_cache_folder(tmp_path: Path) -> None:
    home, state = tmp_path / "home", tmp_path / "state"
    # The Mac has a second default folder: shells use the first, the daily pass under pitchfork the other.
    folders = [home / base / "mise" for base in (".cache", "Library/Caches")]
    folders += [tmp_path / "named", tmp_path / "xdg/mise"]
    for folder in folders:
        (folder / "sub").mkdir(parents=True)

    def run(*flags: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", "-B", str(owner.__file__), *flags],
            env={
                "HOME": str(home),
                "MISE_CACHE_DIR": str(folders[2]),
                "XDG_CACHE_HOME": str(folders[3].parent),
                "XDG_STATE_HOME": str(state),
            },
            capture_output=True,
            text=True,
            check=False,
        )

    run("--check")
    assert not state.exists()
    assert run().stdout.count(" looked at in ") == len(folders)
    assert run("--check").stdout.count(" was clean as of ") == len(folders)
    for folder in folders:
        (folder / "sub").chmod(0)
        warned, seen = run("--full"), run("--check")
        assert warned.returncode == 0 and warned.stdout.count("WARN  ") == 1
        assert seen.returncode == 1 and f"could not read all of {folder}" in seen.stderr
        (folder / "sub").chmod(0o700)
        assert run().returncode == 0 and run("--check").returncode == 0
    (state / "dotfiles-v2").chmod(0o500)
    try:
        broken = run("--full")
        assert broken.returncode == 1 and "cannot check " in broken.stderr
    finally:
        (state / "dotfiles-v2").chmod(0o700)
