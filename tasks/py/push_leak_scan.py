#!/usr/bin/env python3
"""Scan every commit a `git push` would publish with betterleaks (hk pre-push step).

hk hands a pre-push step a single from_ref/to_ref pair, so a push of several refs
(`git push origin a b`, or a delete plus an update) used to scan only one of them.
This reads the full ref list from stdin and scans
the union of all pushed commits that the target remote does not have yet.

Without hook input (`hk run pre-push` by hand, `--from-ref`), it falls back to the
HK_FROM_REF..HK_TO_REF range. Stdlib only.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import betterleaks_cli

# betterleaks 2: findings print by default, and `-v`/`--verbose` would turn on credential validation
# (requests to provider APIs), so it must never be passed here. `--include=merges` scans merge patches
# too (the default skips them), so a secret added only while resolving a merge is still caught.
BETTERLEAKS = ["betterleaks", "git", "--redact", "--no-banner", "--include=merges"]
# betterleaks 1 (a host that has not yet synced to the pinned 2.x, or a stale PATH): its CLI has `--verbose`
# for printing and `--log-opts` for the revision set, and no commit-list flag. This flow is exactly what ran before
# the bump, so it still does not scan merge patches; only the 2.x flow above does. Delete it once every host is on 2.x.
BETTERLEAKS_V1 = ["betterleaks", "git", "--redact", "--verbose", "--no-banner"]
MAX_LOG_OPTS_BYTES = 120 * 1024  # Leave room below Linux's 128 KiB per-argument limit.


def git_env() -> dict[str, str]:
    """Run scans against the original objects Git will publish, ignoring replace refs."""
    env = os.environ.copy()
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return env


def run_git(
    args: list[str],
    *,
    input: bytes | None = None,
    capture_output: bool = False,
    check: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    """Invoke local Git with replacement objects disabled."""
    return subprocess.run(
        ["git", *args],
        env=git_env(),
        input=input,
        capture_output=capture_output,
        check=check,
    )


def is_zero(oid: str) -> bool:
    """True for git's all-zero object id (a deleted or new ref), any hash length."""
    return bool(oid) and set(oid) == {"0"}


def parse_hook_args(hook_args: str) -> tuple[str, str]:
    """Split flattened Git hook arguments without truncating direct destinations.

    Git passes the destination as both arguments when invoked directly by path or
    URL. If that destination contains spaces, hk's single string argument contains
    the same field twice; detect that exact form before splitting a named remote.
    """
    midpoint = len(hook_args) // 2
    if (
        len(hook_args) % 2 == 1
        and hook_args[midpoint] == " "
        and hook_args[:midpoint] == hook_args[midpoint + 1 :]
        and hook_args[:midpoint]
    ):
        destination = hook_args[:midpoint]
        return destination, destination
    remote_name, separator, destination = hook_args.partition(" ")
    if not separator or not remote_name or not destination:
        raise ValueError("missing pre-push remote name and destination")
    return remote_name, destination


def parse_push_records(
    hook_stdin: bytes,
) -> list[tuple[bytes, bytes, bytes, bytes]]:
    """Parse Git pre-push records without decoding ref names.

    Git separates records with LF and the four fields with ASCII spaces. Ref names
    may contain non-ASCII bytes (including bytes that are not valid UTF-8), so only
    the object ID fields are decoded after validating their byte representation.
    """
    records: list[tuple[bytes, bytes, bytes, bytes]] = []
    if not hook_stdin:
        return records
    lines = hook_stdin.split(b"\n")
    # Git terminates its last record with LF. Accept that one terminator, while
    # refusing blank records inside a non-empty stream (including b"\n").
    if lines[-1] == b"":
        lines.pop()
    for raw in lines:
        fields = raw.split(b" ")
        if len(fields) != 4 or any(not field for field in fields):
            raise ValueError(f"unexpected pre-push line: {raw!r}")
        local_ref, local_oid, remote_ref, remote_oid = fields
        if not all(
            re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", oid)
            for oid in (local_oid, remote_oid)
        ):
            raise ValueError(f"unexpected object ID in pre-push line: {raw!r}")
        records.append((local_ref, local_oid, remote_ref, remote_oid))
    return records


