"""The privacy:scan gate: this machine's private paths in tracked files, given files or outgoing commits."""

# Ported from cpp-standard's MIT-licensed repotools privacy-scan at 6eec09e9.

import os
import shlex
import subprocess
import sys
from pathlib import Path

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


def privacy_scan(pattern_text: str, files: str, *, outgoing: bool) -> None:
    """Report each private path in the given or tracked files, or in each commit not yet on a remote."""
    patterns = [
        line.encode() for line in pattern_text.split("\n") if len(line) >= SHORTEST
    ]
    if not patterns:
        sys.stderr.write(EMPTY + "\n")
        raise SystemExit(2)
    found: list[str] = []
    if outgoing:
        for commit in subprocess.check_output(
            ["git", "rev-list", "--branches", "--tags", "--not", "--remotes"], text=True
        ).split():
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
                summary = subprocess.check_output(
                    ["git", "log", "-1", "--format=%h %s", commit], text=True
                ).rstrip("\n")
                found.append(f"commit {summary} holds a private path")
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
            exists = path.is_file()
            lines = set(leaks(path.read_bytes(), patterns)) if exists else set()
            if index_name in staged and (
                index_name in changed or not exists or path.is_symlink()
            ):
                data = subprocess.check_output(
                    ["git", "cat-file", "blob", staged[index_name]]
                )
                lines.update(leaks(data, patterns))
            found.extend(f"{name}:{n} holds a private path" for n in sorted(lines))
    if found:
        # Bytes, so a name that is not UTF-8 is printed as git stores it.
        sys.stderr.flush()
        lines = [f"privacy:scan: {line}" for line in found] + [HINT]
        sys.stderr.buffer.write(b"".join(os.fsencode(line + "\n") for line in lines))
        raise SystemExit(1)


if __name__ == "__main__":
    privacy_scan(
        os.environ["PRIVATE_PATTERNS"],
        os.environ.get("usage_file", ""),  # noqa: SIM112 - mise argument
        outgoing=bool(os.environ.get("usage_outgoing")),  # noqa: SIM112 - mise flag
    )
