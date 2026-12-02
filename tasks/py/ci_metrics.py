#!/usr/bin/env python3
"""Pull a recent GitHub Actions history report for the CI workflow."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import statistics
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

DEFAULT_LIMIT = 200
WORKFLOW = ".github/workflows/ci.yml"
DEFAULT_REPORT = ".planning/ci-metrics.md"


def _run(command: list[str]) -> str:
    try:
        result = subprocess.run(command, check=True, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise RuntimeError(f"required command is unavailable: {command[0]}") from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.strip() or exc.stdout.strip() or str(exc)
        raise RuntimeError(detail) from exc
    return result.stdout


def repository() -> str:
    remote = _run(["git", "remote", "get-url", "origin"]).strip()
    match = re.search(r"(?:github\.com[:/])([^/]+/[^/.]+?)(?:\.git)?$", remote)
    if not match:
        raise RuntimeError("origin is not a GitHub repository")
    return match.group(1)


def api(endpoint: str, **params: str) -> dict[str, Any]:
    command = ["gh", "api", "--method", "GET", endpoint]
    for name, value in params.items():
        command.extend(["-f", f"{name}={value}"])
    try:
        return json.loads(_run(command))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh api returned invalid JSON for {endpoint}") from exc


def paged_items(
    endpoint: str,
    key: str,
    *,
    limit: int | None = None,
    **params: str,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        page_size = min(100, limit) if limit is not None else 100
        if page_size <= 0:
            return items
        payload = api(endpoint, **params, per_page=str(page_size), page=str(page))
        batch = payload.get(key)
        if not isinstance(batch, list):
            raise RuntimeError(f"{endpoint} response has no {key} array")
        remaining = len(batch) if limit is None else limit - len(items)
        items.extend(batch[:remaining])
        if len(batch) < page_size or (limit is not None and len(items) >= limit):
            return items
        page += 1


def recent_runs(repo: str, limit: int) -> list[dict[str, Any]]:
    endpoint = f"repos/{repo}/actions/workflows/ci.yml/runs"
    return paged_items(endpoint, "workflow_runs", limit=limit)


def run_jobs(repo: str, run: dict[str, Any]) -> dict[str, Any]:
    endpoint = f"repos/{repo}/actions/runs/{run['id']}/jobs"
    jobs = paged_items(endpoint, "jobs", filter="all")
    return {"run": run, "jobs": jobs}


def seconds(start: str | None, end: str | None) -> float | None:
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    try:
        first = dt.datetime.fromisoformat(start.replace("Z", "+00:00"))
        last = dt.datetime.fromisoformat(end.replace("Z", "+00:00"))
    except ValueError:
        return None
    if first.utcoffset() is None or last.utcoffset() is None or last < first:
        return None
    return (last - first).total_seconds()


def platform(job_name: str) -> str:
    if not job_name.startswith("Image Build ("):
        return "workflow"
    match = re.search(r"\(([^)]+)\)", job_name)
    return match.group(1) if match else "all"


def image_build_timeout_seconds() -> int:
    in_image_build = False
    for line in Path(WORKFLOW).read_text(encoding="utf-8").splitlines():
        if line == "  image-build:":
            in_image_build = True
            continue
        if in_image_build and re.match(r"^  [a-zA-Z0-9_-]+:", line):
            break
        if in_image_build:
            match = re.match(r"^    timeout-minutes:\s*(\d+)\s*(?:#.*)?$", line)
            if match:
                return int(match.group(1)) * 60
    raise RuntimeError(f"could not find image-build timeout-minutes in {WORKFLOW}")


def duration_table(records: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    grouped: dict[str, list[float]] = {}
    for record in records:
        value = record.get(key)
        if value is not None:
            grouped.setdefault(record["name"], []).append(value)
    rows = []
    for name, values in sorted(grouped.items()):
        ordered = sorted(values)
        rows.append(
            {
                "name": name,
                "count": len(values),
                "median_seconds": round(statistics.median(values), 1),
                "p90_seconds": round(ordered[math.ceil(0.9 * len(ordered)) - 1], 1),
                "max_seconds": round(max(values), 1),
            }
        )
    return rows


def summarize(history: list[dict[str, Any]], timeout_seconds: int) -> dict[str, Any]:
    runs: list[dict[str, Any]] = []
    jobs: list[dict[str, Any]] = []
    steps: list[dict[str, Any]] = []
    for item in history:
        run = item["run"]
        attempt = run.get(
            "run_attempt",
            max((job.get("run_attempt", 1) for job in item["jobs"]), default=1),
        )
        run_status = {
            "id": run.get("id"),
            "created_at": run.get("created_at"),
            "head_sha": run.get("head_sha"),
            "run_number": run.get("run_number"),
            "status": run.get("status"),
            "conclusion": run.get("conclusion"),
            "attempt": attempt,
            "pull_requests": [pr.get("number") for pr in run.get("pull_requests", [])],
            "queue_seconds": (
                seconds(run.get("created_at"), run.get("run_started_at"))
                if attempt == 1
                else None
            ),
        }
        runs.append(run_status)
        for job in item["jobs"]:
            if job.get("status") == "skipped" or job.get("conclusion") == "skipped":
                continue
            name = job.get("name", "unknown")
            job_record = {
                "name": name,
                "platform": platform(name),
                "run_id": run.get("id"),
                "attempt": job.get("run_attempt", run.get("run_attempt")),
                "run_number": run.get("run_number"),
                "head_sha": run.get("head_sha"),
                "created_at": run.get("created_at"),
                "started_at": job.get("started_at"),
                "pull_requests": run_status["pull_requests"],
                "status": job.get("status"),
                "conclusion": job.get("conclusion"),
                "duration_seconds": seconds(
                    job.get("started_at"), job.get("completed_at")
                ),
            }
            jobs.append(job_record)
            for step in job.get("steps", []):
                if (
                    step.get("status") == "skipped"
                    or step.get("conclusion") == "skipped"
                ):
                    continue
                steps.append(
                    {
                        "name": f"{name} / {step.get('name', 'unknown')}",
                        "duration_seconds": seconds(
                            step.get("started_at"), step.get("completed_at")
                        ),
                    }
                )
    completed = [run for run in runs if run["conclusion"]]
    queue = [run["queue_seconds"] for run in runs if run["queue_seconds"] is not None]
    image_amd64 = [
        job
        for job in jobs
        if job["name"].startswith("Image Build (") and job["platform"] == "linux/amd64"
    ]
    image_amd64.sort(key=lambda job: job["created_at"] or "")
    threshold_runs = [
        job
        for job in jobs
        if job["name"].startswith("Image Build (")
        if job["duration_seconds"] is not None
        and job["duration_seconds"] >= timeout_seconds * 0.8
    ]
    daily_platform: dict[tuple[str, str], list[float]] = {}
    for job in jobs:
        duration = job["duration_seconds"]
        started_at = job["started_at"]
        if (
            duration is not None
            and started_at
            and job["name"].startswith("Image Build (")
        ):
            daily_platform.setdefault((started_at[:10], job["platform"]), []).append(
                duration
            )
    outcome_counts: dict[tuple[str, str], dict[str, int]] = {}
    for job in jobs:
        counts = outcome_counts.setdefault((job["name"], job["platform"]), {})
        conclusion = job["conclusion"] or job["status"] or "unknown"
        counts[conclusion] = counts.get(conclusion, 0) + 1
    queue_ordered = sorted(queue)
    return {
        "workflow": WORKFLOW,
        "run_count": len(runs),
        "completed_run_count": len(completed),
        "cancelled_runs": sum(run["conclusion"] == "cancelled" for run in completed),
        "timed_out_runs": sum(run["conclusion"] == "timed_out" for run in completed),
        "completed_jobs": sum(job["status"] == "completed" for job in jobs),
        "cancelled_jobs": sum(job["conclusion"] == "cancelled" for job in jobs),
        "timed_out_jobs": sum(job["conclusion"] == "timed_out" for job in jobs),
        "queue_seconds": {
            "median": round(statistics.median(queue), 1) if queue else None,
            "p90": round(queue_ordered[math.ceil(0.9 * len(queue_ordered)) - 1], 1)
            if queue
            else None,
        },
        "job_durations": duration_table(jobs, "duration_seconds"),
        "platform_durations": duration_table(
            [
                dict(job, name=job["platform"])
                for job in jobs
                if job["name"].startswith("Image Build (")
            ],
            "duration_seconds",
        ),
        "daily_platform_durations": [
            {
                "date": date,
                "platform": name,
                "count": len(values),
                "median_seconds": round(statistics.median(values), 1),
                "max_seconds": round(max(values), 1),
            }
            for (date, name), values in sorted(daily_platform.items())
        ],
        "amd64_runs": image_amd64,
        "image_timeout_seconds": timeout_seconds,
        "image_regression_threshold_seconds": timeout_seconds * 0.8,
        "image_threshold_exceeded_count": len(threshold_runs),
        "image_threshold_exceeded_runs": [
            f"{job['run_number']} attempt {job['attempt']} {job['platform']}"
            for job in threshold_runs
        ],
        "job_outcomes": [
            {"job": name, "platform": platform_name, **counts}
            for (name, platform_name), counts in sorted(outcome_counts.items())
        ],
        "step_durations": duration_table(steps, "duration_seconds"),
        "runs": runs,
        "jobs": jobs,
    }


def markdown(report: dict[str, Any]) -> str:
    lines = [
        "# GitHub Actions CI history baseline",
        "",
        f"Workflow: `{report['workflow']}`",
        f"Runs sampled: {report['run_count']} ({report['completed_run_count']} completed)",
        f"Cancelled runs: {report['cancelled_runs']} / {report['completed_run_count']}",
        f"Timed out runs: {report['timed_out_runs']} / {report['completed_run_count']}",
        f"Cancelled jobs: {report['cancelled_jobs']} / {report['completed_jobs']} completed jobs",
        f"Timed out jobs: {report['timed_out_jobs']} / {report['completed_jobs']} completed jobs",
        f"Queue time, median / p90: {_format(report['queue_seconds']['median'])} / {_format(report['queue_seconds']['p90'])} seconds",
        "",
        "## Job duration",
        "",
        "| Job | Runs | Median seconds | P90 seconds | Max seconds |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for row in report["job_durations"]:
        lines.append(
            f"| {row['name']} | {row['count']} | {row['median_seconds']} | {row['p90_seconds']} | {row['max_seconds']} |"
        )
    lines.extend(
        [
            "",
            "## Platform duration",
            "",
            "| Platform | Runs | Median seconds | P90 seconds | Max seconds |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
    )
    for row in report["platform_durations"]:
        lines.append(
            f"| {row['name']} | {row['count']} | {row['median_seconds']} | {row['p90_seconds']} | {row['max_seconds']} |"
        )
    lines.extend(
        [
            "",
            "## Job conclusions",
            "",
            "| Job | Platform | Success | Failure | Cancelled | Timed out |",
            "| --- | --- | ---: | ---: | ---: | ---: |",
        ]
    )
    for row in report["job_outcomes"]:
        lines.append(
            f"| {row['job']} | {row['platform']} | {row.get('success', 0)} | {row.get('failure', 0)} | {row.get('cancelled', 0)} | {row.get('timed_out', 0)} |"
        )
    lines.extend(
        [
            "",
            "## Step duration",
            "",
            "| Job / step | Runs | Median seconds | P90 seconds | Max seconds |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
    )
    for row in report["step_durations"]:
        lines.append(
            f"| {row['name']} | {row['count']} | {row['median_seconds']} | {row['p90_seconds']} | {row['max_seconds']} |"
        )
    lines.extend(
        [
            "",
            "## Trend",
            "",
            "Daily Image Build duration by platform shows execution-time trend. The amd64 run rows identify the commit and linked pull request for change-point investigation.",
            "",
            "| Date | Platform | Samples | Median seconds | Max seconds |",
            "| --- | --- | ---: | ---: | ---: |",
        ]
    )
    for row in report["daily_platform_durations"]:
        lines.append(
            f"| {row['date']} | {row['platform']} | {row['count']} | {row['median_seconds']} | {row['max_seconds']} |"
        )
    lines.extend(
        [
            "",
            "| Run | Date | Conclusion | Duration seconds | Commit | PRs |",
            "| ---: | --- | --- | ---: | --- | --- |",
        ]
    )
    for job in report["amd64_runs"]:
        prs = ", ".join(str(number) for number in job["pull_requests"]) or "—"
        lines.append(
            f"| {job['run_number']} attempt {job['attempt']} | {job['created_at']} | {job['conclusion']} | {_format(job['duration_seconds'])} | `{job['head_sha']}` | {prs} |"
        )
    threshold_count = report["image_threshold_exceeded_count"]
    threshold_runs = ", ".join(report["image_threshold_exceeded_runs"]) or "none"
    lines.extend(
        [
            "",
            "## Regression checks",
            "",
            f"Image builds on either platform at or above 80% of the configured job timeout ({report['image_regression_threshold_seconds']} seconds): {threshold_count}. Attempts: {threshold_runs}.",
            "",
            "Historical cache hit rates and runner resource traces are not available from the Actions runs/jobs endpoints. New telemetry artifacts will establish those measurements going forward.",
            "",
        ]
    )
    return "\n".join(lines)


def _format(value: float | None) -> str:
    return "unavailable" if value is None else str(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    parser.add_argument("--output", type=Path, default=Path(DEFAULT_REPORT))
    parser.add_argument(
        "--json", action="store_true", help="write JSON instead of Markdown"
    )
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 1000:
        parser.error("--limit must be between 1 and 1000")
    try:
        repo = repository()
        runs = recent_runs(repo, args.limit)
        history: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(run_jobs, repo, run) for run in runs]
            for future in as_completed(futures):
                history.append(future.result())
        history.sort(key=lambda item: item["run"].get("created_at", ""), reverse=True)
        report = summarize(history, image_build_timeout_seconds())
        content = json.dumps(report, indent=2) + "\n" if args.json else markdown(report)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(content, encoding="utf-8")
        sys.stdout.write(f"Wrote {args.output}\n")
    except (RuntimeError, OSError, KeyError) as exc:
        sys.stderr.write(f"ci:metrics: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
