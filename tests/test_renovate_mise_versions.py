"""Keep .github/renovate.json5 in step with how mise pins tools and with the frozen test fixtures."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
RENOVATE = REPO / ".github/renovate.json5"
MISE = REPO / "unix/home/.config/mise"
LOCKS = ("mise.lock", "mise.pc.lock", "mise.container.lock")


def _renovate_text() -> str:
    return RENOVATE.read_text(encoding="utf-8")


def _packslip_registry_tools() -> set[str]:
    """Registry short names (no backend prefix) that mise resolves to the packslip backend."""
    names: set[str] = set()
    for lock in LOCKS:
        path = MISE / lock
        if not path.is_file():
            continue
        tools = tomllib.loads(path.read_text(encoding="utf-8")).get("tools", {})
        for name, entries in tools.items():
            if ":" in name:
                continue
            for entry in entries if isinstance(entries, list) else [entries]:
                if str(entry.get("backend", "")).startswith("packslip:"):
                    names.add(name)
    return names


def _bare_version_rule_dep_names(text: str) -> set[str]:
    anchor = text.index('extractVersion: "^v?(?<version>.+)$"')
    start = text.rindex("matchDepNames: [", 0, anchor)
    end = text.index("]", start)
    return set(re.findall(r'"([^"]+)"', text[start:end]))


def test_bare_version_rule_covers_every_packslip_registry_tool() -> None:
    # packslip stores the bare version in mise.lock; a `v` pin from Renovate fails mise-lock-integrity (#514).
    expected = _packslip_registry_tools()
    assert expected, "no packslip registry tools found in the mise locks"
    listed = _bare_version_rule_dep_names(_renovate_text()) - {"/^github:/"}
    assert listed == expected, (
        f"missing {sorted(expected - listed)}, stale {sorted(listed - expected)}"
    )


def test_fixture_trees_are_ignored_by_renovate() -> None:
    match = re.search(r"^  ignorePaths: \[([^\]]*)\]", _renovate_text(), re.MULTILINE)
    assert match, "top-level ignorePaths is missing"
    paths = set(re.findall(r'"([^"]+)"', match.group(1)))
    # Renovate's defaults must survive: ignorePaths is not mergeable, so setting it replaces them.
    assert {
        "**/node_modules/**",
        "**/bower_components/**",
        "tests/fixtures/**",
    } <= paths
