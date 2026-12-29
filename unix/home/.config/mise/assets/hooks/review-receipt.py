"""The managed Git pre-push hook. Load only the tools shipped beside this file."""

from __future__ import annotations

import json
import os
import posixpath
import re
import runpy
import signal
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import NoReturn
from urllib.parse import unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[6]))
from tasks.py import pr_ship_receipts as proof
from tasks.py import prepush_review as review
from tasks.py.push_leak_scan import is_zero, parse_push_records
from tasks.py.ref_publish import PROOF_BRANCH

from project_harness_overrides import POLICY_HARNESSES, TRUSTED_HOSTS

DOTFILES = review.TASKS.parent
guard = runpy.run_path(str(DOTFILES / proof.GUARD_REL))
COMMAND = 'mise -C "$(git -C "$HOME/.config/mise" rev-parse --show-toplevel)" run pr:review-prepush --repo "$PWD"'


def refuse(reason: str) -> NoReturn:
    sys.exit(
        f"review-pre-push: {reason}. Review the outgoing branch in its worktree:\n  {COMMAND}"
    )


@contextmanager
def reading(what: str):
    try:
        yield
    except Exception as exc:
        # Git input, process arguments and service replies may contain credentials.
        refuse(f"cannot read {what} ({type(exc).__name__})")


def project(url: str) -> str:
    # A Git remote helper can wrap a normal URL as <transport>::<address>.
    url = re.sub(r"^(?:[a-zA-Z][a-zA-Z0-9+.-]*::)+", "", url)
    if "://" not in url:
        if not re.match(r"^[^/:]+:", url):
            return ""  # local path
        url = re.sub(r"^([^/:]+):", r"ssh://\1/", url)
    remote = urlsplit(url)
    if remote.scheme == "file":
        return ""
    if not remote.hostname:
        refuse("cannot identify the Git destination host")
    if (
        unquote(remote.hostname, errors="strict").lower().rstrip(".")
        not in TRUSTED_HOSTS
    ):
        return ""
    path = posixpath.normpath(unquote(remote.path, errors="strict")).lstrip("/")
    match = re.fullmatch(
        r"([a-z0-9-]+)/([a-z0-9_.-]+)", path.lower().removesuffix(".git")
    )
    if not match:
        refuse("cannot identify the GitHub owner and repository")
    return match[2] if match[1] == "ray-manaloto" else ""


def git(*args: str) -> str:
    rc, out = proof._git(Path.cwd(), *args)
    if rc:
        refuse(f"cannot read {args[0]} for the outgoing branch")
    return out


def owner(common: Path, head: str, shipping: bool) -> None:
    from tasks.py.pc_update import agent_process

    agent = agent_process("|".join(POLICY_HARNESSES) + r"|claude/versions/[\d.]+")
    pid = os.getppid()
    while True:
        if pid < 1:
            refuse("cannot read owner process ancestry")
        row = subprocess.check_output(
            ["/bin/ps", "-ww", "-p", str(pid), "-o", "ppid=,args="],
            text=True,
            timeout=2,
        )
        parent, args = row.split(None, 1)
        if not args.strip():
            refuse("cannot read owner process ancestry")
        # A waiver can name a harness. Its text is not the running command.
        if agent.search(re.split(r" --no-ai[= ]", args, maxsplit=1)[0]):
            refuse("owner marker inside an agent harness")
        if pid == 1:
            break
        pid = int(parent)
        # A namespace hides the caller of docker exec. Require both the
        # sanctioned waiver below and a check of the container's init.
        if pid == 0 and shipping:
            pid = 1
    if shipping:
        waiver = json.loads(
            proof.no_ai_record(common, head).read_bytes(),
            object_pairs_hook=guard["_strict_json_object"],
        )
        if waiver["commit"] != head or not waiver["reason"].strip():
            refuse("missing owner waiver for this commit")


def exhausted(passes: list) -> bool:
    names = sorted(review.REVIEWERS)
    if sorted(p["ai"] for p in passes) != names or not all(
        p["reason"].startswith("no allowance (") for p in passes
    ):
        return False
    with reading("live env:quota evidence"):
        live = review.read_allowance(DOTFILES, live=True)
    return all(live[name][0] == "no" for name in names)


def _raw_docs(diff: bytes) -> bool:
    """Each raw diff record has old and new modes, then one NUL-delimited path."""
    fields = diff.split(b"\0")
    if fields[-1] or len(fields) % 2 == 0:
        refuse("malformed Git diff")
    return all(
        re.match(rb":+(?:(?:000000|100644) ){2,}[0-9a-f]{40,} ", record)
        and guard["_is_doc_path"](os.fsdecode(path))
        for record, path in zip(fields[:-1:2], fields[1::2])
    )


def plain_docs(merge: str, head: str) -> bool:
    """Exempt only when both endpoint diff and full branch history are plain docs outside gh stack."""
    diff = proof._branch_diff(Path.cwd(), merge, head)
    if diff is None:
        refuse("cannot read changed paths and modes")
    if not _raw_docs(diff):
        return False
    if guard["_stack_push_process"]():
        return False
    history = proof._branch_history(Path.cwd(), merge, head)
    if history is None:
        refuse("cannot read branch commit history")
    return _raw_docs(history)


