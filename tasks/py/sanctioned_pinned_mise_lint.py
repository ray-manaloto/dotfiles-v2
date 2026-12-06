"""Fail on a nested `mise run` in launcher-run code that does not name the trusted root.

`~/.local/bin/dotfiles-sanctioned` runs a sanctioned task from a pinned, verified export of origin/main. A task the
launcher runs has its working directory in the caller's worktree (`[task_config] dir`), so a bare nested
`mise run <task>` would resolve <task> from that worktree, which the agent being confined can edit. Every nested call
therefore pins the root explicitly: `mise -C <root> run <task>` (Python: `["mise", "-C", root, "run", ...]`, normally
through `pr_finish.mise_run`). This replaces the old `libexec/sanctioned/mise` PATH shim (LR6): the call sites are pinned
by construction and this step keeps them pinned.

Python files: a list literal `"mise", "run"` (any whitespace between the two items) is unpinned.
Shell files: a command-position `mise run` or `mise r` (at line start, after `exec`, `;`, `&&`, `||`, `|`, `$(` or env
assignments) outside a comment is unpinned.

Usage: sanctioned_pinned_mise_lint.py <file>...
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

PY_UNPINNED = re.compile(r"""["']mise["']\s*,\s*["'](?:run|r)["']""")
SH_UNPINNED = re.compile(
    r"""(?:^|[;&|(]\s*|\bexec\s+|\$\(\s*)(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*(?:\S*/)?mise\s+(?:run|r)\b"""
)
HINT = "pin the trusted root: `mise -C <root> run <task>` (Python: pr_finish.mise_run)"


def is_python(path: Path, text: str) -> bool:
    first = text.split("\n", 1)[0]
    return path.suffix == ".py" or (first.startswith("#!") and "python" in first)


def scan(path: Path, name: str) -> list[str]:
    text = path.read_text(errors="replace")
    out = []
    if is_python(path, text):
        for hit in PY_UNPINNED.finditer(text):
            line = text.count("\n", 0, hit.start()) + 1
            out.append(f"{name}:{line}: unpinned nested `mise run`; {HINT}")
        return out
    for number, line in enumerate(text.splitlines(), 1):
        code = line.lstrip()
        if code.startswith("#"):
            continue
        if SH_UNPINNED.search(code):
            out.append(f"{name}:{number}: unpinned nested `mise run`; {HINT}")
    return out


def main(argv: list[str]) -> int:
    problems: list[str] = []
    for arg in argv:
        path = Path(arg)
        if path.is_file():
            problems += scan(path, arg)
    for problem in problems:
        sys.stderr.write(problem + "\n")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
