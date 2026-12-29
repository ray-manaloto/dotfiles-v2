"""The managed Git pre-push hook. Load only the tools shipped beside this file."""

from __future__ import annotations

import json
import os
import re
import runpy
import signal
import subprocess
import sys
import uuid
from pathlib import Path
from typing import NoReturn
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parents[6]))
from tasks.py import pr_ship_receipts as proof
from tasks.py import prepush_review as review
from tasks.py.push_leak_scan import is_zero, parse_push_records

DOTFILES = review.TASKS.parent
guard = runpy.run_path(str(DOTFILES / proof.GUARD_REL))
TARGET = re.compile(
    r"(?:(?:https?|git|(?:git\+)?ssh|ssh\+git)://(?:[^/]*@)?(?:ssh\.)?github\.com\.?(?::\d+)?/|"
    r"(?:[^/@:]+@)?(?:ssh\.)?github\.com\.?:)/*ray-manaloto/([a-z0-9_.-]+?)(?:\.git)?/*",
    re.I | re.ASCII,
)
COMMAND = 'mise -C "$(git -C "$HOME/.config/mise" rev-parse --show-toplevel)" run pr:review-prepush --repo "$PWD"'


def refuse(reason: str) -> NoReturn:
    sys.exit(
        f"review-pre-push: {reason}. Review the outgoing branch in its worktree:\n  {COMMAND}"
    )


def git(*args: str) -> str:
    rc, out = proof._git(Path.cwd(), *args)
    if rc:
        refuse(f"cannot read {args[0]} for the outgoing branch")
    return out


def owner(common: Path, head: str, shipping: bool) -> None:
    from tasks.py.pc_update import AGENT_PROCESS

    pid = os.getppid()
    while pid > 1:
        row = subprocess.check_output(
            ["/bin/ps", "-ww", "-p", str(pid), "-o", "ppid=,args="],
            text=True,
            timeout=2,
        )
        parent, args = row.split(None, 1)
        if AGENT_PROCESS.search(args):
            refuse("owner marker inside an agent harness")
        pid = int(parent)
    if shipping:
        waiver = json.loads(proof.no_ai_record(common, head).read_bytes())
        if waiver["commit"] != head or not waiver["reason"].strip():
            refuse("missing owner waiver for this commit")


def exhausted(passes: list) -> bool:
    names = sorted(review.REVIEWERS)
    if (
        sorted(
            p["ai"]
            for p in passes
            if p["ok"] is False and p["reason"].startswith("no allowance (")
        )
        != names
    ):
        return False
    rows = review.agent_allowance.readings(
        review.TASKS, names, lambda cmd: review.launch(cmd, DOTFILES, 20)[:2]
    )
    return sorted(r["harness"] for r in rows) == names and all(
        q["probe_ok"] is True
        and q["fresh"] is True
        and q["can_review"] == "no"
        and q["reason"].strip()
        for q in (r["quota"] for r in rows)
    )


def check(repo: str, ref: str, head: str) -> str:
    directory, tree = git(
        "rev-parse",
        "--path-format=absolute",
        "--git-common-dir",
        "--verify",
        f"{head}^{{tree}}",
    ).rsplit("\n", 1)
    common = Path(directory)
    shipping = os.environ.get(guard["SHIP_PUSH_ENV"]) == "1"
    if os.environ.get(guard["OWNER_PUSH_ENV"]) == "1":
        owner(common, head, shipping)
        return "owner"
    base = os.environ.get("DOTFILES_PR_BASE", "main") if shipping else "main"
    target = "refs/remotes/origin/" + base
    merge = git("merge-base", "--all", target, head)
    if not re.fullmatch("[a-f0-9]{40}", merge):
        refuse("no unique merge base")
    paths = git("diff", "--name-only", "--no-renames", "-z", merge, head)
    if base == "main" and all(guard["_is_doc_path"](p) for p in paths.split("\0") if p):
        return ""
    rnd: dict = {}
    problems = guard["_prepush_review_problems"](
        common,
        ref,
        tree,
        head,
        root=Path.cwd(),
        base_ref=target,
        selected=rnd,
        check_dispositions=shipping and repo == "dotfiles-v2",
    )
    if problems:
        refuse(problems[0].partition(" although pr:ship")[0])
    if rnd["stopped"] and not rnd.get("answer", "").strip():
        refuse("missing answer to the blocker")
    if rnd["status"] == "reviewed" and any(
        p["ok"] is True
        and p["ai"] in review.REVIEWERS
        and uuid.UUID(p["usage"]["session"])
        for p in rnd["passes"]
    ):
        return ""
    if rnd["status"] == "not_reviewed" and exhausted(rnd["passes"]):
        return "no allowance"
    refuse("neither a proven review nor live proof of exhausted allowance")


def main() -> None:
    if len(sys.argv) != 3 or not sys.argv[2]:
        refuse("missing Git destination")
    match = TARGET.fullmatch(unquote(sys.argv[2]))
    if not match:
        return
    repo = match[1].lower()
    audit = []
    for _, oid, ref, _ in parse_push_records(sys.stdin.buffer.read()):
        if ref.startswith(b"refs/heads/") and not is_zero(oid.decode()):
            kind = check(repo, ref.decode(), oid.decode())
            if kind:
                from tasks.py.pc_update import ts_ns

                audit.append(
                    f"{ts_ns()}\tray-manaloto/{repo}\t{oid.decode()}\t{kind}\n"
                )
    if audit:
        log = Path.home() / ".local/state/dotfiles-v2/review-exceptions.tsv"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as out:
            out.writelines(audit)
        for line in audit:
            sys.stderr.write("review-pre-push: NOT REVIEWED " + line)


if __name__ == "__main__":
    signal.signal(signal.SIGALRM, lambda *_: refuse("timed out after 30 seconds"))
    signal.alarm(30)
    try:
        main()
    except (
        OSError,
        ValueError,
        TypeError,
        LookupError,
        AttributeError,
        subprocess.SubprocessError,
        review.Unproven,
    ) as exc:
        refuse(
            f"cannot read Git input, review evidence or exception record ({type(exc).__name__})"
        )
