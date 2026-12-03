from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any

import pytest
from tasks_py_loader import load_module

report = load_module("gha_cache_report")

NOW = datetime(2026, 12, 2, 18, tzinfo=UTC)
CACHE_IDS = count(1)


def cache(
    key: str,
    *,
    ref: str = "refs/heads/main",
    size: int = 100,
    age_hours: float = 4,
) -> dict[str, Any]:
    created_at = NOW - timedelta(hours=age_hours)
    return {
        "id": next(CACHE_IDS),
        "key": key,
        "ref": ref,
        "size_in_bytes": size,
        "created_at": created_at.isoformat().replace("+00:00", "Z"),
    }


def test_main_indexes_must_exist_on_main_for_both_architectures() -> None:
    entries = [
        cache("index-image-amd64-1-d9561723#1", ref="refs/pull/12/merge"),
        cache("index-image-arm64-1-d9561723#1"),
    ]
    lines, problems = report.build_report(
        {"active_caches_count": 2, "active_caches_size_in_bytes": 200},
        entries,
        NOW,
    )
    assert "main image indexes: ['index-image-arm64']" in lines
    assert problems == ["main has no amd64 image index in the listed inventory"]


@pytest.mark.parametrize(
    ("listed_bytes", "oldest_age", "has_churn"),
    [
        (8_000_000_001, 2.99, True),
        (8_000_000_000, 2.0, False),
        (9_000_000_000, 3.0, False),
    ],
)
def test_churn_thresholds_are_strict(
    listed_bytes: int, oldest_age: float, has_churn: bool
) -> None:
    entries = [
        cache(
            "index-image-amd64-1-d9561723#1", size=listed_bytes, age_hours=oldest_age
        ),
        cache("index-image-arm64-1-d9561723#1", size=0, age_hours=oldest_age),
    ]
    _, problems = report.build_report(
        {"active_caches_count": 2, "active_caches_size_in_bytes": listed_bytes},
        entries,
        NOW,
    )
    assert (
        any(
            "listed inventory meets the churn thresholds" in problem
            for problem in problems
        )
        is has_churn
    )


def test_report_displays_exact_churn_measurements() -> None:
    entries = [
        cache("blob", size=8_000_000_001, age_hours=2.99),
        cache("other", size=0, age_hours=2.99),
    ]
    lines, problems = report.build_report(
        {"active_caches_count": 2, "active_caches_size_in_bytes": 8_000_000_001},
        entries,
        NOW,
    )
    assert "listed bytes 8000000001; oldest entry 10764.000000s old" in lines[0]
    assert (
        "listed inventory meets the churn thresholds (listed 8000000001 bytes; "
        "oldest 10764.000000s; thresholds >8000000000 bytes and <10800s)" in problems
    )


def test_age_display_distinguishes_value_just_below_churn_cutoff() -> None:
    entry = cache("index-image-amd64-1-d9561723#1", size=8_000_000_001, age_hours=0)
    other = cache("index-image-arm64-1-d9561723#1", size=0, age_hours=0)
    entry["created_at"] = (NOW - timedelta(seconds=10_799.999)).isoformat()
    other["created_at"] = entry["created_at"]
    lines, problems = report.build_report(
        {"active_caches_count": 1, "active_caches_size_in_bytes": 1},
        [entry, other],
        NOW,
    )
    assert "oldest entry 10799.999000s old" in lines[0]
    assert "oldest 10799.999000s" in problems[-1]


def test_empty_cache_list_skips_age_check_but_reports_missing_indexes() -> None:
    lines, problems = report.build_report(
        {"active_caches_count": 0, "active_caches_size_in_bytes": 0}, [], NOW
    )
    assert "oldest entry n/a (no listed cache entries)" in lines[0]
    assert "eviction history unavailable; credits unavailable" in lines[0]
    assert problems == [
        "main has no amd64 image index in the listed inventory",
        "main has no arm64 image index in the listed inventory",
    ]


def test_buildkit_index_key_requires_observed_hash_and_generation_shape() -> None:
    _, problems = report.build_report(
        {"active_caches_count": 2, "active_caches_size_in_bytes": 2},
        [
            cache("index-image-amd64-1-garbage"),
            cache("index-image-arm64-1-d9561723#x"),
        ],
        NOW,
    )
    assert problems == [
        "main has no amd64 image index in the listed inventory",
        "main has no arm64 image index in the listed inventory",
    ]


def test_future_cache_timestamp_fails_closed() -> None:
    entry = cache("blob", age_hours=-24)
    with pytest.raises(
        report.CacheReportError, match="more than 5 minutes in the future"
    ):
        report.build_report(
            {"active_caches_count": 1, "active_caches_size_in_bytes": 1},
            [entry],
            NOW,
        )


