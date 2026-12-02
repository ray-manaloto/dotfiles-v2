"""The privacy:scan gate: this machine's private paths in tracked files, given files or outgoing commits."""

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
# The task always renders /Users/<user>/, 8 characters even for an empty user; a direct call may not.
EMPTY = "privacy:scan: no patterns rendered"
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
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--stage"], capture_output=True, check=True
    ).stdout
    entries = [entry.split(b"\t", 1) for entry in listed.split(b"\0")[:-1]]
    return {
        os.fsdecode(name): info.split()[1].decode()
        for info, name in entries
        if not info.startswith(GITLINK)
    }


def pushed_commits(stdin: bytes, hook_args: str) -> set[str]:
    """Resolve commits with the same target-aware range logic as push_leak_scan.py."""
    if not stdin.strip():
        raise ValueError("no pre-push ref updates received")
    words = hook_args.split(maxsplit=1)
    if len(words) < 2:
        raise ValueError("missing pre-push remote name and URL")
    commits = push_leak_scan.pushed_commits(stdin.decode("ascii"), words[1])
    return commits or set()


def privacy_scan(
    pattern_text: str,
    files: str,
    *,
    outgoing: bool,
    pre_push: bytes = b"",
    hook_args: str = "",
) -> None:
    """Report private paths in selected files or commits named by Git's pre-push input."""
    patterns = [
        line.encode() for line in pattern_text.split("\n") if len(line) >= SHORTEST
    ]
    if not patterns:
        sys.stderr.write(EMPTY + "\n")
        raise SystemExit(2)
    found: list[str] = []
    if outgoing:
        try:
            commits = pushed_commits(pre_push, hook_args)
        except (ValueError, UnicodeDecodeError, subprocess.CalledProcessError) as error:
            sys.stderr.write("privacy:scan: cannot determine pushed commits\n")
            raise SystemExit(2) from error
        for commit in commits:
            # git show prints the patch too, so a path added or removed in the diff counts.
            shown = subprocess.run(
                [
                    "git",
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
            if any(p in shown for p in patterns):
                found.append(f"commit {commit[:12]} holds a private path")
    else:
        staged = tracked()
        # A partial commit can publish different bytes than those currently on disk.
        changed = {
            os.fsdecode(name)
            for name in subprocess.check_output(
                ["git", "diff", "--cached", "--name-only", "--no-renames", "-z"]
            ).split(b"\0")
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
                data = subprocess.check_output(
                    ["git", "cat-file", "blob", staged[index_name]]
                )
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
    privacy_scan(
        os.environ["PRIVATE_PATTERNS"],
        os.environ.get("usage_file", ""),  # noqa: SIM112 - mise argument
        outgoing=outgoing,
        pre_push=sys.stdin.buffer.read() if outgoing else b"",
        hook_args=os.environ.get("usage_hook_args", ""),  # noqa: SIM112 - mise argument
    )
