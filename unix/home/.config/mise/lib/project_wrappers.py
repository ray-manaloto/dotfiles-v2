"""Which tracked mise configs may own `[wrappers]` (stdlib only; shared by host-hygiene and host:prune).

A wrapper in `command-wrappers/bin` shadows the real command for every shell. It is declared state when the
global config declares it, or when a live tracked config of an owned project declares it (a lead's project or
worktree still in use). A tracked config in any other repository (a third-party clone someone ran mise in) never
owns a wrapper: that wrapper is residue (#140). Ownership is the repository's `origin` remote, never its path. This
is a convention for telling residue from live state, not a security boundary.

`ownership` is three-valued: a probe that cannot decide (git timed out, refused the checkout, or is missing) is
`unknown`. host:prune keeps the wrappers of an `unknown` config (never deletes on an undecided state);
host-hygiene reports the probe failure instead of calling the config third-party.
"""

from __future__ import annotations

import re
import subprocess
import tomllib
import urllib.parse
from pathlib import Path

PROJECT_OWNER = "ray-manaloto"
_OWNED_ORIGIN = re.compile(
    rf"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/){PROJECT_OWNER}/[^/]+?(?:\.git)?/?$",
    re.IGNORECASE,
)
OWNED, NOT_OWNED, UNKNOWN = "owned", "not-owned", "unknown"


def config_origin(config: Path) -> tuple[str, str | None]:
    """(state, origin URL) for the checkout holding *config*; state is OWNED, NOT_OWNED or UNKNOWN."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(config.parent), "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):  # fmt: skip
        return UNKNOWN, None
    url = proc.stdout.strip()
    if proc.returncode == 0 and url:
        return (OWNED if _OWNED_ORIGIN.fullmatch(url) else NOT_OWNED), url
    if proc.returncode == 1:  # a checkout with no origin remote
        return NOT_OWNED, None
    if (
        "not a git repository" in proc.stderr
    ):  # an extracted tree, e.g. a trusted export
        return NOT_OWNED, None
    return UNKNOWN, None  # safe.directory refusal, corrupt config, ...


def ownership(config: Path) -> str:
    return config_origin(config)[0]


def shown_origin(url: str | None) -> str:
    """The origin URL without any credentials it embeds (userinfo dropped), for messages."""
    if not url:
        return "none"
    parts = urllib.parse.urlsplit(url)
    if parts.scheme and parts.hostname:
        host = parts.hostname + (f":{parts.port}" if parts.port else "")
        return urllib.parse.urlunsplit((parts.scheme, host, parts.path, "", ""))
    return url.split("@", 1)[-1] if "://" not in url else url


def config_wrappers(config: Path) -> set[str]:
    """The `[wrappers]` names *config* declares (empty when it declares none or cannot be parsed)."""
    try:
        data = tomllib.loads(config.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):  # fmt: skip
        return set()
    wrappers = data.get("wrappers")
    return {str(k) for k in wrappers} if isinstance(wrappers, dict) else set()
