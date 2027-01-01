"""pc's hourly timer and read-only start check. No workflow, ref or inputs from the caller."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ref_publish

sys.path.insert(0, str(ref_publish.REPO_ROOT / "unix/home/.config/mise/lib"))

from github_workflow_runs import ACTIVE, PAGE_SIZE, recent_runs, started

TARGETS = ref_publish.REPO_ROOT / "unix/home/.config/mise/assets/hourly-dispatch.json"
TIMER = "dev.mise.hourly-dispatch-timer.timer"
CGROUP = Path("/proc/self/cgroup")
AGENTS_ID = 358133101  # ray-manaloto-agents[bot], the sender allowed by both receivers
# All repositories together stay below the unit's `timeout 5m` and pc:doctor's `timeout 90s`.
CALL_SECONDS, RUN_SECONDS, CHECK_SECONDS = 30, 260, 75


def limited(seconds: float) -> ref_publish.Runner:
    """A runner that gives each call what is left of one repository's time."""
    deadline = time.monotonic() + seconds

    def call(cmd, **kwargs):
        left = min(CALL_SECONDS, deadline - time.monotonic())
        try:
            if left > 0:
                return ref_publish._run(cmd, timeout=left, **kwargs)
        except subprocess.TimeoutExpired:
            pass  # its text holds the command, so it goes no further
        raise ref_publish.Refused("out of time")

    return call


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


def process(
    repository: str, workflow: str, ref: str, *, check: bool, now: datetime
) -> tuple[bool, str]:
    root = f"repos/{repository}"
    path = f"{root}/actions/workflows/{workflow}/runs?branch={ref}"
    step = "get the repository lease"
    try:
        bounded = limited((CHECK_SECONDS if check else RUN_SECONDS) / len(targets()))
        token = ref_publish.mint_token(f"gh-{repository.split('/')[1]}", run=bounded)
        api = ref_publish.github_api(token, run=bounded)

        def runs(query: str) -> Iterator[dict]:
            return recent_runs(
                lambda page: (
                    api(f"{path}{query}&per_page={PAGE_SIZE}&page={page}").stdout
                ),
                dispatch_actor_id=AGENTS_ID,
            )

        def history() -> Iterator[dict]:
            # Reruns keep their original creation time for up to 30 days. Two
            # windows fit even two starts per hour below GitHub's 1,000-row cap.
            today = now.date()
            yield from runs(f"&created=%3E%3D{today - timedelta(days=15)}")
            yield from runs(
                f"&created={today - timedelta(days=31)}..{today - timedelta(days=16)}"
            )

        def jobs(run_id: int, attempt: int) -> str:
            url = f"{root}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"
            return api(url).stdout

        step = "read workflow starts"
        previous = set()
        since = now - (timedelta(hours=2) if check else timedelta(minutes=45))
        for row in history():
            if not check:
                previous.add(row["id"])
                if row["status"] in ACTIVE:
                    return True, "already running or queued"
            stamp = started(row, since=since, fetch_jobs=jobs)
            if stamp is not None:
                if check:
                    return True, f"started at {stamp.isoformat()}"
                if stamp > since:
                    return True, "started within 45 minutes"
        if check:
            return False, "no start within the last two hours"
        if any(runs("&status=in_progress")):
            return True, "already running"
        step = "verify the default branch"
        if api(root, "--jq", ".default_branch").stdout.strip() != ref:
            return False, "default branch is not main"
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
            for row in runs(f"&event=repository_dispatch&created=%3E%3D{now.date()}"):
                if row["id"] in previous or row["event"] != "repository_dispatch":
                    continue
                if row["status"] == "completed" and row["conclusion"] != "success":
                    return False, "dispatched run did not succeed"
                stamp = started(row, since=now.replace(microsecond=0), fetch_jobs=jobs)
                if stamp is not None:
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
