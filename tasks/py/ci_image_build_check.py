"""Per-run Image Build health check (D89).

Reads the Image Build jobs of ONE CI run from the Actions jobs API, compares each job
and step duration with the committed baseline
(``unix/home/.config/mise/assets/ci-health/baseline.json``), and writes one
``image_build_check`` record (schemas/ci_health/image_build_check.schema.json).

Policy: a job or step over its baseline threshold gives a warning annotation plus a job
summary line and never fails. Only a measured apt download rate under the fail rate
fails (exit 1). A broken check (API or baseline fault) is an ``error`` verdict that
warns and exits 0: the health check must never block a build.

stdlib only, so it runs under ``python3 -I -B`` on a hosted runner.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE = REPO_ROOT / "unix/home/.config/mise/assets/ci-health/baseline.json"
JOB_RE = re.compile(r"^Image Build \((linux/(?:amd64|arm64))\)$")


def timestamp_fields(now_ns: int | None = None) -> tuple[str, int]:
    ns = time.time_ns() if now_ns is None else now_ns
    sec, frac = divmod(ns, 1_000_000_000)
    stamp = datetime.fromtimestamp(sec, UTC).strftime("%Y%m%dT%H%M%S")
    return f"{stamp}.{frac:09d}+0000", ns


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def seconds_between(start: str | None, end: str | None) -> float:
    a, b = parse_time(start), parse_time(end)
    if a is None or b is None:
        return 0.0
    return max(0.0, round((b - a).total_seconds(), 1))


def load_baseline(path: Path = BASELINE) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    ib, apt = data["image_build"], data["apt"]
    if data.get("schema_version") != 1:
        raise ValueError("baseline schema_version must be 1")
    if not isinstance(ib["job_warn_s"], int) or ib["job_warn_s"] < 1:
        raise ValueError("image_build.job_warn_s must be a positive integer")
    if apt["fail_bytes_per_s"] > apt["warn_bytes_per_s"]:
        raise ValueError("apt fail rate must not exceed the warn rate")
    return data


def evaluate(
    jobs: list[dict[str, Any]],
    baseline: dict[str, Any],
    run: dict[str, str],
    apt_bps: int | None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Build the image_build_check record from the jobs API ``jobs`` list."""
    ib, apt = baseline["image_build"], baseline["apt"]
    out_jobs: list[dict[str, Any]] = []
    reasons: list[str] = []
    for job in jobs:
        match = JOB_RE.match(str(job.get("name", "")))
        # A skipped job keeps its unexpanded matrix name or a zero duration: nothing to measure.
        if match is None or job.get("conclusion") in (None, "skipped", "cancelled"):
            continue
        platform = match.group(1)
        if (
            parse_time(job.get("started_at")) is None
            or parse_time(job.get("completed_at")) is None
        ):
            reasons.append(
                f"{platform} job has no usable timestamps; its duration was not measured"
            )
            continue
        duration = seconds_between(job.get("started_at"), job.get("completed_at"))
        over = duration > ib["job_warn_s"]
        if over:
            reasons.append(
                f"{platform} job took {duration:.0f}s (baseline {ib['job_warn_s']}s)"
            )
        steps: list[dict[str, Any]] = []
        for step in job.get("steps") or []:
            name = str(step.get("name", ""))
            limit = ib["step_warn_s"].get(name)
            if limit is None:
                continue
            took = seconds_between(step.get("started_at"), step.get("completed_at"))
            step_over = took > limit
            if step_over:
                reasons.append(
                    f"{platform} step '{name}' took {took:.0f}s (baseline {limit}s)"
                )
            steps.append({"name": name, "duration_s": took, "over_baseline": step_over})
        out_jobs.append(
            {
                "platform": platform,
                "conclusion": str(job.get("conclusion")),
                "duration_s": duration,
                "over_baseline": over,
                "steps": steps,
            }
        )
    if not out_jobs and not reasons:
        reasons.append(
            f"no Image Build job with a usable duration found in run {run['run_id']}; "
            "the job name or API shape may have changed"
        )
    verdict = "warn" if reasons else "pass"
    if apt_bps is not None:
        if apt_bps < apt["fail_bytes_per_s"]:
            verdict = "fail"
            reasons.append(
                f"apt throughput {apt_bps} B/s is under the fail rate {apt['fail_bytes_per_s']} B/s"
            )
        elif apt_bps < apt["warn_bytes_per_s"]:
            verdict = "warn" if verdict == "pass" else verdict
            reasons.append(
                f"apt throughput {apt_bps} B/s is under the warn rate {apt['warn_bytes_per_s']} B/s"
            )
    stamp, stamp_ns = timestamp_fields(now_ns)
    return {
        "kind": "image_build_check",
        "timestamp": stamp,
        "timestamp_unix_ns": stamp_ns,
        "verdict": verdict,
        "run": run,
        "jobs": out_jobs,
        "apt_throughput_bytes_per_s": apt_bps,
        "thresholds": {
            "job_warn_s": ib["job_warn_s"],
            "apt_warn_bytes_per_s": apt["warn_bytes_per_s"],
            "apt_fail_bytes_per_s": apt["fail_bytes_per_s"],
        },
        "reasons": reasons,
        "errors": [],
        "returns": [
            {
                "code": "RET_PARTIAL" if verdict == "fail" else "RET_OK",
                "message": verdict,
            }
        ],
    }


