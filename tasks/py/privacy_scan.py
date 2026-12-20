"""The privacy:scan gate: the owner's private paths in tracked files, given files or outgoing commits."""

# Ported from cpp-standard's MIT-licensed repotools privacy-scan at 6eec09e9.

import os
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import push_leak_scan

HINT = "privacy:scan: replace each host path with ~ or a {{ env.HOME }} template"
# Short values (a CI runner's HOME, say) would match ordinary text; only real paths are kept.
SHORTEST = 8
EMPTY = (
    "privacy:scan: no private path known here: this account's home is public and no host private-paths"
    " was delivered; on the host serving this guest run `mise run agents:secrets-write --only <guest> --force`"
)
# The account every container guest runs as (the docker/ubuntu image user, uid 1000). In a guest its home is public
# by design: Dockerfiles, docs and guest config name it in tracked files (#1115).
PUBLIC_ACCOUNTS = ("dev",)
# Where agents:secrets-write delivers the serving host's own private paths into a guest: the container bind and the
# VM's VirtioFS share. A guest's account home is not the owner's, so these carry the paths it must refuse.
DELIVERED = (
    Path("/run/agent-secrets/private-paths"),
    Path("/Volumes/My Shared Files/agent-secrets/private-paths"),
)
GITLINK = b"160000 "


def leaks(data: bytes, patterns: list[bytes]) -> list[int]:
    """Line numbers holding a pattern, as grep -n counts them, in any file whatever bytes it holds.

    The shell scan's grep -I skipped a file it took for binary: BSD grep one with a NUL in its first 32 KiB,
    GNU grep by its own rules. A private path is as public in a binary file, so none is skipped.
    """
    return [
        number
        for number, line in enumerate(data.split(b"\n"), 1)
        if any(p in line for p in patterns)
    ]


def home_account(pattern: str) -> str | None:
    """The account a /home/<a> or /Users/<a> pattern names ('' when rendered from an empty user), else None."""
    for root in ("/home/", "/Users/"):
        if pattern.startswith(root):
            return pattern[len(root) :].rstrip("/")
    return None


def private_patterns(
    pattern_text: str, delivered: tuple[Path, ...] | None = None
) -> list[bytes]:
    """This account's rendered paths plus the host paths delivered to a guest.

    Only a guest, a machine with a mounted agent-secrets folder, treats the image account's home as public; any
    other machine keeps its own home whatever the account is called. A delivered file that exists but cannot be
    read stops the scan: a guest must not pass on fewer paths.
    """
    sources = DELIVERED if delivered is None else delivered
    guest = any(path.parent.is_dir() for path in sources)
    lines = [
        line
        for line in pattern_text.split("\n")
        if not (guest and home_account(line) in PUBLIC_ACCOUNTS)
    ]
    for path in sources:
        try:
            lines.extend(path.read_text(encoding="utf-8").splitlines())
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError) as error:
            sys.stderr.write("privacy:scan: cannot read delivered host private-paths\n")
            raise SystemExit(2) from error
    return [
        line.encode()
        for line in dict.fromkeys(lines)
        if len(line) >= SHORTEST and home_account(line) != ""
    ]


def given(files: str) -> list[str]:
    """The files hk passes, split as bash's eval split them, at a space, tab or newline only.

    usage-lib quotes a word holding a space, tab or newline but not a \\r, which shlex.split would split at.
    """
    lexer = shlex.shlex(files, posix=True)
    lexer.whitespace_split = True
    lexer.whitespace = " \t\n"
    lexer.commenters = ""
    return list(lexer)


def tracked() -> dict[str, str]:
    """Each tracked name and its staged object, but submodules: their commits belong to another repository.

    Read as bytes: text mode turns a \\r in a name into \\n and stops on a name that is not UTF-8.
    """
    listed = push_leak_scan.run_git(
        ["ls-files", "-z", "--stage"], capture_output=True, check=True
    ).stdout
    entries = [entry.split(b"\t", 1) for entry in listed.split(b"\0")[:-1]]
    return {
        os.fsdecode(name): info.split()[1].decode()
        for info, name in entries
        if not info.startswith(GITLINK)
    }


