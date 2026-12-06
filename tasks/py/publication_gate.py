"""Inspect the immutable Git graph and local publication inputs before release."""

# ruff: noqa: E402, SIM112 -- isolated imports and mise usage variables
import codecs
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from itertools import islice
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "unix/home/.config/mise/lib"))
sys.path.insert(0, str(ROOT / "tasks/py"))
from privacy_scan import given

from env_inventory import build_privacy_context, validate_no_privacy_leaks
from env_inventory.collector import default_run_command

MARKER = re.compile(rb"PRIVATE-PROSE\[[^]\r\n]+\]")
JSON_ESCAPES = re.compile(r'(?:\\(?:u[0-9A-Fa-f]{4}|["\\/bfnrt]))+')


class Refusal(Exception):
    """A printable reason containing no input-derived text."""


def git(repo: Path, *args: str) -> bytes:
    # Never let the calling hook's GIT_DIR select a different repository.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(
        ["git", "--no-replace-objects", "--no-lazy-fetch", "-C", repo, *args],
        env=env,
        capture_output=True,
        check=False,
    )
    if proc.returncode:
        raise Refusal(f"Git {args[0]} could not read the publication graph")
    return proc.stdout


def objects(repo: Path, ref: str) -> Iterator[tuple[str, bytes]]:
    """Walk actual parent headers, so local grafts cannot hide earlier objects."""
    if git(repo, "rev-parse", "--show-prefix").strip():
        raise Refusal("expected a repository root")
    if git(repo, "rev-parse", "--is-shallow-repository").strip() != b"false":
        raise Refusal("shallow history")
    pending = [ref]
    seen = set()
    while pending:
        oid = pending.pop()
        if oid in seen:
            continue
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid):
            raise Refusal("malformed object reference")
        seen.add(oid)
        kind = git(repo, "cat-file", "-t", oid).decode("ascii").strip()
        label = f"{kind} {oid[:12]}"
        if kind == "tree":
            listing = git(repo, "ls-tree", "-r", "-t", "-z", "--full-tree", oid)
            names = []
            for entry in listing.split(b"\0")[:-1]:
                meta, name = entry.split(b"\t", 1)
                _, target_kind, target = meta.split(b" ")
                names.append(name)
                if target_kind == b"blob":
                    pending.append(target.decode("ascii"))
            yield label, b"\n".join(names)
            continue
        if kind not in {"blob", "commit", "tag"}:
            raise Refusal("unsupported Git object type")
        data = git(repo, "cat-file", kind, oid)
        yield label, data
        if kind == "commit":
            yield (
                f"diff {oid[:12]}",
                git(
                    repo,
                    "diff-tree",
                    "--root",
                    "-m",
                    "-p",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--no-renames",
                    oid,
                    "--",
                ),
            )
        if kind in {"commit", "tag"}:
            fields = (b"parent ", b"tree ") if kind == "commit" else (b"object ",)
            for line in data.partition(b"\n\n")[0].splitlines():
                if line.startswith(fields):
                    pending.append(line.split(b" ", 1)[1].decode("ascii"))


def read_file(path: Path, label: str) -> bytes:
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise Refusal(f"{label} is not a regular file")
        return path.read_bytes()
    except OSError as exc:
        raise Refusal(f"cannot read {label}") from exc


def artifacts(path: Path, published: Path) -> Iterator[tuple[str, bytes]]:
    try:
        if not stat.S_ISDIR(path.lstat().st_mode):
            raise Refusal("artifact directory is unavailable")
        for entry in path.iterdir():
            name = published / entry.name
            yield "artifact name", os.fsencode(name)
            if stat.S_ISDIR(entry.lstat().st_mode):
                yield from artifacts(entry, name)
            else:
                yield "artifact file", read_file(entry, "artifact file")
    except OSError as exc:
        raise Refusal("cannot read artifact directory") from exc


def inputs(repo: Path, oid: str, destination: bytes) -> Iterator[tuple[str, bytes]]:
    yield "published ref name", destination
    yield from objects(repo, oid)
    for key, label in (
        ("usage_pr_title_file", "PR title"),
        ("usage_pr_body_file", "PR body"),
        ("usage_release_title_file", "release title"),
    ):
        if path := os.environ.get(key):
            yield label, read_file(Path(path), label)
    for directory in given(os.environ.get("usage_artifacts", "")):
        root = Path(directory)
        name = root.name if root.name not in ("", "..") else root.resolve().name
        if not name:
            raise Refusal("artifact root has no publishable name")
        yield "artifact root name", os.fsencode(name)
        yield from artifacts(root, Path(name))


def hostname_probe(argv, timeout, env):
    rc, out, err = default_run_command(argv, timeout, env)
    # A macOS machine can legitimately have no explicitly set HostName.
    if rc and not (argv[0] == "scutil" and err.strip() == f"{argv[-1]}: not set"):
        raise Refusal("private hostname discovery unavailable")
    if argv[0] == "ssh" and not any(
        line.startswith("hostname ") for line in out.splitlines()
    ):
        raise Refusal("missing SSH hostname configuration")
    return rc, out, err


