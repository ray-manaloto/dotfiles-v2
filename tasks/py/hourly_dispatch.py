"""pc's hourly timer and read-only start check. No workflow, ref or inputs from the caller."""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ref_publish

TARGETS = (
    Path(__file__).resolve().parents[2]
    / "unix/home/.config/mise/assets/hourly-dispatch.json"
)
TIMER = "dev.mise.hourly-dispatch-timer.timer"
CGROUP = Path("/proc/self/cgroup")
AGENTS_ID = 358133101  # ray-manaloto-agents[bot], the sender allowed by both receivers
ACTIVE = {"in_progress", "queued", "waiting", "pending", "requested"}


def targets() -> list[dict[str, str]]:
    """Check the whole list before minting any of the repository-scoped leases."""
    config = json.loads(TARGETS.read_text())
    items = config["workflows"]
    if (
        set(config) != {"$schema", "workflows"}
        or not isinstance(config["$schema"], str)
        or not config["$schema"]
        or not isinstance(items, list)
        or not items
    ):
        raise ValueError
    for index, item in enumerate(items):
        if (
            set(item) != {"repository", "workflow", "ref"}
            or not re.fullmatch(r"ray-manaloto/[a-z0-9][a-z0-9-]*", item["repository"])
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,92}\.yml", item["workflow"])
            or item["ref"] != "main"
            or item in items[:index]
        ):
            raise ValueError
    return items


def runs(api: ref_publish.Runner, path: str) -> list[dict]:
    data = json.loads(api(path).stdout)
    rows = data["workflow_runs"]
    if not isinstance(rows, list) or (not rows and data["total_count"] != 0):
        raise ValueError
    # Anybody with Contents write can send the event. A rejected run must not suppress the timer.
    return [
        row
        for row in rows
        if row["event"] != "repository_dispatch" or row["actor"]["id"] == AGENTS_ID
    ]


def started(row: dict) -> datetime | None:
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


def process(
    repository: str, workflow: str, ref: str, *, check: bool, now: datetime
) -> tuple[bool, str]:
    root = f"repos/{repository}"
    path = f"{root}/actions/workflows/{workflow}/runs?branch={ref}"
    step = "get the repository lease"
    try:
        token = ref_publish.mint_token(f"gh-{repository.split('/')[1]}")
        api = ref_publish.github_api(token)
        step = "read workflow starts"
        rows = runs(api, f"{path}&per_page=100")
        last = max(
            (stamp for row in rows if (stamp := started(row)) is not None), default=None
        )
        if check:
            if last is None:
                return False, "no start recorded"
            if now - last > timedelta(hours=2):
                return False, f"last start {last.isoformat()} is over two hours old"
            return True, f"last start {last.isoformat()}"
        if any(row["status"] in ACTIVE for row in rows):
            return True, "already running or queued"
        if last is not None and now - last < timedelta(minutes=45):
            return True, "started within 45 minutes"
        # A rerun can be older than the first page by creation time.
        if runs(api, f"{path}&status=in_progress&per_page=1"):
            return True, "already running"
        step = "verify the default branch"
        if api(root, "--jq", ".default_branch").stdout.strip() != ref:
            return False, "default branch is not main"
        previous = {row["id"] for row in rows}
        step = "send repository_dispatch"
        api(
            f"{root}/dispatches",
            "--method",
            "POST",
            "-f",
            f"event_type=hourly-{Path(workflow).stem}",
        )

        # HTTP 204 also answers an event with no listener. Confirm a new run, never retry the POST.
        step = "confirm the dispatched run"
        for _ in range(12):
            time.sleep(5)
            for row in runs(api, f"{path}&event=repository_dispatch&per_page=10"):
                if row["id"] in previous or row["event"] != "repository_dispatch":
                    continue
                if (stamp := started(row)) is not None and stamp >= now.replace(
                    microsecond=0
                ):
                    if row["status"] == "completed" and row["conclusion"] != "success":
                        return False, "dispatched run did not succeed"
                    return True, f"started at {stamp.isoformat()}"
        return False, "event accepted but no new start observed in 60 seconds"
    except (ref_publish.Refused, OSError, ValueError, TypeError, KeyError):
        # gh and fnox errors may contain response bodies or credentials. Never log their text.
        return False, f"could not {step}"


def run(*, check: bool) -> int:
    try:
        items = targets()
    except (OSError, ValueError, TypeError, KeyError):
        sys.stderr.write(f"FAIL  {TIMER}: invalid or unreadable {TARGETS.name}\n")
        return 1
    failed = False
    for item in items:
        ok, detail = process(**item, check=check, now=datetime.now(UTC))
        label = f"{TIMER} {item['repository']}/{item['workflow']}"
        if ok:
            sys.stdout.write(f"PASS  {label}: {detail}\n")
        else:
            failed = True
            sys.stderr.write(f"FAIL  {label}: {detail}\n")
    return int(failed)


def main(argv: list[str]) -> int:
    if argv == ["--check"]:
        return run(check=True)
    # A guard against accidental hand starts. Only the pc host holds the lease-minting credentials.
    if argv == ["--scheduled"]:
        try:
            groups = CGROUP.read_text().splitlines()
        except OSError:
            sys.stderr.write(f"FAIL  {TIMER}: cannot identify the service\n")
            return 2
        if any(line.endswith("/dev.mise.hourly-dispatch.service") for line in groups):
            return run(check=False)
    sys.stderr.write(f"Use --check. Only {TIMER} sends events.\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