def test_timestamp_with_non_utc_offset_is_accepted() -> None:
    entry = cache("blob", age_hours=4)
    entry["created_at"] = "2026-12-02T11:00:00-07:00"
    report._cache_page({"actions_caches": [entry], "total_count": 1}, 1)


def test_fetch_snapshot_paginates_until_a_short_page() -> None:
    first = [cache(f"blob-{index}") for index in range(report.PAGE_SIZE)]
    last = cache("next-page")
    calls: list[str] = []

    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        path = command[-1]
        calls.append(path)
        if path.endswith("/usage"):
            payload: Any = {
                "active_caches_count": 100,
                "active_caches_size_in_bytes": 100,
            }
        else:
            assert "--paginate" in command
            assert "--slurp" in command
            assert "sort=created_at&direction=asc" in path
            payload = [
                {"total_count": 101, "actions_caches": first},
                {"total_count": 101, "actions_caches": [last]},
            ]
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    usage, caches = report.fetch_snapshot("o/r", runner)
    assert usage["active_caches_count"] == 100
    assert len(caches) == 101
    assert calls == [
        "repos/o/r/actions/cache/usage",
        "repos/o/r/actions/caches?per_page=100&sort=created_at&direction=asc",
        "repos/o/r/actions/caches?per_page=100&sort=created_at&direction=asc",
    ]


def test_multi_page_listing_rejects_same_count_and_bytes_mutation() -> None:
    old_large = cache(
        "old-large", ref="refs/pull/12/merge", size=9_000_000_000, age_hours=4
    )
    old_large["id"] = 1
    replacement = cache(
        "new-large", ref="refs/pull/12/merge", size=9_000_000_000, age_hours=1
    )
    replacement["id"] = 102
    middle = [cache(f"blob-{index}", size=0, age_hours=1) for index in range(2, 101)]
    for cache_id, entry in enumerate(middle, start=2):
        entry["id"] = cache_id
    tail = cache("tail", size=0, age_hours=1)
    tail["id"] = 101
    first_pages = [
        {"total_count": 101, "actions_caches": [old_large, *middle]},
        {"total_count": 101, "actions_caches": [tail]},
    ]
    current_pages = [
        {"total_count": 101, "actions_caches": [replacement, *middle]},
        {"total_count": 101, "actions_caches": [tail]},
    ]
    first_inventory = [old_large, *middle, tail]
    current_inventory = [replacement, *middle, tail]
    assert len(first_inventory) == len(current_inventory) == 101
    assert sum(entry["size_in_bytes"] for entry in first_inventory) == sum(
        entry["size_in_bytes"] for entry in current_inventory
    )
    usage = {"active_caches_count": 101, "active_caches_size_in_bytes": 9_000_000_000}
    _, old_problems = report.build_report(usage, first_inventory, NOW)
    _, current_problems = report.build_report(usage, current_inventory, NOW)
    assert not any("churn thresholds" in item for item in old_problems)
    assert any("churn thresholds" in item for item in current_problems)

    list_calls = 0

    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal list_calls
        if command[-1].endswith("/usage"):
            payload: Any = usage
        else:
            list_calls += 1
            payload = first_pages if list_calls == 1 else current_pages
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    with pytest.raises(
        report.CacheReportError, match="changed while pagination was in progress"
    ):
        report.fetch_snapshot("o/r", runner)
    assert list_calls == 2


def test_api_failure_is_fail_closed() -> None:
    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 1, "", "HTTP 403")

    with pytest.raises(
        report.CacheReportError, match=r"cache usage request failed \(exit 1\)"
    ):
        report.fetch_snapshot("o/r", runner)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ref", " "),
        ("ref", "refs/heads/bad..branch"),
        ("created_at", "2026-12-02x14:00:00Z"),
        ("created_at", "2026-12-02T14:00:00"),
        ("created_at", "2026-12-02T14:00:00+00:99"),
    ],
)
def test_malformed_verdict_fields_fail_closed(field: str, value: str) -> None:
    entry = cache("blob")
    entry[field] = value
    with pytest.raises(report.CacheReportError, match="cache page 1 entry 0 field"):
        report._cache_page({"total_count": 1, "actions_caches": [entry]}, 1)


def test_github_pull_and_merge_queue_refs_are_valid() -> None:
    for ref in (
        "refs/pull/12/merge",
        "refs/pull/12/head",
        "refs/heads/gh-readonly-queue/main/pr-12",
    ):
        report._cache_page(
            {"total_count": 1, "actions_caches": [cache("blob", ref=ref)]}, 1
        )


def test_repository_argument_is_validated_before_request() -> None:
    with pytest.raises(report.CacheReportError, match="owner/repository"):
        report.fetch_snapshot("owner/repo/extra")
    assert report.GITHUB_REPOSITORY.fullmatch("_managed_user/.github")


