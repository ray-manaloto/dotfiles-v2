"""Sanctioned replies for agents: `gh:reply`.

Raw `gh api ... -f` and `gh issue comment` prompt the owner, which stalled the merge queue whenever a bot review
thread needed an answer. This task is the task-scoped allow (the D95 pattern, like `gh:dispatch`): it posts exactly
one comment, to exactly one of two endpoints, in the pinned repository, with a body read from a size-capped file:

* `--pr N --comment-id ID --body-file F` replies to a review-thread comment
  (`POST repos/<repo>/pulls/N/comments/ID/replies`);
* `--issue N --body-file F` adds an issue or pull request comment (`POST repos/<repo>/issues/N/comments`).

gh is the mise-resolved absolute binary (the resolver ref_publish.py uses) with a sanitised environment, the API
call names `--hostname github.com`, and the body travels as JSON on stdin so no argument is ever built from it.
Anything else exits 2. Run it through `~/.local/bin/dotfiles-sanctioned gh:reply`.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

PINNED_REPOSITORY = "ray-manaloto/dotfiles-v2"
NUMBER = re.compile(r"[1-9][0-9]{0,9}")
GITHUB_HOST = "github.com"
API_VERSION = "2026-03-10"
MAX_BODY_BYTES = 32 * 1024  # GitHub's own limit is 65536 characters
REFUSED = 2


def _load_ref_publish():
    spec = importlib.util.spec_from_file_location(
        "ref_publish", Path(__file__).with_name("ref_publish.py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_owner_acceptance():
    """The acceptance line pattern has one source: owner_acceptance.LINE_RE."""
    spec = importlib.util.spec_from_file_location(
        "owner_acceptance", Path(__file__).with_name("owner_acceptance.py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Refused(Exception):
    """A request the task will not perform; the message names the rule."""


def _number(value: str | None, what: str) -> str:
    if value is None or not NUMBER.fullmatch(value):
        raise Refused(f"{what} must be a positive integer, got {value!r}")
    return value


def endpoint(
    pr: str | None, comment_id: str | None, issue: str | None
) -> tuple[str, str]:
    """Return (description, API path) for the one allowed form, or raise Refused."""
    if (pr is None) == (issue is None):
        raise Refused("give exactly one of --pr (with --comment-id) or --issue")
    if pr is not None:
        number, cid = _number(pr, "--pr"), _number(comment_id, "--comment-id")
        return (
            f"reply to review comment {cid} on PR {number}",
            f"repos/{PINNED_REPOSITORY}/pulls/{number}/comments/{cid}/replies",
        )
    if comment_id is not None:
        raise Refused("--comment-id applies only with --pr")
    number = _number(issue, "--issue")
    return (
        f"comment on #{number}",
        f"repos/{PINNED_REPOSITORY}/issues/{number}/comments",
    )


def body_roots() -> list[Path]:
    """Directories a body file may live in: the caller's worktree and the temp directories."""
    roots = [
        Path("/tmp"),
        Path("/private/tmp"),
    ]  # fixed: a caller-set TMPDIR must never widen the roots
    caller = os.environ.get("DOTFILES_CALLER_DIR")
    if caller:
        roots.append(Path(caller))
    return [root.resolve() for root in roots if root.is_dir()]


def read_body(path: str) -> str:
    """The body file's text: a regular file under a body root, at most MAX_BODY_BYTES, UTF-8, non-blank."""
    target = Path(os.path.abspath(path))
    parent = target.parent.resolve()
    if not any(parent == root or root in parent.parents for root in body_roots()):
        raise Refused(
            f"--body-file {path!r} must live in the caller worktree or a temp directory"
        )
    fd = dir_fd = -1
    try:
        dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        fd = os.open(
            target.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd
        )
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused(f"--body-file {path!r} is not a regular file")
        if (
            target.parent.resolve() != parent
        ):  # a directory swapped for a symlink while we opened
            raise Refused(f"--body-file {path!r} moved while it was being opened")
        raw = os.read(fd, MAX_BODY_BYTES + 1)
    except OSError as exc:
        raise Refused(
            f"--body-file {path!r} is not a readable regular file: {exc}"
        ) from exc
    finally:
        for handle in (fd, dir_fd):
            if handle >= 0:
                os.close(handle)
    if len(raw) > MAX_BODY_BYTES:
        raise Refused(f"--body-file is larger than {MAX_BODY_BYTES} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Refused("--body-file is not UTF-8 text") from exc
    if "\0" in text:
        raise Refused("--body-file contains a NUL byte")
    if not text.strip():
        raise Refused("--body-file is empty")
    if _load_owner_acceptance().LINE_RE.search(text):
        raise Refused(
            "the body carries an OWNER-ACCEPT line: an acceptance is the owner's own comment, never an agent's reply"
        )
    return text


def post(
    api_path: str, body: str, *, gh: str, env: dict[str, str]
) -> subprocess.CompletedProcess:
    cmd = [
        gh,
        "api",
        "--hostname",
        GITHUB_HOST,
        "-X",
        "POST",
        "-H",
        f"X-GitHub-Api-Version: {API_VERSION}",
        api_path,
        "--input",
        "-",
    ]
    return subprocess.run(
        cmd,
        input=json.dumps({"body": body}),
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gh:reply", allow_abbrev=False)
    parser.add_argument("--pr")
    parser.add_argument("--comment-id")
    parser.add_argument("--issue")
    parser.add_argument("--body-file", required=True)
    args = parser.parse_args(argv)  # argparse errors exit 2
    try:
        what, api_path = endpoint(args.pr, args.comment_id, args.issue)
        body = read_body(args.body_file)
    except Refused as exc:
        sys.stderr.write(f"gh:reply: refused: {exc}\n")
        return REFUSED
    rp = _load_ref_publish()
    try:
        gh = rp._resolve_tool("gh", guest_lease=True)
        env = rp._tool_env(rp._sanitized_env(), gh)
    except rp.Refused as exc:
        sys.stderr.write(f"gh:reply: refused: {exc}\n")
        return REFUSED
    proc = post(api_path, body, gh=gh, env=env)
    if proc.returncode != 0:
        sys.stderr.write(
            f"gh:reply: gh failed ({proc.returncode}): {proc.stderr.strip()[:300]}\n"
        )
        return 1
    url = ""
    with contextlib.suppress(ValueError, AttributeError):
        url = str(json.loads(proc.stdout or "{}").get("html_url") or "")
    sys.stdout.write(
        f"posted: {what} in {PINNED_REPOSITORY}" + (f": {url}" if url else "") + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
