"""Copy what a person or agent wrote out of a scratch entry before the cleanup moves it (#1789).

The cleanup only moves an entry whose repositories are clean and pushed, so clones are skipped whole.
The copy is plain folders, so `rg` and qmd can search it. Anything that fails raises `SaveError`,
and the caller then leaves the entry where it is.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time

LIMIT = 5_000_000
SUFFIXES = frozenset(
    [
        ".md",
        ".rst",
        ".org",
        ".adoc",
        ".txt",
        ".html",
        ".pdf",
        ".patch",
        ".diff",
        ".csv",
        ".tsv",
        ".svg",
        ".json",
        ".jsonl",
        ".toml",
        ".yaml",
        ".yml",
        ".pkl",
        ".py",
        ".sh",
        ".bash",
        ".zsh",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".cxx",
        ".hpp",
        ".cppm",
        ".ixx",
        ".cmake",
        ".rs",
        ".go",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".lua",
        ".rb",
        ".sql",
        ".gdb",
        ".bt",
    ]
)
NAMES = frozenset({"Makefile", "Dockerfile", "Containerfile", "justfile"})
# Text about secrets is still a report; in any other file such a name means the secret itself.
PROSE = frozenset({".md", ".rst", ".org", ".adoc", ".html", ".pdf", ".patch", ".diff"})
SECRET_NAME = re.compile(
    r"(^|[._-])(auth|tokens?|credentials?|oauth|oauth_creds|secrets?|passwd|passwords?|keychain|cookies?|env)"
    r"([._-]|$)",
    re.IGNORECASE,
)
SECRET_DIRS = frozenset({"secrets", "credentials"})
# Other people's code and installed tools. Hidden folders and `*cache` folders are left out too.
FOREIGN = frozenset(
    [
        "node_modules",
        "__pycache__",
        "site-packages",
        "vendor",
        "third_party",
        "registry",
        "cargo",
        "installs",
        "plugins",
        "marketplaces",
        "venv",
        "Library",
    ]
)
# A folder with one of these is a clone (git holds it), a cache, a build tree or a virtual environment.
MARKERS = frozenset(
    {".git", "CACHEDIR.TAG", "CMakeCache.txt", "build.ninja", "pyvenv.cfg"}
)

# A folder with all of these is an installed toolchain or package.
PREFIX = frozenset({"bin", "include", "lib", "share"})


class SaveError(Exception):
    """The files of an entry could not be saved."""


def _raise(error: OSError) -> None:
    raise error


def _wanted(path: str, name: str) -> bool:
    if name.startswith("."):
        return False
    suffix = os.path.splitext(name)[1].lower()
    if suffix not in PROSE and SECRET_NAME.search(name):
        return False
    if suffix in SUFFIXES or name in NAMES:
        return True
    if suffix:
        return False
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        return stream.read(2) == b"#!"


def collect(entry: str) -> tuple[list[tuple[str, str]], list[str]]:
    """(path, path below the entry) of each file to save, and the paths that are too large."""
    found: list[tuple[str, str]] = []
    large: list[str] = []

    def add(path: str, below: str) -> None:
        st = os.lstat(path)
        name = os.path.basename(path)
        if not stat.S_ISREG(st.st_mode) or not st.st_size or not _wanted(path, name):
            return
        if os.path.splitext(name)[1].lower() not in PROSE and SECRET_DIRS.intersection(
            below.split(os.sep)[:-1]
        ):
            return
        if st.st_size > LIMIT:
            large.append(below)
        else:
            found.append((path, below))

    mode = os.lstat(entry).st_mode
    if stat.S_ISREG(mode):
        add(entry, os.path.basename(entry))
    elif stat.S_ISDIR(mode):
        for root, dirs, files in os.walk(entry, onerror=_raise):
            bare = "HEAD" in files and {"objects", "refs"} <= set(dirs)
            if bare or MARKERS.intersection(dirs + files) or set(dirs) >= PREFIX:
                dirs.clear()
                continue
            dirs[:] = sorted(
                d
                for d in dirs
                if not d.startswith(".")
                and d not in FOREIGN
                and not d.lower().endswith("cache")
            )
            for name in sorted(files):
                path = os.path.join(root, name)
                add(path, os.path.relpath(path, entry))
    return found, large


def _blob_id(path: str) -> str:
    """The id git gives this content."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        data = stream.read(LIMIT + 1)
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def held_by_git(repos: list[str]) -> set[str]:
    """Ids of everything a ref of one of *repos* reaches. A repository that cannot answer holds nothing."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_NO_LAZY_FETCH"] = "1"  # a partial clone must not ask its remote
    held: set[str] = set()
    for repo in repos:
        argv = ["git", "-c", "core.fsmonitor=false", "-C", repo, "rev-list", "--all"]
        argv += ["--objects", "--no-object-names", "--missing=allow-any"]
        try:
            proc = subprocess.run(
                argv, env=env, capture_output=True, text=True, timeout=120, check=False
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode == 0:
            held.update(proc.stdout.split())
    return held


def new_content(files: list[tuple[str, str]], held: set[str]) -> list[tuple[str, str]]:
    """*files* without what git already holds, and with one copy of each content."""
    by_id: dict[str, tuple[str, str]] = {}
    for source, below in files:
        by_id.setdefault(_blob_id(source), (source, below))
    return [item for blob, item in by_id.items() if blob not in held]


def _sweep(parent: str) -> None:
    """Remove the work folders that a killed run left."""
    for name in os.listdir(parent):
        path = os.path.join(parent, name)
        if name.startswith((".partial-", ".scan-")) and (
            os.lstat(path).st_mtime < time.time() - 86400
        ):
            shutil.rmtree(path, ignore_errors=True)


def _copy(source: str, target: str) -> None:
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as reader:
        st = os.fstat(reader.fileno())
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        with os.fdopen(os.open(target, flags, 0o600), "wb") as writer:
            shutil.copyfileobj(reader, writer)
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))


def _scan(folders: list[str], work: str) -> set[str]:
    """Paths of the files in *folders* in which betterleaks finds a key or a password."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("BETTERLEAKS_", "GITLEAKS_"))
    }
    report = os.path.join(work, "report.json")
    argv = ["betterleaks", "fs", "--no-banner", "--log-level", "error", "--redact"]
    argv += ["--no-allow-signatures", "--exit-code", "0", "-o", report, *folders]
    try:
        proc = subprocess.run(
            argv, cwd=work, env=env, capture_output=True, timeout=600, check=False
        )
        if proc.returncode != 0:
            raise SaveError(f"the secret scanner exited {proc.returncode}")
        with open(report, encoding="utf-8") as stream:
            result = json.load(stream)
        if result["scan"]["state"] != "complete":
            raise SaveError("the secret scan was not complete")
        return {finding["location"]["path"] for finding in result["findings"]}
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        raise SaveError(f"the secret scanner failed: {type(exc).__name__}") from exc


