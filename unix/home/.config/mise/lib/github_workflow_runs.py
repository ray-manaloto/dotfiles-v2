"""Read GitHub Actions workflow start times from the REST runs endpoint."""

import json
from collections.abc import Callable, Iterator
from datetime import datetime

ACTIVE = {"in_progress", "queued", "waiting", "pending", "requested"}
PAGE_SIZE = 100


def recent_runs(
    fetch: Callable[[int], str], *, dispatch_actor_id: int
) -> Iterator[dict]:
    """Yield eligible attempts in creation order, which can differ from start order."""
    # GitHub caps a filtered workflow search at 1,000 results. An inconclusive search must not justify a POST.
    for page in range(1, 1000 // PAGE_SIZE + 1):
        data = json.loads(fetch(page))
        batch = data["workflow_runs"]
        total = data["total_count"]
        if not isinstance(batch, list) or not isinstance(total, int) or total < 0:
            raise ValueError
        for row in batch:
            if (
                row["event"] != "repository_dispatch"
                or row["actor"]["id"] == dispatch_actor_id
            ):
                yield row
        seen = (page - 1) * PAGE_SIZE + len(batch)
        if total <= seen < 1000:
            return
        if len(batch) != PAGE_SIZE:
            raise ValueError
    raise ValueError


def started(
    row: dict, *, since: datetime, fetch_jobs: Callable[[int, int], str]
) -> datetime | None:
    """Return a recent start, checking for a runner when the run state is ambiguous."""
    if row["status"] not in ACTIVE | {"completed"}:
        raise ValueError
    if row["status"] in {"queued", "pending", "requested"} or row["conclusion"] in {
        "skipped",
        "startup_failure",
    }:
        return None
    stamp = row["run_started_at"]
    if stamp is None and (
        row["status"] == "waiting" or row["conclusion"] == "cancelled"
    ):
        return None
    value = datetime.fromisoformat(stamp)
    if value.tzinfo is None:
        raise ValueError
    if value < since:
        return None
    if row["status"] == "in_progress" or (
        row["status"] == "completed" and row["conclusion"] == "success"
    ):
        return value

    # GitHub can stamp a waiting or unsuccessful run before a runner gets work.
    # Jobs from a previous attempt of the same run cannot prove this one started.
    run_id, attempt = row["id"], row["run_attempt"]
    if any(type(n) is not int or n < 1 for n in (run_id, attempt)):
        raise ValueError
    data = json.loads(fetch_jobs(run_id, attempt))
    jobs = data["jobs"]
    if not isinstance(jobs, list) or len(jobs) != data["total_count"]:
        raise ValueError
    if any(
        job["conclusion"] != "skipped" and job["runner_id"] and job["started_at"]
        for job in jobs
    ):
        return value
    return None
