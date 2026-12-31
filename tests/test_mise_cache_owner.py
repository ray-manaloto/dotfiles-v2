"""mise_cache_owner: foreign-owned mise cache entries are reported with their fix, not failed (#1118)."""

from __future__ import annotations

import os
import subprocess
import sys
import types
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


class _Entry:
    """A folder entry whose name says what the scan meets: root-* has another owner, gone-* vanished, broken-* cannot be read."""

    def __init__(self, entry: os.DirEntry) -> None:
        self.name, self.path, self._entry = entry.name, entry.path, entry

    def is_dir(self, *, follow_symlinks: bool) -> bool:
        return self._entry.is_dir(follow_symlinks=follow_symlinks)

    def stat(self, *, follow_symlinks: bool) -> types.SimpleNamespace:
        _meet(self.path)
        return _owned(self.path, self._entry.stat(follow_symlinks=follow_symlinks))


def _meet(path: str) -> None:
    name = os.path.basename(path)
    if name.startswith("gone-"):
        raise FileNotFoundError(2, "No such file or directory", path)
    if name.startswith("broken-"):
        raise OSError(5, "Input/output error", path)


def _owned(path: str, info: os.stat_result) -> types.SimpleNamespace:
    foreign = os.path.basename(path).startswith("root-")
    uid = os.getuid() + foreign
    return types.SimpleNamespace(st_uid=uid, st_ctime_ns=info.st_ctime_ns)


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A cache with a record of a complete pass; no test can give a file to another user without root."""
    real_scandir, real_lstat = os.scandir, os.lstat

    class Scan:
        def __init__(self, path: str) -> None:
            self._scan = real_scandir(path)

        def __enter__(self):
            return (_Entry(e) for e in self._scan)

        def __exit__(self, *_exc: object) -> None:
            self._scan.close()

    def lstat(path: str) -> types.SimpleNamespace:
        _meet(path)
        return _owned(path, real_lstat(path))

    fake_os = types.SimpleNamespace(
        **{**vars(os), "scandir": Scan, "lstat": lstat, "environ": os.environ}
    )
    monkeypatch.setattr(owner, "os", fake_os)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    root = tmp_path / "mise"
    for folder in ("npm/old", "http"):
        (root / folder).mkdir(parents=True)
        (root / folder / "file").touch()
    assert _pass(root) == ""
    # The pass began before the folders above were made; move them clearly before the record.
    record = _record(root)
    later = record.stat().st_mtime_ns + 10**9
    monkeypatch.setattr(owner.mise_binaries.time, "time_ns", lambda: later + 10**9)
    os.utime(record, ns=(later, later))
    return root


def _pass(root: Path, *, full: bool = False, deadline: float = float("inf")) -> str:
    return owner.owner_fault(root, full, True, 300, deadline)


def _doctor(root: Path, deadline: float = float("inf")) -> str:
    return owner.owner_fault(root, False, False, 45, deadline)


def _record(root: Path) -> Path:
    return owner.mise_binaries.record_path(root, "cache-owners")


def _renew(root: Path, folder: str) -> None:
    """Put the record before the last change of *folder*, as when a file came in after the pass."""
    before = (root / folder).stat().st_ctime_ns
    os.utime(_record(root), ns=(before, before))


@pytest.mark.parametrize(
    ("made", "message"),
    [
        ("npm/old/root-dir/", "1 entries in "),
        ("npm/old/root-file", "1 entries in "),
        ("npm/old/root-two\nlines", "/npm/old/root-two?lines)"),
        ("npm/old/broken-dir/", "Input/output error"),
        ("npm/old/broken-file", "Input/output error"),
        ("npm/old/gone-dir/", ""),
        ("npm/old/gone-file", ""),
    ],
)
def test_a_new_fault_in_an_old_folder_shows_at_once(
    cache: Path, made: str, message: str
) -> None:
    path = cache / made
    path.mkdir() if made.endswith("/") else path.touch()
    _renew(cache, "npm/old")
    fault = _doctor(cache)
    assert message in fault and bool(fault) is bool(message)
    assert ("sudo chown -R" in fault) is ("root-" in made)


@pytest.mark.skipif(os.getuid() == 0, reason="root reads every folder")
def test_a_folder_without_read_right_shows_at_once(cache: Path) -> None:
    (cache / "npm").chmod(0o300)
    try:
        assert "Permission denied" in _doctor(cache)
        assert "ownership is unproven" in _pass(cache, full=True)
    finally:
        (cache / "npm").chmod(0o700)


def _chown_old_file(cache: Path) -> None:
    """A rename stands in for a chown of an old file: the record is newer than the folder's change."""
    (cache / "npm/old/file").rename(cache / "npm/old/root-file")