def pushed_commits(
    stdin: bytes,
    hook_args: str,
    *,
    from_ref: str = "",
    to_ref: str = "",
) -> set[str]:
    """Resolve commits with the same target-aware range logic as push_leak_scan.py."""
    if not stdin:
        if hook_args not in {"", " "}:
            push_leak_scan.parse_hook_args(hook_args)
            return set()
        if from_ref or to_ref:
            opts = push_leak_scan.range_log_opts(from_ref, to_ref)
        else:
            # Preserve the interactive standalone mode: inspect commits on local
            # branches and tags that are not reachable from configured remotes.
            opts = ["--branches", "--tags", "--not", "--remotes"]
        resolved = push_leak_scan.run_git(
            ["rev-list", "--stdin"],
            input=("\n".join(opts) + "\n").encode("ascii"),
            capture_output=True,
            check=True,
        )
        return set(resolved.stdout.decode("ascii").splitlines())
    _remote_name, destination = push_leak_scan.parse_hook_args(hook_args)
    commits = push_leak_scan.pushed_commits(stdin, destination)
    return commits or set()


def pushed_noncommit_objects(stdin: bytes) -> dict[str, bytes]:
    """Read newly pushed tag annotations and non-commit ref targets.

    Commit diffs cover files changed by commits. Git's commit walk does not cover
    a newly published tag annotation or a blob/tree ref, so inspect those objects
    directly. Annotated tags may point at another tag or a non-commit object.
    """
    records = push_leak_scan.parse_push_records(stdin)
    found: dict[str, bytes] = {}
    for _local_ref, local_oid, _remote_ref, remote_oid in records:
        local_id = local_oid.decode("ascii")
        if push_leak_scan.is_zero(local_id) or local_id == remote_oid.decode("ascii"):
            continue
        pending = [local_id]
        while pending:
            oid = pending.pop()
            if oid in found:
                continue
            kind = push_leak_scan.run_git(
                ["cat-file", "-t", oid], capture_output=True, check=True
            ).stdout.strip()
            if kind == b"commit":
                continue
            if kind not in {b"tag", b"tree", b"blob"}:
                raise ValueError(f"unsupported outgoing object type for {oid[:12]}")
            data = push_leak_scan.run_git(
                ["cat-file", kind.decode("ascii"), oid],
                capture_output=True,
                check=True,
            ).stdout
            nested_paths: list[bytes] = []
            if kind == b"tag":
                header = data.split(b"\n\n", 1)[0].splitlines()
                targets = [line[7:] for line in header if line.startswith(b"object ")]
                if len(targets) != 1:
                    raise ValueError(f"malformed annotated tag object {oid[:12]}")
                pending.append(targets[0].decode("ascii"))
            elif kind == b"tree":
                entries = push_leak_scan.run_git(
                    ["ls-tree", "-r", "-z", "--full-tree", oid],
                    capture_output=True,
                    check=True,
                ).stdout
                for entry in entries.split(b"\0"):
                    if entry:
                        metadata, name = entry.split(b"\t", 1)
                        _mode, object_kind, object_oid = metadata.split(b" ", 2)
                        if object_kind != b"commit":
                            pending.append(object_oid.decode("ascii"))
                            nested_paths.append(name)
            # `ls-tree -r` supplies full raw-byte paths; tree objects themselves
            # encode only their immediate entry names. Keep gitlink paths excluded
            # with their commit targets above.
            found[oid] = data + b"\0" + b"\0".join(nested_paths)
    return found


