"""When pr:ship's gh adapter (libexec/pr-draft/gh) posts `@graphify review` after a push."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ADAPTER = Path(__file__).resolve().parents[1] / "libexec/pr-draft/gh"
OLD, HEAD = "a" * 40, "b" * 40
FAKE_GH = """#!/usr/bin/env python3
import json, pathlib, sys
here, args = pathlib.Path(__file__).parent, sys.argv[1:]
case = json.loads((here / "case.json").read_text())
if args[:2] == ["pr", "view"]:
    print(json.dumps({k: case["pr"][k] for k in args[-1].split(",")}))
elif args[:2] == ["api", "user"]:
    if not case["person"]:
        sys.exit("Resource not accessible by integration (HTTP 403)")
    print("User")
elif args[:2] == ["pr", "comment"]:
    with (here / "posted").open("a") as log:
        log.write(" ".join(args) + "\\n")
    sys.exit(case["post_exit"])
"""
ASKED = "asked Graphify"


def check(status: str) -> dict:
    return {"name": "Graphify", "status": status}


def review(oid: str) -> dict:
    return {"author": {"login": "graphify-labs"}, "commit": {"oid": oid}}


@pytest.fixture
def view(tmp_path):
    """Run shipkit's `gh pr view` through the adapter; returns (stderr, posted comments)."""
    gh = tmp_path / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    git = tmp_path / "git"
    git.write_text(
        f"#!/bin/sh\n[ \"$2\" = HEAD ] && echo {HEAD} || echo '{tmp_path}'\n"
    )
    git.chmod(0o755)
    env = os.environ | {
        "DOTFILES_DRAFT_GH": str(gh),
        "DOTFILES_DRAFT_GIT": str(git),
        "DOTFILES_DRAFT_HEAD": HEAD,
        "DOTFILES_DRAFT_ADAPTER": str(ADAPTER.parent),
        "DOTFILES_DRAFT_PARENT": str(os.getpid()),
    }

    def run(*, person: bool = True, post_exit: int = 0, **pr) -> tuple[str, list[str]]:
        base = {
            "state": "OPEN",
            "isDraft": False,
            "isCrossRepository": False,
            "headRefOid": HEAD,
            "reviews": [review(OLD)],
            # A status context has no name.
            "statusCheckRollup": [{"context": "ci"}, check("QUEUED")],
        }
        case = {"pr": base | pr, "person": person, "post_exit": post_exit}
        (tmp_path / "case.json").write_text(json.dumps(case))
        args = ["pr", "view", "9", "-R", "o/r", "--json", "state,headRefOid"]
        done = subprocess.run(
            [sys.executable, "-I", "-B", str(ADAPTER), *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        # Whatever happens to the comment, shipkit gets its answer.
        assert done.returncode == 0, done.stderr
        assert json.loads(done.stdout) == {
            "state": case["pr"]["state"],
            "headRefOid": case["pr"]["headRefOid"],
        }
        posted = tmp_path / "posted"
        return done.stderr, posted.read_text().splitlines() if posted.exists() else []

    return run


def test_a_follow_up_push_is_asked_for_once(view):
    # Graphify's check is not there yet right after the push: a later view asks.
    assert view(statusCheckRollup=[]) == ("", [])
    said, posted = view()
    assert ASKED in said
    assert posted == ["pr comment 9 -R o/r --body @graphify review"]
    assert view() == ("", posted)


@pytest.mark.parametrize(
    "pr",
    [
        {"reviews": []},
        {"reviews": [{"author": None, "commit": {"oid": OLD}}]},
        {"reviews": [review(OLD), review(HEAD)]},
        {"statusCheckRollup": [check("IN_PROGRESS")]},
        {"statusCheckRollup": [check("COMPLETED")]},
        {"state": "MERGED"},
        {"headRefOid": OLD},
    ],
    ids=[
        "first review",
        "another reviewer",
        "already reviewed",
        "running",
        "finished",
        "merged",
        "other head",
    ],
)
def test_no_comment_when_graphify_is_not_waiting_on_a_follow_up(view, pr):
    assert view(**pr) == ("", [])


def test_the_agents_app_does_not_ask_and_says_so_once(view):
    said, posted = view(person=False)
    assert "starts by itself" in said and said.count("\n") == 1 and not posted
    assert view(person=False) == ("", [])


def test_a_comment_that_fails_is_one_warning(view):
    said, posted = view(post_exit=1)
    assert "WARNING" in said and ASKED not in said and len(posted) == 1
    assert view(post_exit=1) == ("", posted)


def test_a_pr_that_is_still_a_draft_is_not_asked_for(view):
    # A draft whose head GitHub does not show yet is only read again.
    assert view(isDraft=True, headRefOid=OLD) == ("", [])