def test_a_new_owner_of_an_old_file_shows_after_the_full_pass(cache: Path) -> None:
    _chown_old_file(cache)
    assert _doctor(cache) == ""
    assert "root-file" in _pass(cache, full=True)
    # The finding took the record away, so the doctor looks at everything until the owner is right again.
    assert not _record(cache).exists()
    assert "root-file" in _doctor(cache)
    assert "root-file" in _pass(cache)
    assert not _record(cache).exists()
    (cache / "npm/old/root-file").unlink()
    assert _doctor(cache) == "" and not _record(cache).exists()
    assert _pass(cache) == "" and _record(cache).exists()


def test_without_a_record_of_the_last_day_every_file_is_looked_at(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _chown_old_file(cache)
    now = owner.time.time_ns()
    for age, seen in ((23, False), (25, True), (-1, True)):
        clock = now + age * 3600 * 10**9
        monkeypatch.setattr(owner.time, "time_ns", lambda t=clock: t)
        assert ("root-file" in _doctor(cache)) is seen, age
    _record(cache).unlink()
    assert "root-file" in _doctor(cache)


def test_a_pass_renews_its_record_after_half_a_day(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else it could run out between container:sync and the doctor of the same rollout, minutes later."""
    now = owner.time.time_ns()
    for age, renewed in ((11, False), (13, True)):
        os.utime(_record(cache), ns=(now, now))
        clock = now + age * 3600 * 10**9
        monkeypatch.setattr(owner.time, "time_ns", lambda t=clock: t)
        assert _pass(cache) == ""
        assert (_record(cache).stat().st_mtime_ns != now) is renewed, age


def test_a_pass_that_runs_out_of_time_leaves_no_new_record(cache: Path) -> None:
    os.utime(_record(cache), (86400, 86400))
    for look in (_doctor, _pass):
        fault = look(cache, deadline=0)
        assert "last full pass: 1970-01-0" in fault
        assert "maintenance:daily" in fault and "host:harden-bins --full" in fault
    assert _record(cache).stat().st_mtime == 86400
    _record(cache).unlink()
    assert "last full pass: none on record" in _pass(cache, deadline=0)
    assert list(_record(cache).parent.iterdir()) == []


@pytest.mark.skipif(os.getuid() == 0, reason="root writes every folder")
def test_a_record_that_cannot_be_removed_is_an_error(cache: Path) -> None:
    _chown_old_file(cache)
    state = _record(cache).parent
    state.chmod(0o500)
    try:
        with pytest.raises(PermissionError):
            _pass(cache, full=True)
    finally:
        state.chmod(0o700)


@pytest.mark.skipif(os.getuid() == 0, reason="root writes and reads every folder")
def test_the_command_looks_at_every_cache_folder_and_fails_only_where_it_must(
    tmp_path: Path,
) -> None:
    home, state = tmp_path / "home", tmp_path / "state"
    folders = [tmp_path / "named", tmp_path / "resolved"]
    # The Mac has a second default folder: shells use the first, the daily pass under pitchfork the other.
    folders += [home / base / "mise" for base in (".cache", "Library/Caches")]
    for folder in folders:
        (folder / "sub").mkdir(parents=True)
    mise = tmp_path / "bin/mise"
    mise.parent.mkdir()
    mise.write_text(f"#!/bin/sh\necho {folders[1]}\n")
    mise.chmod(0o755)

    def run(*flags: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", "-B", str(owner.__file__), *flags],
            env={
                "HOME": str(home),
                "PATH": f"{mise.parent}:/usr/bin:/bin",
                "MISE_CACHE_DIR": str(folders[0]),
                "XDG_STATE_HOME": str(state),
            },
            capture_output=True,
            text=True,
            check=False,
        )

    assert (run("--check").returncode, state.exists()) == (0, False)
    made = run("--limit", "300")
    assert made.returncode == 0 and made.stdout.count(" looked at in ") == 4
    assert len(list((state / "dotfiles-v2").iterdir())) == 4
    for folder in folders:
        (folder / "sub").chmod(0)
        seen, warned = run("--check"), run("--full")
        assert seen.returncode == 1 and str(folder) in seen.stderr
        assert warned.returncode == 0 and warned.stderr.startswith(
            "WARN  mise-cache-writable: could not"
        )
        assert run("--check", "--limit", "0").returncode == 1
        (state / "dotfiles-v2").chmod(0o500)
        assert run("--full").returncode == 1
        (state / "dotfiles-v2").chmod(0o700)
        (folder / "sub").chmod(0o700)
    assert run().returncode == 0 and run("--check").returncode == 0
