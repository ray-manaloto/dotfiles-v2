"""Read GitHub Actions workflow start times from the REST runs endpoint."""

import json
from datetime import datetime

ACTIVE = {"in_progress", "queued", "waiting", "pending", "requested"}


def parse_runs(raw: str, *, dispatch_actor_id: int) -> list[dict]:
    """Ignore repository events from senders the receiving workflow rejects."""
    data = json.loads(raw)
    rows = data["workflow_runs"]
    if not isinstance(rows, list) or (not rows and data["total_count"] != 0):
        raise ValueError
    return [
        row
        for row in rows
        if row["event"] != "repository_dispatch"
        or row["actor"]["id"] == dispatch_actor_id
    ]


def started(row: dict) -> datetime | None:
    """Return the attempt's start time. A queued run is active but hasn't started."""
    if row["status"] not in ACTIVE | {"completed"}:
        raise ValueError
    if (
        row["status"] in {"queued", "pending", "requested"}
        or row["conclusion"] == "skipped"
    ):
        return None
    stamp = row["run_started_at"]
    if stamp is None and (
        row["status"] == "waiting" or row["conclusion"] == "cancelled"
    ):
        return None
    value = datetime.fromisoformat(stamp)
    if value.tzinfo is None:
        raise ValueError
    return value
