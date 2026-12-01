"""Reuse a successful local hk + repo doctor run for the same clean worktree and commit."""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()


def clean_head() -> str:
    head = git("rev-parse", "--verify", "HEAD")
    if git(
        "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"
    ):
        return ""
    return head


def matches(receipt: Path, head: str) -> bool:
    if not head or os.environ.get("CI"):
        return False
    try:
        return receipt.read_bytes() == (head + "\n").encode("ascii")
    except FileNotFoundError:
        return False


def run_suite(receipt: Path) -> int:
    command = ["uv", "run", "--offline", "--locked", "pytest", "-n", "auto"]
    # A filtered or plugin-modified run may be useful locally but cannot qualify the suite.
    if any(os.environ.get(key) for key in ("CI", "PYTEST_ADDOPTS", "PYTEST_PLUGINS")):
        return subprocess.run(command, close_fds=False, check=False).returncode
    head = clean_head()
    if not head:
        return subprocess.run(command, close_fds=False, check=False).returncode
    with receipt.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(
                "Full pytest is already running in this worktree. Retry after it finishes."
            )
        if matches(receipt, head) and clean_head() == head:
            sys.stdout.write(f"Full pytest already passed for {head}.\n")
            return 0
        subprocess.run(command, close_fds=False, check=True)
        if clean_head() != head:
            sys.exit(
                "Worktree or HEAD changed during pytest. Run it on the new clean head."
            )
        with tempfile.TemporaryDirectory(dir=receipt.parent) as tmp:
            pending = Path(tmp) / "receipt"
            pending.write_text(head + "\n", encoding="ascii")
            pending.replace(receipt)
    return 0


def run_gates(receipt: Path) -> int:
    with receipt.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(
                "Local gates are already running in this worktree. Retry once that run finishes."
            )
        head = clean_head()
        if matches(receipt, head):
            sys.stdout.write(
                f"Local hk, pytest and repo doctor already passed for {head}.\n"
            )
            return 0
        if not head:
            sys.exit("Local shipping gates require a clean, committed worktree.")
        env = os.environ.copy()
        for key in ("DOTFILES_DOCTOR_SCOPE", "PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
            env.pop(key, None)
        for key in (
            "HK_SKIP_STEP",
            "HK_SKIP_STEPS",
            "HK_SKIP_HOOK",
            "HK_SKIP_HOOKS",
            "HK_EXCLUDE",
            "HK_FILE",
        ):
            if env.get(key):
                sys.exit(f"Unset {key} before qualifying the full local gates.")
        with tempfile.TemporaryDirectory(dir=receipt.parent) as tmp:
            junit = Path(tmp) / "hk.xml"
            subprocess.run(
                ["hk", "check", "--all", "--junit-xml", str(junit)],
                env=env,
                close_fds=False,
                check=True,
            )
            cases = ElementTree.parse(junit).findall(
                ".//testcase[@classname='hk.check'][@name='pytest']"
            )
            if len(cases) != 1 or any(
                cases[0].find(tag) is not None
                for tag in ("skipped", "error", "failure")
            ):
                sys.exit(
                    "hk did not record a passing pytest step. No local gates receipt issued."
                )
            if not env.get("CI") and not matches(
                receipt.with_name("dotfiles-local-pytest-v1"), head
            ):
                sys.exit(
                    "The full pytest run did not qualify this commit. No local gates receipt issued."
                )
            subprocess.run(
                ["mise", "doctor", "project"],
                env={**env, "DOTFILES_DOCTOR_SCOPE": "repo"},
                close_fds=False,
                check=True,
            )
            if clean_head() != head:
                sys.exit(
                    "Worktree or HEAD changed during local shipping gates. Run them on the new clean head."
                )
            if not env.get("CI"):
                pending = Path(tmp) / "receipt"
                pending.write_text(head + "\n", encoding="ascii")
                pending.replace(receipt)
            sys.stdout.write(f"Local hk, pytest and repo doctor passed for {head}.\n")
    return 0


def main(mode: str) -> int:
    receipt = Path(
        git(
            "rev-parse",
            "--path-format=absolute",
            "--git-path",
            "dotfiles-local-gates-v1",
        )
    )
    if mode == "suite":
        return run_suite(receipt.with_name("dotfiles-local-pytest-v1"))
    if mode == "run":
        return run_gates(receipt)
    head = clean_head()
    if not matches(receipt, head):
        return 1
    if mode == "push":
        refs = [line.split() for line in sys.stdin]
        if not refs or any(len(ref) != 4 or ref[1] != head for ref in refs):
            return 1
    sys.stdout.write(f"Using successful local gates for {head}.\n")
    return 0


if __name__ == "__main__":
    if sys.argv[1:] not in (["run"], ["suite"], ["check"], ["push"]):
        sys.exit("usage: local_gate_receipt.py run|suite|check|push")
    try:
        sys.exit(main(sys.argv[1]))
    except (OSError, subprocess.CalledProcessError, ElementTree.ParseError) as exc:
        sys.exit(f"Local gates: {exc}")
