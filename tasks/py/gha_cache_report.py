"""Report GitHub Actions cache usage and detect main image-index eviction churn."""

from __future__ import annotations

import argparse
import json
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
    for index, cache in enumerate(caches):
        label = f"cache page {page} entry {index}"
        if not isinstance(cache.get("key"), str) or not cache["key"]:
            raise CacheReportError(f"{label} has no cache key")
        if not isinstance(cache.get("ref"), str) or not cache["ref"]:
            raise CacheReportError(f"{label} has no ref")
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
    pages = _gh_json(path, runner, paginate=True)
    if not isinstance(pages, list):
        raise CacheReportError("paginated cache response must be a JSON array of pages")
    caches: list[dict[str, Any]] = []
    for page_number, payload in enumerate(pages, start=1):
        caches.extend(_cache_page(payload, page_number))
    return usage, caches


def _image_index_key(cache_key: str, architecture: str) -> bool:
    return cache_key.startswith(f"index-image-{architecture}-1-")


def build_report(
    usage: dict[str, int], caches: list[dict[str, Any]], now: datetime | None = None
) -> tuple[list[str], list[str]]:
    now = now or datetime.now(UTC)
    ages_hours: list[float] = []
    sizes_by_ref: dict[str, int] = defaultdict(int)
    main_image_indexes: set[str] = set()

    for cache in caches:
        created_at = datetime.fromisoformat(cache["created_at"].replace("Z", "+00:00"))
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        ages_hours.append((now - created_at).total_seconds() / 3600)
        sizes_by_ref[cache["ref"]] += cache["size_in_bytes"]
        if cache["ref"] == "refs/heads/main":
            for architecture in IMAGE_ARCHITECTURES:
                if _image_index_key(cache["key"], architecture):
                    main_image_indexes.add(f"index-image-{architecture}")

    listed_bytes = sum(sizes_by_ref.values())
    if ages_hours:
        oldest_entry = f"{max(ages_hours):.1f}h old"
    else:
        oldest_entry = "n/a (no listed cache entries)"

    lines = [
        f"usage {usage['active_caches_size_in_bytes'] / GIGABYTE:.2f} GB in "
        f"{usage['active_caches_count']} entries; listed {len(caches)}; oldest entry {oldest_entry}"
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
        f"main has no {architecture} image index (evicted)"
        for architecture in IMAGE_ARCHITECTURES
        if f"index-image-{architecture}" not in main_image_indexes
    ]
    if (
        ages_hours
        and max(ages_hours) < CHURN_MAXIMUM_OLDEST_AGE_HOURS
        and listed_bytes > CHURN_MINIMUM_BYTES
    ):
        problems.append(
            f"oldest entry < {CHURN_MAXIMUM_OLDEST_AGE_HOURS}h with listed size "
            f"> {CHURN_MINIMUM_BYTES / GIGABYTE:g} GB: LRU eviction churn"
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

    lines, problems = build_report(usage, caches)
    for line in lines:
        sys.stdout.write(f"{line}\n")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
