"""local-python-lint: tasks must run mise's python3, never the system /usr/bin/python3.

macOS ships /usr/bin/python3 at 3.9 and containers may lack it, so a task that execs it locally runs a
different interpreter from the one mise pins (pr:finish needs tomllib). Flags a literal `/usr/bin/python3`
command in a task script (shell, or a Python string that starts with it). Exempt:
  - comment lines and Python docstrings (prose, not a command);
  - a command that runs it on a remote host (`ssh` earlier in the same `;`/`&&`/`|` command);
  - a line with a `# local-python-ok: <reason>` comment (non-empty reason), or directly below one.
agy hooks (`unix/home/.gemini/config/hooks`) and portable skill scripts are outside the hk glob.

Stdlib only, 3.9-compatible syntax.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

NEEDLE = "/usr/bin/python3"  # local-python-ok: the pattern this lint searches for
MARKER = "local-python-ok:"  # documented marker text
SSH_WORD = re.compile(r"""(?:^\s*|[;&|(\[,]\s*|\bexec\s+)["']?ssh["']?(?=[\s,\]])""")


MARKER_RE = re.compile(r"(?:^|\s)#\s*local-python-ok:\s*\S")


def command_segment_head(line: str, pos: int) -> str:
    """Text of the shell command containing `pos`, up to `pos`; `;`, `&&`, `||` and `|` outside quotes split commands."""
    start = 0
    quote = ""
    i = 0
    while i < pos:
        ch = line[i]
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch in ";|" or line.startswith("&&", i):
            start = i + (2 if line.startswith(("&&", "||"), i) else 1)
        i += 1
    return line[start:pos]


def exempt(lines: list, index: int) -> bool:
    line = lines[index]
    if MARKER_RE.search(line):
        return True
    if index > 0 and MARKER_RE.search(lines[index - 1]):
        return True
    pos = line.find(NEEDLE)
    return pos >= 0 and bool(SSH_WORD.search(command_segment_head(line, pos)))


def docstring_nodes(tree: ast.AST) -> set:
    found = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            body = getattr(node, "body", [])
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                found.add(id(body[0].value))
    return found


def is_command(text: str) -> bool:
    head = text.strip()
    return head == NEEDLE or head.startswith(NEEDLE + " ")


def lint_python(lines: list, source: str, path: str) -> list:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    skip = docstring_nodes(tree)
    out = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in skip
            and is_command(node.value)
            and not exempt(lines, node.lineno - 1)
        ):
            out.append((path, node.lineno))
    return out


def lint_text(lines: list, path: str) -> list:
    out = []
    for i, line in enumerate(lines):
        if NEEDLE not in line:
            continue
        if line.lstrip().startswith("#") and not line.startswith("#!"):
            continue
        if not exempt(lines, i):
            out.append((path, i + 1))
    return out


def lint(path: str) -> list:
    try:
        source = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    if NEEDLE not in source:
        return []
    lines = source.splitlines()
    if path.endswith(".py"):
        found = lint_python(lines, source, path)
        shebang = bool(lines) and lines[0].startswith("#!") and NEEDLE in lines[0]
        if shebang and not exempt(lines, 0):
            found.append((path, 1))
        return found
    return lint_text(lines, path)


def main(argv: list) -> int:
    bad = []
    for path in argv:
        bad.extend(lint(path))
    for path, lineno in sorted(bad):
        sys.stderr.write(
            f"{path}:{lineno}: local-python: use mise's `python3`, not {NEEDLE} "
            f"(a remote `ssh` call or a `{MARKER} <reason>` marker is exempt)\n"
        )
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
