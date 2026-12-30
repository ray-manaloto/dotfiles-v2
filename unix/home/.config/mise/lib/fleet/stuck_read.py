"""Audit our checkouts on one machine. Runs alone under any system Python, also in guests."""

import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from functools import partial

ROOTS = (
    "~/dev/github/ray-manaloto",
    "~/dev/containers",
    "~/dev/dotfiles-v2",
    "/workspace",
    "/project",
    "/build",
)
ORIGIN = re.compile(r"[:/]ray-manaloto/([\w.-]+?)(?:\.git)?/?$")
FIELDS = ("head", "status", "local_only", "age_days")


def checkouts(root, depth=5):
    """Yield main checkouts. A linked worktree has a .git file and belongs to one of them."""
    if os.path.isdir(os.path.join(root, ".git")):
        yield root
    if depth == 0 or os.path.exists(os.path.join(root, ".git")):
        return
    try:
        entries = [e for e in os.scandir(root) if e.is_dir(follow_symlinks=False)]
    except (FileNotFoundError, NotADirectoryError, PermissionError):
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
        url = run("git", "-C", path, "config", "--get", "remote.origin.url")
        # Exit 1 means that there is no origin. Anything else is a broken checkout.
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
                {"branch": e.get("branch")} | {k: e[k] for k in FIELDS} for e in entries
            ]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError):
        pass  # The caller reports missing entries as unknown.
    return row


if __name__ == "__main__":
    found = [p for r in ROOTS for p in checkouts(os.path.expanduser(r))]
    with ThreadPoolExecutor(3) as pool:
        rows = pool.map(partial(audit, active=sys.argv[1:]), found)
        json.dump([r for r in rows if r], sys.stdout)
