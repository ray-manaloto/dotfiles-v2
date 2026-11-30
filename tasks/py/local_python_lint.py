"""local-python-lint: tasks must run mise's python3, never the system /usr/bin/python3.

macOS ships /usr/bin/python3 at 3.9 and containers may lack it, so a task that execs it locally runs a
different interpreter from the one mise pins (pr:finish needs tomllib). Flags a literal `/usr/bin/python3`
command in a task script (shell, or a Python string that starts with it). Exempt:
  - comment lines and Python docstrings (prose, not a command);
  - a line that runs it on a remote host (`ssh` on the same line);
  - a line carrying `local-python-ok: <reason>`, or directly below a line that does.
agy hooks (`unix/home/.gemini/config/hooks`) and portable skill scripts are outside the hk glob.

Stdlib only, 3.9-compatible syntax.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

NEEDLE = "/usr/bin/python3"  # local-python-ok: the pattern this lint searches for
MARKER = "local-python-ok:"
SSH_WORD = re.compile(r"""(?:^\s*|[;&|(\[,]\s*|\bexec\s+)["']?ssh["']?(?=[\s,\]])""")


def exempt(lines: list, index: int) -> bool:
    line = lines[index]
    head = line.split(NEEDLE)[0] if NEEDLE in line else line
    if MARKER in line or SSH_WORD.search(head):
        return True
    return index > 0 and MARKER in lines[index - 1]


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
