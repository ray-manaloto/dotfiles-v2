"""Schema-generated data models and atomic persistence for `herdr_roll`."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from dotfiles_py.generated.herdr_roll_schema import (
    AgyLogProof,
    HarnessKind,
    TerminalSnapshot,
)

__all__ = ["AgyLogProof", "HarnessKind", "TerminalSnapshot", "write_atomic"]


def write_atomic(path: Path, content: str | bytes) -> None:
    """Write *content* to *path* atomically via a temporary file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    tmp_path = Path(tmp_name)
    raw = content.encode("utf-8") if isinstance(content, str) else content
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.replace(path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
