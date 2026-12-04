"""Warn when a newly added test only re-asserts real repo config (skill: verification-altitude).

A test function whose `def` line is added in the diff, that takes no `tmp_path` fixture and
reads a real repo file (workflow, `hk.pkl`, `mise.toml`, Dockerfile, assets, `doctor_checks`)
through a repo-root constant, verifies a fact about that file. A doctor check or hk step reads
the same file at push time, so the claim belongs there.

The step prints `WARN` lines and exits 0 (a pre-push step cannot carry `allow_failure`).
Allow a reviewed test with `# altitude-ok: <reason>` inside the function or on one of the two
lines above its `def`. The reason is required.

Usage: test_altitude_lint.py <test file>...   (added lines come from `git diff` against the
merge-base with origin/main, falling back to HEAD; an untracked file counts as all added.)
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

ALLOW = re.compile(r"altitude-ok:\s*\w")
ROOT_REF = re.compile(r"\b(?:ROOT|REPO|REPO_ROOT|PROJECT_ROOT)\b|parents\[")
CONFIG_TOKEN = re.compile(
    r"\.github/workflows|\.github[\"'],\s*[\"']workflows|hk\.pkl|mise\.toml|Dockerfile"
    r"|doctor_checks|[\"']assets[\"']|/assets/|mise\.lock"
)


def _git(*args: str) -> str:
    proc = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    return proc.stdout if proc.returncode == 0 else ""


def _base() -> str:
    merge_base = _git("merge-base", "origin/main", "HEAD").strip()
    return merge_base or "HEAD"


def added_lines(path: str, base: str) -> set[int] | None:
    """Line numbers added in `path` since `base`; None when the file is untracked (all added)."""
    if not _git("ls-files", "--", path).strip():
        return None
    out = _git("diff", "--unified=0", base, "--", path)
    lines: set[int] = set()
    for match in re.finditer(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", out, re.M):
        start = int(match.group(1))
        count = int(match.group(2)) if match.group(2) is not None else 1
        lines.update(range(start, start + count))
    return lines


def findings(path: str, source: str, added: set[int] | None) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    src_lines = source.splitlines()
    out: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("test_"):
            continue
        if added is not None and node.lineno not in added:
            continue
        if any(a.arg == "tmp_path" for a in node.args.args + node.args.kwonlyargs):
            continue
        end = node.end_lineno or node.lineno
        body = "\n".join(src_lines[node.lineno - 1 : end])
        if not (ROOT_REF.search(body) and CONFIG_TOKEN.search(body)):
            continue
        window = "\n".join(src_lines[max(node.lineno - 3, 0) : end])
        if ALLOW.search(window):
            continue
        out.append(
            f"WARN {path}:{node.lineno}: {node.name} reads a real repo file with no tmp_path "
            "fixture. A fact about repo config belongs in a doctor check or hk step "
            "(skill verification-altitude); for logic that only reads a real file as "
            "input add `# altitude-ok: <reason>`"
        )
    return out


def main(argv: list[str]) -> int:
    base = _base()
    for arg in argv:
        path = Path(arg)
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for line in findings(arg, text, added_lines(arg, base)):
            sys.stdout.write(line + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
