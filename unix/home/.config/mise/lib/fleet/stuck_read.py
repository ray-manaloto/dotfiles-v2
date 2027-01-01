"""Audit our checkouts on one machine. Runs alone under any system Python, also in guests."""

import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from functools import partial

# docs/dev-roots.md. ssh and `docker exec` start without the variables that mise sets.
DEV = os.environ.get("DOTFILES_DEV_ROOT") or os.path.join(
    os.path.expanduser("~"), "dev"
)
REPOS = os.environ.get("DOTFILES_REPOS_ROOT") or os.path.join(DEV, "github")
ROOTS = (
    os.path.join(REPOS, "ray-manaloto"),
    os.path.join(DEV, "containers"),
    os.path.join(DEV, "dotfiles-v2"),
    "/workspace",
    "/project",
    "/build",
)
ORIGIN = re.compile(r"[:/]ray-manaloto/([\w.-]+?)(?:\.git)?/?$")
FIELDS = ("head", "status", "local_only", "age_days")


def separate(root):
    """Is .git a file of a checkout that keeps its Git directory elsewhere?

    A linked worktree has one, too. Its Git directory has a commondir file, and the checkout
    that it belongs to lists it.
    """
    try:
        with open(os.path.join(root, ".git"), "rb") as file:
            target = os.fsdecode(file.read()).partition("gitdir:")[2].strip()
    except OSError:
        return True  # audit() reports it as unknown.
    if not target:
        return False  # uv marks folders of its cache with an empty .git file.
    try:
        os.stat(os.path.join(root, target, "HEAD"))
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return not os.path.exists(os.path.join(root, target, "commondir"))


def checkouts(root, depth=5):
    """Yield main checkouts, and folders that cannot be read, which audit() then rejects."""
    git = os.path.join(root, ".git")
    if os.path.isdir(git):
        # Tests leave empty .git folders behind. Without objects there are no commits.
        if os.path.isdir(os.path.join(git, "objects")) or not os.access(git, os.X_OK):
            yield root
        return
    if os.path.isfile(git):
        if separate(root):
            yield root
        return
    if depth == 0:
        return
    try:
        entries = [e for e in os.scandir(root) if e.is_dir(follow_symlinks=False)]
    except PermissionError:
        yield root
        return
    except (FileNotFoundError, NotADirectoryError):
        return
    for entry in entries:
        if not entry.name.startswith(".") and entry.name != "node_modules":
            yield from checkouts(entry.path, depth - 1)


def audit(path, active):
    """Return None for another project. Without entries the checkout is unknown."""
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    # `docker exec` and a launchd job start without the mise shims.
    env["PATH"] = os.pathsep.join(
        [
            env.get("PATH", os.defpath),
            os.path.expanduser("~/.local/bin"),
            os.path.expanduser("~/.local/share/mise/shims"),
        ]
    )

    def run(*argv):
        program = shutil.which(argv[0], path=env["PATH"]) or argv[0]
        return subprocess.run(
            (program, *argv[1:]),
            env=env,
            cwd=os.path.expanduser("~"),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=200,
        )

    row = {"path": path, "project": None, "entries": None}
    try:
        # Exit 1 means that there is no origin. Anything else is a broken checkout.
        # Without --local git also exits 1 for a repository of another user.
        url = run("git", "-C", path, "config", "--local", "--get", "remote.origin.url")
        if url.returncode not in (0, 1):
            return row
        match = ORIGIN.search(url.stdout.decode(errors="replace").strip())
        if not match or match[1] not in active:
            return None
        row["project"] = match[1]
        done = run("shipkit", "worktree", "audit", "--json", "--repo", path)
        if done.returncode == 0:
            entries = json.loads(done.stdout)["data"]["entries"]
            # Only a detached head has no branch. Any other missing field is a KeyError.
            row["entries"] = [
                dict({k: e[k] for k in FIELDS}, branch=e.get("branch")) for e in entries
            ]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError):
        pass  # The caller reports missing entries as unknown.
    return row


if __name__ == "__main__":
    found = [p for r in ROOTS for p in checkouts(r)]
    with ThreadPoolExecutor(3) as pool:
        rows = pool.map(partial(audit, active=sys.argv[1:]), found)
        json.dump([r for r in rows if r], sys.stdout)
