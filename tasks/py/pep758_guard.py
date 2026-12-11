"""Reject PEP 758 unparenthesized multi-except clauses (`except A, B:`).

`except A, B:` parses only on Python >= 3.14. Real lanes run older interpreters
(#759: the gate lane can be 3.13, and macOS `/usr/bin/python3` is 3.9.6), and
`ruff format` rewrites `except (A, B):` back to the 3.14 form in any file whose
ruff target is >= py314. Write the parenthesized tuple instead; it is valid on
every Python.

Scans the files given as arguments, or every tracked Python file (`.py`, or an
extensionless script with a Python shebang) when run without arguments.
Runtime constructs stay 3.9-safe because the hook can run under
`/usr/bin/python3` (#112); the py39 ruff pin and the py39-compat hk step enforce it.
"""

from __future__ import annotations

import io
import subprocess
import sys
import tokenize
from pathlib import Path

_OPEN = "([{"
_CLOSE = ")]}"
Position = tuple[tuple[int, int], tuple[int, int]]


def find_sites(source: str) -> list[Position]:
    """Token positions of unparenthesized multi-except expressions: (open-at, close-at)."""
    sites: list[Position] = []
    tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.type == tokenize.NAME and tok.string == "except":
            j = i + 1
            if (
                j < len(tokens)
                and tokens[j].type == tokenize.OP
                and tokens[j].string == "*"
            ):
                j += 1
            depth = 0
            top_comma = False
            first_expr: tokenize.TokenInfo | None = (
                tokens[j] if j < len(tokens) else None
            )
            while j < len(tokens):
                t = tokens[j]
                if t.type == tokenize.OP:
                    if t.string in _OPEN:
                        depth += 1
                    elif t.string in _CLOSE:
                        depth -= 1
                    elif t.string == "," and depth == 0:
                        top_comma = True
                    elif t.string == ":" and depth == 0:
                        break
                if t.type in (tokenize.NEWLINE, tokenize.ENDMARKER):
                    break
                j += 1
            if (
                top_comma
                and first_expr is not None
                and j < len(tokens)
                and tokens[j].type == tokenize.OP
                and tokens[j].string == ":"
            ):
                sites.append((first_expr.start, tokens[j - 1].end))
            i = j
        i += 1
    return sites


def scan(path: Path) -> list[int]:
    """Line numbers of unparenthesized multi-except sites in `path`."""
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    try:
        sites = find_sites(source)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return []  # ruff owns syntax errors; this guard only judges what tokenizes
    return sorted({start[0] for start, _ in sites})


def is_python(path: Path) -> bool:
    """A `.py` file or an extensionless script with a Python shebang (dotfiles-sanctioned, agent-send)."""
    if path.suffix == ".py":
        return True
    try:
        with path.open("rb") as handle:
            first = handle.readline(200)
    except OSError:
        return False
    return first.startswith(b"#!") and b"python" in first


def tracked_python_files() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], check=True, capture_output=True
    ).stdout
    return [Path(p) for p in out.decode().split("\0") if p and is_python(Path(p))]


def main(argv: list[str]) -> int:
    paths = [Path(a) for a in argv] or tracked_python_files()
    bad = 0
    for path in paths:
        if not is_python(path):
            continue
        for line_no in scan(path):
            bad += 1
            sys.stderr.write(
                f"{path}:{line_no}: pep758: unparenthesized multiple exception types "
                "(`except A, B:`) parse only on Python >= 3.14; write `except (A, B):`\n"
            )
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
