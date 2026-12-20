"""Sanctioned issue creation for agents: `gh:issue`.

A raw `gh issue create --body-file F` publishes the bytes of any local file to a public repository, so the managed
Claude settings ask the owner for it. This task is the prompt-free path (the D95 pattern of `gh:reply`, reached
through `~/.local/bin/dotfiles-sanctioned gh:issue`). It opens exactly one issue in one `ray-manaloto` repository
(`POST repos/<repo>/issues`) and reuses gh:reply's rules: the repository check, the body file under the caller's
worktree or a temp directory, the 32 KiB cap, the mise-resolved gh with a sanitised environment and the JSON body on
stdin. Before anything is published, the title, labels and body must pass three leak scans, each failing closed:

* the privacy:scan home paths (`PRIVATE_PATTERNS`, rendered by the task from the same `[vars]` as privacy:scan);
* the owner's private-name regexes (`PRIVATE_PATTERNS_FILE`, rendered from `vars.private_patterns_file`; a missing,
  empty, group- or world-readable file, or a bad regex, refuses);
* betterleaks (`stdin` mode, allow markers ignored, run in an empty directory so no caller config or ignore file
  applies).

A refusal names the rule and the line number, never a pattern or the matched text. Every label must already exist
in the repository (a read-only lookup), so the task never creates labels. `--dry-run` runs every check and posts
nothing. A created issue prints its URL. Anything refused exits 2.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unicodedata
import urllib.parse
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import betterleaks_cli
import gh_reply
import privacy_scan

Refused = gh_reply.Refused
REFUSED = gh_reply.REFUSED
MAX_TITLE = 256
MAX_LABELS = 10
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._:/+-]{0,49}")
BETTERLEAKS_TIMEOUT = 60
MAX_PATTERNS_BYTES = 64 * 1024


def title_text(raw: str) -> str:
    """The issue title: one line of printable text, at most MAX_TITLE characters."""
    title = raw.strip()
    if not title:
        raise Refused("--title is empty")
    if len(title) > MAX_TITLE:
        raise Refused(f"--title is longer than {MAX_TITLE} characters")
    if any(unicodedata.category(ch) in {"Cc", "Cf"} for ch in title):
        raise Refused("--title holds a control or format character")
    return title


def label_names(raw: Sequence[str]) -> list[str]:
    """Distinct label names of a plain shape, at most MAX_LABELS."""
    labels = list(dict.fromkeys(raw))
    if len(labels) > MAX_LABELS:
        raise Refused(f"at most {MAX_LABELS} --label values")
    for name in labels:
        if not LABEL.fullmatch(name):
            raise Refused(f"--label {name!r} is not a plain label name")
    return labels


def caller_root(raw: str | None, home: str, *, run=subprocess.run) -> None:
    """The caller directory is a body root (gh_reply.body_roots), and the launcher falls back to the cwd outside a
    checkout. It must be a git top level whose origin is a github.com/ray-manaloto repository (gh_reply's own
    origin rule), never /, the home directory or one of its parents; otherwise only the temp roots would do."""
    if not raw:
        return
    root = Path(raw).resolve()
    account = Path(home).resolve()
    if root == Path("/") or root == account or root in account.parents:
        raise Refused(
            "run gh:issue from a checkout: the caller directory is /, the home directory or above it"
        )
    if not (root / ".git").exists():
        raise Refused(
            "run gh:issue from a checkout: the caller directory is not a git top level"
        )
    try:
        gh_reply.repository(None, run=run, caller=str(root))
    except Refused as exc:
        raise Refused(
            f"run gh:issue from a {gh_reply.OWNER} checkout: the caller directory's origin is missing or "
            f"not a github.com/{gh_reply.OWNER} repository"
        ) from exc


def home_paths(rendered: str | None) -> list[bytes]:
    """The privacy:scan patterns, kept as privacy:scan keeps them; none rendered refuses."""
    patterns = [
        line.encode()
        for line in (rendered or "").split("\n")
        if len(line) >= privacy_scan.SHORTEST
    ]
    if not patterns:
        raise Refused(
            "PRIVATE_PATTERNS is not rendered; run through dotfiles-sanctioned gh:issue"
        )
    return patterns


def private_regexes(path: str | None) -> list[re.Pattern[str]]:
    """The owner's private-name regexes, one per line; blank and # lines skipped. Fails closed, prints no pattern."""
    if not path:
        raise Refused(
            "PRIVATE_PATTERNS_FILE is not rendered; run through dotfiles-sanctioned gh:issue"
        )
    fd = -1
    try:
        # Non-blocking, then checked on the open descriptor: a FIFO or device in its place refuses, never hangs.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise Refused("the private patterns file is not a regular file")
        if info.st_mode & 0o077:
            raise Refused(
                "the private patterns file is readable by others; chmod 600 it"
            )
        raw = b""
        while (
            len(raw) <= MAX_PATTERNS_BYTES
        ):  # read to EOF: a short read must never drop patterns
            chunk = os.read(fd, MAX_PATTERNS_BYTES + 1 - len(raw))
            if not chunk:
                break
            raw += chunk
        if len(raw) > MAX_PATTERNS_BYTES:
            raise Refused(
                f"the private patterns file is larger than {MAX_PATTERNS_BYTES} bytes"
            )
        lines = raw.decode("utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise Refused(
            f"cannot read the private patterns file ({type(exc).__name__}); doctor check agent-private-patterns"
        ) from exc
    finally:
        if fd >= 0:
            os.close(fd)
    regexes = []
    for number, line in enumerate(lines, 1):
        if line.strip() and not line.lstrip().startswith("#"):
            try:
                regexes.append(re.compile(line.strip(), re.IGNORECASE))
            except re.error as exc:
                raise Refused(
                    f"line {number} of the private patterns file is not a valid regex"
                ) from exc
    if not regexes:
        raise Refused("the private patterns file holds no pattern")
    return regexes


