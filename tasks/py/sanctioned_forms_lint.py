"""Fail on agent-facing instructions that still use the prompt-requiring sanctioned-task forms.

The managed Claude allow rules let only `~/.local/bin/dotfiles-sanctioned <task>` run prompt-free
(#568, F42). Docs, skills, dcg hints and task hints that tell an agent to type
`mise run pr:ship` (or `mise run gate:slot -- mise run pr:ship`, `pr:finish`, `proof:publish`,
`release:tag`, `gh:dispatch`) would make every agent prompt the owner, so they must use the launcher.

A historical mention stays with `sanctioned-legacy-ok` on the same line. The decisions log is
exempt as a historical record.

Usage: sanctioned_forms_lint.py <file>...
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

OLD_FORM = re.compile(
    r"mise run (?:gate:slot -- mise run )?(?:pr:ship|pr:finish|pr:reship|proof:publish|release:tag|gh:dispatch|gh:reply|gh:issue|agents:launch|container:project-up|container:project-lead-tab)(?![-\w:])"
)
ALLOW = "sanctioned-legacy-ok"
EXEMPT_FILES = ("docs/decisions/decisions-log.md",)


def scan(path: Path, name: str) -> list[str]:
    if name in EXEMPT_FILES:
        return []
    out = []
    for number, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
        hit = OLD_FORM.search(line)
        if hit and ALLOW not in line:
            out.append(
                f"{name}:{number}: prompt-requiring form `{hit.group(0)}`; "
                f"use `~/.local/bin/dotfiles-sanctioned [--slot] <task>` (or add `{ALLOW}` for a historical note)"
            )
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