def known_commits(oids: list[str]) -> set[str]:
    """The subset of ``oids`` that name commits in the local object store (one git call)."""
    if not oids:
        return set()
    result = run_git(
        ["cat-file", "--batch-check=%(objecttype)"],
        input="".join(f"{oid}^{{commit}}\n" for oid in oids).encode("ascii"),
        capture_output=True,
        check=False,
    )
    answers = result.stdout.decode("ascii", errors="replace").splitlines()
    if result.returncode != 0 or len(answers) != len(oids):
        return set()
    return {oids[i] for i, kind in enumerate(answers) if kind == "commit"}


def _ls_remote(remote: str, *patterns: str) -> list[tuple[str, bytes]]:
    """(oid, ref) rows of the branches and tags the push target holds now. Raises if it cannot be listed."""
    result = run_git(
        ["ls-remote", "--heads", "--tags", "--", remote, *patterns],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        # Transport and credential-helper diagnostics can contain arbitrary secrets.
        raise ValueError(
            f"git ls-remote of the push target failed (exit {result.returncode})"
        )
    rows: list[tuple[str, bytes]] = []
    for row in result.stdout.split(b"\n"):
        oid, _, ref = row.partition(b"\t")
        if oid.strip():
            rows.append((oid.strip().decode("ascii", errors="replace"), ref.strip()))
    return rows


def server_oids(remote: str) -> list[str]:
    """Branch and tag oids the push target holds right now (`git ls-remote`).

    Local tracking refs can be stale (a server branch deleted without `fetch --prune`),
    so they must not decide what counts as already published. Raises if the server
    cannot be listed, which blocks the push rather than scanning too little.
    """
    oids: list[str] = []
    for oid, _ in _ls_remote(remote):
        if oid not in oids:
            oids.append(oid)
    return oids


def server_branch(remote: str, branch: str) -> str:
    """The oid of `refs/heads/<branch>` on the push target right now, or "" if it has none (raises like server_oids)."""
    ref = f"refs/heads/{branch}"
    found = [oid for oid, name in _ls_remote(remote, ref) if name == ref.encode()]
    return found[0] if len(found) == 1 else ""


def push_log_opts(hook_stdin: bytes, remote: str) -> list[str] | None:
    """git-log arguments covering every commit the push publishes, or None if it publishes none.

    Each hook line is ``<local ref> <local oid> <remote ref> <remote oid>``. Deletes
    (all-zero local oid) publish nothing. Every other local oid is a tip to scan; the
    remote oids it replaces bound the scan, plus (for new refs or unfetched bases) the
    branch and tag tips the server holds.
    """
    tips: dict[str, None] = {}
    replaced: dict[str, None] = {}
    new_refs = 0
    for (
        _local_ref,
        local_oid_bytes,
        _remote_ref,
        remote_oid_bytes,
    ) in parse_push_records(hook_stdin):
        local_oid = local_oid_bytes.decode("ascii")
        remote_oid = remote_oid_bytes.decode("ascii")
        if is_zero(local_oid):
            continue
        tips[local_oid] = None
        if is_zero(remote_oid):
            new_refs += 1
        else:
            replaced[remote_oid] = None
    if not tips:
        return None
    # A replaced remote oid we never fetched (e.g. before a force push) cannot bound the
    # scan; leaving it out only makes the scan wider.
    known = known_commits(list(replaced))
    bases = [oid for oid in replaced if oid in known]
    # New refs (or unfetched bases) have no oid of their own to stop at, so bound them by
    # what the server holds now. Server oids we never fetched cannot bound anything.
    if new_refs or len(bases) < len(replaced):
        if not remote:
            raise ValueError("pre-push input has new refs but no remote to list")
        listed = server_oids(remote)
        on_server = known_commits(listed)
        bases += [oid for oid in listed if oid in on_server and oid not in bases]
    return [*tips, "--not", *bases]


def pushed_commits(hook_stdin: bytes, remote: str) -> set[str] | None:
    """Resolve the same exact-target range used by the push leak gate to commit IDs."""
    opts = push_log_opts(hook_stdin, remote)
    if opts is None:
        return None
    result = run_git(
        ["rev-list", "--stdin"],
        input=("\n".join(opts) + "\n").encode("ascii"),
        capture_output=True,
        check=True,
    )
    return set(result.stdout.decode("ascii").splitlines())


def range_log_opts(from_ref: str, to_ref: str) -> list[str]:
    """Fallback for runs without hook input: the hk range.

    A delete's all-zero to_ref is no range at all, and hk may have picked it from a
    push that also updates other refs, so scan every local commit no remote has yet.
    """
    if not from_ref or not to_ref:
        raise ValueError("no pre-push input and no HK_FROM_REF/HK_TO_REF range")
    if is_zero(to_ref):
        return ["--all", "--not", "--remotes"]
    if is_zero(from_ref):  # a new ref: no old tip, so bound by what any remote holds
        return [to_ref, "--not", "--remotes"]
    return [f"{from_ref}..{to_ref}"]


def betterleaks_major() -> int:
    """Major version of the betterleaks on PATH (shared with the other scans: betterleaks_cli)."""
    return betterleaks_cli.major()


def scan_with_betterleaks_v1(opts: list[str]) -> int:
    log_opts = " ".join(opts)
    if len(log_opts.encode()) <= MAX_LOG_OPTS_BYTES:
        return subprocess.run(
            [*BETTERLEAKS_V1, "--log-opts=" + log_opts], env=git_env(), check=False
        ).returncode

    # Resolve the same revision set through Git's stdin, then scan bounded batches.
    # Betterleaks 1's custom git log command does not forward stdin to Git.
    commits = (
        run_git(
            ["rev-list", "--stdin"],
            input=("\n".join(opts) + "\n").encode("ascii"),
            capture_output=True,
            check=True,
        )
        .stdout.decode("ascii")
        .splitlines()
    )
    for start in range(0, len(commits), 1000):
        batch = " ".join(commits[start : start + 1000])
        result = subprocess.run(
            [*BETTERLEAKS_V1, "--log-opts=--no-walk " + batch],
            env=git_env(),
            check=False,
        )
        if result.returncode:
            return result.returncode
    return 0


def scan_with_betterleaks(opts: list[str]) -> int:
    if betterleaks_major() < 2:
        return scan_with_betterleaks_v1(opts)
    # Resolve the revision set through Git's stdin (no argument size limit), then hand the
    # exact commit ids to betterleaks 2, which reads Git in process and walks no history of
    # its own. An empty list selects no commits.
    commits = (
        run_git(
            ["rev-list", "--stdin"],
            input=("\n".join(opts) + "\n").encode("ascii"),
            capture_output=True,
            check=True,
        )
        .stdout.decode("ascii")
        .splitlines()
    )
    return subprocess.run(
        [*BETTERLEAKS, "--commit-list-file=-"],
        input=("\n".join(commits) + "\n").encode("ascii") if commits else b"",
        env=git_env(),
        check=False,
    ).returncode


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        sys.stderr.write(
            "usage: push_leak_scan.py <hook_args> (ref updates on stdin)\n"
        )
        return 2
    try:
        hook_stdin = sys.stdin.buffer.read()
        if hook_stdin:
            _remote_name, destination = parse_hook_args(argv[0])
            opts = push_log_opts(hook_stdin, destination)
        elif argv[0] in {"", " "}:
            # With no Git remote, hk renders its two empty arguments as one space.
            opts = range_log_opts(
                os.environ.get("HK_FROM_REF", ""), os.environ.get("HK_TO_REF", "")
            )
        else:
            parse_hook_args(argv[0])
            # An up-to-date Git push supplies a remote but no ref records.
            opts = None
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"push-leak-scan: {exc}\n")
        return 2
    if opts is None:
        sys.stdout.write("push-leak-scan: push publishes no commits; nothing to scan\n")
        return 0
    try:
        return scan_with_betterleaks(opts)
    except (OSError, subprocess.CalledProcessError) as exc:
        sys.stderr.write(f"push-leak-scan: could not scan pushed commits: {exc}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
