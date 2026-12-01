#!/usr/bin/env python3
"""Print the open pull request URL whose head is the commit a workflow run built.

Prints one URL on stdout when the run belongs to an open pull request on
github.com, and nothing otherwise. The reason is always written to stderr so the
caller can report which watch mode applies. Exit status is 0 for both answers and
64 for bad arguments.

`gh run view --json` has no pull-request field, so this reads the run through the
REST API (`pull_requests`, empty for fork and push runs) and falls back to the
pull requests that contain the run's head commit.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any, Callable
from urllib.parse import urlsplit

GITHUB_HOST = "github.com"


def gh(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["gh", *arguments],
        check=False,
        capture_output=True,
        text=True,
    )


def gh_json(host: str, endpoint: str) -> tuple[Any | None, str]:
    """Read one REST endpoint. Returns (data, error); error is empty on success."""
    result = gh("api", "--hostname", host, endpoint)
    if result.returncode != 0:
        detail = (result.stderr.strip().splitlines() or ["no output"])[-1]
        return None, f"{endpoint}: {detail}"
    try:
        return json.loads(result.stdout), ""
    except json.JSONDecodeError:
        return None, f"{endpoint}: response is not JSON"


def split_repo(value: str) -> tuple[str, str]:
    """Return (host, OWNER/REPO) for `[HOST/]OWNER/REPO`."""
    parts = value.split("/")
    if len(parts) == 3:
        return parts[0], "/".join(parts[1:])
    return GITHUB_HOST, value


def same_repo_pull(pull: dict[str, Any], name: str, head_sha: str) -> bool:
    """True for an open pull request in `name` whose head is `head_sha` on that same repository."""
    if pull.get("state") != "open":
        return False
    head = pull.get("head") or {}
    if head.get("sha") != head_sha:
        return False
    wanted = name.lower()
    base_repo = ((pull.get("base") or {}).get("repo") or {}).get("full_name", "")
    head_repo = (head.get("repo") or {}).get("full_name", "")
    return base_repo.lower() == wanted and head_repo.lower() == wanted


def select_pull_request(
    run: dict[str, Any],
    commit_pulls: Callable[[], tuple[list[dict[str, Any]], str]],
    fetch_pull: Callable[[int], tuple[dict[str, Any] | None, str]],
    name: str,
) -> tuple[str | None, str]:
    """Pick the open same-repository pull request whose head is the run's head commit.

    Fork pull requests are skipped: event streams for them need a different token scope
    and their runs are not in the base repository. Returns (html_url or None, reason).
    """
    head_sha = run.get("head_sha")
    if not head_sha:
        return None, "run has no head_sha"
    event = run.get("event", "")

    problems: list[str] = []
    candidates: dict[int, dict[str, Any]] = {}
    for stub in run.get("pull_requests") or []:
        number = stub.get("number")
        if isinstance(number, int):
            pull, error = fetch_pull(number)
            if pull:
                candidates[number] = pull
            elif error:
                problems.append(error)

    def pick() -> tuple[str | None, str]:
        for number in sorted(candidates):
            pull = candidates[number]
            if not same_repo_pull(pull, name, head_sha):
                continue
            url = pull.get("html_url")
            if isinstance(url, str) and url:
                return url, f"open pull request #{number} has head {head_sha[:12]}"
        return None, ""

    url, reason = pick()
    if url:
        return url, reason
    # A stale or foreign stub on the run must not hide the PR that really owns the commit.
    pulls, error = commit_pulls()
    if error:
        problems.append(error)
    for pull in pulls:
        number = pull.get("number")
        if isinstance(number, int):
            candidates.setdefault(number, pull)
    url, reason = pick()
    if url:
        return url, reason
    if problems:
        return None, "could not read: " + "; ".join(problems)
    if not candidates:
        return None, f"no pull request found for {event or 'this'} run"
    return (
        None,
        "no open same-repository pull request has the run's head commit as its head",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--repo", help="[HOST/]OWNER/REPO")
    args = parser.parse_args()
    if args.run_id <= 0:
        parser.error("--run-id must be positive")

    if args.repo:
        host, name = split_repo(args.repo)
    else:
        result = gh("repo", "view", "--json", "url", "--jq", ".url")
        if result.returncode != 0:
            print("repository could not be resolved", file=sys.stderr)
            return 0
        try:
            url = urlsplit(result.stdout.strip())
            host = url.hostname or ""
        except ValueError:
            print("invalid repository URL", file=sys.stderr)
            return 0
        name = url.path.strip("/")
        if not host or len(name.split("/")) != 2 or "//" in name:
            print("invalid repository URL", file=sys.stderr)
            return 0
    if host != GITHUB_HOST:
        print(f"event streams are github.com only, not {host}", file=sys.stderr)
        return 0

    run, error = gh_json(host, f"repos/{name}/actions/runs/{args.run_id}")
    if not isinstance(run, dict):
        print(
            f"run could not be read: {error or 'unexpected response'}", file=sys.stderr
        )
        return 0

    def commit_pulls() -> tuple[list[dict[str, Any]], str]:
        value, error = gh_json(
            host, f"repos/{name}/commits/{run.get('head_sha')}/pulls"
        )
        return (value if isinstance(value, list) else []), error

    def fetch_pull(number: int) -> tuple[dict[str, Any] | None, str]:
        value, error = gh_json(host, f"repos/{name}/pulls/{number}")
        return (value if isinstance(value, dict) else None), error

    url, reason = select_pull_request(run, commit_pulls, fetch_pull, name)
    print(reason, file=sys.stderr)
    if url:
        print(url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
