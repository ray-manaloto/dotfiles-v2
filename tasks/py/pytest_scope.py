"""Choose the pytest modules that the local shipping gates run for one commit (#1179).

GitHub runs the full suite on the submitted commit before it can merge. Before the push this machine runs the
modules that name a changed file, plus the modules in GUEST. Everything is read from committed Git objects, so the
same commit and merge base always give the same list. FullRun says why a commit needs the full suite here.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_changes import is_light_docs

# Set by the shipping gates for their own hk run: the merge base to compare the commit with.
BASIS_ENV = "DOTFILES_PYTEST_BASIS"
SUITE_RECEIPT = "dotfiles-local-pytest-focused-v1"
GATES_RECEIPT = "dotfiles-local-gates-focused-v1"
# GitHub's runner skips cases of the first three (zsh, gio) and takes another branch in the fourth (no container).
# The last one checks every task with this machine's own bash and finds its inputs at collection time.
GUEST = frozenset(
    {
        "tests/test_pc_host.py",
        "tests/test_zsh_path_dedupe.py",
        "tests/test_agentsview_ops.py",
        "tests/test_offload.py",
        "tests/test_task_scripts_bash32.py",
    }
)
# GitHub tests exactly the submitted commit once the target branch has the proof. A branch that changes these files
# would be judged by its own version of them.
CI_WORKFLOW = ".github/workflows/ci.yml"
CI_PROOF = "tasks/py/ci_test_proof.py"


class FullRun(Exception):
    """This commit needs the full suite on this machine; the message is the reason."""


def stamp(head: str, basis: str, modules: list[str]) -> str:
    """The receipt line of a focused run: the commit, the merge base and a digest of the exact module list."""
    digest = hashlib.sha256("\n".join(modules).encode()).hexdigest()
    return f"{head} {basis} {digest}\n"


def git(root: Path, *args: str, stdin: str | None = None, ok: tuple = (0,)) -> str:
    try:
        done = subprocess.run(
            ["git", "--no-replace-objects", *args],
            cwd=root,
            input="" if stdin is None else stdin,
            capture_output=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        raise FullRun(f"git {args[0]} failed ({exc})") from exc
    if done.returncode not in ok:
        raise FullRun(f"git {args[0]} failed ({done.stderr.strip()[-200:]})")
    return done.stdout


def changed_paths(root: Path, basis: str, head: str) -> set[str]:
    out = git(root, "diff", "--name-only", "--no-renames", "-z", basis, head)
    paths = {path for path in out.split("\0") if path}
    if not paths:
        raise FullRun("the commit changes no file")
    if any("\n" in path for path in paths):
        raise FullRun("a changed path holds a line break")
    return paths


def phrases(changed: set[str]) -> set[str]:
    """How a test can name a changed file: path, file name, Python module or mise task."""
    found = set(changed)
    for path in changed:
        file = Path(path)
        if file.suffix and file.name not in ("__init__.py", "__main__.py"):
            found.add(file.name)
            if file.suffix == ".py":
                found.add(file.stem)
        if "tasks/" in path:
            task = path.split("tasks/", 1)[1]
            found.update((task, task.replace("/", ":")))
    return found


def select(root: Path, head: str, basis: str) -> list[str]:
    """The modules to run at `head`. Never empty: GUEST always runs, and a missing GUEST module is a full run."""
    changed = changed_paths(root, basis, head)
    listed = git(root, "ls-tree", "-r", "-z", "--name-only", head, "--", "tests")
    modules = {
        path
        for path in listed.split("\0")
        if re.fullmatch(r"tests/(?:.*/)?(?:test_[^/]*|[^/]*_test)\.py", path)
    }
    if missing := sorted(GUEST - modules):
        raise FullRun(f"{', '.join(missing)} must always run here but does not exist")
    flags = ["--no-color", "-z", "-l", "-F", "-w", "-f", "-"]
    grep = ["grep", *flags, head, "--", "tests"]
    names = "\n".join(sorted(phrases(changed))) + "\n"
    # git grep exits 1 when nothing matches.
    hits = git(root, *grep, stdin=names, ok=(0, 1)).split("\0")
    matched = ({hit.removeprefix(f"{head}:") for hit in hits} | changed) & modules
    return sorted(matched | GUEST)


def focus(root: Path, head: str, base: str) -> tuple[str, list[str]]:
    """Merge base and modules for a commit proposed to `base`, or FullRun when GitHub does not cover it."""
    base = base.removeprefix("refs/remotes/").removeprefix("origin/")
    if base != "main" and not base.startswith("wt/"):
        raise FullRun(f"GitHub does not test pull requests to {base!r}")
    target = f"refs/remotes/origin/{base}"
    basis = git(root, "merge-base", "--all", target, head).strip()
    if not re.fullmatch("[0-9a-f]{40}", basis):
        raise FullRun(f"no single merge base with origin/{base}")
    for ref in (target, head):
        if not git(root, "ls-tree", "--name-only", ref, "--", CI_PROOF):
            where = f"origin/{base}" if ref == target else "this branch"
            raise FullRun(f"{where} does not yet test the exact commit on GitHub")
    changed = changed_paths(root, basis, head)
    if touched := sorted(changed & {CI_WORKFLOW, CI_PROOF}):
        raise FullRun(f"the branch changes {', '.join(touched)}")
    if all(is_light_docs(path) for path in changed):
        raise FullRun("GitHub can skip the tests of this documentation change")
    return basis, select(root, head, basis)


def base_from_env() -> str:
    return (
        os.environ.get("DOTFILES_PR_BASE") or os.environ.get("SHIPKIT_BASE") or "main"
    )


def qualifies(root: Path, receipt: Path, head: str, base: str) -> bool:
    """True when `receipt` was written for exactly this commit, merge base and module list."""
    if os.environ.get("CI"):
        return False
    try:
        line = receipt.read_text(encoding="ascii")
        return line.startswith(f"{head} ") and line == stamp(
            head, *focus(root, head, base)
        )
    except (OSError, UnicodeError, FullRun):
        return False
