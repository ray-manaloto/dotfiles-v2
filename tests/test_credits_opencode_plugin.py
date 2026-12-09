"""The OpenCode credits plugin formatter mirrors the Python renderer.

Drives unix/home/.config/opencode/plugins/credits-status/format.ts with
node's type stripping (no JSX, no @opencode imports in the formatter).
The tui.tsx slot wiring itself is [U] live-verified; see
docs/credits-statusline.md.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "unix/home/.config/opencode/plugins/credits-status"
FORMAT_TS = PLUGIN_DIR / "format.ts"
NODE = shutil.which("node")


def _node_supports_ts() -> bool:
    # F7: running an .mts driver flag-free needs native TypeScript
    # stripping (Node >= 22.18 / 23.6); probe once and skip clearly on
    # older Node instead of failing before the formatter is exercised.
    if NODE is None:
        return False
    try:
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "probe.mts"
            probe.write_text(
                "const x: number = 1\nprocess.stdout.write(String(x))\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [NODE, str(probe)],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            return proc.returncode == 0 and proc.stdout == "1"
    except OSError, subprocess.SubprocessError:
        return False


NODE_TS = _node_supports_ts()
pytestmark = pytest.mark.skipif(
    NODE is None or not NODE_TS,
    reason="node without native .mts TypeScript stripping (needs Node >= 22.18)",
)


def _run_format(cache: object, now: float, tmp_path: Path) -> str:
    assert NODE is not None  # narrowed for ty; skipif covers runtime
    driver = tmp_path / "_credits_driver.mts"
    driver.write_text(
        f"import {{ formatCredits }} from {json.dumps(str(FORMAT_TS))}\n"
        "const cache = JSON.parse(process.argv[2])\n"
        "process.stdout.write(formatCredits(cache, Number(process.argv[3])))\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [NODE, str(driver), json.dumps(cache), str(now)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _stamp(epoch: float) -> str:
    from datetime import datetime

    local = datetime.fromtimestamp(epoch).astimezone()
    return f"{local:%Y%m%dT%H%M%S}.{0:09d}{local:%z}"


NOW = 1_700_000_000


def _cache() -> dict:
    return {
        "schema": "credits-cache/v1",
        "generated_at": _stamp(NOW),
        "sources": [
            {
                "id": "api-openai",
                "kind": "ledger",
                "label": "openai",
                "value": 37.0,
                "cap": 50.0,
                "unit": "USD",
                "stale": False,
                "read_at": "2026-12-08T00:00:00Z",
                "error": None,
            },
            {
                "id": "anthropic-balance",
                "kind": "browser-carried",
                "label": "anthropic-bal",
                "value": 122.36,
                "cap": None,
                "unit": "USD",
                "stale": True,
                "read_at": "2026-11-27T23:22:41.055Z",
                "error": None,
            },
            {
                "id": "colab",
                "kind": "cli",
                "label": "colab",
                "value": 1800.0,
                "cap": None,
                "unit": "CCU",
                "stale": False,
                "read_at": "2026-12-08T00:00:00Z",
                "error": None,
            },
            {
                "id": "modal",
                "kind": "cli",
                "label": "modal",
                "value": None,
                "cap": None,
                "unit": "USD",
                "stale": False,
                "read_at": "2026-12-08T00:00:00Z",
                "error": "modal: token missing",
            },
        ],
    }


def test_formatter_matches_python_segment_rules(tmp_path: Path) -> None:
    assert _run_format(_cache(), NOW, tmp_path) == (
        "openai $37/$50 · ~anthropic-bal $122.36 · colab 1,800CCU · modal !"
    )


def test_formatter_age_suffix_and_bad_cache(tmp_path: Path) -> None:
    assert _run_format(_cache(), NOW + 3600, tmp_path).endswith("(~60m)")
    assert _run_format(None, NOW, tmp_path) == ""
    assert _run_format({"schema": "other/v9", "sources": []}, NOW, tmp_path) == ""
    assert (
        _run_format({"schema": "credits-cache/v1", "sources": []}, NOW, tmp_path) == ""
    )


def test_tui_part_registers_prompt_footer_status_slot() -> None:
    tui = (PLUGIN_DIR / "tui.tsx").read_text(encoding="utf-8")
    assert '"prompt.footer.status"' in tui
    # The slot registers unconditionally so a cache first written after
    # startup still appears (no setup-time cache gate).
    assert "if (!readCreditsText()) return" not in tui
    package = json.loads((PLUGIN_DIR / "package.json").read_text(encoding="utf-8"))
    assert "credits-status" in package["name"]
    assert "@opencode/plugin" in package["dependencies"]
    # TUI-only package: registered in cli.json, not opencode.json.
    cli = json.loads(
        (ROOT / "unix/home/.config/opencode/cli.json").read_text(encoding="utf-8")
    )
    assert "./plugins/credits-status" in cli["plugins"]
    config = json.loads(
        (ROOT / "unix/home/.config/opencode/opencode.json").read_text(encoding="utf-8")
    )
    assert "./plugins/credits-status" not in config["plugins"]
