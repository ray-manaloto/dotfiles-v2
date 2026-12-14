#!/usr/bin/env python3
"""Owner acceptance: the one record format and predicate for "the owner accepts this, for this exact head".

An acceptance is a pull-request comment by a human account (not a bot) with admin permission on the repository that
carries a line

    OWNER-ACCEPT <kind> <40-hex head sha> [targets=<a,b>] [free text]

`<kind>` names what is accepted (`live-proof`: not-proven live-proof targets; `openai-findings`: open high, critical or
untriaged review findings). The sha binds it to one head, so any new commit needs a new comment. Only the comment's
author and permission are trusted; the admin lookup is injected so the predicate is unit-testable. Stdlib only.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from typing import Any

GH_TIMEOUT_S = int(os.environ.get("LIVE_PROOF_GH_TIMEOUT_S", "60"))

KIND_LIVE_PROOF = "live-proof"
KIND_OPENAI = "openai-findings"
LINE_RE = re.compile(
    r"^[ \t]*OWNER-ACCEPT[ \t]+(?P<kind>[a-z][a-z-]*)[ \t]+(?P<sha>[0-9a-f]{40})\b(?P<rest>[^\n]*)$",
    re.MULTILINE,
)


def parse(body: str) -> list[dict[str, Any]]:
    """Every acceptance line in one comment body: kind, sha, targets (list) and the free text."""
    out: list[dict[str, Any]] = []
    for m in LINE_RE.finditer(body or ""):
        rest = m.group("rest")
        t = re.search(r"\btargets=([A-Za-z0-9_,*:.-]+)", rest)
        out.append(
            {
                "kind": m.group("kind"),
                "sha": m.group("sha"),
                "targets": [x for x in (t.group(1).split(",") if t else []) if x],
                "text": rest.strip(),
            }
        )
    return out


def accepted(
    comments: list[dict[str, Any]],
    kind: str,
    sha: str,
    is_admin: Callable[[str], bool],
) -> list[dict[str, Any]]:
    """Acceptances of `kind` for exactly `sha`, each from a human admin. Bots and non-admins never count."""
    found: list[dict[str, Any]] = []
    for c in comments:
        user = c.get("user") or {}
        login = user.get("login") or ""
        if not login or user.get("type") != "User" or c.get("performed_via_github_app"):
            continue  # a bot, or a comment posted through an App (the agents' identity), never counts
        for rec in parse(c.get("body") or ""):
            if rec["kind"] == kind and rec["sha"] == sha and is_admin(login):
                found.append({**rec, "login": login, "comment_id": c.get("id")})
    return found


def gh_json(args: list[str]) -> Any:
    try:
        proc = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            check=False,
            timeout=GH_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        msg = f"`gh {' '.join(args[:2])}` did not finish within {GH_TIMEOUT_S}s"
        sys.stderr.write(f"live-proof: gate failure: {msg}\n")
        raise OSError(msg) from None
    if proc.returncode:
        raise OSError(proc.stderr.strip()[:200])
    return json.loads(proc.stdout or "null")


def admin_lookup(repo: str) -> Callable[[str], bool]:
    """is_admin(login) from GitHub's collaborator permission, cached; any lookup failure means not admin."""
    cache: dict[str, bool] = {}

    def is_admin(login: str) -> bool:
        if login not in cache:
            try:
                got = gh_json(["api", f"repos/{repo}/collaborators/{login}/permission"])
                cache[login] = (got or {}).get("permission") == "admin"
            except (OSError, ValueError):
                cache[login] = False
        return cache[login]

    return is_admin


def pr_comments(repo: str, pr: int) -> list[dict[str, Any]]:
    pages = (
        gh_json(["api", "--paginate", "--slurp", f"repos/{repo}/issues/{pr}/comments"])
        or []
    )
    return [c for page in pages for c in (page if isinstance(page, list) else [page])]


def lookup(repo: str, pr: int | None, kind: str, sha: str) -> list[dict[str, Any]]:
    """Acceptances for `sha` on PR `pr`; none when there is no PR yet or GitHub cannot be read (never raises)."""
    if pr is None:
        return []
    try:
        return accepted(pr_comments(repo, pr), kind, sha, admin_lookup(repo))
    except (OSError, ValueError):
        return []


def pr_for_sha(repo: str, sha: str) -> int | None:
    """The open pull request whose head is `sha`, or None."""
    try:
        pulls = gh_json(["api", f"repos/{repo}/commits/{sha}/pulls"]) or []
    except (OSError, ValueError):
        return None
    for p in pulls:
        if p.get("state") == "open" and (p.get("head") or {}).get("sha") == sha:
            return int(p["number"])
    return None
