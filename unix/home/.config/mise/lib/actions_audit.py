"""Weekly GitHub Actions hygiene snapshot and opt-in closed-PR cache cleanup."""

import argparse
import base64
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import orjson
import yaml

from dotfiles_py.generated.actions_audit_schema import (
    ActionsAuditSnapshot,
    AuditError,
    AuditRepository,
    AuditReturn,
    Code,
    Code1,
)
from dotfiles_py.logging import configure_logging, get_logger
from dotfiles_py.time_ns import now_ns_pair

OWNER = "ray-manaloto"
ROOT = Path(__file__).resolve().parents[5]
LIMIT_NOTE = "unknown (402: billing endpoint needs a payment method)"
PR_REF = re.compile(r"refs/pull/([1-9][0-9]*)/merge")
STATE = (
    Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    / "dotfiles-v2/actions-audit"
)


class ApiError(RuntimeError):
    def __init__(self, path, status, message):
        super().__init__(f"{path}: {message}")
        self.status = status


def api(path, *, pages=False, delete=False):
    args = ["gh", "api"]
    if pages:
        args.extend(["--paginate", "--slurp"])
    if delete:
        args.extend(["--method", "DELETE"])
    result = subprocess.run([*args, path], capture_output=True, timeout=120)
    if result.returncode:
        message = result.stderr.decode(errors="replace").strip()
        match = re.search(r"\(HTTP (\d{3})\)", message)
        raise ApiError(path, int(match[1]) if match else None, message)
    return None if delete else orjson.loads(result.stdout)


def rows(path, field=None):
    sep = "&" if "?" in path else "?"
    pages = api(f"{path}{sep}per_page=100", pages=True)
    return [row for page in pages for row in (page[field] if field else page)]


def sunset_names():
    agents = (ROOT / "unix/home/.agents/AGENTS.md").read_text()
    _, marker, rest = agents.partition("**Sunset repositories:**")
    if not marker:
        raise ValueError("Cannot locate the Sunset repositories policy in AGENTS.md")
    block = rest.split("\n- ", 1)[0]
    decisions = (ROOT / "docs/decisions/decisions-log.md").read_text()
    active = [
        line
        for line in decisions.splitlines()
        if "| active |" in line and "sunset" in line.lower()
    ]
    return set(re.findall(rf"{OWNER}/([\w.-]+)", "\n".join([block, *active])))


def workflow_schedule(base, path):
    # GitHub-managed workflows do not have a repository workflow file.
    if not path.startswith(".github/workflows/"):
        return None
    try:
        document = api(f"{base}/contents/{quote(path)}")
    except ApiError as exc:
        # GitHub retains workflow records after their default-branch file disappears.
        if exc.status == 404:
            return None
        raise
    content = document.get("content")
    if not isinstance(content, str) or not content.strip():
        return None
    workflow = yaml.load(base64.b64decode(content), Loader=yaml.BaseLoader)
    if not isinstance(workflow, dict):
        return None
    triggers = workflow.get("on", {})
    return (
        "schedule" in triggers
        if isinstance(triggers, (dict, list))
        else triggers == "schedule"
    )


def recent_runs(base, now):
    counts = Counter()
    # Unfiltered runs are newest first and avoid GitHub's filtered-search 1,000-run cap.
    cutoff = now - timedelta(days=7)
    seen = set()
    page = 1
    while True:
        batch = api(f"{base}/actions/runs?per_page=100&page={page}")["workflow_runs"]
        for run in batch:
            created = datetime.fromisoformat(run["created_at"])
            if created < cutoff:
                return counts
            if run["id"] not in seen and created <= now:
                counts[
                    (run["event"], (run["actor"] or {}).get("login", "(unknown)"))
                ] += 1
                seen.add(run["id"])
        if len(batch) < 100:
            return counts
        page += 1


