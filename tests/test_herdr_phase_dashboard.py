"""Managed pr-flow / usage-limits Herdr mods: render mapping, palette pins,
source hygiene, and the node selftests (docs/herdr-phase-dashboard.md)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MODS_DIR = REPO_ROOT / "unix" / "home" / ".config" / "herdr-app" / "mods"
MISE_DIR = REPO_ROOT / "unix" / "home" / ".config" / "mise"
# Built by concatenation so this test file does not itself trip the
# private-paths scan it asserts on the mod sources.
HOME_PATH_NEEDLE = "/Us" + "ers/"


def _macos_config() -> dict:
    return tomllib.loads((MISE_DIR / "config.macos.toml").read_text(encoding="utf-8"))


def test_herdr_mods_dotfile_groups_render_managed_trees() -> None:
    groups = _macos_config()["dotfile_groups"]
    for name in ("pr-flow", "usage-limits"):
        group = groups[f"herdr-{name}"]
        assert group["root"] == f".config/herdr-app/mods/{name}"
        assert group["target"] == f"~/.config/herdr-app/mods/{name}"
        assert group["mode"] == "copy"
        # herdr-app check regenerates these in the live dir; never render them.
        assert group["exclude"] == ["gpui-kit.d.ts", "jsconfig.json", ".DS_Store"]
        assert (MODS_DIR / name / "main.js").is_file()
        assert (MODS_DIR / name / "mod.json").is_file()


def test_pr_flow_palette_and_phase_tab_pins() -> None:
    mod_json = json.loads(
        (MODS_DIR / "pr-flow" / "mod.json").read_text(encoding="utf-8")
    )
    assert mod_json["place"] == "none"
    assert mod_json["focusable"] is True
    commands = [entry["command"] for entry in mod_json["palette"]]
    assert commands[0] == "tab.new"
    assert "pr-flow.phase" in commands
    main_js = (MODS_DIR / "pr-flow" / "main.js").read_text(encoding="utf-8")
    assert "v_virtual_list(" in main_js
    assert ".on_item_click((key, cx)" in main_js
    assert "prForTicket(" in main_js
    snapshot_js = (MODS_DIR / "pr-flow" / "snapshot.js").read_text(encoding="utf-8")
    assert "planIdFromFile" in snapshot_js
    assert "distinctiveSlugOverlap" in snapshot_js
    assert "__PR_UNAVAILABLE__" in snapshot_js


def test_usage_limits_credits_provider_pins() -> None:
    mod_json = json.loads(
        (MODS_DIR / "usage-limits" / "mod.json").read_text(encoding="utf-8")
    )
    commands = [entry["command"] for entry in mod_json["palette"]]
    assert "usage-limits.credits" in commands
    provider = MODS_DIR / "usage-limits" / "providers" / "credits.js"
    assert provider.is_file()
    assert "helpers/credits-cache.sh" in provider.read_text(encoding="utf-8")
    assert (MODS_DIR / "usage-limits" / "lib" / "credits.js").is_file()
    helper = MODS_DIR / "usage-limits" / "helpers" / "credits-cache.sh"
    assert helper.is_file()
    assert helper.stat().st_mode & 0o111, (
        "credits-cache.sh must be executable (shebang hygiene)"
    )
    prefs = (MODS_DIR / "usage-limits" / "lib" / "prefs.js").read_text(encoding="utf-8")
    assert "show_credits" in prefs
    assert "toggleShowCredits" in prefs


def test_managed_mod_sources_have_no_literal_home_paths_or_js_timers() -> None:
    roots = [MODS_DIR / "pr-flow", MODS_DIR / "usage-limits"]
    for root in roots:
        for path in sorted(root.rglob("*.js")):
            text = path.read_text(encoding="utf-8")
            assert HOME_PATH_NEEDLE not in text, f"literal home path in {path}"
            assert "setTimeout" not in text, f"JS timer in {path} (native motion only)"
            assert "setInterval" not in text, f"JS timer in {path} (native motion only)"


def test_bootstrap_herdr_mods_validates_pr_flow_without_upstream_sync() -> None:
    text = (MISE_DIR / "tasks" / "bootstrap" / "herdr-mods").read_text(encoding="utf-8")
    assert "pr-flow" in text
    assert "herdr-app check" in text
    # The default upstream clone/rsync is gone: it would erase the managed
    # usage-limits extensions. The explicit override stays.
    assert "nozikov/herdr-usage-limits.git" not in text
    assert "HERDR_USAGE_LIMITS_SRC" in text
    # An explicitly invalid override must fail loudly, not be ignored.
    assert "refusing to ignore an explicitly set override" in text


@pytest.mark.skipif(shutil.which("node") is None, reason="node selftests need node")
def test_usage_limits_node_selftest() -> None:
    node = shutil.which("node")
    assert node is not None
    result = subprocess.run(
        [node, str(MODS_DIR / "usage-limits" / "selftest.mjs")],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(
    shutil.which("node") is None
    or shutil.which("herdr-app") is None
    or sys.platform != "darwin",
    reason="pr-flow selftest runs herdr-app check (scratch copy) on macOS",
)
def test_pr_flow_node_selftest() -> None:
    node = shutil.which("node")
    assert node is not None
    result = subprocess.run(
        [node, str(MODS_DIR / "pr-flow" / "selftest.mjs")],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
