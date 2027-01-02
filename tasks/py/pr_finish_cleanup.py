"""Trusted guest checks streamed by pr_finish_guest, including to an older checkout."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

# Herdr app names that differ from the executable.
PROGRAM = {"claude-code": "claude", "antigravity": "agy"}


def hc(*args):
    try:
        raw = subprocess.check_output(
            ["hc", *args, "--json"], stderr=subprocess.DEVNULL, timeout=10
        )
        row = json.loads(raw)
        if isinstance(row, dict):
            return row
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return {}


def session(wt, address, agent, summary=None):
    """Verify both launch and current folder. Only display fields and identity leave the guest."""
    detail = hc("get", address)
    key = None
    try:
        fg, status = detail["foreground"], detail["status"]
        launch, cwd = Path(detail["cwd"]), Path(fg["cwd"])
        if detail["address"] != address or detail["state"] != "live":
            raise ValueError
        if summary and (summary["state"] != "live" or Path(summary["cwd"]) != launch):
            raise ValueError
        if not launch.is_absolute() or not cwd.is_absolute():
            raise ValueError
        paths = (launch, cwd, launch.resolve(), cwd.resolve())
        if not any(p.is_relative_to(wt) for p in paths):
            return None
        state = status["state"]
        announced = summary["status"] if summary else state
        if state != announced or not re.fullmatch("[a-z-]+", state):
            raise ValueError
        ids = [detail["created_ms"], detail["pid"], fg["pid"], detail["status_ms"]]
        if (
            state in ("idle", "done")
            and launch == cwd == wt
            and status["app"] == agent
            and PROGRAM.get(agent, agent) == fg["name"]
            and fg["name"] in ("codex", "claude", "agy", "opencode")
            and all(type(n) is int and n > 0 for n in ids)
        ):
            key = ids
    except (KeyError, TypeError, ValueError, OSError):
        state = "unreadable"
    return [address, agent, state, key]


def sessions(wt):
    tabs = hc("ls").get("terminals")
    if not isinstance(tabs, list):
        sys.exit("cannot list Herdr sessions, check hc ls --json")
    found = []
    pattern = r"(?:[\w.-]+/)?t[1-9][0-9bcdfghjkmnpqrstvwxyz]*"
    for tab in tabs:
        address = tab.get("address") if isinstance(tab, dict) else None
        if not isinstance(address, str) or not re.fullmatch(pattern, address):
            sys.exit("invalid Herdr address, check hc ls --json")
        if "/" in address or tab.get("state") == "finished":
            continue
        agent = tab.get("agent")
        if not isinstance(agent, str) or not re.fullmatch(r"[\w.-]+", agent):
            agent = "unknown"
        if item := session(wt, address, agent, tab):
            found.append(item)
    return found


def retire(wt, before):
    # A second occupant may be a reviewer. Shipkit's force switch stops them all.
    now = sessions(wt)
    if not before and not now:
        return
    safe = len(now) == 1 and now[0][3] and now == before
    if not safe or session(wt, *now[0][:2]) != now[0]:
        addresses = dict.fromkeys(t[0] for t in before + now)
        sys.exit(
            "cannot safely end guest sessions. Inspect before closing: "
            + ", ".join(f"hc get {a} --json, hc kill {a}" for a in addresses)
        )
    address = now[0][0]
    # Explicit kill clears the kept resume command. rm only accepts a finished terminal.
    killed = hc("kill", address)
    if (
        killed.get("address") != address
        or killed.get("state") != "finished"
        or hc("rm", address).get("removed") != address
    ):
        sys.exit(f"could not retire {address}, check hc get {address} --json")


def manifest(root):
    files = {}
    for path in root.iterdir():
        if path.is_symlink():
            value = os.readlink(path)
        elif path.is_dir():
            value = manifest(path)
        elif path.is_file():
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").digest()
                value = (path.stat().st_size, digest)
        else:
            sys.exit(f"unsupported plan entry {path.name}")
        files[path.name] = value
    return files


def git(root, *args):
    cmd = ["git", "-C", root, *args]
    return subprocess.check_output(cmd, stderr=subprocess.DEVNULL)


def can_remove(wt, sha, branch, merge):
    tip = "refs/remotes/origin/main"
    git(".", "fetch", "-q", "--no-tags", "origin", f"refs/heads/main:{tip}")
    git(".", "merge-base", "--is-ancestor", merge, tip)
    # 0.1.10 drops the worktree before git branch -d checks its upstream (HEAD when unset).
    upstream = git(wt, "for-each-ref", "--format=%(upstream)", branch).strip()
    try:
        for ref in (tip, upstream or "HEAD"):
            git(".", "merge-base", "--is-ancestor", sha, ref)
    except subprocess.CalledProcessError:
        return False
    return bool(re.fullmatch("refs/heads/wt/[a-z0-9][a-z0-9_-]*", branch))


def prepare(wt, pin, before, sha, branch, pr, merge, close):
    plans, archive = wt / ".planning", Path.cwd() / ".planning"
    common = Path(os.fsdecode(git(".", "rev-parse", "--git-common-dir").rstrip()))
    for dest in (archive, common / ".planning"):
        if dest.is_symlink() or os.path.lexists(dest / pin):
            sys.exit(f"refusing to overwrite a saved plan in {dest}")
    active, local = plans / pin, wt / "mise.local.toml"
    files = (active / "task_plan.md", active / "progress.md", active / ".attestation")
    if (
        any(p.is_symlink() for p in (local, plans, active, *files))
        or not files[0].is_file()
        or tomllib.loads(local.read_text())["env"]["PLAN_ID"] != pin
    ):
        sys.exit("cannot verify the pinned plan")
    branch = f"refs/heads/{branch}"
    if (
        git(".", "symbolic-ref", "HEAD").strip() != b"refs/heads/main"
        or git(wt, "rev-parse", "HEAD").strip() != sha.encode()
        or git(wt, "symbolic-ref", "HEAD").strip() != branch.encode()
        or git(wt, "status", "--porcelain", "-uall", "--ignore-submodules=none")
    ):
        sys.exit("the worktree changed since it was verified")
    for entry in git(wt, "ls-files", "-v", "-z").split(b"\0"):
        if entry[:1].islower() or entry.startswith(b"S "):
            name = os.fsdecode(entry[2:])
            path = wt / name
            try:
                mode = b"100755" if path.lstat().st_mode & 0o100 else b"100644"
            except FileNotFoundError:
                continue  # Sparse checkout.
            if path.is_symlink() or not path.is_file():
                sys.exit("cannot verify a hidden tracked file, keeping the worktree")
            tree = git(wt, "--literal-pathspecs", "ls-tree", "HEAD", "--", name)
            oid = git(wt, "hash-object", "--no-filters", "--", name).strip()
            if tree.partition(b"\t")[0] != mode + b" blob " + oid:
                sys.exit("Git is ignoring a changed tracked file, keeping the worktree")
    remove = not close or can_remove(wt, sha, branch, merge)
    retire(wt, before)
    if close:
        cmd = [sys.executable, "-I", "-B", "-c", close, "--worktree-only"]
        cmd += ["--main-root", wt, "--plan-id", pin]
        cmd += ["--pr", str(pr), "--merge-sha", merge]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, check=True)
    archive.mkdir(mode=0o700, exist_ok=True)
    prefix = f"saved-{wt.name}-{time.time_ns()}-{merge}-"
    saved = Path(tempfile.mkdtemp(prefix=prefix, dir=archive))
    for p in plans.iterdir():
        if not p.is_symlink() and p.is_dir():
            shutil.copytree(p, saved / p.name, symlinks=True)
        else:
            shutil.copy2(p, saved / p.name, follow_symlinks=False)
    if manifest(plans) != manifest(saved):
        sys.exit(f"plan copy differs at {saved}, keeping the worktree")
    return {"saved": str(saved), "remove": remove}


def check(saved, pin, pr, merge):
    old, new = Path(saved) / pin, Path.cwd() / ".planning" / pin
    plan = new / "task_plan.md"
    if new.is_symlink() or plan.is_symlink() or not plan.is_file():
        sys.exit(f"missing landed plan, check the private copy at {saved}")
    lhs, rhs = manifest(old), manifest(new)
    # land-post may append exactly this receipt. Verify every original byte, including progress.
    progress = "progress.md"
    if lhs.get(progress) != rhs.get(progress) and isinstance(rhs.get(progress), tuple):
        original = (old / progress).read_bytes() if progress in lhs else b""
        sep = b"\n" if original and not original.endswith(b"\n") else b""
        stamp = f"- Landed: PR #{pr} merged {merge} (plan closed by pr:land)\n".encode()
        if (new / progress).read_bytes() == original + sep + stamp:
            lhs[progress] = rhs[progress]
    for key in ("task_plan.md", ".attestation"):
        lhs.pop(key, None)
        rhs.pop(key, None)
    if lhs != rhs:
        sys.exit(f"landed plan differs, check the private copy at {saved}")
    return sorted(p.name for p in Path(saved).iterdir() if p.name != pin)


if __name__ == "__main__":
    data = json.load(sys.stdin)
    if "wt" in data:
        data["wt"] = Path(data["wt"])
    try:
        commands = {"sessions": sessions, "prepare": prepare, "check": check}
        sys.stdout.write(json.dumps(commands[sys.argv[1]](**data)) + "\n")
    except subprocess.CalledProcessError as exc:
        step = exc.cmd[3] if exc.cmd[0] == "git" else "plan close"
        sys.exit(f"{step} failed ({exc.returncode})")