def inspect_repo(repo, sunsets, now):
    name = repo["name"]
    base = f"repos/{OWNER}/{name}"
    usage = api(f"{base}/actions/cache/usage")
    size = usage["active_caches_size_in_bytes"]
    try:
        reported = api(f"{base}/actions/cache/storage-limit")["max_cache_size_gb"]
        note = "repository API"
    except ApiError as exc:
        if exc.status != 402:
            raise
        reported = None
        note = f"{LIMIT_NOTE}; using GitHub's 10 GB default for the over-90% finding"
    effective = 10 if reported is None else reported
    closed = []
    states = {}
    for cache in rows(f"{base}/actions/caches", "actions_caches"):
        match = PR_REF.fullmatch(cache["ref"])
        if match:
            number = int(match[1])
            if number not in states:
                states[number] = api(f"{base}/pulls/{number}")["state"]
            if states[number] == "closed":
                closed.append(
                    dict(
                        id=cache["id"],
                        ref=cache["ref"],
                        pull_request=number,
                        size_bytes=cache["size_in_bytes"],
                    )
                )
    workflows = [
        dict(
            name=w["name"], path=w["path"], scheduled=workflow_schedule(base, w["path"])
        )
        for w in rows(f"{base}/actions/workflows", "workflows")
        if w["state"] == "active"
    ]
    counts = recent_runs(base, now)
    findings = []
    if name in sunsets and not repo["archived"]:
        findings.append("sunset-unarchived")
    if size * 10 > effective * 1024**3 * 9:
        findings.append("cache-over-90-percent")
    if closed:
        findings.append("closed-pr-caches")
    pushed = repo["pushed_at"]
    if (
        pushed
        and datetime.fromisoformat(pushed) <= now - timedelta(days=30)
        and any(w["scheduled"] for w in workflows)
    ):
        findings.append("inactive-schedule")
    statuses = {
        s: api(f"{base}/actions/runs?status={s}&per_page=1")["total_count"]
        for s in ("queued", "in_progress")
    }
    return AuditRepository.model_validate(
        dict(
            name=name,
            archived=repo["archived"],
            pushed_at=pushed,
            cache_bytes=size,
            cache_count=usage["active_caches_count"],
            reported_limit_gb=reported,
            effective_limit_gb=effective,
            limit_note=note,
            closed_pr_caches=closed,
            active_workflows=workflows,
            findings=findings,
            recent_runs=[
                dict(event=e, actor=a, count=n) for (e, a), n in sorted(counts.items())
            ],
            **statuses,
        )
    )


def collect():
    now = datetime.now(UTC)
    sunsets = sunset_names()
    org = f"orgs/{OWNER}"
    total = api(f"{org}/actions/cache/usage")["total_active_caches_size_in_bytes"]
    runners = [
        {k: r[k] for k in ("name", "status", "busy")}
        for r in rows(f"{org}/actions/runners", "runners")
    ]
    repos = rows(f"{org}/repos")
    records, errors = [], []
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [(r["name"], pool.submit(inspect_repo, r, sunsets, now)) for r in repos]
        for name, job in jobs:
            try:
                records.append(job.result())
            except (
                RuntimeError,
                ValueError,
                KeyError,
                OSError,
                subprocess.SubprocessError,
                yaml.YAMLError,
            ) as exc:
                errors.append(
                    dict(code="collection-failed", scope=name, message=str(exc))
                )
    stamp, ns = now_ns_pair(utc=True)
    return ActionsAuditSnapshot.model_validate(
        dict(
            timestamp=stamp,
            timestamp_unix_ns=ns,
            organization=OWNER,
            total_cache_bytes=total,
            runners=runners,
            repositories=records,
            errors=errors,
            returns=[dict(code="partial" if errors else "ok")],
        )
    )


