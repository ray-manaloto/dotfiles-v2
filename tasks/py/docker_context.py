"""Check literal COPY/ADD inputs of tracked recipes built from the repository root."""

from __future__ import annotations

import glob
import os
import posixpath
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
from image_inputs import copy_operands

RECIPE = re.compile(
    r"(?:dockerfile|containerfile)(?:\..+)?|.+\.(?:dockerfile|containerfile)", re.I
)
type Rule = tuple[bool, re.Pattern[str]]


def patterns(text: str) -> list[Rule]:
    """Compile root-relative Docker globs. A later match supersedes earlier ones."""
    rules = []
    for raw in text.removeprefix("\ufeff").splitlines():
        if raw.startswith("#") or not (line := raw.strip()):
            continue
        allow = line.startswith("!")
        pattern = posixpath.normpath(line.removeprefix("!").strip()).lstrip("/")
        if pattern in {"", "."}:
            continue
        regex = glob.translate(pattern, recursive=True, include_hidden=True, seps="/")
        rules.append((allow, re.compile(regex)))
    return rules


def admitted(name: str, rules: list[Rule]) -> bool:
    path = PurePosixPath(name)
    candidates = [name, *(str(p) for p in path.parents if p != PurePosixPath("."))]
    for allow, pattern in reversed(rules):
        if any(pattern.fullmatch(candidate) for candidate in candidates):
            return allow
    return True


def sources(text: str) -> Iterator[str]:
    """Parse each instruction independently so a generated input cannot hide a later COPY."""
    directive = re.search(r"(?im)^#\s*escape\s*=\s*([\\`])\s*$", text)
    escape = directive[1] if directive else "\\"
    lines = iter(text.splitlines())
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        while line.endswith(escape) and not line.endswith(escape * 2):
            tail = next(
                (s for s in lines if s.strip() and not s.lstrip().startswith("#")), ""
            )
            line = line[:-1] + tail
        if not re.match(r"\s*(?:RUN|COPY|ADD)\s", line, re.I):
            continue
        # Skip heredoc bodies, which can contain arbitrary instruction-like text.
        for _, marker in re.findall(r"""\s<<-?(['"]?)([\w.-]+)\1(?=\s|$)""", line):
            for body in lines:
                if body.lstrip("\t") == marker:
                    break
        op = re.match(r"\s*(?:COPY|ADD)\s+(.+)", line, re.I)
        if not op or not (parsed := copy_operands(op[1])):
            continue
        flags, inputs = parsed
        if any(flag.startswith("--from=") for flag in flags):
            continue
        for source in inputs:
            # Generated, remote, wildcard and inline inputs need a real build.
            if re.search(r"[$*?\[]|^<<|://|^git@", source):
                continue
            path = posixpath.normpath("/" + source).lstrip("/")
            if path:
                yield path


def check(root: Path, files: set[str]) -> list[str]:
    errors = []
    for name in sorted(files):
        if name.startswith("tests/fixtures/") or name.endswith(
            (".dockerignore", ".md")
        ):
            continue
        if not RECIPE.fullmatch(posixpath.basename(name)):
            continue
        override = name + ".dockerignore"
        ignore = override if override in files else ".dockerignore"
        if ignore not in files:
            continue
        rules = patterns((root / ignore).read_text(encoding="utf-8"))
        for source in sources((root / name).read_text(encoding="utf-8")):
            # Even a directory excluded by * can contain explicitly admitted files.
            matches = (
                [source]
                if source in files
                else [f for f in files if f.startswith(source + "/")]
            )
            # A recipe alone cannot establish the location of a staged or generated context.
            if matches and not any(admitted(f, rules) for f in matches):
                errors.append(f"{name}: {source} excluded by {ignore}")
    return errors


def main() -> int:
    # A hook's GIT_DIR can make a nested canary look like the whole worktree.
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(key, None)
    names = subprocess.check_output(["git", "ls-files", "-z"], env=env, text=True)
    errors = check(Path.cwd(), set(names.split("\0")))
    for error in errors:
        sys.stdout.write(error + "\n")
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
