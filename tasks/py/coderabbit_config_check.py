#!/usr/bin/env python3
"""Check the CodeRabbit free-tier settings at their YAML keys (issue #883).

The three shipped files use a small YAML subset (nested mappings, `- item` lists, scalars, comments), so this
parses exactly that subset with the standard library and rejects every other construct instead of guessing.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

SCHEMA_LINE = "# yaml-language-server: $schema=https://www.coderabbit.ai/integrations/schema.v2.json"
SKIPPED_AUTHORS = ["renovate[bot]", "dependabot[bot]", "github-actions[bot]"]
SKIPPED_TITLES = ["(deps)", "bump"]


class ConfigError(ValueError):
    """The file uses a construct outside the supported subset."""


def _scalar(text: str) -> Any:
    if text in {"true", "false"}:
        return text == "true"
    if text.isdigit():
        return int(text)
    return text.strip("'\"")


def parse(text: str) -> dict[str, Any]:
    """Parse block mappings and block lists of scalars; raise ConfigError on anything else."""
    root: dict[str, Any] = {}
    stack: list[tuple[int, Any]] = [(-1, root)]
    for number, raw in enumerate(text.splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if "\t" in raw[: len(raw) - len(raw.lstrip())]:
            raise ConfigError(f"line {number}: tab indentation")
        indent = len(raw) - len(raw.lstrip(" "))
        body = raw.strip()
        while stack and indent <= stack[-1][0]:
            stack.pop()
        if not stack:
            raise ConfigError(f"line {number}: bad indentation")
        parent = stack[-1][1]
        if body.startswith("- "):
            if not isinstance(parent, list):
                raise ConfigError(f"line {number}: list item outside a list")
            parent.append(_scalar(body[2:].strip()))
            continue
        key, sep, value = body.partition(":")
        if not sep or not isinstance(parent, dict) or key in parent:
            raise ConfigError(f"line {number}: unsupported or duplicate key")
        value = value.strip()
        if value:
            if value[0] in "[{|>&*!":
                raise ConfigError(f"line {number}: unsupported value form")
            parent[key] = _scalar(value)
        else:
            following = _next_is_list(text, number)
            parent[key] = [] if following else {}
            stack.append((indent, parent[key]))
    return root


def _next_is_list(text: str, number: int) -> bool:
    for raw in text.splitlines()[number:]:
        if raw.strip() and not raw.lstrip().startswith("#"):
            return raw.strip().startswith("- ")
    return False


def problems(path: Path, *, private: bool) -> list[str]:
    """Return what is wrong with one config file (empty when it is right)."""
    if not path.is_file():
        return [f"{path} is missing"]
    text = path.read_text()
    found: list[str] = []
    try:
        reviews = parse(text).get("reviews", {})
    except ConfigError as error:
        return [f"{path}: {error}"]
    if not isinstance(reviews, dict):
        return [f"{path}: reviews is not a mapping"]
    auto = reviews.get("auto_review", {})
    if not isinstance(auto, dict):
        return [f"{path}: reviews.auto_review is not a mapping"]
    if private:
        if auto.get("enabled") is not False:
            found.append(f"{path}: reviews.auto_review.enabled must be false")
        return found
    if SCHEMA_LINE not in text.splitlines():
        found.append(f"{path}: schema header line is missing or changed")
    expected: dict[str, Any] = {
        "enabled": True,
        "drafts": False,
        "auto_incremental_review": True,
        "auto_pause_after_reviewed_commits": 1,
        "ignore_usernames": SKIPPED_AUTHORS,
        "ignore_title_keywords": SKIPPED_TITLES,
    }
    for key, want in expected.items():
        got = auto.get(key)
        if got != want or type(got) is not type(want):
            found.append(
                f"{path}: reviews.auto_review.{key} must be {want!r}, is {got!r}"
            )
    return found


def main(argv: list[str]) -> int:
    """Check .coderabbit.yaml and the shared and private templates under the given asset directory."""
    asset = (
        Path(argv[1])
        if len(argv) > 1
        else Path("unix/home/.config/mise/assets/coderabbit")
    )
    found = (
        problems(Path(".coderabbit.yaml"), private=False)
        + problems(asset / "central.coderabbit.yaml", private=False)
        + problems(asset / "private.coderabbit.yaml", private=True)
    )
    for line in found:
        sys.stderr.write(f"coderabbit-free-tier: {line}\n")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