def check(
    repo: str,
    ref: str,
    head: str,
    local: bytes,
    pushed: dict[str, str],
    deleted: set[str],
) -> str:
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
        with reading("owner process ancestry or waiver"):
            owner(common, head, shipping)
        return "owner"
    if project(git("remote", "get-url", "origin")) != repo:
        refuse("origin does not identify the destination project's review base")
    # proof:publish sends the checked-out commit by SHA to a throwaway name.
    if (
        local == head.encode()
        and PROOF_BRANCH.fullmatch(ref.removeprefix("refs/heads/"))
        and git("rev-parse", "HEAD") == head
    ):
        rc, sym = proof._git(Path.cwd(), "symbolic-ref", "HEAD")
        if rc == 0 and sym.startswith("refs/heads/"):
            ref = sym
    branch = ref.removeprefix("refs/heads/")
    base = os.environ.get("DOTFILES_PR_BASE") if shipping else ""
    if not base:
        with reading("gh-stack metadata"):
            base = proof.stack_parent(common, branch)
            if local.startswith(b"refs/heads/"):
                local_branch = local.decode().removeprefix("refs/heads/")
                if local_branch != branch:
                    local_base = proof.stack_parent(common, local_branch)
                    if base and local_base and base != local_base:
                        refuse("ambiguous gh-stack parent for renamed push")
                    base = base or local_base
    if not base:
        # A push can send another branch or several commits. Ignore local edits.
        mode = git("ls-tree", "--format=%(objectmode)", head, "--", ".shipkit.toml")
        if mode and mode not in ("100644", "100755"):
            refuse("expected a regular .shipkit.toml")
        with reading(".shipkit.toml [ship] base_branch"):
            base = review.configured_base(
                git("cat-file", "blob", f"{head}:.shipkit.toml") if mode else ""
            )
    remote_target = "refs/remotes/origin/" + base
    if base != "main":
        git("check-ref-format", remote_target)
        if "refs/heads/" + base in deleted:
            refuse("base branch is being deleted in this push")
    target = (
        pushed.get("refs/heads/" + base, remote_target)
        if base != "main"
        else remote_target
    )
    merge = git("merge-base", "--all", target, head)
    if not re.fullmatch("[a-f0-9]{40}", merge):
        refuse("no unique merge base")
    if base == "main" and plain_docs(merge, head):
        return ""
    rnd: dict = {}
    problems = guard["_prepush_review_problems"](
        common,
        ref,
        tree,
        head,
        root=Path.cwd(),
        target=(remote_target, merge),
        selected=rnd,
        check_dispositions=shipping and repo == "dotfiles-v2",
    )
    if problems:
        refuse(problems[0])
    review.validate_round(rnd)
    if rnd["status"] == "reviewed":
        # ls-tree succeeds with empty output for a missing file, unlike an unreadable base.
        if rnd.get("rules") != git(
            "ls-tree", "--format=%(objectname)", target, "--", "REVIEW.md"
        ):
            refuse("the base REVIEW.md changed since the review")
        return ""
    if rnd["status"] == "not_reviewed" and exhausted(rnd["passes"]):
        return "no allowance"
    refuse("neither a proven review nor live proof of exhausted allowance")


def main() -> None:
    if len(sys.argv) != 3 or not sys.argv[2]:
        refuse("missing Git destination")
    repo = project(sys.argv[2])
    if not repo:
        return
    if sys.stdin.isatty():
        refuse("missing Git ref stream")
    records = parse_push_records(sys.stdin.buffer.read())
    pushed: dict[str, str] = {}
    deleted: set[str] = set()
    for _, oid, ref, _ in records:
        if ref.startswith(b"refs/heads/"):
            ref_name, oid_str = ref.decode(), oid.decode()
            if ref_name in pushed or ref_name in deleted:
                refuse("duplicate pushed branch ref")
            if is_zero(oid_str):
                deleted.add(ref_name)
            else:
                pushed[ref_name] = oid_str
    audit = []
    for local, oid, ref, _ in records:
        if ref.startswith(b"refs/heads/") and not is_zero(oid.decode()):
            with reading(f"review evidence for {oid[:10].decode()}"):
                kind = check(repo, ref.decode(), oid.decode(), local, pushed, deleted)
            if kind:
                from tasks.py.pc_update import ts_ns

                audit.append(
                    f"{ts_ns()}\tray-manaloto/{repo}\t{oid.decode()}\t{kind}\n"
                )
    if audit:
        log = Path.home() / ".local/state/dotfiles-v2/review-exceptions.tsv"
        with reading("or append to the review exception log"):
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("a") as out:
                out.writelines(audit)
        for line in audit:
            sys.stderr.write("review-pre-push: NOT REVIEWED " + line)
        sys.stderr.write("Report this exception and its reason on the pull request.\n")


if __name__ == "__main__":
    signal.signal(signal.SIGALRM, lambda *_: refuse("timed out after 30 seconds"))
    signal.alarm(30)
    with reading("Git destination or pre-push ref stream"):
        main()
