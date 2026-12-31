"""Copy what a person or agent wrote out of a scratch entry before the cleanup moves it (#1789).

The cleanup only moves an entry whose repositories are clean and pushed, so clones are skipped whole.
The copy is plain folders, so `rg` and qmd can search it. What is left out is named in `NOT-SAVED.txt`
beside the copy. Anything that fails raises `SaveError`, and the caller then leaves the entry where it is.
"""

from __future__ import annotations

import bisect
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
# More than this in one entry is a data set or an unpacked source tree, not notes: the entry stays.
MOST_BYTES = 500_000_000
MOST_FILES = 100_000
SECRET = "possible key, password or cookie"
SIGN_IN = "sign-in or cookie file"
NOT_TEXT = "not plain text"
CUT = "lines with a possible key, password or cookie removed"
# What the filter saw in a file. It can be wrong, so the original must stay (#1855).
# Lists of earlier runs hold these words: a changed one must keep its old form here.
REFUSED = (SECRET, SIGN_IN, NOT_TEXT, CUT)
RECORD = "NOT-SAVED.txt"
RECORDS = re.compile(r"NOT-SAVED(\.[0-9]+)?\.txt")
TWIN = "same content as "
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
        ".jq",
        ".bats",
        ".awk",
        ".proto",
        ".alloy",
        ".caddyfile",
        ".tsx",
        ".ipp",
        ".inl",
        ".conf",
        ".cfg",
        ".ini",
        ".service",
        ".timer",
        ".rules",
        ".jinja2",
        ".tera",
        ".ipynb",
        ".tex",
        ".cu",
        ".cuh",
        ".java",
        ".kt",
        ".swift",
        ".asm",
        ".s",
        ".ld",
        ".nix",
        ".mk",
        ".ps1",
    ]
)
NAMES = frozenset(
    {"Makefile", "Dockerfile", "Containerfile", "justfile", "Caddyfile", "Brewfile"}
)
# A file without a suffix that people write by hand: README, NOTES, TODO, FINDINGS.
CAPITALS = re.compile(r"[A-Z][A-Z0-9_-]+")
# Text files from which single lines can be taken out; any other file with a secret is left out.
LINEWISE = frozenset(
    {".md", ".rst", ".org", ".adoc", ".txt", ".html", ".patch", ".diff", ""}
)
# The scanner passes over sessions. These are the shapes they are stored in.
# A quote or a tab may stand as it is or escaped, inside a JSON string.
# A cookie jar, a netrc or a recorded request:
JAR = re.compile(
    rb"(?i)#( Netscape)? HTTP Cookie File"
    rb"|(\t|\\t)(TRUE|FALSE)(\t|\\t)[^\t\\\n]*(\t|\\t)(TRUE|FALSE)(\t|\\t)\d+"
    rb"|\bmachine\s+\S+(\s|\\n)+login\s+\S+((\s|\\n)+account\s+\S+)?(\s|\\n)+password\s+\S+"
    rb"|\x22name\\*\x22\s*:\s*\\*\x22(set-)?cookie\\*\x22"
)
# A browser's saved state or an exported cookie list:
STATE = re.compile(
    rb"\x22(httpOnly|hostOnly)\\*\x22\s*:|\x22cookies\\*\x22\s*:\s*[\[{]\s*[^\]}\s]"
)
STATE_VALUE = re.compile(rb"\x22value\\*\x22\s*:")
# A cookie or an access token in a header, on a command line or in code:
COOKIE = re.compile(
    rb"(?i)cookie[\\\x22\x27]*\s*:\s*[\\\x22\x27]*[\w.-]+=[^\s;\\\x22\x27]+"
    rb"|authorization[\\\x22\x27]*\s*[:=]\s*[\\\x22\x27]*(bearer|basic|token)\s+[\w.~+/=-]{16,}"
    rb"|(\s-b|--cookie)[ =]+[\x22\x27]?[\w.-]+=[^\s;\x22\x27]+"
    rb"|\bcookies?[\x22\x27]?\]?\s*[:=]\s*\{\s*[\x22\x27][^}\n]*[:=]"
)
# Text about secrets is still a report; in any other file such a name means the secret itself.
PROSE = frozenset({".md", ".rst", ".org", ".adoc", ".html", ".pdf", ".patch", ".diff"})
SECRET_NAME = re.compile(
    r"(^|[._-])(auth|tokens?|credentials?|oauth|oauth_creds|secrets?|passwd|passwords?|keychain|cookies?|env|netrc|htpasswd|kubeconfig|api[_-]?keys?|private[_-]?key|storage[_-]?state)"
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
# The folders of an installed toolchain, package or virtual environment.
PREFIX = frozenset({"bin", "include", "lib", "share"})
# What a CMake build makes for itself.
GENERATED = frozenset({"CMakeFiles", "_deps"})


class SaveError(Exception):
    """The files of an entry could not be saved."""


class TooMuch(Exception):
    """There is more to save than one entry should hold: it stays, and nothing has failed."""


def _raise(error: OSError) -> None:
    raise error


def sign_in(data: bytes, suffix: str) -> bool:
    """Whether a file that is not a report is to be left out for the login session in it.

    A text file with a cookie header only loses that line; a jar, netrc or saved state goes whole.
    """
    whole = (JAR, STATE) if suffix in LINEWISE else (JAR, STATE, COOKIE)
    return any(pattern.search(data) for pattern in whole)


def session_lines(data: bytes) -> set[int]:
    """The lines of a report that hold a login session."""
    ends = [match.start() for match in re.finditer(rb"\n", data)]
    patterns = [JAR, COOKIE] + ([STATE, STATE_VALUE] if STATE.search(data) else [])
    lines: set[int] = set()
    for pattern in patterns:
        for match in pattern.finditer(data):
            first = bisect.bisect_left(ends, match.start()) + 1
            last = bisect.bisect_left(ends, match.end()) + 1
            lines.update(range(first, last + 1))
    return lines


def _left_out(path: str, name: str, below: str) -> str | None:
    """Why the file is not copied, or None when it is."""
    if name.startswith("."):
        return "hidden"
    suffix = os.path.splitext(name)[1].lower()
    secret = SECRET_NAME.search(name) or SECRET_DIRS.intersection(
        below.split(os.sep)[:-1]
    )
    if suffix not in PROSE and secret:
        return "name of a secret"
    if suffix in SUFFIXES or name in NAMES:
        return None
    if suffix:
        return "other kind of file"
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        head = stream.read(4096)
    if head.startswith(b"#!") or (CAPITALS.fullmatch(name) and b"\0" not in head):
        return None
    return "other kind of file"


def _folder_left_out(name: str) -> str | None:
    if name.startswith("."):
        return "hidden folder"
    if name in FOREIGN or name.lower().endswith("cache"):
        return "folder of installed or downloaded files"
    return None


def collect(entry: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """(path, path below the entry) of each file to save, and (reason, path) of what is left out."""
    found: list[tuple[str, str]] = []
    left: list[tuple[str, str]] = []

    def add(path: str, below: str) -> None:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or not st.st_size:
            left.append(("empty, a link or a special file", below))
            return
        reason = _left_out(path, os.path.basename(path), below)
        if reason is None and st.st_size > LIMIT:
            reason = "over 5 MB"
        if reason:
            left.append((reason, below))
        else:
            found.append((path, below))

    mode = os.lstat(entry).st_mode
    if stat.S_ISREG(mode):
        add(entry, os.path.basename(entry))
    elif stat.S_ISDIR(mode):
        for root, dirs, files in os.walk(entry, onerror=_raise):
            here = os.path.relpath(root, entry)
            bare = "HEAD" in files and {"objects", "refs"} <= set(dirs)
            if bare or ".git" in dirs or ".git" in files:
                left.append(("clone", here))
                dirs.clear()
                continue
            if "CACHEDIR.TAG" in files:
                left.append(("folder of installed or downloaded files", here))
                dirs.clear()
                continue
            skipped = []
            if "pyvenv.cfg" in files or set(dirs) >= PREFIX:
                installed = PREFIX | {"lib64"}
                skipped = [("folder of installed or downloaded files", installed)]
            if "CMakeCache.txt" in files or "build.ninja" in files:
                skipped.append(("build tree", GENERATED))
            for reason, names in skipped:
                for name in [d for d in dirs if d in names]:
                    left.append((reason, os.path.normpath(os.path.join(here, name))))
                    dirs.remove(name)
            for name in sorted(dirs):
                reason = _folder_left_out(name)
                if not reason and os.path.islink(os.path.join(root, name)):
                    reason = "empty, a link or a special file"
                if reason:
                    left.append((reason, os.path.normpath(os.path.join(here, name))))
            dirs[:] = sorted(d for d in dirs if not _folder_left_out(d))
            for name in sorted(files):
                path = os.path.join(root, name)
                add(path, os.path.relpath(path, entry))
    return found, left


def _blob_id(path: str) -> str:
    """The id git gives this content."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        data = stream.read(LIMIT + 1)
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def held_by_git(repos: list[str]) -> set[str]:
    """Ids of everything a remote branch of one of *repos* reaches; one that cannot answer holds nothing.

    Stashes and local branches do not count: they can be dropped, and then the copy was the last one.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_NO_LAZY_FETCH"] = "1"  # a partial clone must not ask its remote
    held: set[str] = set()
    for repo in repos:
        argv = [
            "git",
            "-c",
            "core.fsmonitor=false",
            "-C",
            repo,
            "rev-list",
            "--remotes",
        ]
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


def new_content(
    files: list[tuple[str, str]], held: set[str]
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """*files* without what git already holds and with one copy of each content, and why the rest is out.

    A PDF and a text file of equal bytes both stay: only one of them survives the scan, and which depends
    on the bytes.
    """
    by_id: dict[tuple[str, bool], tuple[str, str]] = {}
    left: list[tuple[str, str]] = []

    def strictness(item: tuple[str, str]) -> int:
        suffix = os.path.splitext(item[1])[1].lower()
        return 0 if suffix in PROSE else 1 if suffix in LINEWISE else 2

    # A report first: of two equal files the one that keeps its other lines must be the one kept.
    for source, below in sorted(files, key=strictness):
        blob = _blob_id(source)
        if blob in held:
            left.append(("already on a remote branch", below))
        elif (key := (blob, below.lower().endswith(".pdf"))) in by_id:
            left.append((TWIN + by_id[key][1], below))
        else:
            by_id[key] = (source, below)
    return list(by_id.values()), left


# A finished copy ends in the stamp `save` was given; a work folder never does.
SAVED = re.compile(r"\.[0-9]{8}T[0-9]{6}\Z")


def _sweep(parent: str) -> None:
    """Remove the work folders that a killed run left."""
    for name in os.listdir(parent):
        path = os.path.join(parent, name)
        if (
            name.startswith((".partial-", ".scan-"))
            and not SAVED.search(name)  # an entry may be named like a work folder
            and os.lstat(path).st_mtime < time.time() - 86400
        ):
            shutil.rmtree(path, ignore_errors=True)


def _copy(source: str, target: str) -> None:
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as reader:
        st = os.fstat(reader.fileno())
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        with os.fdopen(os.open(target, flags, 0o600), "wb") as writer:
            head = reader.read(2)
            if head in (b"\xff\xfe", b"\xfe\xff"):  # the scanner cannot read UTF-16
                data = head + reader.read()
                writer.write(data.decode("utf-16", "replace").encode("utf-8"))
            else:
                writer.write(head)
                shutil.copyfileobj(reader, writer)
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))


def _scan(folders: list[str], work: str) -> list[tuple[str, int, int]]:
    """(path, first line, last line) of each key or password that betterleaks finds in *folders*."""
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
        found = [finding["location"] for finding in result["findings"]]
        return [(at["path"], at["start_line"], at["end_line"]) for at in found]
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        raise SaveError(f"the secret scanner failed: {type(exc).__name__}") from exc


def _scanned(copies: list[str], parent: str) -> dict[str, set[int]]:
    """The lines of each copy that hold a key or a password.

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
        lines: dict[str, set[int]] = {}
        for path, first, last in _scan([folder, plain], work):
            # `--redact` also blanks a flagged value in a path: then every copy that fits is flagged.
            found = os.path.realpath(path)
            if found in targets:
                named = {targets[found]}
            else:
                fits = re.escape(found).replace("REDACTED", ".*")
                named = {c for known, c in targets.items() if re.fullmatch(fits, known)}
            if not named:
                raise SaveError("the secret scanner named a file that was not copied")
            for copy in named:
                lines.setdefault(copy, set()).update(range(first, last + 1))
    for copy in copies:
        with open(copy, "rb") as stream:
            found = session_lines(stream.read())
        if found:
            lines.setdefault(copy, set()).update(found)
    return lines


def _drop_secrets(copies: list[str], parent: str) -> dict[str, str]:
    """Take keys and passwords out of the copies; return what was done to which copy.

    Lines are cut from text for people, so a report that quotes one is not lost. The result is
    scanned again, and any other file, or a file that still holds one, is deleted.
    """
    done: dict[str, str] = {}
    cut: list[str] = []
    rest: list[str] = []
    for copy in copies:
        suffix = os.path.splitext(copy)[1].lower()
        with open(copy, "rb") as stream:
            data = stream.read()
        if (
            suffix != ".pdf" and b"\0" in data
        ):  # UTF-16 without a mark hides from the scanner
            done[copy] = NOT_TEXT
        elif suffix not in PROSE and sign_in(data, suffix):
            done[copy] = SIGN_IN
        else:
            rest.append(copy)
            continue
        os.unlink(copy)
    for copy, lines in _scanned(rest, parent).items() if rest else []:
        if os.path.splitext(copy)[1].lower() not in LINEWISE:
            done[copy] = SECRET
            os.unlink(copy)
            continue
        st = os.stat(copy)
        with open(copy, "rb") as stream:
            kept = [
                b"[line removed: possible key, password or cookie]\n"
                if n in lines
                else line
                for n, line in enumerate(stream, 1)
            ]
        with open(copy, "wb") as stream:
            stream.writelines(kept)
        os.utime(copy, ns=(st.st_atime_ns, st.st_mtime_ns))
        done[copy] = CUT
        cut.append(copy)
    for copy in _scanned(cut, parent) if cut else []:
        done[copy] = SECRET
        os.unlink(copy)
    return done


def _mark(final: str) -> str:
    """The first line of our list in the saved copy *final*; no list that an entry brings has it.

    An older copy's list, saved again, is newer than the time in that copy's name, so the entry
    that brings it is too, and its own copy gets another name.
    """
    digest = hashlib.sha256(os.path.basename(final).encode()).hexdigest()
    return f"Left out or cut by the cleanup ({digest[:12]}):\n"


def _record(
    folder: str, left: list[tuple[str, str]], parent: str, mark: str
) -> tuple[list[tuple[str, str]], str]:
    """Name in *folder* what was left out of it, and return those names and the list's own.

    The list is scanned as well: a name that holds a key is not written down or printed.
    """
    path = os.path.join(folder, RECORD)
    number = 0
    while os.path.lexists(path):  # the entry has a file of that name
        number += 1
        path = os.path.join(folder, f"NOT-SAVED.{number}.txt")
    left = sorted(left)
    for _ in range(2):
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        with os.fdopen(os.open(path, flags, 0o600), "w", errors="replace") as stream:
            stream.write(mark)
            stream.writelines(
                f"{reason}: {below}".replace("\n", " ") + "\n" for reason, below in left
            )
        lines = _scanned([path], parent).get(path, set())
        if not lines:
            return left, os.path.basename(path)
        left = [
            (
                "same content as another file" if reason.startswith(TWIN) else reason,
                "(a name that holds a key or password)",
            )
            if n in lines
            else (reason, below)
            for n, (reason, below) in enumerate(left, 2)  # line 1 is the mark
        ]
    raise SaveError("the list of what was left out still holds a key or password")


def _our_list(folder: str) -> tuple[int, str]:
    """How many files our list in the finished copy *folder* names as refused or cut, and its name."""
    for found in os.scandir(folder):
        if RECORDS.fullmatch(found.name) and found.is_file(follow_symlinks=False):
            with open(found.path, encoding="utf-8", errors="replace") as stream:
                if stream.readline() == _mark(folder):
                    reasons = tuple(f"{reason}: " for reason in REFUSED)
                    return sum(line.startswith(reasons) for line in stream), found.name
    root = os.path.dirname(os.path.dirname(folder))
    raise SaveError(
        f"our list is missing in {folder}; move that copy into {root}/aside, then the entry is saved again"
    )


def _folder_name(entry: str) -> str:
    """The entry's name, short enough to take the stamp; a changed one gets a hash of the whole."""
    whole = os.path.basename(entry).encode("utf-8", "surrogateescape")
    name = whole[:180].decode("utf-8", "ignore")
    if name.encode("utf-8") == whole:
        return name
    short = whole[:167].decode("utf-8", "ignore")
    return f"{short}-{hashlib.sha256(whole).hexdigest()[:12]}"


def save(
    entry: str, root: str, label: str, stamp: str, held: set[str]
) -> tuple[int, list[tuple[str, str]], int, str]:
    """Save *entry* under *root*. Returns how many files were copied, (reason, path) of
    every file or folder that was not copied whole, how many the filter refused or cut (then the
    entry holds the only whole original and must stay), and the name of our list."""
    try:
        files, left = collect(entry)
        files, more = new_content(files, held)
        left += more
        size = sum(os.lstat(source).st_size for source, _ in files)
        if len(files) > MOST_FILES or size > MOST_BYTES:
            raise TooMuch(f"{len(files)} files, {size // 1_000_000} MB to save")
        if not files and not left:
            return 0, left, 0, ""
        parent = os.path.join(root, label)
        final = os.path.join(parent, f"{_folder_name(entry)}.{stamp}")
        if os.path.isdir(final):  # saved by an earlier run; nothing changed since
            refused, named = _our_list(final)
            if refused:
                return 0, [], refused, named
            left = [("saved by an earlier run", f"see {named} beside the copy")]
            return 0, left, 0, named
        os.makedirs(root, mode=0o700, exist_ok=True)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        _sweep(parent)
        partial = tempfile.mkdtemp(prefix=".partial-", dir=parent)
        saved = len(files)
        try:
            copies = [os.path.join(partial, below) for _, below in files]
            for (source, _), target in zip(files, copies, strict=True):
                os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
                _copy(source, target)
            for copy, done in _drop_secrets(copies, parent).items() if copies else []:
                left.append((done, os.path.relpath(copy, partial)))
                saved -= not os.path.exists(copy)
            refused = sum(reason in REFUSED for reason, _ in left)
            left, named = _record(partial, left, parent, _mark(final))
            os.rename(partial, final)
        finally:
            if os.path.isdir(partial):
                shutil.rmtree(partial, ignore_errors=True)
    except OSError as exc:
        where = os.path.relpath(exc.filename, entry) if exc.filename else ""
        reason = exc.strerror or type(exc).__name__
        raise SaveError(
            f"{reason}: {where}" if where and ".." not in where else reason
        ) from exc
    return saved, left, refused, named