def _plain(text: str) -> str:
    """NFKC with format characters (zero-width and the like) removed, so one cannot split a private name."""
    folded = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in folded if unicodedata.category(ch) != "Cf")


def scan(
    parts: Sequence[tuple[str, str]],
    *,
    paths: list[bytes],
    regexes: list[re.Pattern[str]],
    betterleaks: str,
    env: dict[str, str],
    run=subprocess.run,
) -> None:
    """Refuse when any part (title, a label, the body) holds a private home path or matches a private-name regex,
    or when betterleaks flags the text. A refusal names the part and its line, never the match."""
    for where, text in parts:
        lines = privacy_scan.leaks(text.encode(), paths) or privacy_scan.leaks(
            _plain(text).encode(), paths
        )
        if lines:
            raise Refused(f"the {where} holds a private home path (line {lines[0]})")
        # The published spelling and its NFKC form without format characters, each searched whole (a pattern
        # spanning a line break, `a\s+b`) and per line (`^`/`$` patterns).
        hits = []
        for form in dict.fromkeys((text, _plain(text))):
            hits += [
                form.count("\n", 0, m.start()) + 1
                for rx in regexes
                if (m := rx.search(form))
            ]
            hits += [
                number
                for number, line in enumerate(form.split("\n"), 1)
                if any(rx.search(line) for rx in regexes)
            ]
        if hits:
            raise Refused(
                f"the {where} matches a private-name pattern (line {min(hits)})"
            )
    text = "\n".join(text for _, text in parts)
    try:
        with tempfile.TemporaryDirectory(prefix="gh-issue-scan-") as empty:
            proc = run(
                betterleaks_cli.stdin_scan(betterleaks),
                input=text,
                text=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=empty,
                env=env,
                timeout=BETTERLEAKS_TIMEOUT,
                check=False,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refused(
            f"betterleaks could not scan the issue text: {type(exc).__name__}"
        ) from exc
    if proc.returncode != 0:
        raise Refused(f"betterleaks flagged the issue text (exit {proc.returncode})")


def missing_labels(
    repo: str,
    labels: Sequence[str],
    *,
    gh: str,
    env: dict[str, str],
    run=subprocess.run,
) -> list[str]:
    """Labels the repository does not have (a read-only GET each), so creating the issue never creates a label."""
    missing = []
    for name in labels:
        path = f"repos/{repo}/labels/{urllib.parse.quote(name, safe='')}"
        proc = run(
            [gh, "api", "--hostname", gh_reply.GITHUB_HOST, "-H",
             f"X-GitHub-Api-Version: {gh_reply.API_VERSION}", path],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )  # fmt: skip
        if proc.returncode == 0:
            continue
        if "(HTTP 404)" not in proc.stderr:
            raise Refused(
                f"could not look up label {name!r} in {repo} (gh exit {proc.returncode})"
            )
        missing.append(name)
    return missing


def payload(title: str, body: str, labels: Sequence[str]) -> dict:
    out: dict = {"title": title, "body": body}
    if labels:
        out["labels"] = list(labels)
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gh:issue", allow_abbrev=False)
    parser.add_argument("--title", required=True)
    parser.add_argument("--body-file", required=True)
    parser.add_argument("--label", action="append", default=[])
    parser.add_argument("--repo")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)  # argparse errors exit 2
    rp = gh_reply._load_ref_publish()
    try:
        repo = gh_reply.repository(args.repo)
        title = title_text(args.title)
        labels = label_names(args.label)
        base = rp._sanitized_env()
        caller_root(os.environ.get("DOTFILES_CALLER_DIR"), base["HOME"])
        body = gh_reply.read_body(args.body_file)
        paths = home_paths(os.environ.get("PRIVATE_PATTERNS"))
        regexes = private_regexes(os.environ.get("PRIVATE_PATTERNS_FILE"))
        gh = rp._resolve_tool("gh", guest_lease=True)
        betterleaks = rp._resolve_tool("betterleaks")
        scan(
            [("title", title), *(("label", name) for name in labels), ("body", body)],
            paths=paths,
            regexes=regexes,
            betterleaks=betterleaks,
            env=rp._tool_env(base, betterleaks),
        )
        env = rp._tool_env(base, gh)
        missing = missing_labels(repo, labels, gh=gh, env=env)
        if missing:
            raise Refused(
                f"{repo} has no label {', '.join(map(repr, missing))}; use an existing label"
            )
    except (Refused, rp.Refused) as exc:
        sys.stderr.write(f"gh:issue: refused: {exc}\n")
        return REFUSED
    api_path = f"repos/{repo}/issues"
    if args.dry_run:
        sys.stdout.write(
            f"dry-run: would create an issue in {repo}: POST {api_path} ({len(body.encode())} bytes"
            + (f", labels {', '.join(labels)}" if labels else "")
            + f") with {gh}; leak scans passed\n"
        )
        return 0
    proc = gh_reply.api_post(api_path, payload(title, body, labels), gh=gh, env=env)
    if proc.returncode != 0:
        sys.stderr.write(
            f"gh:issue: gh failed ({proc.returncode}): {proc.stderr.strip()[:300]}\n"
        )
        return 1
    url = ""
    with contextlib.suppress(ValueError, AttributeError):
        url = str(json.loads(proc.stdout or "{}").get("html_url") or "")
    if not url:
        sys.stderr.write(
            f"gh:issue: created an issue in {repo} but gh returned no URL\n"
        )
        return 1
    sys.stdout.write(f"created: {url}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
