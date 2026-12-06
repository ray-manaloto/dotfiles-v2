"""Fail on a `mise` call in launcher-run code that could run a task without naming the trusted root.

`~/.local/bin/dotfiles-sanctioned` runs a sanctioned task from a pinned, verified export of origin/main. A task the
launcher runs has its working directory in the caller's worktree (`[task_config] dir`), so a nested `mise run <task>`
(or the implicit `mise <task>`, or `mise -y run <task>`) would resolve <task> from that worktree, which the agent being
confined can edit. Every nested call therefore pins the root first: `mise -C <root> ...` (Python:
`["mise", "-C", root, ...]`, normally through `pr_finish.mise_run`). This replaces the old `libexec/sanctioned/mise`
PATH shim (LR6): the call sites are pinned by construction and this step keeps them pinned.

The rule is an allowlist, so new spellings fail closed: a `mise` call passes only when its first argument is `-C` /
`--cd` or a subcommand that never runs a task (`which`, `doctor`, `deps`, ...). Everything else (`run`, `r`, a task
name, a global flag such as `-y` or `--env` before the subcommand) is flagged.

- Python: a list literal whose first item is the string `"mise"` (or a path ending in `/mise`), and a `"mise", "run"`
  pair anywhere in a list (a payload after `--`).
- Shell: a `mise` word (a bare `mise`, a path ending in `/mise`, or `${MISE...}`) in command position: at line start
  or after `;`, `&`, `|`, `(`, `!`, `$(`, a backtick, env assignments, or a prefix command (`exec`, `command`, `env`,
  `time`, `nohup`, `sudo`, `xargs`, `timeout N`, `if`, `then`, `do`, ...), outside a comment.

A variable whose name contains `mise` counts as mise (`"$real_mise" run`, `[real_mise, "run"]`), and a shell line that
hands a string containing `mise` to `eval` or `sh -c` is flagged outright. Known limits: a variable with another name
(`"$real" run`) and Python `shell=True` strings are not followed; launcher-run code uses neither.

Usage: sanctioned_pinned_mise_lint.py <file>...
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

SAFE_SUBCOMMANDS = frozenset(
    {
        "-C",
        "--cd",
        "which",
        "where",
        "doctor",
        "ls",
        "ls-remote",
        "current",
        "env",
        "settings",
        "config",
        "trust",
        "version",
        "--version",
        "-v",
        "help",
        "--help",
        "registry",
        "outdated",
        "fmt",
    }
)
PY_MISE_LIST = re.compile(
    r"""\[\s*(?P<m>["'](?:[^"'\s]*/)?mise["'])\s*(?:,\s*["']([^"']*)["'])?"""
)
# A list that starts with a variable naming mise (`[real_mise, "run", ...]`).
PY_MISE_VAR_LIST = re.compile(
    r"""\[\s*(?P<m>[A-Za-z_][\w.]*(?i:mise)\w*)\s*,\s*["']([^"']*)["']"""
)
# `"mise", "run"` anywhere in a list (a payload after `--`, as in the launcher's gate:slot argv).
PY_MISE_RUN = re.compile(r"""["'](?:[^"'\s]*/)?mise["']\s*,\s*["'](?:run|r)["']""")
# A command string handed to another shell: its `mise` word cannot be checked in place.
SH_NESTED_SHELL = re.compile(r"""\b(?:eval|(?:bash|zsh|dash|sh)\s+-c)\b.*\bmise\b""")
SH_MISE = re.compile(
    r"""(?:^|[;&|(!`]\s*|\$\(\s*|\b(?:exec|command|env|time|nohup|sudo|xargs|then|else|do|if|elif|while|until)\s+"""
    r"""|\btimeout\s+\S+\s+)(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*"?(?:\$\{?\w*(?i:mise)\w*(?::-[^}\s]*)?\}?|[^\s=;&|()"'`]*/mise|mise)"?(?:\s+(\S+)|\s*$)"""
)
HINT = "name the trusted root first: `mise -C <root> run <task>` (Python: pr_finish.mise_run)"


def is_python(path: Path, text: str) -> bool:
    first = text.split("\n", 1)[0]
    return path.suffix == ".py" or (first.startswith("#!") and "python" in first)


def unsafe(first_arg: str | None) -> bool:
    return first_arg is None or first_arg.strip("'\"") not in SAFE_SUBCOMMANDS


def scan(path: Path, name: str) -> list[str]:
    text = path.read_text(errors="replace")
    out = []
    if is_python(path, text):
        starts = {
            hit.start("m")
            for pattern in (PY_MISE_LIST, PY_MISE_VAR_LIST)
            for hit in pattern.finditer(text)
            if unsafe(hit.group(2))
        } | {hit.start() for hit in PY_MISE_RUN.finditer(text)}
        lines = sorted({text.count("\n", 0, start) + 1 for start in starts})
        return [f"{name}:{line}: unpinned nested `mise` call; {HINT}" for line in lines]
    for number, line in enumerate(text.splitlines(), 1):
        code = line.lstrip()
        if code.startswith("#"):
            continue
        if SH_NESTED_SHELL.search(code) or any(
            unsafe(hit.group(1)) for hit in SH_MISE.finditer(code)
        ):
            out.append(f"{name}:{number}: unpinned nested `mise` call; {HINT}")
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
