"""Red/green fixture for `ports:check`; the real ledger is guarded by the `port-ledger` doctor check."""

from __future__ import annotations

import json
from pathlib import Path

from ports_ledger.cli import main


def _ledger(tmp_path: Path, location: str) -> list[str]:
    (tmp_path / "present.txt").write_text("x")
    entry = {
        "id": "one",
        "feature": "Feature one",
        "source": {"repo": "dotfiles", "path": "x"},
        "status": "ported",
        "location": location,
        "notes": "n",
    }
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"version": 1, "entries": [entry]}))
    return ["--repo", str(tmp_path), "--ledger", str(ledger)]


def test_ports_check_green_then_red(tmp_path: Path) -> None:
    assert main(_ledger(tmp_path, "present.txt")) == 0
    red = _ledger(tmp_path, "gone/away.py")
    assert main(red) == 1
    assert main([*red, "--warn-only"]) == 0
