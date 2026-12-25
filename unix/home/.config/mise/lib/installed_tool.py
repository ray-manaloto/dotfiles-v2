"""Find a tool on PATH or in its installer's own folder (stdlib only: the pc host runs it without the project venv)."""

import os
import shutil
from collections.abc import Callable
from pathlib import Path

type WhichFn = Callable[[str], str | None]


def resolve_binary(name: str, which: WhichFn | None = None) -> str | None:
    found = (which or shutil.which)(name)
    if found:
        return found
    if which is not None:
        return None
    home = Path.home()
    for directory in (
        home / ".local" / "bin",
        home / ".opencode" / "bin",
        home / ".local" / "share" / "hermes-cli.noindex" / "bin",
    ):
        candidate = directory / name
        if os.access(candidate, os.X_OK):
            return str(candidate)
    return None
