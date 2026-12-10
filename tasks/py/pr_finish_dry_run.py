"""Sanctioned pr:finish dry-run wrapper: `pr:finish-dry-run`.

Raw-text permission globs cannot prove `--dry-run` reaches pr:finish: a
quoted `"--dry-run"` inside `--reason` matches the glob while argparse
leaves `dry_run` false, so the live merge would run. This task is the
task-scoped allow (the D95 pattern, like `gh:read`): it validates the
agent's argv AFTER shell parsing, forwards only allowlisted flags,
strips any caller-supplied `--dry-run`, and appends `--dry-run`
unconditionally — it can never run live. Anything else exits 2. Run it
through `~/.local/bin/dotfiles-sanctioned pr:finish-dry-run`.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REFUSED = 2

_PR = re.compile(r"[1-9][0-9]{0,9}")
_SHA = re.compile(r"[0-9a-f]{40}")
_VALUE_FLAGS = frozenset(
    {
        "--proposals",
        "--reason",
        "--plan-error-ref",
        "--base",
        "--ack-comments",
        "--openai-review-reason",
    }
)
_BOOL_FLAGS = frozenset(
    {"--no-new-proposals", "--allow-openai-findings", "--skip-openai-review"}
)


class Refused(Exception):
    """A request the task will not perform; the message names the rule."""


def build_argv(argv: Sequence[str]) -> list[str]:
    """Validate post-shell-parsing argv; return pr:finish argv ending in --dry-run."""
    out: list[str] = []
    seen: set[str] = set()
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--dry-run":  # idempotent: stripped here, re-appended below
            i += 1
            continue
        if tok in ("--pr", "--sha"):
            if tok in seen:
                raise Refused(f"{tok} may be given only once")
            seen.add(tok)
            if i + 1 >= len(argv):
                raise Refused(f"{tok} needs a value")
            value = argv[i + 1]
            pattern = _PR if tok == "--pr" else _SHA
            what = (
                "a positive PR number"
                if tok == "--pr"
                else "the full 40-char lowercase sha"
            )
            if not pattern.fullmatch(value):
                raise Refused(f"{tok} must be {what}, got {value!r}")
            out += [tok, value]
            i += 2
            continue
        if tok in _VALUE_FLAGS:
            if i + 1 >= len(argv):
                raise Refused(f"{tok} needs a value")
            out += [tok, argv[i + 1]]
            i += 2
            continue
        if tok in _BOOL_FLAGS:
            out.append(tok)
            i += 1
            continue
        raise Refused(
            f"argument {tok!r} is not allowed: pr:finish-dry-run forwards only "
            "--pr/--sha plus the allowlisted proposal/review flags, and "
            "appends --dry-run itself"
        )
    if "--pr" not in seen or "--sha" not in seen:
        raise Refused("--pr <N> and --sha <40-hex> are both required")
    return [*out, "--dry-run"]


def _run(cmd: list[str]) -> int:
    return subprocess.run(cmd, check=False).returncode


def main(
    argv: Sequence[str] | None = None,
    runner: Callable[[list[str]], int] | None = None,
) -> int:
    try:
        rest = build_argv(list(sys.argv[1:] if argv is None else argv))
    except Refused as exc:
        sys.stderr.write(f"pr:finish-dry-run: refused: {exc}\n")
        return REFUSED
    cmd = [sys.executable, "-I", "-B", str(ROOT / "tasks/py/pr_finish.py"), *rest]
    return (runner or _run)(cmd)


if __name__ == "__main__":
    raise SystemExit(main())
