"""Pin the strict research proxy allowlist so webclaw can fetch GitHub pages."""

from __future__ import annotations

import tomllib
from pathlib import Path

RESEARCH_TOML = (
    Path(__file__).resolve().parents[1] / "unix/home/.config/fnox/research.toml"
)


def _allow_domains() -> list[str]:
    return tomllib.loads(RESEARCH_TOML.read_text(encoding="utf-8"))["proxy"][
        "allow_domains"
    ]


def test_github_page_hosts_allowed() -> None:
    """webclaw needs github.com, and its /raw/ redirect lands on raw.githubusercontent.com."""
    domains = _allow_domains()
    assert "github.com" in domains
    assert "raw.githubusercontent.com" in domains


def test_allowlist_has_no_wildcards() -> None:
    assert all("*" not in d for d in _allow_domains())
    assert [d for d in _allow_domains() if d.startswith("api.github")] == [
        "api.github.com"
    ]
