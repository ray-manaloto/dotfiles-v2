from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tasks.py import gha_cache_report as report

NOW = datetime(2026, 12, 2, 18, tzinfo=UTC)


def cache(
    key: str,
    *,
    ref: str = "refs/heads/main",
    size: int = 100,
    age_hours: float = 4,
) -> dict[str, Any]:
    created_at = NOW - timedelta(hours=age_hours)
    return {
        "key": key,
        "ref": ref,
        "size_in_bytes": size,
        "created_at": created_at.isoformat().replace("+00:00", "Z"),
    }


def test_main_indexes_must_exist_on_main_for_both_architectures() -> None:
    entries = [
        cache("index-image-amd64-1-abc#1", ref="refs/pull/12/merge"),
        cache("index-image-arm64-1-def#1"),
    ]
    lines, problems = report.build_report(
        {"active_caches_count": 2, "active_caches_size_in_bytes": 200},
        entries,
        NOW,
    )
    assert "main image indexes: ['index-image-arm64']" in lines
    assert problems == ["main has no amd64 image index (evicted)"]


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
        cache("index-image-amd64-1-abc#1", size=listed_bytes, age_hours=oldest_age),
        cache("index-image-arm64-1-def#1", size=0, age_hours=oldest_age),
    ]
    _, problems = report.build_report(
        {"active_caches_count": 2, "active_caches_size_in_bytes": listed_bytes},
        entries,
        NOW,
    )
    assert any("LRU eviction churn" in problem for problem in problems) is has_churn


def test_empty_cache_list_skips_age_check_but_reports_missing_indexes() -> None:
    lines, problems = report.build_report(
        {"active_caches_count": 0, "active_caches_size_in_bytes": 0}, [], NOW
    )
    assert "oldest entry n/a (no listed cache entries)" in lines[0]
    assert problems == [
        "main has no amd64 image index (evicted)",
        "main has no arm64 image index (evicted)",
    ]


def test_fetch_snapshot_paginates_until_a_short_page() -> None:
    first = [cache(f"blob-{index}") for index in range(report.PAGE_SIZE)]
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
                {"actions_caches": first},
                {"actions_caches": [cache("next-page")]},
            ]
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    usage, caches = report.fetch_snapshot("o/r", runner)
    assert usage["active_caches_count"] == 100
    assert len(caches) == 101
    assert calls == [
        "repos/o/r/actions/cache/usage",
        "repos/o/r/actions/caches?per_page=100&sort=created_at&direction=asc",
    ]


def test_api_failure_is_fail_closed() -> None:
    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 1, "", "HTTP 403")

    with pytest.raises(report.CacheReportError, match="HTTP 403"):
        report.fetch_snapshot("o/r", runner)


@pytest.mark.parametrize(
    "payload",
    [
        {"actions_caches": "bad"},
        {"actions_caches": [{"key": "k", "ref": "main", "size_in_bytes": 1}]},
        {
            "actions_caches": [
                {
                    "key": "k",
                    "ref": "main",
                    "size_in_bytes": -1,
                    "created_at": "2026-12-02T00:00:00Z",
                }
            ]
        },
    ],
)
def test_malformed_cache_pages_fail_closed(payload: dict[str, Any]) -> None:
    with pytest.raises(report.CacheReportError):
        report._cache_page(payload, 1)


def test_naive_timestamp_fails_closed() -> None:
    payload = {
        "actions_caches": [
            {
                "key": "cache",
                "ref": "refs/heads/main",
                "size_in_bytes": 1,
                "created_at": "2026-12-02T00:00:00",
            }
        ]
    }
    with pytest.raises(report.CacheReportError, match="must include a timezone"):
        report._cache_page(payload, 1)
