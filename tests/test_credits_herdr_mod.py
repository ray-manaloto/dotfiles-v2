"""The Herdr credits mod is a read-only view of the credits cache.

Live GPUI rendering needs a running herdr-app window (documented manual
check in docs/credits-statusline.md); this test pins the mod contract:
manifest shape like env-stats, cache path/schema, and JS that parses.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MOD_DIR = ROOT / "unix/home/.config/herdr-app/mods/credits-stats"


def test_mod_manifest_matches_env_stats_shape() -> None:
    mod = json.loads((MOD_DIR / "mod.json").read_text(encoding="utf-8"))
    assert mod["place"] == "none"
    assert mod["focusable"] is True
    entry = mod["palette"][0]
    assert entry["command"] == "tab.new"
    assert entry["args"] == {"name": "AI Credits", "mod": "credits-stats"}


def test_mod_reads_only_the_credits_cache() -> None:
    main = (MOD_DIR / "main.js").read_text(encoding="utf-8")
    assert "credits-cache/v1" in main
    assert "dotfiles-v2/credits" in main
    assert "export default class CreditsStats extends View" in main
    # Read-only board: no CLI probes, no writes.
    assert "writeTextFile" not in main
    assert "colab" not in main and "modal billing" not in main


def test_mod_js_parses_with_oxfmt() -> None:
    oxfmt = shutil.which("oxfmt")
    if oxfmt is None:
        pytest.skip("oxfmt not available")
    proc = subprocess.run(
        [oxfmt, "--check", str(MOD_DIR / "main.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_mod_deployed_by_dotfile_group() -> None:
    config = (ROOT / "unix/home/.config/mise/config.macos.toml").read_text(
        encoding="utf-8"
    )
    assert "[dotfile_groups.herdr-credits-stats]" in config
    assert 'target = "~/.config/herdr-app/mods/credits-stats"' in config
