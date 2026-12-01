"""deps_watch version comparison and offline stale detection."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "deps_watch", _REPO / "tasks/py/deps_watch.py"
)
assert _spec is not None and _spec.loader is not None
dw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dw)


@pytest.mark.parametrize(
    ("pinned", "fixed_in", "expected"),
    [
        ("0.48.0", "v0.49.0", False),
        ("0.49.0", "v0.49.0", True),
        ("0.49", "v0.49.0", True),
        ("2026.11.16", "v2026.11.17", False),
        (None, "v1.0.0", False),
        ("1.0.0", None, False),
    ],
)
def test_pin_has_fix(pinned: str | None, fixed_in: str | None, expected: bool) -> None:
    assert dw.pin_has_fix(pinned, fixed_in) is expected


@pytest.mark.parametrize(
    ("state", "pin_text", "fixed_in", "warns"),
    [
        ("shipped_in_release", "v = 0.48.0", "v0.49.0", 0),
        ("shipped_in_release", "v = 0.49.1", "v0.49.0", 1),
        (
            "shipped_in_release",
            "no version here",
            "v0.49.0",
            1,
        ),  # pin regex stopped matching
        ("ready_to_apply", "v = 0.49.0", "v0.49.0", 1),
        ("open", "v = 0.48.0", None, 0),
    ],
)
def test_stale_entries(
    tmp_path: Path, state: str, pin_text: str, fixed_in: str | None, warns: int
) -> None:
    (tmp_path / "pin.txt").write_text(pin_text)
    (tmp_path / "wa.sh").write_text("")
    asset = tmp_path / dw.ASSET
    asset.parent.mkdir(parents=True)
    entry = {
        "id": "x",
        "upstream": {"repo": "o/r", "number": 1},
        "state": state,
        "fixed_in": fixed_in,
        "pin": {"path": "pin.txt", "regex": r"v = ([0-9.]+)"},
        "workarounds": [{"path": "wa.sh", "note": "n"}],
    }
    asset.write_text(__import__("json").dumps({"entries": [entry]}))
    assert len(dw.stale_entries(tmp_path)) == warns
