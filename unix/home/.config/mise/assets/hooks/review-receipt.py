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
from tasks.py.push_leak_scan import is_zero, parse_push_records, server_branch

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
    """Exempt only when the diff and every commit since main are plain docs (a stacked layer brings its parents)."""
    diff = proof._branch_diff(Path.cwd(), merge, head)
    if diff is None:
        refuse("cannot read changed paths and modes")
    if not _raw_docs(diff):
        return False
    history = proof._branch_history(Path.cwd(), merge, head)
    if history is None:
        refuse("cannot read branch commit history")
    return _raw_docs(history)


def check(repo: str, ref: str, head: str, local: bytes) -> str:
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
    base = os.environ.get("DOTFILES_PR_BASE") if shipping else ""
    if not base:
        # A push can send another branch or several commits. Ignore local edits.
        mode = git("ls-tree", "--format=%(objectmode)", head, "--", ".shipkit.toml")
        if mode and mode not in ("100644", "100755"):
            refuse("expected a regular .shipkit.toml")
        with reading(".shipkit.toml [ship] base_branch"):
            base = review.configured_base(
                git("cat-file", "blob", f"{head}:.shipkit.toml") if mode else ""
            )
    target = "refs/remotes/origin/" + base
    if base != "main":
        git("check-ref-format", target)
    # As in push_leak_scan: a tracking ref can be stale or moved locally, so the destination decides.
    with reading(f"{base} on the destination"):
        served = server_branch(sys.argv[2], base)
    if not served:
        # Not refuse(): a review can't help here.
        if shipping and base != "main":
            sys.exit(
                f"review-pre-push: the base branch {base} no longer exists on the destination. "
                "Rebase the branch onto the current base and ship it against that base."
            )
        sys.exit(
            f"review-pre-push: the destination has no {base} branch to review against. If the repository is empty, "
            f"create a first commit on its {base} on GitHub, run `git fetch origin`, and rebase the branch onto "
            f"origin/{base}. If the base branch has another name, set [ship] base_branch in .shipkit.toml and commit it."
        )
    rc, tracked = proof._git(Path.cwd(), "rev-parse", "--verify", target + "^{commit}")
    if rc or served != tracked:
        refuse(f"origin/{base} is not the destination's {base}; run git fetch origin")
    merge = git("merge-base", "--all", target, head)
    if not re.fullmatch("[a-f0-9]{40}", merge):
        refuse("no unique merge base")
    if base == "main" and plain_docs(merge, head):
        return ""
    # The review names its receipt after the local branch, or "detached". Git passes HEAD or a commit id as typed
    # (proof:publish sends the checked-out commit by SHA). The receipt must still match this tree and merge base.
    if local.startswith(b"refs/heads/"):
        ref = local.decode()
    elif (local == b"HEAD" or head.encode().startswith(local)) and git(
        "rev-parse", "HEAD"
    ) == head:
        ref = "refs/heads/" + (git("branch", "--show-current") or "detached")
    rnd: dict = {}
    problems = guard["_prepush_review_problems"](
        common,
        ref,
        tree,
        head,
        root=Path.cwd(),
        target=(target, merge),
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
    audit = []
    for local, oid, ref, _ in parse_push_records(sys.stdin.buffer.read()):
        if ref.startswith(b"refs/heads/") and not is_zero(oid.decode()):
            with reading(f"review evidence for {oid[:10].decode()}"):
                kind = check(repo, ref.decode(), oid.decode(), local)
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
