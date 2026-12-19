"""Which tracked mise configs may own `[wrappers]` (stdlib only; shared by host-hygiene and host:prune).

A wrapper in `command-wrappers/bin` shadows the real command for every shell. It is declared state when the
global config declares it, or when a live tracked config of an owned project declares it (a lead's project or
worktree still in use). A tracked config in any other repository (a third-party clone someone ran mise in) never
owns a wrapper: that wrapper is residue (#140). Ownership is the repository's `origin` remote, never its path.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

PROJECT_OWNER = "ray-manaloto"
_OWNED_ORIGIN = re.compile(
    rf"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/){PROJECT_OWNER}/[^/]+?(?:\.git)?/?$"
)


def config_origin(config: Path) -> str | None:
    """The `origin` URL of the git checkout holding *config*, or None (no checkout, no origin, git failed)."""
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
        return None
    url = proc.stdout.strip()
    return url if proc.returncode == 0 and url else None


def owned_project_config(config: Path) -> bool:
    """True only when *config* sits in a checkout whose origin is a PROJECT_OWNER repository on GitHub."""
    url = config_origin(config)
    return bool(url and _OWNED_ORIGIN.fullmatch(url))
