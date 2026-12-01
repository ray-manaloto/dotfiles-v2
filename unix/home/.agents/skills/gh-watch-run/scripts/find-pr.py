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

GITHUB_HOST = "github.com"


def gh(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["gh", *arguments],
        check=False,
        capture_output=True,
        text=True,
    )


def gh_json(*arguments: str) -> Any | None:
    result = gh(*arguments)
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def split_repo(value: str) -> tuple[str, str]:
    """Return (host, OWNER/REPO) for `[HOST/]OWNER/REPO`."""
    parts = value.split("/")
    if len(parts) == 3:
        return parts[0], "/".join(parts[1:])
    return GITHUB_HOST, value


def select_pull_request(
    run: dict[str, Any],
    commit_pulls: Callable[[], list[dict[str, Any]]],
    fetch_pull: Callable[[int], dict[str, Any] | None],
) -> tuple[str | None, str]:
    """Pick the open pull request whose head is the run's head commit.

    Returns (html_url or None, reason).
    """
    head_sha = run.get("head_sha")
    if not head_sha:
        return None, "run has no head_sha"
    event = run.get("event", "")

    candidates: dict[int, dict[str, Any]] = {}
    for stub in run.get("pull_requests") or []:
        number = stub.get("number")
        if isinstance(number, int):
            pull = fetch_pull(number)
            if pull:
                candidates[number] = pull
    if not candidates:
        for pull in commit_pulls():
            number = pull.get("number")
            if isinstance(number, int):
                candidates[number] = pull

    if not candidates:
        return None, f"no pull request found for {event or 'this'} run"
    for number in sorted(candidates):
        pull = candidates[number]
        if pull.get("state") != "open":
            continue
        if (pull.get("head") or {}).get("sha") != head_sha:
            continue
        url = pull.get("html_url")
        if isinstance(url, str) and url:
            return url, f"open pull request #{number} has head {head_sha[:12]}"
    return None, "no open pull request has the run's head commit as its head"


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
        result = gh(
            "repo", "view", "--json", "nameWithOwner,url", "--jq", ".nameWithOwner"
        )
        if result.returncode != 0:
            print("repository could not be resolved", file=sys.stderr)
            return 0
        host, name = GITHUB_HOST, result.stdout.strip()
    if host != GITHUB_HOST:
        print(f"event streams are github.com only, not {host}", file=sys.stderr)
        return 0

    run = gh_json("api", f"repos/{name}/actions/runs/{args.run_id}")
    if not isinstance(run, dict):
        print("run could not be read through the REST API", file=sys.stderr)
        return 0

    def commit_pulls() -> list[dict[str, Any]]:
        value = gh_json("api", f"repos/{name}/commits/{run.get('head_sha')}/pulls")
        return value if isinstance(value, list) else []

    def fetch_pull(number: int) -> dict[str, Any] | None:
        value = gh_json("api", f"repos/{name}/pulls/{number}")
        return value if isinstance(value, dict) else None

    url, reason = select_pull_request(run, commit_pulls, fetch_pull)
    print(reason, file=sys.stderr)
    if url:
        print(url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