def test_api_errors_do_not_include_runner_diagnostics() -> None:
    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 1, "", "secret header")

    with pytest.raises(report.CacheReportError, match="exit 1") as error:
        report._gh_json("repos/o/r/actions/cache/usage", runner)
    assert "secret header" not in str(error.value)


def test_timeout_error_does_not_include_command_arguments() -> None:
    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(command, 60)

    with pytest.raises(report.CacheReportError, match="request timed out") as error:
        report._gh_json("repos/o/r/actions/cache/usage", runner)
    assert "repos/o/r" not in str(error.value)


def test_oversized_api_integer_fails_closed() -> None:
    with pytest.raises(report.CacheReportError, match="64-bit integer"):
        report._usage(
            {
                "active_caches_count": 1,
                "active_caches_size_in_bytes": 10**400,
            }
        )


def test_zero_page_envelope_fails_closed() -> None:
    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        payload: Any = {"active_caches_count": 0, "active_caches_size_in_bytes": 0}
        if not command[-1].endswith("/usage"):
            payload = []
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    with pytest.raises(report.CacheReportError, match="contained no pages"):
        report.fetch_snapshot("o/r", runner)


def test_explicit_empty_page_is_valid() -> None:
    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        payload: Any = {"active_caches_count": 0, "active_caches_size_in_bytes": 0}
        if not command[-1].endswith("/usage"):
            payload = [{"total_count": 0, "actions_caches": []}]
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    usage, caches = report.fetch_snapshot("o/r", runner)
    assert usage["active_caches_count"] == 0
    assert caches == []


def test_truncated_listing_fails_closed() -> None:
    listed = cache("one")

    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        payload: Any = {"active_caches_count": 2, "active_caches_size_in_bytes": 2}
        if not command[-1].endswith("/usage"):
            payload = [{"total_count": 2, "actions_caches": [listed]}]
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    with pytest.raises(report.CacheReportError, match="listing is incomplete"):
        report.fetch_snapshot("o/r", runner)


def test_overlapping_pages_fail_closed() -> None:
    duplicate = cache("same")

    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        payload: Any = {"active_caches_count": 2, "active_caches_size_in_bytes": 2}
        if not command[-1].endswith("/usage"):
            payload = [
                {"total_count": 2, "actions_caches": [duplicate]},
                {"total_count": 2, "actions_caches": [duplicate]},
            ]
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    with pytest.raises(report.CacheReportError, match="duplicate id"):
        report.fetch_snapshot("o/r", runner)


def test_paginated_api_failure_fails_closed() -> None:
    calls = 0

    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return subprocess.CompletedProcess(
                command,
                0,
                json.dumps(
                    {"active_caches_count": 1, "active_caches_size_in_bytes": 1}
                ),
                "",
            )
        return subprocess.CompletedProcess(command, 1, "", "page 2 failed")

    with pytest.raises(report.CacheReportError, match="cache listing request failed"):
        report.fetch_snapshot("o/r", runner)


@pytest.mark.parametrize(
    "payload",
    [
        {"actions_caches": "bad"},
        {
            "total_count": 1,
            "actions_caches": [{"key": "k", "ref": "main", "size_in_bytes": 1}],
        },
        {
            "total_count": 1,
            "actions_caches": [
                {
                    "id": 1,
                    "key": "k",
                    "ref": "main",
                    "size_in_bytes": -1,
                    "created_at": "2026-12-02T00:00:00Z",
                }
            ],
        },
    ],
)
def test_malformed_cache_pages_fail_closed(payload: dict[str, Any]) -> None:
    with pytest.raises(report.CacheReportError):
        report._cache_page(payload, 1)


def test_naive_timestamp_fails_closed() -> None:
    payload = {
        "total_count": 1,
        "actions_caches": [
            {
                "id": 1,
                "key": "cache",
                "ref": "refs/heads/main",
                "size_in_bytes": 1,
                "created_at": "2026-12-02T00:00:00",
            }
        ],
    }
    with pytest.raises(report.CacheReportError, match="must include a timezone"):
        report._cache_page(payload, 1)


def test_page_totals_must_be_consistent() -> None:
    entries = [cache("first"), cache("second")]

    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        payload: Any = {"active_caches_count": 2, "active_caches_size_in_bytes": 2}
        if not command[-1].endswith("/usage"):
            payload = [
                {"total_count": 2, "actions_caches": entries[:1]},
                {"total_count": 3, "actions_caches": entries[1:]},
            ]
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    with pytest.raises(report.CacheReportError, match="changed between pages"):
        report.fetch_snapshot("o/r", runner)
