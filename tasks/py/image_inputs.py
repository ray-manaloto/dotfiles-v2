"""The files a Dockerfile's COPY/ADD lines read: one parser for CI path gating and lock-step sync.

Shared by `ci_changes.py` (the CI "Changes" job decides whether Image Build runs) and
`lockstep_sync.py` (`image_inputs()` decides whether a merge needs an image rebuild). Both derive
the build inputs from the Dockerfile itself, so they cannot drift from it or from each other.
Stdlib only (Python 3.9 syntax): the bare CI runner python imports it.
"""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path


def _stage_bind(mount: str, stages: set[str]) -> bool:
    """A bind mount of an earlier stage of the same recipe (G26's digest-pinned apt mirror).

    That stage's content is fixed by the recipe's own FROM line (an image pinned by digest), and
    the recipe is already an input, so the mount adds no input of its own. A bind from the build
    context, or from a stage not defined above, stays unknown.
    """
    opts = dict(opt.split("=", 1) for opt in mount.split(",") if "=" in opt)
    return opts.get("type") == "bind" and opts.get("from", "") in stages


def copy_sources(recipe: str) -> list[str] | None:
    """Return the repo-root COPY/ADD sources of ``recipe``, or None when they cannot be proven.

    Unknown flags, ambiguous continuations, escape directives, ONBUILD, context mounts and
    unproven sources all mean callers must assume everything is an input and build.
    """
    # Joining past a comment or an escaped backslash can hide the next ONBUILD.
    # A comment inside a continued RUN can also hide a context mount.
    continued = False
    for raw in recipe.splitlines():
        if raw.endswith("\\\\"):
            return None
        if (continued or raw.endswith("\\")) and raw.lstrip().startswith("#"):
            return None
        continued = raw.endswith("\\")

    sources: list[str] = []
    stages: set[str] = set()
    for line in recipe.replace("\\\n", " ").splitlines():
        line = line.strip()
        if re.match(r"#\s*escape\s*=", line, re.I):
            return None
        if not line or line.startswith("#"):
            continue
        fields = line.split(None, 1)
        op = fields[0].upper()
        rest = fields[1] if len(fields) == 2 else ""
        if op == "ONBUILD":
            # A build using this stage as its base can COPY from its own context (#466).
            return None
        if op == "FROM":
            stages.update(re.findall(r"\s+AS\s+(\S+)$", rest, re.I))
        if op == "RUN" and any(
            not mount.startswith("type=cache,") and not _stage_bind(mount, stages)
            for mount in re.findall(r"--mount=(\S+)", rest)
        ):
            return None
        if op not in {"COPY", "ADD"}:
            continue
        parsed = copy_operands(rest)
        if parsed is None:
            return None
        flags, inputs = parsed
        stage = ""
        for flag in flags:
            if flag.startswith("--from="):
                stage = flag.removeprefix("--from=")
            elif not flag.startswith(("--chown=", "--chmod=")):
                return None
        if stage and stage in stages:
            continue
        if stage:
            return None
        for source in inputs:
            if (
                not re.fullmatch(r"[\w./ -]+", source)
                or ".." in Path(source).parts
                or source.startswith("/")
                or source.rstrip("/") in {"", "."}
                or source.startswith("./")
            ):
                return None
            sources.append(source)
    return sources


def copy_operands(rest: str) -> tuple[list[str], list[str]] | None:
    """Split a COPY/ADD tail into flags and sources, leaving input policy to each caller."""
    flags = []
    while rest.startswith("--"):
        parts = rest.split(None, 1)
        if len(parts) != 2:
            return None
        flag, rest = parts
        flags.append(flag)
    try:
        # The shell form can start with a character-class glob like [ab]*.
        args = json.loads(rest) if re.match(r'\[\s*"', rest) else shlex.split(rest)
    except ValueError:
        return None
    if (
        not isinstance(args, list)
        or len(args) < 2
        or not all(isinstance(s, str) for s in args)
    ):
        return None
    return flags, args[:-1]


def covers(source: str, path: str) -> bool:
    """True when ``path`` is ``source`` or lies under it (a COPY source may be a file or a directory)."""
    base = source.rstrip("/")
    return path == base or path.startswith(base + "/")