def prune(snapshot):
    if snapshot.errors:
        return snapshot
    for repo in snapshot.repositories:
        for cache in repo.closed_pr_caches:
            base = f"repos/{OWNER}/{repo.name}"
            match = PR_REF.fullmatch(cache.ref)
            try:
                if not match or int(match[1]) != cache.pull_request:
                    raise ValueError(f"Unexpected cache ref {cache.ref}")
                if api(f"{base}/pulls/{cache.pull_request}")["state"] == "closed":
                    sys.stderr.write(
                        f"Deleting {repo.name} cache {cache.id} ({cache.ref})\n"
                    )
                    api(f"{base}/actions/caches/{cache.id}", delete=True)
            except (
                RuntimeError,
                ValueError,
                KeyError,
                OSError,
                subprocess.SubprocessError,
            ) as exc:
                error = AuditError(
                    code=Code.PRUNE_FAILED,
                    scope=f"{repo.name}/cache/{cache.id}",
                    message=str(exc),
                )
                return snapshot.model_copy(
                    update={
                        "errors": [error],
                        "returns": [AuditReturn(code=Code1.PARTIAL)],
                    }
                )
    return snapshot


def render(snapshot, check):
    if not check:
        sys.stdout.write(
            f"{snapshot.organization}: {snapshot.total_cache_bytes} cache bytes\n"
        )
        for runner in snapshot.runners:
            sys.stdout.write(
                f"runner {runner.name}: {runner.status}, busy={runner.busy}\n"
            )
    for repo in snapshot.repositories:
        if not check:
            sys.stdout.write(
                f"{repo.name}: archived={repo.archived} pushed={repo.pushed_at} caches={repo.cache_count} bytes={repo.cache_bytes} limit={repo.effective_limit_gb} GB ({repo.limit_note}) queued={repo.queued} in_progress={repo.in_progress}\n"
            )
            for w in repo.active_workflows:
                sys.stdout.write(
                    f"  workflow {w.name} ({w.path}), scheduled={w.scheduled}\n"
                )
            for r in repo.recent_runs:
                sys.stdout.write(
                    f"  runs over 7 days: {r.event} by {r.actor}: {r.count}\n"
                )
            for c in repo.closed_pr_caches:
                sys.stdout.write(
                    f"  would delete cache {c.id} ({c.ref}, {c.size_bytes} bytes)\n"
                )
        for finding in repo.findings:
            sys.stdout.write(
                f"WARN {repo.name}: {finding}"
                + (
                    f" ({repo.limit_note})"
                    if finding == "cache-over-90-percent"
                    else ""
                )
                + "\n"
            )
    for err in snapshot.errors:
        sys.stdout.write(f"WARN {err.scope}: {err.message}\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    modes = parser.add_mutually_exclusive_group()
    for flag in ("--check", "--weekly", "--prune-closed-pr-caches"):
        modes.add_argument(flag, action="store_true")
    args = parser.parse_args()
    snapshot_path = STATE / "weekly.json"
    try:
        if args.check:
            snapshot = ActionsAuditSnapshot.model_validate_json(
                snapshot_path.read_bytes()
            )
            stamp = datetime.strptime(snapshot.timestamp[:15], "%Y%m%dT%H%M%S").replace(
                tzinfo=UTC
            )
            if datetime.now(UTC) - stamp > timedelta(days=8):
                sys.stderr.write(
                    f"WARN weekly Actions audit is stale ({snapshot.timestamp})\n"
                )
        else:
            STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
            configure_logging(jsonl_path=STATE / "audit.jsonl")
            snapshot = collect()
            get_logger("actions_audit").info(
                "snapshot",
                repositories=len(snapshot.repositories),
                errors=len(snapshot.errors),
            )
        if args.weekly:
            with tempfile.NamedTemporaryFile(dir=STATE, delete=False) as stream:
                stream.write(snapshot.model_dump_json().encode())
            os.replace(stream.name, snapshot_path)
        if args.prune_closed_pr_caches:
            snapshot = prune(snapshot)
        if args.json:
            sys.stdout.write(snapshot.model_dump_json() + "\n")
        else:
            render(snapshot, args.check)
        return int(bool(snapshot.errors) and not args.check)
    except (
        RuntimeError,
        ValueError,
        OSError,
        KeyError,
        subprocess.SubprocessError,
    ) as exc:
        sys.stderr.write(f"WARN Actions audit unavailable: {exc}\n")
        return 0 if args.check else 1


if __name__ == "__main__":
    sys.exit(main())
