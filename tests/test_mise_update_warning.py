"""The managed mise config silences only the upstream-release nag."""

from __future__ import annotations

import tomllib
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[1] / "unix/home/.config/mise/config.toml"


def test_managed_config_disables_update_warning() -> None:
    # mise is pinned on purpose; without this, every upstream release makes
    # `mise doctor --json` report a warning and mise-doctor-clean goes red.
    settings = tomllib.loads(CONFIG.read_text(encoding="utf-8"))["settings"]
    assert settings.get("disable_update_warning") is True
