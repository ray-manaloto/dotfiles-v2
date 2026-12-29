"""Which tracked mise configs may own `[wrappers]` (stdlib only; shared by host-hygiene and host:prune).

A wrapper in `command-wrappers/bin` shadows the real command for every shell. It is declared state when the
global config declares it, or when a live tracked config of an owned project declares it (a lead's project or
worktree still in use). A tracked config in any other repository (a third-party clone someone ran mise in) never
owns a wrapper: that wrapper is residue (#140), and host:prune also makes mise forget or ignore the config,
because every reshim would write the wrapper again (#1606). Ownership is the repository's `origin` remote, never its path. This
is a convention for telling residue from live state, not a security boundary.

`ownership` is three-valued: a probe that cannot decide (git timed out, refused the checkout, or is missing) is
`unknown`. host:prune keeps the wrappers of an `unknown` config (never deletes on an undecided state);
host-hygiene reports the probe failure instead of calling the config third-party.
"""

from __future__ import annotations

import os
import re
import subprocess
import tomllib
from pathlib import Path

PROJECT_OWNER = "ray-manaloto"
_OWNED_ORIGIN = re.compile(
    # Matched against shown_origin(), which drops userinfo (git@, tokens), so the forms carry no user part.
    rf"^(?:https://(?:www\.)?github\.com/|github\.com:|(?:git\+)?ssh://github\.com/){PROJECT_OWNER}/[^/]+?(?:\.git)?/?$",
    re.IGNORECASE,
)
# Any other remote (a path, file://, a host of ours over ssh, an ssh alias) may be a copy of our own checkout.
_FORGE_URL = re.compile(
    r"^(?:(?:https?|git|(?:git\+)?ssh)://)?(?:www\.|ssh\.|altssh\.)?(?:github\.com|gitlab\.com|codeberg\.org)"
    r"(?::\d+(?=/))?[/:](?P<account>[^/]+)/",
    re.IGNORECASE,
)
# Every GitHub account of the owner, in lower case; keep it in step with owner_re in tasks/host/trust.
_OWNER_ACCOUNTS = (PROJECT_OWNER, "sortakool")
OWNED, NOT_OWNED, UNKNOWN = "owned", "not-owned", "unknown"


def _git(config: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(config.parent), *args],
            env={
                **os.environ,
                "LC_ALL": "C",
            },  # the classification reads git's English messages
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):  # fmt: skip
        return None


def config_origin(config: Path) -> tuple[str, str | None]:
    """(state, origin URL) for the checkout holding *config*; state is OWNED, NOT_OWNED or UNKNOWN.

    `git config` treats a checkout git refuses (safe.directory) as no repository and exits 1, so the repository is
    confirmed first: only a confirmed repository without an origin, or a tree git reports as no repository, is
    NOT_OWNED.
    """
    top = _git(config, "rev-parse", "--show-toplevel")
    if top is None:
        return UNKNOWN, None
    if top.returncode != 0:
        refused = "dubious ownership" in top.stderr or "safe.directory" in top.stderr
        if "not a git repository" in top.stderr and not refused:
            return NOT_OWNED, None  # an extracted tree, e.g. a trusted export
        return UNKNOWN, None
    proc = _git(config, "config", "--get", "remote.origin.url")
    if proc is None:
        return UNKNOWN, None
    url = proc.stdout.strip()
    if proc.returncode == 0 and url:
        # Match without any credentials the URL embeds (https://<token>@github.com/ray-manaloto/x is still owned).
        return (OWNED if _OWNED_ORIGIN.fullmatch(shown_origin(url)) else NOT_OWNED), url
    if (
        proc.returncode == 1 and not proc.stderr.strip()
    ):  # a confirmed checkout with no origin remote
        return NOT_OWNED, None
    return UNKNOWN, None


def ownership(config: Path) -> str:
    return config_origin(config)[0]


def shown_origin(url: str | None) -> str:
    """The origin URL without any credentials it embeds (userinfo dropped), for messages."""
    if not url:
        return "none"
    if "@" not in url:
        return url
    # Cut at the LAST '@': a password may itself hold '@' or '/'. Over-redacting a path '@' is the safe side.
    scheme, sep, _ = url.partition("://")
    return (scheme + sep if sep else "") + url.rsplit("@", 1)[-1]


def _is_someone_elses(url: str) -> bool:
    """True when *url* surely is someone else's repository: on a public forge, under no account of ours."""
    # Without the login name: it says nothing about whose repository it is.
    match = _FORGE_URL.match(shown_origin(url))
    return match is not None and match["account"].lower() not in _OWNER_ACCOUNTS


def is_foreign_checkout(config: Path) -> bool:
    """True when the checkout holding *config* has an origin and every remote of it is surely someone else's.

    A fork of ours as a second remote means that somebody works there. Anything undecided is False.
    """
    # --null: `key LF value NUL`, so a space in a remote's name cannot move the URL.
    proc = _git(config, "config", "--null", "--get-regexp", r"^remote\..*\.(push)?url$")
    if proc is None or proc.returncode != 0:
        return False
    remotes = [entry.partition("\n")[::2] for entry in proc.stdout.split("\0") if entry]
    return any(key == "remote.origin.url" for key, _ in remotes) and all(
        _is_someone_elses(url) for _, url in remotes
    )


def config_wrappers(config: Path) -> set[str]:
    """The `[wrappers]` names *config* declares (empty when it declares none or cannot be parsed)."""
    try:
        data = tomllib.loads(config.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):  # fmt: skip
        return set()
    wrappers = data.get("wrappers")
    return {str(k) for k in wrappers} if isinstance(wrappers, dict) else set()
