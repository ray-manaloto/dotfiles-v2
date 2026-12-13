"""Canary run: every doctor check with a known-bad fixture must fail on it (skill: verification-altitude).

A check that cannot fail proves nothing. Each directory under `tests/fixtures/doctor-canaries/`
is named after a registered `[doctor.checks.<name>]` and holds:

- `tree/`: a minimal repo that violates the check (the check runs with this as its cwd),
- `expect.txt`: a substring the failure output must contain.

The runner executes the check's registered `run` command against `tree/` (paths beginning with
`tasks/` resolve to the real repo scripts) and requires a non-zero exit plus the substring.

`uncovered.txt` is a ratchet: it lists registered checks with no canary yet. A registered check
that is neither covered nor listed fails (a new check enters with its canary), and so does a
listed name that is unregistered or already covered (delete the stale line).
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

FIXTURES = Path("tests/fixtures/doctor-canaries")
UNCOVERED = FIXTURES / "uncovered.txt"
TIMEOUT_SECONDS = 60


def registered_checks(repo: Path) -> dict[str, str]:
    """Checks from mise/conf.d/*.toml, with root mise.toml last (mise's own override order)."""
    paths = [*sorted((repo / "mise/conf.d").glob("*.toml")), repo / "mise.toml"]
    return {
        name: run
        for path in paths
        if path.is_file()
        for name, run in checks_from(
            tomllib.loads(path.read_text(encoding="utf-8"))
        ).items()
    }


def main_checks(repo: Path) -> set[str] | None:
    """Doctor checks registered on origin/main, or None when that ref cannot be read."""

    def show(path: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "git",
                *path.split(),
            ],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )

    listing = show("ls-tree --name-only origin/main mise/conf.d/")
    root = show("show origin/main:mise.toml")
    if root.returncode != 0 or listing.returncode != 0:
        return None
    names: set[str] = set()
    try:
        for path in ("mise.toml", *listing.stdout.split()):
            if path.endswith(".toml"):
                text = show(f"show origin/main:{path}").stdout
                names |= set(checks_from(tomllib.loads(text)))
    except tomllib.TOMLDecodeError:
        return None
    return names


def checks_from(data: dict) -> dict[str, str]:
    checks = data.get("doctor", {}).get("checks", {})
    return {
        name: spec["run"]
        for name, spec in checks.items()
        if isinstance(spec, dict) and isinstance(spec.get("run"), str)
    }


def parse_names(text: str) -> set[str]:
    names = set()
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            names.add(line)
    return names


def uncovered_names(repo: Path) -> set[str]:
    path = repo / UNCOVERED
    if not path.is_file():
        return set()
    return parse_names(path.read_text(encoding="utf-8"))


def baseline_names(repo: Path) -> set[str] | None:
    """Names listed on origin/main, or None when there is no baseline to compare with."""
    proc = subprocess.run(
        ["git", "show", f"origin/main:{UNCOVERED}"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    return parse_names(proc.stdout) if proc.returncode == 0 else None


def run_canary(repo: Path, name: str, run: str, case: Path) -> str | None:
    """Return a problem string, or None when the check fails on its known-bad tree as required."""
    expect_file = case / "expect.txt"
    tree = case / "tree"
    if not tree.is_dir() or not expect_file.is_file():
        return f"{name}: canary needs tree/ and expect.txt"
    expect = expect_file.read_text(encoding="utf-8").strip()
    if not expect:
        return f"{name}: expect.txt is empty"
    argv = [
        str((repo / tok).resolve()) if tok.startswith("tasks/") else tok
        for tok in shlex.split(run)
    ]
    try:
        proc = subprocess.run(
            argv,
            cwd=tree,
            # Checks whose facts are live read recorded facts from tree/ only under this flag (roster-state-drift).
            env=dict(os.environ, DOTFILES_DOCTOR_CANARY="1"),
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"{name}: could not run `{run}` ({exc})"
    output = proc.stdout + proc.stderr
    if proc.returncode == 0:
        return f"{name}: the check PASSED on its known-bad fixture, so it cannot fail (output: {output.strip()[:200]!r})"
    if expect not in output:
        return f"{name}: failed without the expected text {expect!r} (output: {output.strip()[:200]!r})"
    return None


def main() -> int:
    repo = Path.cwd().resolve()
    checks = registered_checks(repo)
    cases = sorted(p for p in (repo / FIXTURES).iterdir() if p.is_dir())
    listed = uncovered_names(repo)
    covered = {p.name for p in cases}
    problems: list[str] = []
    for case in cases:
        if case.name not in checks:
            problems.append(
                f"{case.name}: canary directory names no registered doctor check"
            )
            continue
        problem = run_canary(repo, case.name, checks[case.name], case)
        if problem:
            problems.append(problem)
    on_main = main_checks(repo)
    notes: list[str] = []
    for name in sorted(set(checks) - covered - listed):
        if "tasks/py/" not in checks[name]:
            continue  # a one-line shell `run =` proves itself with one red and one green run in the PR body
        msg = (
            f"{name}: registered check has no canary; add tests/fixtures/doctor-canaries/{name}/ "
            f"(tree/ + expect.txt) instead of listing it in {UNCOVERED}"
        )
        # A check already on origin/main came from another PR: warn, so a concurrent merge never
        # fails this branch (an unreadable ref cannot tell, so it warns too). A check this branch introduces must ship with its canary.
        if on_main is None or name in on_main:
            notes.append(f"WARN {msg}")
        else:
            problems.append(msg)
    base = baseline_names(repo)
    if base is not None:
        for name in sorted(listed - base):
            problems.append(
                f"{name}: added to {UNCOVERED} since origin/main; the baseline only shrinks, "
                "so give the new check a canary instead"
            )
    for name in sorted(listed & covered):
        problems.append(f"{name}: has a canary now; remove it from {UNCOVERED}")
    for name in sorted(listed - set(checks)):
        problems.append(
            f"{name}: listed in {UNCOVERED} but no such registered check; remove the line"
        )
    if problems:
        sys.stderr.write("\n".join(f"doctor-canaries: {p}" for p in problems) + "\n")
        return 1
    for note in notes:
        sys.stdout.write(f"doctor-canaries: {note}\n")
    sys.stdout.write(
        f"doctor-canaries: {len(cases)} checks fail on their known-bad fixture; "
        f"{len(listed)} still uncovered (ratchet in {UNCOVERED})\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