def decode_text(label: str, data: bytes) -> str:
    """Return inspectable text; refuse payloads whose contents are unavailable."""
    encoding = "utf-8-sig"
    for prefix, name in (
        (codecs.BOM_UTF32_LE, "utf-32"),
        (codecs.BOM_UTF32_BE, "utf-32"),
        (codecs.BOM_UTF16_LE, "utf-16"),
        (codecs.BOM_UTF16_BE, "utf-16"),
    ):
        if data.startswith(prefix):
            encoding = name
            break
    try:
        text = data.decode(encoding)
    except UnicodeError as exc:
        raise Refusal(f"{label} has unsupported binary or encoded content") from exc
    if "\0" in text or (
        text.startswith("version ")
        and re.search(r"(?m)^oid sha256:[0-9a-f]{64}$", text)
    ):
        raise Refusal(f"{label} has opaque or external content")
    return text


def publication_text(label: str, data: bytes) -> bytes:
    text = decode_text(label, data)
    layers = [text.encode()]
    # Nested JSON log events can escape a previously escaped string. Scan each
    # representation, and refuse excessive nesting before claiming a pass.
    while JSON_ESCAPES.search(text):
        if len(layers) > 8:
            raise Refusal(f"{label} exceeds the escape decoding limit")
        decoded = JSON_ESCAPES.sub(lambda match: json.loads('"' + match[0] + '"'), text)
        layers.append(decoded.encode("utf-8", "surrogatepass"))
        text = decoded
    return b"\n".join(layers)


def check_privacy(label, data, markers, privacy):
    if MARKER.search(data) or any(marker in data for marker in markers):
        raise Refusal(f"{label} contains a private marker")
    if validate_no_privacy_leaks(data.decode("utf-8", "replace"), privacy):
        raise Refusal(f"{label} contains a private path, hostname or credential")


def scan() -> None:
    markers = []
    if path := os.environ.get("usage_markers_file"):
        phrases = decode_text("markers file", read_file(Path(path), "markers file"))
        markers = [line.encode() for line in phrases.splitlines() if line]
        if not markers:
            raise Refusal("markers file is empty")
    scanner = shutil.which("betterleaks")
    if not scanner:
        raise Refusal("betterleaks unavailable")
    if Path(scanner).parent.name == "shims":
        resolved = subprocess.run(
            ["mise", "which", "betterleaks"],
            cwd=ROOT,
            env=dict(
                os.environ, MISE_AUTO_INSTALL="0", MISE_NOT_FOUND_AUTO_INSTALL="0"
            ),
            capture_output=True,
            check=False,
        )
        if resolved.returncode:
            raise Refusal("betterleaks installation unavailable")
        scanner = os.fsdecode(resolved.stdout.rstrip(b"\n"))
        if not os.path.isabs(scanner) or not os.access(scanner, os.X_OK):
            raise Refusal("betterleaks executable unavailable")
    privacy = build_privacy_context(runner=hostname_probe)
    # Publication may legitimately credit the user by name.
    privacy["users"] = ()
    repo = Path(os.environ["usage_repo"])
    ref = os.environ.get("usage_ref", "HEAD")
    if publish_ref := os.environ.get("usage_publish_ref"):
        destination = os.fsencode(publish_ref)
    else:
        destination = git(
            repo,
            "rev-parse",
            "--symbolic-full-name",
            "--verify",
            "--end-of-options",
            ref,
        ).removesuffix(b"\n")
        ref = os.fsdecode(destination)
    if not destination.startswith((b"refs/heads/", b"refs/tags/")):
        raise Refusal("supply an exact destination ref with --publish-ref")
    git(repo, "check-ref-format", os.fsdecode(destination))
    oid = (
        git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{object}")
        .decode("ascii")
        .strip()
    )
    count = 0
    source = inputs(repo, oid, destination)
    while True:
        with tempfile.TemporaryDirectory() as scratch:
            batch = 0
            for label, data in islice(source, 128):
                check_privacy(label, data, markers, privacy)
                normalized = publication_text(label, data)
                if normalized != data:
                    check_privacy(label, normalized, markers, privacy)
                # Uniform text filenames prevent repository paths or ignore files
                # from changing betterleaks' directory scan.
                Path(scratch, f"input-{batch}.txt").write_bytes(normalized)
                batch += 1
            if not batch:
                break
            result = subprocess.run(
                [
                    scanner,
                    "dir",
                    "--ignore-gitleaks-allow",
                    "--redact",
                    "--no-banner",
                    "--log-level",
                    "warn",
                    "--exit-code",
                    "23",
                    ".",
                ],
                env={"PATH": os.defpath},
                cwd=scratch,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
            )
            if result.returncode == 23:
                raise Refusal("publication inputs contain a betterleaks finding")
            if result.returncode or result.stderr:
                raise Refusal("betterleaks could not scan publication inputs")
            count += batch
    sys.stdout.write(f"pub:gate PASS {oid} ({count} inputs)\n")


if __name__ == "__main__":
    try:
        scan()
    except Refusal as error:
        sys.exit(f"pub:gate REFUSED: {error}")
    except (OSError, ValueError, KeyError, RecursionError) as error:
        sys.exit(
            f"pub:gate REFUSED: input or scanner unavailable ({type(error).__name__})"
        )