def _drop_secrets(copies: list[str], parent: str) -> int:
    """Delete every copy that holds a key or a password; return how many.

    The scanner passes over some files by their path (`.svg`, lock files, `lib/python*`),
    so each copy is also scanned through a link with a plain name.
    """
    with (
        tempfile.TemporaryDirectory(prefix=".scan-", dir=parent) as plain,
        tempfile.TemporaryDirectory() as work,
    ):
        targets: dict[str, str] = {}
        for number, copy in enumerate(copies):
            link = os.path.join(plain, f"{number}.txt")
            os.link(copy, link)
            targets[os.path.realpath(copy)] = targets[os.path.realpath(link)] = copy
        folder = os.path.commonpath(copies) if len(copies) > 1 else copies[0]
        flagged = set()
        for path in _scan([folder, plain], work):
            copy = targets.get(os.path.realpath(path))
            if copy is None:
                raise SaveError("the secret scanner named a file that was not copied")
            flagged.add(copy)
    for copy in flagged:
        os.unlink(copy)
    return len(flagged)


def save(
    entry: str, root: str, label: str, stamp: str, held: set[str]
) -> tuple[int, list[str]]:
    """Save *entry* under *root*. Returns how many files were copied and which were too large."""
    try:
        files, large = collect(entry)
        files = new_content(files, held)
        if not files:
            return 0, large
        parent = os.path.join(root, label)
        name = os.path.basename(entry).encode("utf-8", "surrogateescape")[:180]
        final = os.path.join(parent, f"{name.decode('utf-8', 'ignore')}.{stamp}")
        if os.path.isdir(final):  # saved by an earlier run; nothing changed since
            return 0, large
        os.makedirs(root, mode=0o700, exist_ok=True)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        _sweep(parent)
        partial = tempfile.mkdtemp(prefix=".partial-", dir=parent)
        try:
            copies = [os.path.join(partial, below) for _, below in files]
            for (source, _), target in zip(files, copies, strict=True):
                os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
                _copy(source, target)
            dropped = _drop_secrets(copies, parent)
            os.rename(partial, final)
        finally:
            if os.path.isdir(partial):
                shutil.rmtree(partial, ignore_errors=True)
    except OSError as exc:
        raise SaveError(exc.strerror or type(exc).__name__) from exc
    return len(files) - dropped, large
