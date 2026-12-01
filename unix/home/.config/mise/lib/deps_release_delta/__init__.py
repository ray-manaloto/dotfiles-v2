"""Zero-LLM upstream release-delta collector (`deps:release-delta`)."""

from deps_release_delta.collector import (
    breaking_lines,
    breaking_tokens,
    collect_release_delta,
    is_newer,
    mark_reviewed,
    pr_links,
)

__all__ = [
    "breaking_lines",
    "breaking_tokens",
    "collect_release_delta",
    "is_newer",
    "mark_reviewed",
    "pr_links",
]
