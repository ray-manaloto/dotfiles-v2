"""mise_cache_owner: foreign-owned mise cache entries are reported with their fix, not failed (#1118)."""

from __future__ import annotations

import os
from pathlib import Path

import mise_cache_owner as owner

DENIED = "failed to remove: ~/Library/Caches/mise/ruff/0.15.11\nPermission denied (os error 13)\n"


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
    failures = ["mise prune: exit 1", "mise cache prune: exit 1"]
    note = owner.settle_prune_failure(
        failures, "mise cache prune", DENIED, cache, other
    )
    assert note and failures == ["mise prune: exit 1"]
    # Another failure output, no foreign entry, an unknown cache, or another step's failure last: it stays.
    for out, cache_arg, uid, last in (
        (
            "mise ERROR timed out waiting for lock",
            cache,
            other,
            "mise cache prune: exit 1",
        ),
        (DENIED, cache, os.getuid(), "mise cache prune: exit 1"),
        (DENIED, None, other, "mise cache prune: exit 1"),
        (DENIED, cache, other, "mise reshim: exit 1"),
    ):
        failures = [last]
        assert (
            owner.settle_prune_failure(
                failures, "mise cache prune", out, cache_arg, uid
            )
            is None
        )
        assert failures == [last]
