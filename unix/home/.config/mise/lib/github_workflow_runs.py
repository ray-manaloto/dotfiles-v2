"""Read GitHub Actions workflow start times from the REST runs endpoint."""

import json
from collections.abc import Callable
from datetime import datetime

ACTIVE = {"in_progress", "queued", "waiting", "pending", "requested"}
PAGE_SIZE = 100


def recent_runs(fetch: Callable[[int], str], *, dispatch_actor_id: int) -> list[dict]:
    """Read through rejected or skipped events until a page contains an actual start."""
    runs = []
    # GitHub caps a filtered workflow search at 1,000 results. An inconclusive search must not justify a POST.
    for page in range(1, 1000 // PAGE_SIZE + 1):
        data = json.loads(fetch(page))
        batch = data["workflow_runs"]
        total = data["total_count"]
        if not isinstance(batch, list) or not isinstance(total, int) or total < 0:
            raise ValueError
        accepted = [
            row
            for row in batch
            if row["event"] != "repository_dispatch"
            or row["actor"]["id"] == dispatch_actor_id
        ]
        runs.extend(accepted)
        if any(started(row) is not None for row in accepted):
            return runs
        seen = (page - 1) * PAGE_SIZE + len(batch)
        if total <= seen < 1000:
            return runs
        if len(batch) != PAGE_SIZE:
            raise ValueError
    raise ValueError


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