def error_record(
    run: dict[str, str], baseline: dict[str, Any] | None, message: str
) -> dict[str, Any]:
    stamp, stamp_ns = timestamp_fields()
    ib = (baseline or {}).get("image_build", {})
    apt = (baseline or {}).get("apt", {})
    return {
        "kind": "image_build_check",
        "timestamp": stamp,
        "timestamp_unix_ns": stamp_ns,
        "verdict": "error",
        "run": run,
        "jobs": [],
        "apt_throughput_bytes_per_s": None,
        "thresholds": {
            "job_warn_s": ib.get("job_warn_s", 1),
            "apt_warn_bytes_per_s": apt.get("warn_bytes_per_s", 0),
            "apt_fail_bytes_per_s": apt.get("fail_bytes_per_s", 0),
        },
        "reasons": [message],
        "errors": [{"code": "ERR_PRECONDITION_FAILED", "message": message}],
        "returns": [{"code": "RET_PARTIAL", "message": "error"}],
    }


def render_summary(record: dict[str, Any]) -> str:
    lines = [
        "## Image Build health",
        "",
        f"Verdict: **{record['verdict']}** (run {record['run']['run_id']}, attempt {record['run']['run_attempt']})",
        "",
        "| platform | job | duration | baseline | build step |",
        "|---|---|---|---|---|",
    ]
    for job in record["jobs"]:
        step = "; ".join(f"{s['duration_s']:.0f}s" for s in job["steps"]) or "-"
        lines.append(
            f"| {job['platform']} | {job['conclusion']} | {job['duration_s']:.0f}s "
            f"| {'OVER' if job['over_baseline'] else 'ok'} | {step} |"
        )
    if record["apt_throughput_bytes_per_s"] is None:
        lines.append("\nApt throughput: not reported by this build.")
    else:
        lines.append(f"\nApt throughput: {record['apt_throughput_bytes_per_s']} B/s.")
    for reason in record["reasons"]:
        lines.append(f"- {reason}")
    return "\n".join(lines) + "\n"


def _escape(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def annotations(record: dict[str, Any]) -> list[str]:
    if record["verdict"] == "fail":
        level = "error"
    elif record["verdict"] in ("warn", "error"):
        level = "warning"
    else:
        return []
    return [
        f"::{level} title=Image Build health::{_escape(reason)}"
        for reason in record["reasons"]
    ]


def fetch_jobs(repo: str, run_id: str, attempt: str) -> list[dict[str, Any]]:
    proc = subprocess.run(
        [
            "gh",
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"gh api failed ({proc.returncode}): {proc.stderr.strip()[:200]}"
        )
    pages = json.loads(proc.stdout)
    return [job for page in pages for job in page.get("jobs", [])]


def _write_summary(path: Path | None, text: str) -> None:
    if path:
        with path.open("a", encoding="utf-8") as stream:
            stream.write(text)
    else:
        sys.stdout.write(text)


def _write_record(path: Path | None, record: dict[str, Any]) -> None:
    if path:
        path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", ""))
    parser.add_argument("--attempt", default=os.environ.get("GITHUB_RUN_ATTEMPT", "1"))
    parser.add_argument("--apt-bps", type=int, default=None)
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args(argv)
    run = {
        "run_id": args.run_id or "local",
        "run_attempt": args.attempt,
        "event": os.environ.get("GITHUB_EVENT_NAME", "local"),
        "ref": os.environ.get("GITHUB_REF", "local"),
    }
    baseline: dict[str, Any] | None = None
    try:
        baseline = load_baseline(args.baseline)
        if args.apt_bps is not None and args.apt_bps < 0:
            raise ValueError("--apt-bps must not be negative")
        record = evaluate(
            fetch_jobs(args.repo, args.run_id, args.attempt),
            baseline,
            run,
            args.apt_bps,
        )
    except Exception as exc:  # a broken health check must warn, never block
        record = error_record(run, baseline, f"image build check failed: {exc}")
    for line in annotations(record):
        sys.stdout.write(line + "\n")
    text = render_summary(record)
    for write in (
        lambda: _write_summary(args.summary, text),
        lambda: _write_record(args.output, record),
    ):
        try:
            write()
        except OSError as exc:
            sys.stdout.write(
                f"::warning title=Image Build health::could not write the report: {_escape(str(exc))}\n"
            )
    return 1 if record["verdict"] == "fail" else 0


if __name__ == "__main__":
    raise SystemExit(main())
