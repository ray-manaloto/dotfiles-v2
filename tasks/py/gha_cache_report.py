"""Report GitHub Actions cache usage and detect main image-index eviction churn."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

REPOSITORY = "ray-manaloto/dotfiles-v2"
PAGE_SIZE = 100
GIGABYTE = 1_000_000_000
CHURN_MINIMUM_BYTES = 8 * GIGABYTE
CHURN_MAXIMUM_OLDEST_AGE_HOURS = 3
IMAGE_ARCHITECTURES = ("amd64", "arm64")
MAX_CLOCK_SKEW_SECONDS = 5 * 60


class CacheReportError(RuntimeError):
    """Raised when GitHub cache data cannot be read or validated."""


def _gh_json(path: str, runner: Any = subprocess.run, *, paginate: bool = False) -> Any:
    command = ["gh", "api"]
    if paginate:
        command.extend(["--paginate", "--slurp"])
    command.append(path)
    result = runner(
        command,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit {result.returncode}"
        raise CacheReportError(f"gh api {path} failed: {detail}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise CacheReportError(f"gh api {path} returned invalid JSON: {exc}") from exc


def _nonnegative_integer(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise CacheReportError(f"{label} must be a nonnegative integer")
    return value


def _cache_page(payload: Any, page: int) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        raise CacheReportError(f"cache page {page} must be a JSON object")
    caches = payload.get("actions_caches")
    if not isinstance(caches, list) or not all(
        isinstance(cache, dict) for cache in caches
    ):
        raise CacheReportError(f"cache page {page} must contain actions_caches objects")
    if len(caches) > PAGE_SIZE:
        raise CacheReportError(f"cache page {page} exceeded the requested page size")
    _nonnegative_integer(payload.get("total_count"), f"cache page {page} total_count")
    for index, cache in enumerate(caches):
        label = f"cache page {page} entry {index}"
        if not isinstance(cache.get("key"), str) or not cache["key"]:
            raise CacheReportError(f"{label} has no cache key")
        if not isinstance(cache.get("ref"), str) or not cache["ref"]:
            raise CacheReportError(f"{label} has no ref")
        _nonnegative_integer(cache.get("id"), f"{label} id")
        _nonnegative_integer(cache.get("size_in_bytes"), f"{label} size")
        if not isinstance(cache.get("created_at"), str):
            raise CacheReportError(f"{label} has no creation timestamp")
        try:
            created_at = datetime.fromisoformat(
                cache["created_at"].replace("Z", "+00:00")
            )
        except ValueError as exc:
            raise CacheReportError(
                f"{label} has an invalid creation timestamp"
            ) from exc
        if created_at.tzinfo is None or created_at.utcoffset() is None:
            raise CacheReportError(
                f"{label} creation timestamp must include a timezone"
            )
    return caches


def _usage(payload: Any) -> dict[str, int]:
    if not isinstance(payload, dict):
        raise CacheReportError("cache usage must be a JSON object")
    return {
        "active_caches_count": _nonnegative_integer(
            payload.get("active_caches_count"), "active_caches_count"
        ),
        "active_caches_size_in_bytes": _nonnegative_integer(
            payload.get("active_caches_size_in_bytes"),
            "active_caches_size_in_bytes",
        ),
    }


def fetch_snapshot(
    repo: str, runner: Any = subprocess.run
) -> tuple[dict[str, int], list[dict[str, Any]]]:
    usage = _usage(_gh_json(f"repos/{repo}/actions/cache/usage", runner))
    path = (
        f"repos/{repo}/actions/caches?per_page={PAGE_SIZE}"
        "&sort=created_at&direction=asc"
    )
    caches, page_count = _fetch_cache_listing(path, runner)
    if page_count > 1:
        confirmed_caches, _ = _fetch_cache_listing(path, runner)
        if _verdict_inventory(caches) != _verdict_inventory(confirmed_caches):
            raise CacheReportError(
                "cache inventory changed while pagination was in progress"
            )
    return usage, caches


def _fetch_cache_listing(path: str, runner: Any) -> tuple[list[dict[str, Any]], int]:
    pages = _gh_json(path, runner, paginate=True)
    if not isinstance(pages, list):
        raise CacheReportError("paginated cache response must be a JSON array of pages")
    if not pages:
        raise CacheReportError("paginated cache response contained no pages")
    caches: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    expected_total: int | None = None
    for page_number, payload in enumerate(pages, start=1):
        page_caches = _cache_page(payload, page_number)
        page_total = payload["total_count"]
        if expected_total is None:
            expected_total = page_total
        elif page_total != expected_total:
            raise CacheReportError("cache listing total_count changed between pages")
        for cache in page_caches:
            cache_id = cache["id"]
            if cache_id in seen_ids:
                raise CacheReportError(
                    f"cache listing contains duplicate id {cache_id}"
                )
            seen_ids.add(cache_id)
        caches.extend(page_caches)
    if expected_total != len(caches):
        raise CacheReportError(
            f"cache listing is incomplete: expected {expected_total} entries, got {len(caches)}"
        )
    return caches, len(pages)


def _verdict_inventory(caches: list[dict[str, Any]]) -> dict[int, tuple[Any, ...]]:
    return {
        cache["id"]: (
            cache["key"],
            cache["ref"],
            cache["size_in_bytes"],
            cache["created_at"],
        )
        for cache in caches
    }


def _image_index_key(cache_key: str, architecture: str) -> bool:
    return (
        re.fullmatch(rf"index-image-{architecture}-1-[0-9a-f]{{8}}#[0-9]+", cache_key)
        is not None
    )


def build_report(
    usage: dict[str, int], caches: list[dict[str, Any]], now: datetime | None = None
) -> tuple[list[str], list[str]]:
    now = now or datetime.now(UTC)
    if now.tzinfo is None or now.utcoffset() is None:
        raise CacheReportError("reporting time must include a timezone")
    ages_seconds: list[float] = []
    sizes_by_ref: dict[str, int] = defaultdict(int)
    main_image_indexes: set[str] = set()

    for cache in caches:
        created_at = datetime.fromisoformat(cache["created_at"].replace("Z", "+00:00"))
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        age_seconds = (now - created_at).total_seconds()
        if age_seconds < -MAX_CLOCK_SKEW_SECONDS:
            raise CacheReportError(
                "cache creation timestamp is more than 5 minutes in the future"
            )
        ages_seconds.append(max(age_seconds, 0))
        sizes_by_ref[cache["ref"]] += cache["size_in_bytes"]
        if cache["ref"] == "refs/heads/main":
            for architecture in IMAGE_ARCHITECTURES:
                if _image_index_key(cache["key"], architecture):
                    main_image_indexes.add(f"index-image-{architecture}")

    listed_bytes = sum(sizes_by_ref.values())
    if ages_seconds:
        oldest_age_seconds = max(ages_seconds)
        oldest_entry = f"{oldest_age_seconds:.1f}s old"
    else:
        oldest_age_seconds = None
        oldest_entry = "n/a (no listed cache entries)"

    lines = [
        f"usage {usage['active_caches_size_in_bytes'] / GIGABYTE:.2f} GB in "
        f"{usage['active_caches_count']} entries; listed {len(caches)}; "
        f"listed bytes {listed_bytes}; oldest entry {oldest_entry}; "
        "eviction history unavailable; credits unavailable"
    ]
    lines.extend(
        f"  {size / GIGABYTE:6.2f} GB  {ref}"
        for ref, size in sorted(
            sizes_by_ref.items(), key=lambda item: (-item[1], item[0])
        )
    )
    found_indexes = sorted(main_image_indexes)
    lines.append(f"main image indexes: {found_indexes}")

    problems = [
        f"main has no {architecture} image index in the listed inventory"
        for architecture in IMAGE_ARCHITECTURES
        if f"index-image-{architecture}" not in main_image_indexes
    ]
    if (
        oldest_age_seconds is not None
        and oldest_age_seconds < CHURN_MAXIMUM_OLDEST_AGE_HOURS * 3600
        and listed_bytes > CHURN_MINIMUM_BYTES
    ):
        problems.append(
            "listed inventory meets the churn thresholds "
            f"(listed {listed_bytes} bytes; oldest {oldest_age_seconds:.1f}s; "
            f"thresholds >{CHURN_MINIMUM_BYTES} bytes and "
            f"<{CHURN_MAXIMUM_OLDEST_AGE_HOURS * 3600}s)"
        )
    lines.append("RED: " + "; ".join(problems) if problems else "GREEN")
    return lines, problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=REPOSITORY, help="GitHub owner/repository")
    args = parser.parse_args(argv)
    try:
        usage, caches = fetch_snapshot(args.repo)
    except (CacheReportError, OSError, subprocess.TimeoutExpired) as exc:
        sys.stderr.write(f"FAIL GitHub Actions cache report: {exc}\n")
        return 2

    try:
        lines, problems = build_report(usage, caches)
    except CacheReportError as exc:
        sys.stderr.write(f"FAIL GitHub Actions cache report: {exc}\n")
        return 2
    for line in lines:
        sys.stdout.write(f"{line}\n")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
