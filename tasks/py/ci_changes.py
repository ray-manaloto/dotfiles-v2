#!/usr/bin/env python3
"""Classify a pull request, merge group or push for .github/workflows/ci.yml.

Writes GitHub step outputs: ``docs_only`` (every changed path is documentation, so the
heavy jobs are skipped), ``image`` (a path the image build or the compose validation consumes
changed) and ``reason``. Only a conclusive diff sets ``classified=true``, allowing a main push
to look for prior queue checks. Any doubt (unknown event, no base, git failure, empty diff,
unknown image inputs) fails open: everything runs. Stdlib only (Python 3.9 syntax) so the bare
runner python works.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from image_inputs import copy_sources, covers

# Agent instructions change what agents do, so an edit to them runs the full checks like code.
INSTRUCTION_MARKDOWN = ("AGENTS.md", "SKILL.md", "CLAUDE.md", "REVIEW.md")

# Any edit to the classifier or workflow itself forces a full run.
FULL_RUN_TRIGGERS = (
    ".github/workflows/ci.yml",
    "tasks/py/ci_changes.py",
    "tasks/py/image_inputs.py",
)

# Added Markdown link/URL patterns on root *.md files that require CI link checks (lychee).
LINK_RE = re.compile(
    r"\]\(|https?://|http|://|mailto:|\]:|(?:href|src)\s*=",
    re.IGNORECASE,
)
# A line that opens a link destination continued on the next line: `[text](` or `[ref]:`.
# An added line right after one is a destination even though it matches nothing above.
OPEN_DEST_RE = re.compile(r"\]\(\s*$|\]:\s*$")
DIFF_PATH_CHUNK_SIZE = 200

# The Dockerfile whose COPY/ADD lines define what the image build reads.
DOCKERFILE = "docker/ubuntu/Dockerfile"

# Image triggers that are not COPY sources. The COPY sources are derived from DOCKERFILE by
# `image_inputs.copy_sources`, the parser lock-step sync (`lockstep_sync.image_inputs`) uses too,
# so CI, lock-step and the Dockerfile cannot drift (tests/test_ci_changes.py pins the two sets).
# A prefix ends in "/". Each entry states why the image build or compose validation reads it.
EXTRA_IMAGE_TRIGGERS = (
    # The Dockerfile itself and its siblings, the compose files, start scripts and CUDA config.
    "docker/",
    # Filters the build context: it decides which files the COPY lines can see.
    ".dockerignore",
    # Defines the Image Build and compose jobs, so any edit must prove them.
    ".github/workflows/ci.yml",
    # The classifier and the Dockerfile parser it imports decide whether the image builds.
    "tasks/py/ci_changes.py",
    "tasks/py/image_inputs.py",
    # Reads the build resources the image jobs record.
    "tasks/py/ci_image_resource_trace.py",
)


def image_triggers(root: str | Path = ".") -> tuple[str, ...] | None:
    """The paths whose change runs Image Build: the Dockerfile's COPY sources plus the extras.

    None when the Dockerfile cannot be read or its COPY set cannot be proven; callers fail open.
    """
    try:
        recipe = (Path(root) / DOCKERFILE).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    sources = copy_sources(recipe)
    if sources is None:
        return None
    return tuple(dict.fromkeys((*EXTRA_IMAGE_TRIGGERS, *sources)))


def is_docs(path: str) -> bool:
    if os.path.basename(path) in INSTRUCTION_MARKDOWN:
        return False
    return path.startswith("docs/") or path.endswith(".md")


def is_light_docs(path: str) -> bool:
    """A root-level *.md (ROADMAP.md): no hk, pytest or blocking doctor check reads it
    (only the warn-only roadmap-drift reads ROADMAP.md).
    Accepted gaps: CI-side typos, rumdl and betterleaks on a root *.md edit rely on the local
    pre-commit and pre-push hooks; added links and deleted pages still force the full run (lychee).

    Narrower than is_docs on purpose: docs/** is scanned by hk steps (isolated-import-lint,
    decisions-log) and doctor checks, and markdown under .github/, unix/home/** and tasks/**
    feeds prompts, dotfiles and tests. AGENTS.md, SKILL.md, CLAUDE.md and REVIEW.md are never docs.
    """
    return is_docs(path) and "/" not in path and path.endswith(".md")


def is_image_trigger(path: str, triggers: tuple[str, ...] | None = None) -> bool:
    """True when ``path`` is, or lies under, a trigger. ``triggers`` defaults to the derived set."""
    if triggers is None:
        triggers = image_triggers()
    if triggers is None:  # unreadable Dockerfile: assume everything is an input
        return True
    return any(covers(t, path) for t in triggers)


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


def diff_deletes_files(base: str) -> bool:
    """Return True if the diff removes a file: an unchanged page may still link to it."""
    return bool(
        subprocess.run(
            [
                "git",
                "diff",
                "--name-only",
                "--no-renames",
                "--diff-filter=D",
                base,
                "HEAD",
            ],
            check=True,
            capture_output=True,
        ).stdout
    )


def classify(
    paths: list[str], *, base: str | None = None, root: str | Path = "."
) -> dict[str, object]:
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
    triggers = image_triggers(root)
    # Unknown inputs come before the docs decision: a root *.md may be read by a recipe this
    # parser cannot prove, and the link and deletion readers must not select a lighter path.
    # Unclassified, so a main push cannot reuse prior queue checks (#1207).
    if triggers is None:
        return {
            "docs_only": False,
            "image": True,
            "reason": f"cannot derive image inputs from {DOCKERFILE}, running everything",
        }
    # A root *.md the Dockerfile COPYs is an image input before it is documentation.
    reads_image = any(is_image_trigger(p, triggers) for p in paths)
    docs_only = all(is_light_docs(p) for p in paths) and not reads_image
    if docs_only and base is not None and diff_adds_links(base, paths):
        return {
            "classified": True,
            "docs_only": False,
            "image": False,
            "reason": f"{len(paths)} root markdown file(s) with added links/URLs",
        }
    if docs_only and base is not None and diff_deletes_files(base):
        return {
            "classified": True,
            "docs_only": False,
            "image": False,
            "reason": f"{len(paths)} root markdown file(s), at least one deleted",
        }
    image = (not docs_only) and reads_image
    return {
        "classified": True,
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
    if args.event in ("pull_request", "merge_group", "push") and args.base.strip("0"):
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
