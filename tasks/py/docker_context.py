"""Check tracked literal COPY/ADD inputs without requiring a BuildKit builder in doctor."""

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
DIRECTIVE = re.compile(r"#\s*(syntax|check|escape)\s*=\s*(.+)", re.I)
type Rule = tuple[bool, re.Pattern[str]]


def _glob(pattern: str) -> re.Pattern[str]:
    """Match Moby patternmatcher on POSIX, including its leading ** suffix match."""
    if re.fullmatch(r"\*\*(?!/)[^\\*?\[\]]*", pattern):
        return re.compile(".*" + re.escape(pattern[2:]))
    parts = []
    for item in re.finditer(r"\\.|\*\*/?|\[(?:\\.|[^\]\\])+\]|.", pattern):
        token = item[0]
        if token.startswith("**"):
            parts.append(".*" if item.end() == len(pattern) else "(?:.*/)?")
        elif token.startswith("[") and token.endswith("]"):
            parts.append(token)  # [^x] negates, [!x] matches either character.
        else:
            parts.append({"*": "[^/]*", "?": "[^/]"}.get(token, re.escape(token[-1])))
    return re.compile("".join(parts))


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
        rules.append((allow, _glob(pattern)))
    return rules


def admitted(name: str, rules: list[Rule]) -> bool:
    path = PurePosixPath(name)
    candidates = [str(p) for p in (path, *path.parents) if p.parts]
    for allow, pattern in reversed(rules):
        if any(pattern.fullmatch(candidate) for candidate in candidates):
            return allow
    return True


# Skip quoted text, escaped characters and arithmetic before matching heredoc words.
HEREDOC = re.compile(
    r"""\\.|'[^']*'|"(?:\\.|[^"\\])*"|\$\(\(.*?\)\)|(?<!\S)\d*<<(-?)(['"]?)([\w.-]+)\2(?=\s|$)"""
)


def sources(text: str) -> Iterator[str]:
    """Parse each instruction independently so a generated input cannot hide a later COPY."""
    escape = "\\"
    recipe = text.removeprefix("\ufeff").splitlines()
    for line in recipe:
        if not (directive := DIRECTIVE.fullmatch(line.strip())):
            break
        if directive[1].lower() == "escape":
            escape = directive[2]
            break
    lines = iter(recipe)
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        line = line.rstrip(" \t")
        while line.endswith(escape) and not line.endswith(escape * 2):
            tail = next(
                (s for s in lines if s.strip() and not s.lstrip().startswith("#")), ""
            )
            line = line[:-1] + tail.rstrip(" \t")
        op = re.fullmatch(r"\s*(RUN|COPY|ADD)(?:\s+|$)(.*)", line, re.I)
        if not op:
            continue
        # Skip heredoc bodies, which can contain arbitrary instruction-like text.
        for chomp, _, marker in HEREDOC.findall(line) if "<<" in line else ():
            if marker and not any(
                (s.lstrip("\t") if chomp else s) == marker for s in lines
            ):
                raise ValueError(f"unterminated heredoc {marker}")
        if op[1].upper() == "RUN":
            continue
        if not (parsed := copy_operands(op[2])):
            raise ValueError(f"cannot parse {op[1]} operands")
        flags, inputs = parsed
        if any(flag.startswith("--from=") for flag in flags):
            continue
        for source in inputs:
            # Generated, remote, wildcard and inline inputs need a real build.
            if re.search(r"[$*?\[]|^<<|://|^git@", source):
                continue
            if path := posixpath.normpath("/" + source).lstrip("/"):
                yield path


def check(root: Path, files: set[str]) -> list[str]:
    errors = []
    checked = False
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
        checked = True
        try:
            rules = patterns((root / ignore).read_text(encoding="utf-8"))
            inputs = list(sources((root / name).read_text(encoding="utf-8")))
        except (ValueError, re.PatternError) as error:
            errors.append(f"{name} ({ignore}): {error}")
            continue
        for source in inputs:
            # Even a directory excluded by * can contain explicitly admitted files.
            matches = (
                [source]
                if source in files
                else [f for f in files if f.startswith(source + "/")]
            )
            # A recipe alone cannot establish the location of a staged or generated context.
            if matches and not any(admitted(f, rules) for f in matches):
                errors.append(f"{name}: {source} excluded by {ignore}")
    return errors if checked else ["No tracked recipe with an applicable .dockerignore"]


def main() -> int:
    # A hook's GIT_DIR can make a nested canary look like the whole worktree.
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(key, None)
    try:
        names = subprocess.check_output(
            ["git", "ls-files", "-z"], env=env, text=True, timeout=10
        )
    except subprocess.TimeoutExpired:
        sys.stderr.write("docker-context: git ls-files timed out\n")
        return 1
    errors = check(Path.cwd(), set(names.split("\0")) - {""})
    for error in errors:
        sys.stdout.write(error + "\n")
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
