#!/usr/bin/env python3
"""Lock-step rollout verify: prove one target now runs the synced commit (stdlib only; runs inside the target).

Three checks, each printed as one OK/FAIL line; exit 1 when any fails:
  1. the dotfiles-v2 checkout HEAD equals the synced sha and no tracked file is modified;
  2. dotfiles are in sync, strictly (`tasks/pr/land-dotfiles --check --strict`: every entry is in a healthy
     state from an allowlist, and nothing is orphaned);
  3. tools match the lock (`mise ls --missing` lists nothing but lazy tools, so every locked non-lazy tool version
     is installed; a lazy tool is installed on its first use, so its absence is expected).

The sync runs this after a target's sync steps; its exit code is part of the merge-blocking rollout verdict.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

TIMEOUT_S = 300


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        # A read-only probe of a checkout others are committing to: never take git's optional index.lock.
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=TIMEOUT_S,
        check=False,
    )


def _tail(proc: subprocess.CompletedProcess[str]) -> str:
    text = (proc.stdout + proc.stderr).strip()
    return " | ".join(text.splitlines()[-6:]) or f"rc={proc.returncode}"


def check_head(root: Path, sha: str) -> tuple[bool, str]:
    proc = _run(["git", "-C", str(root), "rev-parse", "HEAD"])
    head = proc.stdout.strip()
    if proc.returncode or not head:
        return False, f"cannot read checkout HEAD: {_tail(proc)}"
    # A tracked file changed in place means the target does not run the synced content, whatever HEAD says.
    dirty = _run(
        ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"]
    )
    if dirty.returncode:
        return False, f"cannot read checkout status: {_tail(dirty)}"
    changed = dirty.stdout.splitlines()
    if changed:
        shown = ", ".join(line[3:] for line in changed[:5])
        more = f" and {len(changed) - 5} more" if len(changed) > 5 else ""
        return (
            False,
            f"checkout has {len(changed)} modified tracked file(s): {shown}{more}",
        )
    if head == sha:
        return True, f"checkout HEAD is the synced sha {sha[:12]}"
    # pc:sync and vm:sync stay put (never rewind) when an earlier `up` already moved the checkout past the pin on
    # origin/main's lineage; that pushed descendant is the only other state a sync can legitimately leave.
    ahead = _run(["git", "-C", str(root), "merge-base", "--is-ancestor", sha, "HEAD"])
    pushed = _run(
        ["git", "-C", str(root), "merge-base", "--is-ancestor", "HEAD", "origin/main"]
    )
    if ahead.returncode == 0 and pushed.returncode == 0:
        return True, (
            f"checkout HEAD {head[:12]} is a pushed descendant of the synced sha {sha[:12]} "
            "(the sync stays put past the pin and never rewinds)"
        )
    return False, f"checkout HEAD {head[:12]} is not the synced sha {sha[:12]}"


def check_dotfiles(root: Path) -> tuple[bool, str]:
    proc = _run(
        ["bash", str(root / "tasks/pr/land-dotfiles"), "--check", "--strict", str(root)]
    )
    if proc.returncode:
        return False, f"dotfiles not in sync (strict): {_tail(proc)}"
    return True, "dotfiles in sync (strict)"


def count_missing(output: str) -> int:
    """Rows of `mise ls --missing`: non-empty lines other than a header row.

    A lazy tool (`lazy = true`, installed on first use) is listed as `<version> (lazy)` though nothing is missing
    (mise ls has no lazy exemption and --json has no lazy field), so its rows do not count. Same rule as
    count_missing_tools in tasks/env/doctor and tasks/pc/host-verify.
    """
    rows = [ln for ln in output.splitlines() if ln.strip()]
    if rows and rows[0].split()[:1] == ["Tool"]:
        rows = rows[1:]
    return len([ln for ln in rows if "(lazy)" not in ln.split()])


def check_tools(root: Path) -> tuple[bool, str]:
    proc = _run(["mise", "-C", str(root), "ls", "--missing"])
    if proc.returncode:
        return False, f"`mise ls --missing` failed: {_tail(proc)}"
    missing = count_missing(proc.stdout)
    if missing:
        return False, f"{missing} locked tool version(s) not installed: {_tail(proc)}"
    return (
        True,
        "every locked non-lazy tool version is installed (lazy tools install on first use)",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--root", required=True, help="the target's dotfiles-v2 checkout"
    )
    parser.add_argument("--sha", required=True, help="the sha this sync rolled out")
    args = parser.parse_args(argv)
    root = Path(os.path.expanduser(args.root))
    ok = True
    for name, check in (
        ("head", lambda: check_head(root, args.sha)),
        ("dotfiles", lambda: check_dotfiles(root)),
        ("tools", lambda: check_tools(root)),
    ):
        try:
            passed, detail = check()
        except (OSError, subprocess.SubprocessError) as exc:
            passed, detail = False, f"could not run: {exc}"
        ok = ok and passed
        sys.stdout.write(
            f"{'OK  ' if passed else 'FAIL'} rollout-verify {name}: {detail}\n"
        )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
