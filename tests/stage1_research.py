"""Shared test helper: a valid `research` array for a stage1-findings block (the guard requires one)."""

from __future__ import annotations

from typing import Any

ROUTES = (
    "local",
    "history",
    "openwiki",
    "ctx7",
    "exa",
    "firecrawl",
    "last30days",
    "github",
)


ALTITUDE = {"result": "no-verification-change", "note": "guard fixture"}
SINGLE_SOURCE = {"result": "no-value-change", "note": "guard fixture"}


def research(**overrides: dict[str, Any]) -> list[dict[str, Any]]:
    """Every route listed: `local` used, the rest not-applicable. `overrides` patch one route; None drops a key."""
    out = []
    for route in ROUTES:
        entry: dict[str, Any] = (
            {"route": route, "query": "read the touched files", "result": "used"}
            if route == "local"
            else {
                "route": route,
                "result": "not-applicable",
                "note": "internal hook change",
            }
        )
        entry.update(overrides.get(route, {}))
        out.append({k: v for k, v in entry.items() if v is not None})
    return out
