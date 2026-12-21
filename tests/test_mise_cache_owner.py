"""mise_cache_owner: foreign-owned mise cache entries are reported with their fix, not failed (#1118)."""

from __future__ import annotations

import os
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
    found, complete = owner.foreign_entries(cache, other)
    assert complete and len(found) == 5 and found[0] == cache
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
            owner, "foreign_entries", lambda root, uid, f=foreign: ([f], True)
        )
        got = owner.foreign_note(cache, 0, _denied(str(blocked)))
        assert (got is not None) is explained, (foreign, blocked)