def privacy_scan(
    pattern_text: str,
    files: str,
    *,
    outgoing: bool,
    pre_push: bytes = b"",
    hook_args: str = "",
) -> None:
    """Report private paths in selected files or commits named by Git's pre-push input."""
    patterns = private_patterns(pattern_text)
    if not patterns:
        sys.stderr.write(EMPTY + "\n")
        raise SystemExit(2)
    found: list[str] = []
    if outgoing:
        try:
            commits = pushed_commits(
                pre_push,
                hook_args,
                from_ref=os.environ.get("HK_FROM_REF", ""),
                to_ref=os.environ.get("HK_TO_REF", ""),
            )
            noncommit_objects = (
                pushed_noncommit_objects(pre_push) if pre_push.strip() else {}
            )
        except (ValueError, UnicodeDecodeError, subprocess.CalledProcessError) as error:
            sys.stderr.write("privacy:scan: cannot determine pushed commits\n")
            raise SystemExit(2) from error
        for commit in commits:
            # `git show` quotes non-ASCII filenames in its patch by default. Keep
            # the raw NUL-delimited names too, so UTF-8 private paths are matched.
            names = push_leak_scan.run_git(
                [
                    "diff-tree",
                    "--root",
                    "--no-commit-id",
                    "--name-only",
                    "--no-renames",
                    "-r",
                    "-z",
                    "-m",
                    commit,
                ],
                capture_output=True,
                check=True,
            ).stdout
            # git show prints the patch too, so a path added or removed in the diff counts.
            shown = push_leak_scan.run_git(
                [
                    "show",
                    "--patch",
                    "--text",
                    "--no-textconv",
                    "--no-ext-diff",
                    "--root",
                    "--diff-merges=first-parent",
                    "--format=%an <%ae>%n%cn <%ce>%n%B",
                    commit,
                ],
                capture_output=True,
                check=True,
            ).stdout
            if any(p in shown for p in patterns) or any(
                p in name for p in patterns for name in names.split(b"\0") if name
            ):
                found.append(f"commit {commit[:12]} holds a private path")
        for oid, data in noncommit_objects.items():
            if any(p in data for p in patterns):
                found.append(f"object {oid[:12]} holds a private path")
    else:
        staged = tracked()
        # A partial commit can publish different bytes than those currently on disk.
        changed = {
            os.fsdecode(name)
            for name in push_leak_scan.run_git(
                ["diff", "--cached", "--name-only", "--no-renames", "-z"],
                capture_output=True,
                check=True,
            ).stdout.split(b"\0")
            if name
        }
        for name in given(files) if files else staged:
            path = Path(name)
            index_name = os.path.relpath(path)
            if (
                not path.is_symlink()
                and not path.is_file()
                and index_name not in staged
            ):
                sys.stderr.write(
                    "privacy:scan: explicit input is missing from disk and index\n"
                )
                raise SystemExit(2)
            if path.is_symlink():
                lines = set(leaks(os.fsencode(os.readlink(path)), patterns))
            else:
                lines = (
                    set(leaks(path.read_bytes(), patterns)) if path.is_file() else set()
                )
            if index_name in staged and (
                index_name in changed or not path.is_file() or path.is_symlink()
            ):
                data = push_leak_scan.run_git(
                    ["cat-file", "blob", staged[index_name]],
                    capture_output=True,
                    check=True,
                ).stdout
                lines.update(leaks(data, patterns))
            found.extend(f"file:{n} holds a private path" for n in sorted(lines))
    if found:
        # Bytes, so a name that is not UTF-8 is printed as git stores it.
        sys.stderr.flush()
        lines = [f"privacy:scan: {line}" for line in found] + [HINT]
        sys.stderr.buffer.write(b"".join(os.fsencode(line + "\n") for line in lines))
        raise SystemExit(1)


if __name__ == "__main__":
    outgoing = bool(os.environ.get("usage_outgoing"))  # noqa: SIM112 - mise flag
    hook_args = os.environ.get("usage_hook_args", "")  # noqa: SIM112 - mise argument
    # Only hk's pre-push step passes --hook-args, and it writes the push records to the
    # step's stdin and closes it. Any other caller (an agent's Bash tool, a pipe) may hold
    # stdin open forever (#1096), so without hook args stdin is never read.
    privacy_scan(
        os.environ["PRIVATE_PATTERNS"],
        os.environ.get("usage_file", ""),  # noqa: SIM112 - mise argument
        outgoing=outgoing,
        pre_push=(
            sys.stdin.buffer.read()
            if outgoing and hook_args.strip() and not sys.stdin.isatty()
            else b""
        ),
        hook_args=hook_args,
    )
