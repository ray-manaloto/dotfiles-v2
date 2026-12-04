#!/usr/bin/env python3
"""Classify a pull request or push for .github/workflows/ci.yml path gating.

Writes three GitHub step outputs: ``docs_only`` (every changed path is documentation, so the
heavy jobs are skipped), ``image`` (a path the image build or the compose validation consumes
changed) and ``reason``. Any doubt (unknown event, no base, git failure, empty diff) fails
open: everything runs. Stdlib only (Python 3.9 syntax) so the bare runner python works.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys

# Agent-instruction markdown is still reviewed; mirrors `paths:` in openai-pr-review.yml and
# openai_ignores() in pr_finish.py (tests/test_ci_changes.py pins all three together).
REVIEWED_MARKDOWN = ("AGENTS.md", "SKILL.md", "CLAUDE.md")

# Any edit to the classifier or workflow itself forces a full run.
FULL_RUN_TRIGGERS = (".github/workflows/ci.yml", "tasks/py/ci_changes.py")

# Added Markdown link/URL patterns on root *.md files that require CI link checks (lychee).
LINK_RE = re.compile(
    r"\]\(|https?://|http|://|mailto:|\]:|(?:href|src)\s*=",
    re.IGNORECASE,
)
# A line that opens a link destination continued on the next line: `[text](` or `[ref]:`.
# An added line right after one is a destination even though it matches nothing above.
OPEN_DEST_RE = re.compile(r"\]\(\s*$|\]:\s*$")
DIFF_PATH_CHUNK_SIZE = 200

# Paths the Docker build context and the compose validation consume: the Dockerfile and its
# context allowlist (.dockerignore: docker/ubuntu/Dockerfile + unix/home/.config/mise/**),
# every compose file and sibling config under docker/, and this workflow. A prefix ends in "/".
IMAGE_TRIGGERS = (
    "docker/",
    "unix/home/.config/mise/",
    ".github/scripts/buildkit-cache-mount-budget.sh",
    ".dockerignore",
    ".github/workflows/ci.yml",
    "tasks/py/ci_changes.py",
    "tasks/py/ci_image_resource_trace.py",
)


def is_docs(path: str) -> bool:
    if os.path.basename(path) in REVIEWED_MARKDOWN:
        return False
    return path.startswith("docs/") or path.endswith(".md")


def is_light_docs(path: str) -> bool:
    """A root-level *.md (ROADMAP.md): no hk, pytest or blocking doctor check reads it
    (only the warn-only roadmap-drift reads ROADMAP.md).
    Accepted gaps: CI-side typos, rumdl and betterleaks on a root *.md edit rely on the local
    pre-commit and pre-push hooks; added links still force the full run (lychee).

    Narrower than is_docs on purpose: docs/** is scanned by hk steps (isolated-import-lint,
    decisions-log) and doctor checks, and markdown under .github/, unix/home/** and tasks/**
    feeds prompts, dotfiles and tests. AGENTS.md, SKILL.md and CLAUDE.md are never docs.
    """
    return is_docs(path) and "/" not in path and path.endswith(".md")


def is_image_trigger(path: str) -> bool:
    return any(
        path == t or (t.endswith("/") and path.startswith(t)) for t in IMAGE_TRIGGERS
    )


def diff_adds_links(base: str, paths: list[str]) -> bool:
    """Return True if any added line in ``paths`` contains a link/URL or is binary."""
    for idx in range(0, len(paths), DIFF_PATH_CHUNK_SIZE):
        chunk = paths[idx : idx + DIFF_PATH_CHUNK_SIZE]
        raw = subprocess.run(
            [
                "git",
                "--literal-pathspecs",
                "-c",
                "diff.noprefix=false",
                "diff",
                "-U1",
                "--no-renames",
                "--no-ext-diff",
                "--no-textconv",
                base,
                "HEAD",
                "--",
                *chunk,
            ],
            check=True,
            capture_output=True,
        ).stdout
        in_hunk = False
        prev_new: str | None = None  # previous line of the new file inside this hunk
        # Split on "\n" only: str.splitlines() also breaks on \x0c, U+2028 and friends, which
        # would hide the rest of an added line from the link check.
        for line in raw.decode("utf-8", errors="replace").split("\n"):
            line = line.removesuffix("\r")
            if line.startswith("diff --git "):
                in_hunk = False
                prev_new = None
            elif (
                not in_hunk
                and line.startswith("Binary files ")
                and line.endswith(" differ")
            ):
                return True
            elif line.startswith("@@ "):
                in_hunk = True
                prev_new = None
            elif in_hunk and line[:1] in (" ", "+", "-"):
                text = line[1:]
                if line[0] == "+" and (
                    LINK_RE.search(text)
                    or (prev_new is not None and OPEN_DEST_RE.search(prev_new))
                ):
                    return True
                if line[0] != "-":
                    prev_new = text
    return False


def classify(paths: list[str], *, base: str | None = None) -> dict[str, object]:
    paths = [p for p in paths if p]
    if not paths:
        return {
            "docs_only": False,
            "image": True,
            "reason": "empty diff, running everything",
        }
    if any(p in FULL_RUN_TRIGGERS for p in paths):
        return {
            "docs_only": False,
            "image": True,
            "reason": "classifier or workflow changed, running everything",
        }
    docs_only = all(is_light_docs(p) for p in paths)
    if docs_only and base is not None and diff_adds_links(base, paths):
        return {
            "docs_only": False,
            "image": False,
            "reason": f"{len(paths)} root markdown file(s) with added links/URLs",
        }
    image = (not docs_only) and any(is_image_trigger(p) for p in paths)
    return {
        "docs_only": docs_only,
        "image": image,
        "reason": f"{len(paths)} changed path(s)",
    }


def changed_paths(base: str) -> list[str]:
    out = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return out.split("\0")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--event", default="")
    ap.add_argument("--base", default="")
    args = ap.parse_args(argv)
    result: dict[str, object] = {
        "docs_only": False,
        "image": True,
        "reason": f"event {args.event!r}: running everything",
    }
    if args.event in ("pull_request", "push") and args.base.strip("0"):
        try:
            result = classify(changed_paths(args.base), base=args.base)
        except (subprocess.CalledProcessError, OSError, ValueError) as exc:
            result["reason"] = (
                f"git diff failed ({type(exc).__name__}): running everything"
            )
    lines = [
        f"{k}={str(v).lower() if isinstance(v, bool) else v}" for k, v in result.items()
    ]
    sys.stdout.write("\n".join(lines) + "\n")
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
