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
SUBPROCESS_TIMEOUT_SECONDS = 30
IMAGE_BUILD_PLATFORMS = {
    "Image Build (linux/amd64)": "linux/amd64",
    "Image Build (linux/arm64)": "linux/arm64",
}


def _run(command: list[str], *, timeout: int = SUBPROCESS_TIMEOUT_SECONDS) -> str:
    operation = " ".join(command[:2]) if command[0] == "gh" else " ".join(command[:3])
    try:
        result = subprocess.run(
            command, check=True, capture_output=True, text=True, timeout=timeout
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"required command is unavailable: {command[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{operation} timed out after {timeout} seconds") from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"{operation} failed (exit {exc.returncode})") from exc
    return result.stdout


def repository() -> str:
    remote = _run(["git", "remote", "get-url", "origin"]).strip()
    return _repository_from_remote(remote)


def _repository_from_remote(remote: str) -> str:
    match = re.fullmatch(
        r"(?:(?:https|ssh|git)://(?:[^/@]+@)?github\.com/|(?:[^@/:]+@)?github\.com:)"
        r"([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)/?",
        remote,
        flags=re.IGNORECASE,
    )
    if not match:
        raise RuntimeError("origin is not a GitHub repository")
    owner, name = match.groups()
    if owner in {".", ".."} or name in {".", ".."}:
        raise RuntimeError("origin is not a GitHub repository")
    name = name.removesuffix(".git")
    if not name:
        raise RuntimeError("origin is not a GitHub repository")
    return f"{owner}/{name}"


