from __future__ import annotations

import os
from pathlib import Path


def state_dir(override: Path | None = None) -> Path:
    """Resolve `$XDG_STATE_HOME/dotfiles-v2` cleanly."""
    if override is not None:
        return override
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    base = (
        Path(os.path.expanduser(xdg_state))
        if xdg_state
        else Path.home() / ".local" / "state"
    )
    return base / "dotfiles-v2"
