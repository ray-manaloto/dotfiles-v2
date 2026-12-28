"""Strict host and guest verdict for mise dot status --json, including orphans."""

import json
import sys

GROUPS = ("files", "edits", "orphaned", "orphaned_changed")
HEALTHY = {
    "applied",
    "tracked",
    "absent",
    "not_on_this_machine",
    "ok",
    "synced",
    "match",
}


def problems(data: object) -> list[str]:
    if isinstance(data, list):
        data = {"files": data}
    if not isinstance(data, dict) or data.keys().isdisjoint(GROUPS):
        return ["invalid dotfile inventory"]
    errors = []
    if not data.get("files") and not data.get("edits"):
        errors.append("empty dotfile inventory")
    for kind in GROUPS:
        rows = data.get(kind, [])
        if not isinstance(rows, list):
            errors.append(f"expected a list of {kind}")
            continue
        for row in rows:
            if not isinstance(row, dict):
                errors.append(f"invalid {kind} entry")
                continue
            target = (
                row.get("target") or row.get("path") or row.get("edit") or "<unnamed>"
            )
            state = row.get("state", row.get("status"))
            if kind.startswith("orphaned"):
                errors.append(f"{kind} {target}")
            elif not isinstance(state, str) or state not in HEALTHY:
                errors.append(f"{target} state={state}")
    return errors


if __name__ == "__main__":
    errors = problems(json.load(sys.stdin))
    if errors:
        raise SystemExit("; ".join(errors))
