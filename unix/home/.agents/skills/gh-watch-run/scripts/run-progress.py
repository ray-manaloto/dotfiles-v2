#!/usr/bin/env python3
"""Print one bounded progress and log-tail snapshot for a GitHub Actions run."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import deque
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryFile
from typing import IO, Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from log_text import plain_lines, shorten_line

LOG_TIMESTAMP = re.compile(r"^(?P<timestamp>\d{4}-\d{2}-\d{2}T\S+?Z)(?:\s|$)")
ZERO_TIME = "0001-01-01T00:00:00Z"
UNSUCCESSFUL = {
    "failure",
    "timed_out",
    "cancelled",
    "action_required",
    "startup_failure",
    "stale",
}
RESOURCE_SIGNAL = re.compile(
    r"(no space left on device|disk quota exceeded|(?:^|\s)enospc(?:\s|$)|"
    r"0\s+(?:mb|gb)\s+(?:available|free)|out of memory|oom-kill|killed process)",
    re.IGNORECASE,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Show exact GitHub Actions job/step progress and bounded log tails."
    )
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--repo")
    parser.add_argument("--tail-lines", type=int, default=20)
    parser.add_argument("--max-line-chars", type=int, default=300)
    parser.add_argument("--state-file")
    parser.add_argument(
        "--changed-only",
        action="store_true",
        help="Emit only when run, job, or active-step state changed.",
    )
    parser.add_argument(
        "--active-only",
        action="store_true",
        help="Attempt log tails only for jobs that are currently active.",
    )
    parser.add_argument(
        "--job-id",
        action="append",
        type=int,
        default=[],
        help="Inspect this job even with --active-only; repeat for multiple jobs.",
    )
    args = parser.parse_args()
    if args.run_id <= 0:
        parser.error("--run-id must be positive")
    if args.tail_lines < 0:
        parser.error("--tail-lines must be non-negative")
    if args.max_line_chars < 0:
        parser.error("--max-line-chars must be non-negative")
    if args.changed_only and not args.state_file:
        parser.error("--changed-only requires --state-file")
    return args


def gh(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["gh", *arguments],
        check=False,
        capture_output=True,
        text=True,
    )


def parse_time(value: str | None) -> datetime | None:
    if not value or value == ZERO_TIME:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def duration(start: str | None, end: str | None = None) -> str:
    started = parse_time(start)
    if started is None:
        return "not started"
    finished = parse_time(end) or datetime.now(timezone.utc)
    seconds = max(0, int((finished - started).total_seconds()))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {seconds:02d}s"
    if minutes:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


def duration_between(start: datetime | None, end: datetime | None = None) -> str:
    if start is None:
        return "unknown"
    finished = end or datetime.now(timezone.utc)
    seconds = max(0, int((finished - start).total_seconds()))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {seconds:02d}s"
    if minutes:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


def state(item: dict[str, Any]) -> str:
    conclusion = item.get("conclusion")
    return str(conclusion or item.get("status") or "unknown")


def bounded_log_lines(stream: IO[str]) -> Iterator[str]:
    # A single unterminated line must not grow to the size of the entire log.
    limit = 1024 * 1024
    while line := stream.readline(limit + 1):
        if len(line) > limit:
            raise ValueError("job log line exceeds the 1 Mi-character read limit")
        yield line


def read_log_tail(
    command: list[str], line_count: int, max_line_chars: int
) -> tuple[deque[str], datetime | None, str, str]:
    tail: deque[str] = deque(maxlen=line_count)
    newest = None
    signal = ""
    with (
        TemporaryFile() as errors,
        subprocess.Popen(
            ["gh", *command],
            stdout=subprocess.PIPE,
            stderr=errors,
            text=True,
            encoding="utf-8",
            errors="replace",
        ) as process,
    ):
        assert process.stdout is not None
        try:
            for line in plain_lines(bounded_log_lines(process.stdout)):
                if not line:
                    continue
                rendered = shorten_line(line, max_line_chars)
                tail.append(rendered)
                if RESOURCE_SIGNAL.search(line):
                    signal = rendered
                match = LOG_TIMESTAMP.match(line)
                if match:
                    try:
                        stamp = parse_time(match.group("timestamp"))
                    except ValueError:
                        continue
                    if stamp is not None and (newest is None or stamp > newest):
                        newest = stamp
        except ValueError as error:
            process.kill()
            return tail, newest, signal, str(error)
        status = process.wait()
        if status:
            errors.seek(0)
            detail = errors.read(4096).decode("utf-8", errors="replace")
            message = " ".join(filter(None, plain_lines(detail.splitlines())))
            return (
                tail,
                newest,
                signal,
                shorten_line(message, 300) or f"gh exited {status}",
            )
    return tail, newest, signal, ""


def print_log_tail(
    job: dict[str, Any],
    run_id: int,
    repository: str | None,
    repository_name: str | None,
    line_count: int,
    max_line_chars: int,
) -> None:
    job_id = int(job["databaseId"])
    print(f"  latest log lines for job {job_id} ({job['name']}):")
    commands = []
    if repository_name:
        parts = (repository or "").split("/")
        host_args = ["--hostname", parts[0]] if len(parts) == 3 else []
        commands.append(
            [
                "api",
                *host_args,
                "-H",
                "Accept: application/vnd.github+json",
                "-H",
                "X-GitHub-Api-Version: 2026-03-10",
                f"repos/{repository_name}/actions/jobs/{job_id}/logs",
            ]
        )
    fallback = ["run", "view", str(run_id), "--job", str(job_id), "--log"]
    if repository:
        fallback.extend(["--repo", repository])
    commands.append(fallback)
    failures = []
    for command in commands:
        lines, newest_timestamp, signal, error = read_log_tail(
            command, line_count, max_line_chars
        )
        if not error:
            break
        failures.append(f"gh {command[0]}: {error}")
    else:
        print("    unavailable: " + "; ".join(failures))
        return
    if not lines:
        print("    unavailable: GitHub returned an empty job log")
        return
    if newest_timestamp is not None:
        freshness = duration_between(newest_timestamp)
        if job.get("status") == "in_progress":
            print(
                "    downloaded partial log; "
                f"newest captured line {newest_timestamp.isoformat()} ({freshness} old); "
                "may lag live job state"
            )
        else:
            print(
                "    completed log; "
                f"newest captured line {newest_timestamp.isoformat()}"
            )
    elif job.get("status") == "in_progress":
        print("    downloaded partial log may lag live job state")
    if signal:
        print(f"    diagnostic resource signal: {signal}")
    for line in lines:
        print(f"    {line}")


def progress_state(run: dict[str, Any]) -> dict[str, Any]:
    return {
        "run": state(run),
        "jobs": {
            str(job["databaseId"]): {
                "state": state(job),
                "active_steps": [
                    step["number"]
                    for step in job.get("steps", [])
                    if step.get("status") == "in_progress"
                ],
            }
            for job in run.get("jobs", [])
        },
    }


def read_state(path: str | None) -> dict[str, Any] | None:
    if not path:
        return None
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def write_state(path: str | None, value: dict[str, Any]) -> None:
    if not path:
        return
    destination = Path(path)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    temporary.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
    temporary.replace(destination)


def main() -> int:
    args = parse_args()
    command = [
        "run",
        "view",
        str(args.run_id),
        "--json",
        "status,conclusion,startedAt,updatedAt,url,jobs",
    ]
    if args.repo:
        command.extend(["--repo", args.repo])
    result = gh(*command)
    if result.returncode != 0:
        message = result.stderr.strip() or "gh run view failed"
        print(f"error: {message}", file=sys.stderr)
        return result.returncode

    run = json.loads(result.stdout)
    previous_state = read_state(args.state_file)
    current_state = progress_state(run)
    write_state(args.state_file, current_state)
    if args.changed_only and previous_state == current_state:
        return 0
    repo_command = ["repo", "view"]
    if args.repo:
        repo_command.append(args.repo)
    repo_command.extend(["--json", "nameWithOwner", "--jq", ".nameWithOwner"])
    repo_result = gh(*repo_command)
    repository_name = (
        repo_result.stdout.strip() if repo_result.returncode == 0 else None
    )
    print("")
    snapshot_kind = "progress transition" if args.changed_only else "progress snapshot"
    print(
        f"{snapshot_kind} at {datetime.now(timezone.utc).isoformat(timespec='seconds')}"
    )
    jobs = run.get("jobs", [])
    run_started = parse_time(run.get("startedAt"))
    job_starts = [
        parsed
        for job in jobs
        if (parsed := parse_time(job.get("startedAt"))) is not None
    ]
    first_job_started = min(job_starts) if job_starts else None
    completed_times = [
        parsed
        for job in jobs
        if (parsed := parse_time(job.get("completedAt"))) is not None
    ]
    last_job_completed = max(completed_times) if completed_times else None
    if first_job_started is None:
        timing = f"queued for {duration_between(run_started)}"
    else:
        execution_end = last_job_completed if run.get("status") == "completed" else None
        timing = (
            f"execution elapsed {duration_between(first_job_started, execution_end)}"
        )
        if run_started is not None and first_job_started > run_started:
            timing += (
                f"; queue wait before first job "
                f"{duration_between(run_started, first_job_started)}"
            )
    print(f"run {args.run_id}: {state(run)}; {timing}")
    print(f"  {run['url']}")

    selected_logs: list[dict[str, Any]] = []
    requested_jobs = set(args.job_id)
    for job in jobs:
        job_id = int(job["databaseId"])
        print(
            f"job {job_id} ({job['name']}): {state(job)}; "
            f"elapsed {duration(job.get('startedAt'), job.get('completedAt'))}"
        )
        active_steps = (
            [
                step
                for step in job.get("steps", [])
                if step.get("status") == "in_progress"
            ]
            if job.get("status") != "completed"
            else []
        )
        pending_steps = [
            step for step in job.get("steps", []) if step.get("status") == "pending"
        ]
        for step in active_steps:
            print(
                f"  active step {step['number']} ({step['name']}): "
                f"elapsed {duration(step.get('startedAt'))}"
            )
        if not active_steps and pending_steps and job.get("status") != "completed":
            next_step = pending_steps[0]
            print(f"  next step {next_step['number']} ({next_step['name']})")

        if requested_jobs:
            if job_id in requested_jobs:
                selected_logs.append(job)
        elif job.get("status") == "in_progress" or (
            not args.active_only and job.get("conclusion") in UNSUCCESSFUL
        ):
            selected_logs.append(job)

    missing_jobs = requested_jobs - {int(job["databaseId"]) for job in selected_logs}
    for job_id in sorted(missing_jobs):
        print(f"job {job_id}: not found in run", file=sys.stderr)

    if args.tail_lines:
        for job in selected_logs:
            print_log_tail(
                job,
                args.run_id,
                args.repo,
                repository_name,
                args.tail_lines,
                args.max_line_chars,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