def api(endpoint: str, **params: str) -> dict[str, Any]:
    command = ["gh", "api", "--method", "GET", endpoint]
    for name, value in params.items():
        command.extend(["-f", f"{name}={value}"])
    try:
        payload = json.loads(_run(command), parse_constant=_reject_json_constant)
    except ValueError as exc:
        raise RuntimeError(f"gh api returned invalid JSON for {endpoint}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"gh api returned a non-object JSON response for {endpoint}")
    return payload


def _reject_json_constant(_value: str) -> None:
    raise ValueError("non-finite JSON number")


def paged_items(
    endpoint: str,
    key: str,
    *,
    limit: int | None = None,
    created_before: dt.datetime | None = None,
    **params: str,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    page = 1
    while True:
        page_size = min(100, limit) if limit is not None else 100
        if page_size <= 0:
            return items
        payload = api(endpoint, **params, per_page=str(page_size), page=str(page))
        batch = payload.get(key)
        if not isinstance(batch, list):
            raise RuntimeError(f"{endpoint} response has no {key} array")
        for item in batch:
            if not isinstance(item, dict):
                raise RuntimeError(
                    f"{endpoint} response contains a non-object {key} entry"
                )
            item_id = item.get("id")
            if not isinstance(item_id, int) or isinstance(item_id, bool):
                raise RuntimeError(
                    f"{endpoint} response contains an entry without an integer id"
                )
            if item_id in seen_ids:
                continue
            seen_ids.add(item_id)
            if created_before is not None and not _run_created_at_or_before(
                item, created_before
            ):
                continue
            items.append(item)
            if limit is not None and len(items) >= limit:
                return items
        if len(batch) < page_size:
            return items
        page += 1


def recent_runs(repo: str, limit: int) -> list[dict[str, Any]]:
    endpoint = f"repos/{repo}/actions/workflows/ci.yml/runs"
    # Capture a local cutoff before the first page. A run created during collection
    # is excluded even if the moving page boundary returns it more than once.
    cutoff = dt.datetime.now(dt.UTC)
    runs = paged_items(
        endpoint,
        "workflow_runs",
        limit=limit,
        created_before=cutoff,
        created=cutoff.strftime("<=%Y-%m-%dT%H:%M:%SZ"),
    )
    for run in runs:
        attempt = run.get("run_attempt")
        if attempt is not None and (
            not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1
        ):
            raise RuntimeError(f"{endpoint} response contains an invalid run_attempt")
        pull_requests = run.get("pull_requests", [])
        if not isinstance(pull_requests, list) or any(
            not isinstance(pr, dict) for pr in pull_requests
        ):
            raise RuntimeError(f"{endpoint} response contains invalid pull_requests")
        run["pull_requests"] = pull_requests
    return runs


def _validated_attempt(value: Any, endpoint: str) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise RuntimeError(f"{endpoint} response contains an invalid run_attempt")
    return value


def _validate_job(job: dict[str, Any], endpoint: str) -> int | None:
    name = job.get("name")
    if not isinstance(name, str) or not name.strip():
        raise RuntimeError(f"{endpoint} response contains an invalid job name")
    attempt = _validated_attempt(job.get("run_attempt"), endpoint)
    steps = job.get("steps", [])
    if steps is None:
        steps = []
    if not isinstance(steps, list) or any(not isinstance(step, dict) for step in steps):
        raise RuntimeError(f"{endpoint} response contains invalid steps")
    job["steps"] = steps
    for field in ("status", "conclusion"):
        value = job.get(field)
        if value is not None and not isinstance(value, str):
            raise RuntimeError(f"{endpoint} response contains an invalid job {field}")
    return attempt


def run_jobs(repo: str, run: dict[str, Any]) -> dict[str, Any]:
    run_id = run.get("id")
    if not isinstance(run_id, int) or isinstance(run_id, bool):
        raise RuntimeError("workflow run is missing an integer id")
    sampled_attempt = _validated_attempt(run.get("run_attempt"), "workflow run")
    if sampled_attempt is not None:
        jobs: list[dict[str, Any]] = []
        seen_job_ids: set[int] = set()
        for attempt in range(1, sampled_attempt + 1):
            endpoint = f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs"
            attempt_jobs = paged_items(endpoint, "jobs", filter="all")
            for job in attempt_jobs:
                job_attempt = _validate_job(job, endpoint)
                if job_attempt is not None and job_attempt != attempt:
                    raise RuntimeError(
                        "workflow job attempt conflicts with requested attempt"
                    )
                job_id = job["id"]
                if job_id in seen_job_ids:
                    continue
                seen_job_ids.add(job_id)
                jobs.append(dict(job, run_attempt=attempt))
    else:
        endpoint = f"repos/{repo}/actions/runs/{run_id}/jobs"
        jobs = paged_items(endpoint, "jobs", filter="all")
    for job in jobs:
        _validate_job(job, endpoint)
    return {"run": run, "jobs": jobs}


def _run_created_at_or_before(run: dict[str, Any], cutoff: dt.datetime) -> bool:
    created_at = run.get("created_at")
    if not isinstance(created_at, str):
        raise RuntimeError("workflow run is missing a valid created_at timestamp")
    try:
        created = dt.datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RuntimeError("workflow run has an invalid created_at timestamp") from exc
    if created.utcoffset() is None:
        raise RuntimeError("workflow run has an invalid created_at timestamp")
    return created <= cutoff


def parse_timestamp(value: str | None) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.utcoffset() is None:
        return None
    return parsed.astimezone(dt.UTC)


def seconds(start: str | None, end: str | None) -> float | None:
    first = parse_timestamp(start)
    last = parse_timestamp(end)
    if first is None or last is None or last < first:
        return None
    return (last - first).total_seconds()


def utc_day(value: str | None) -> str | None:
    parsed = parse_timestamp(value)
    return parsed.date().isoformat() if parsed else None


def platform(job_name: str) -> str:
    return IMAGE_BUILD_PLATFORMS.get(job_name, "workflow")


def is_platform_image_job(job_name: str) -> bool:
    return job_name in IMAGE_BUILD_PLATFORMS


def is_unresolved_image_placeholder(job_name: str) -> bool:
    return job_name.startswith("Image Build (") and not is_platform_image_job(job_name)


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
        item_jobs = item["jobs"]
        run_attempt = _validated_attempt(run.get("run_attempt"), "workflow run")
        job_attempts = [
            _validated_attempt(job.get("run_attempt"), "workflow job")
            for job in item_jobs
        ]
        observed_attempts = {attempt for attempt in job_attempts if attempt is not None}
        if run_attempt is not None:
            if any(
                attempt is not None and attempt > run_attempt
                for attempt in job_attempts
            ):
                raise RuntimeError(
                    "workflow run and job attempts have conflicting identities"
                )
            attempt = run_attempt
        elif len(observed_attempts) > 1:
            # An unscoped jobs response can contain multiple attempts. Preserve
            # each job's own identity without guessing a run-level attempt.
            attempt = None
        else:
            attempt = next(iter(observed_attempts), None)
        run_status = {
            "id": run.get("id"),
            "created_at": run.get("created_at"),
            "api_head_sha": run.get("head_sha"),
            "checkout_sha": None,
            "run_number": run.get("run_number"),
            "status": run.get("status"),
            "conclusion": run.get("conclusion"),
            "attempt": attempt,
            "pull_requests": [pr.get("number") for pr in run.get("pull_requests", [])],
            "workflow_start_latency_seconds": (
                seconds(run.get("created_at"), run.get("run_started_at"))
                if run_attempt is None or run_attempt == 1
                else None
            ),
        }
        runs.append(run_status)
        for job, job_attempt in zip(item_jobs, job_attempts, strict=True):
            name = job.get("name")
            if not isinstance(name, str) or not name.strip():
                raise RuntimeError("workflow job has an invalid name")
            status = job.get("status")
            conclusion = job.get("conclusion")
            terminal_elapsed = (
                seconds(job.get("started_at"), job.get("completed_at"))
                if status == "completed" and conclusion != "skipped"
                else None
            )
            job_record = {
                "name": name,
                "platform": platform(name),
                "run_id": run.get("id"),
                # On the unscoped jobs endpoint, the run may have one validated
                # attempt value without that value establishing a sibling job's
                # attempt. Exact-attempt requests stamp each job before this point.
                "attempt": job_attempt,
                "run_number": run.get("run_number"),
                "api_head_sha": run.get("head_sha"),
                "checkout_sha": None,
                "created_at": run.get("created_at"),
                "started_at": job.get("started_at"),
                "completed_at": job.get("completed_at"),
                "pull_requests": run_status["pull_requests"],
                "status": status,
                "conclusion": conclusion,
                "duration_seconds": terminal_elapsed
                if conclusion == "success"
                else None,
                "terminal_elapsed_seconds": terminal_elapsed,
                "interrupted_elapsed_seconds": (
                    terminal_elapsed
                    if terminal_elapsed is not None and conclusion != "success"
                    else None
                ),
            }
            jobs.append(job_record)
            if is_unresolved_image_placeholder(name):
                continue
            for step in job.get("steps", []):
                steps.append(
                    {
                        "name": f"{name} / {step.get('name', 'unknown')}",
                        "duration_seconds": (
                            seconds(step.get("started_at"), step.get("completed_at"))
                            if conclusion == "success"
                            and status == "completed"
                            and step.get("status") == "completed"
                            and step.get("conclusion") != "skipped"
                            else None
                        ),
                    }
                )
    completed = [run for run in runs if run["conclusion"]]
    workflow_start_latency = [
        run["workflow_start_latency_seconds"]
        for run in runs
        if run["workflow_start_latency_seconds"] is not None
    ]
    metric_jobs = [
        job for job in jobs if not is_unresolved_image_placeholder(job["name"])
    ]
    image_amd64 = [
        job for job in metric_jobs if job["name"] == "Image Build (linux/amd64)"
    ]
    image_amd64.sort(
        key=lambda job: (
            parse_timestamp(job["started_at"]) or dt.datetime.min.replace(tzinfo=dt.UTC)
        )
    )
    threshold_runs = [
        job
        for job in metric_jobs
        if is_platform_image_job(job["name"])
        if job["terminal_elapsed_seconds"] is not None
        and job["terminal_elapsed_seconds"] >= timeout_seconds * 0.8
    ]
    daily_platform: dict[tuple[str, str], list[float]] = {}
    for job in metric_jobs:
        duration = job["duration_seconds"]
        started_at = job["started_at"]
        day = utc_day(started_at)
        if duration is not None and day and is_platform_image_job(job["name"]):
            daily_platform.setdefault((day, job["platform"]), []).append(duration)
    outcome_counts: dict[tuple[str, str, str], int] = {}
    for job in metric_jobs:
        outcome = job["conclusion"] or job["status"] or "unknown"
        key = (job["name"], job["platform"], outcome)
        outcome_counts[key] = outcome_counts.get(key, 0) + 1
    workflow_latency_ordered = sorted(workflow_start_latency)
    interrupted_jobs = [
        job for job in metric_jobs if job["interrupted_elapsed_seconds"] is not None
    ]
    return {
        "workflow": WORKFLOW,
        "run_count": len(runs),
        "completed_run_count": len(completed),
        "cancelled_runs": sum(run["conclusion"] == "cancelled" for run in completed),
        "timed_out_runs": sum(run["conclusion"] == "timed_out" for run in completed),
        "raw_job_record_count": len(jobs),
        "excluded_placeholder_count": len(jobs) - len(metric_jobs),
        "job_attempt_count": len(metric_jobs),
        "completed_jobs": sum(
            job["status"] == "completed" and job["conclusion"] != "skipped"
            for job in metric_jobs
        ),
        "cancelled_jobs": sum(job["conclusion"] == "cancelled" for job in metric_jobs),
        "timed_out_jobs": sum(job["conclusion"] == "timed_out" for job in metric_jobs),
        "skipped_jobs": sum(job["conclusion"] == "skipped" for job in metric_jobs),
        "incomplete_jobs": sum(job["status"] != "completed" for job in metric_jobs),
        "workflow_start_latency_seconds": {
            "sample_count": len(workflow_start_latency),
            "median": round(statistics.median(workflow_start_latency), 1)
            if workflow_start_latency
            else None,
            "p90": round(
                workflow_latency_ordered[
                    math.ceil(0.9 * len(workflow_latency_ordered)) - 1
                ],
                1,
            )
            if workflow_start_latency
            else None,
        },
        "job_durations": duration_table(metric_jobs, "duration_seconds"),
        "interrupted_job_elapsed": duration_table(
            interrupted_jobs, "interrupted_elapsed_seconds"
        ),
        "platform_durations": duration_table(
            [
                dict(job, name=job["platform"])
                for job in metric_jobs
                if is_platform_image_job(job["name"])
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
            f"{job['run_number']} attempt {job['attempt'] or 'unknown'} {job['platform']}"
            for job in threshold_runs
        ],
        "job_outcomes": [
            {
                "job": name,
                "platform": platform_name,
                "outcome": outcome,
                "attempts": count,
            }
            for (name, platform_name, outcome), count in sorted(outcome_counts.items())
        ],
        "step_durations": duration_table(steps, "duration_seconds"),
        "runs": runs,
        "jobs": jobs,
    }


def markdown(report: dict[str, Any]) -> str:
    latency = report["workflow_start_latency_seconds"]
    lines = [
        "# GitHub Actions CI history baseline",
        "",
        f"Workflow: `{report['workflow']}`",
        f"Workflow runs sampled: {report['run_count']}",
        f"Workflow runs with a completed latest attempt: {report['completed_run_count']}",
        f"Workflow runs with a cancelled latest attempt: {report['cancelled_runs']} / {report['completed_run_count']}",
        f"Workflow runs with a timed-out latest attempt: {report['timed_out_runs']} / {report['completed_run_count']}",
        f"Raw job records returned: {report['raw_job_record_count']}",
        f"Excluded unresolved image matrix placeholders: {report['excluded_placeholder_count']}",
        f"Job attempts in metrics denominator: {report['job_attempt_count']} ({report['completed_jobs']} completed, {report['incomplete_jobs']} incomplete, {report['skipped_jobs']} skipped)",
        f"Cancelled job attempts: {report['cancelled_jobs']} / {report['job_attempt_count']}",
        f"Timed out job attempts: {report['timed_out_jobs']} / {report['job_attempt_count']}",
        f"Workflow creation-to-start latency, median / p90: {_format(latency['median'])} / {_format(latency['p90'])} seconds (n={latency['sample_count']})",
        "",
        "## Terminal job attempt duration",
        "",
        "Duration quantiles include successful completed attempts only; interrupted attempts are listed separately below.",
        "",
        "| Job | Attempts | Median seconds | P90 seconds | Max seconds |",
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
            "| Platform | Attempts | Median seconds | P90 seconds | Max seconds |",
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
            "## Job outcomes",
            "",
            "| Job | Platform | Outcome | Attempts |",
            "| --- | --- | --- | ---: |",
        ]
    )
    for row in report["job_outcomes"]:
        lines.append(
            f"| {row['job']} | {row['platform']} | {row['outcome']} | {row['attempts']} |"
        )
    lines.extend(
        [
            "",
            "## Step duration",
            "",
            "| Job / step | Attempts | Median seconds | P90 seconds | Max seconds |",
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
            "## Interrupted job elapsed time",
            "",
            "Elapsed time for completed failed, cancelled, or other non-success attempts is listed separately from successful-build duration quantiles.",
            "",
            "| Job | Attempts | Median seconds | P90 seconds | Max seconds |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
    )
    for row in report["interrupted_job_elapsed"]:
        lines.append(
            f"| {row['name']} | {row['count']} | {row['median_seconds']} | {row['p90_seconds']} | {row['max_seconds']} |"
        )
    lines.extend(
        [
            "",
            "## Trend",
            "",
            "Daily Image Build duration by platform uses UTC execution dates. The amd64 rows identify the API head SHA; the Actions runs/jobs API does not establish the checked-out SHA for historical attempts.",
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
            "| Run / attempt | Execution date (UTC) | Conclusion | Elapsed seconds | API head SHA | Checkout SHA | PRs |",
            "| ---: | --- | --- | ---: | --- | --- | --- |",
        ]
    )
    for job in report["amd64_runs"]:
        prs = ", ".join(str(number) for number in job["pull_requests"]) or "—"
        execution_date = utc_day(job["started_at"]) or "unavailable"
        checkout_sha = job["checkout_sha"] or "unavailable"
        api_head_sha = job["api_head_sha"] or "unavailable"
        elapsed_seconds = job["terminal_elapsed_seconds"]
        lines.append(
            f"| {job['run_number']} attempt {_format_attempt(job['attempt'])} | {execution_date} | {job['conclusion'] or job['status']} | {_format(elapsed_seconds)} | `{api_head_sha}` | {checkout_sha} | {prs} |"
        )
    threshold_count = report["image_threshold_exceeded_count"]
    threshold_runs = ", ".join(report["image_threshold_exceeded_runs"]) or "none"
    lines.extend(
        [
            "",
            "## Regression checks",
            "",
            f"Completed image job attempts on either platform at or above 80% of the configured job timeout ({report['image_regression_threshold_seconds']} seconds): {threshold_count}. Attempts: {threshold_runs}.",
            "",
            "Historical cache hit rates and runner resource traces are not available from the Actions runs/jobs endpoints. New telemetry artifacts will establish those measurements going forward.",
            "",
        ]
    )
    return "\n".join(lines)


def _format(value: float | None) -> str:
    return "unavailable" if value is None else str(value)


def _format_attempt(value: int | None) -> str:
    return "unknown" if value is None else str(value)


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
                try:
                    history.append(future.result())
                except BaseException:
                    for pending in futures:
                        pending.cancel()
                    raise
        history.sort(key=lambda item: item["run"].get("created_at", ""), reverse=True)
        report = summarize(history, image_build_timeout_seconds())
        if args.json:
            try:
                content = json.dumps(report, indent=2, allow_nan=False) + "\n"
            except ValueError as exc:
                raise RuntimeError("report contains a non-finite JSON number") from exc
        else:
            content = markdown(report)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(content, encoding="utf-8")
        sys.stdout.write(f"Wrote {args.output}\n")
    except (RuntimeError, OSError, KeyError) as exc:
        sys.stderr.write(f"ci:metrics: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
