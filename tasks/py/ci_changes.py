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
import subprocess
import sys

# Agent-instruction markdown is still reviewed; mirrors `paths:` in openai-pr-review.yml and
# openai_ignores() in pr_finish.py (tests/test_ci_changes.py pins all three together).
REVIEWED_MARKDOWN = ("AGENTS.md", "SKILL.md", "CLAUDE.md")

# Paths the Docker build context and the compose validation consume: the Dockerfile and its
# context allowlist (.dockerignore: docker/ubuntu/Dockerfile + unix/home/.config/mise/**),
# every compose file and sibling config under docker/, and this workflow. A prefix ends in "/".
IMAGE_TRIGGERS = (
    "docker/",
    "unix/home/.config/mise/",
    ".dockerignore",
    ".github/workflows/ci.yml",
    "tasks/py/ci_changes.py",
)


def is_docs(path: str) -> bool:
    if os.path.basename(path) in REVIEWED_MARKDOWN:
        return False
    return path.startswith("docs/") or path.endswith(".md")


# Docs that checks and tests still read (decisions log, shipping protocol): CI keeps gating them.
CHECKED_DOCS = (
    "docs/decisions/",
    "docs/pr-shipping-protocol.md",
    "docs/mise-services.md",
)


def is_light_docs(path: str) -> bool:
    """Docs no hk/doctor/pytest check or tool reads: safe to skip the heavy jobs for.

    Narrower than is_docs: only a root-level *.md (ROADMAP.md) or docs/**/*.md. Markdown elsewhere
    (.github/, unix/home/**, tasks/**) is consumed by prompts, dotfiles and doctor checks.
    """
    if not is_docs(path) or path.startswith(CHECKED_DOCS):
        return False
    return ("/" not in path and path.endswith(".md")) or (
        path.startswith("docs/") and path.endswith(".md")
    )


def is_image_trigger(path: str) -> bool:
    return any(
        path == t or (t.endswith("/") and path.startswith(t)) for t in IMAGE_TRIGGERS
    )


def classify(paths: list) -> dict:
    paths = [p for p in paths if p]
    if not paths:
        return {
            "docs_only": False,
            "image": True,
            "reason": "empty diff, running everything",
        }
    docs_only = all(is_light_docs(p) for p in paths)
    image = (not docs_only) and any(is_image_trigger(p) for p in paths)
    return {
        "docs_only": docs_only,
        "image": image,
        "reason": f"{len(paths)} changed path(s)",
    }


def changed_paths(base: str) -> list:
    out = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return out.split("\0")


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--event", default="")
    ap.add_argument("--base", default="")
    args = ap.parse_args(argv)
    result = {
        "docs_only": False,
        "image": True,
        "reason": f"event {args.event!r}: running everything",
    }
    if args.event in ("pull_request", "push") and args.base.strip("0"):
        try:
            result = classify(changed_paths(args.base))
        except (subprocess.CalledProcessError, OSError) as exc:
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
