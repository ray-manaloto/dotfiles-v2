"""Tests for the port ledger and `ports:check`."""

from __future__ import annotations

import json
from pathlib import Path

from dotfiles_py.generated.port_ledger_schema import (
    PortsCheckErrorCode,
    PortsCheckResponse,
)
from ports_ledger.cli import check_ledger, main

REPO_ROOT = Path(__file__).resolve().parents[1]


def _entry(**over):
    base = {
        "id": "one",
        "feature": "Feature one",
        "source": {"repo": "dotfiles", "path": "x"},
        "status": "ported",
        "location": "present.txt",
        "notes": "n",
    }
    base.update(over)
    return base


def _write(tmp_path: Path, entries: list[dict]) -> Path:
    (tmp_path / "present.txt").write_text("x")
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"version": 1, "entries": entries}))
    return ledger


def _codes(tmp_path: Path, entries: list[dict]) -> list[PortsCheckErrorCode]:
    _, errors = check_ledger(tmp_path, _write(tmp_path, entries))
    return [e.code for e in errors]


def test_real_ledger_is_green(capsys) -> None:
    assert main(["--repo", str(REPO_ROOT), "--json"]) == 0
    resp = PortsCheckResponse.model_validate_json(capsys.readouterr().out)
    assert resp.errors == []
    assert resp.counts.total > 0


def test_good_entry_passes(tmp_path: Path) -> None:
    assert _codes(tmp_path, [_entry()]) == []


def test_missing_location_flagged(tmp_path: Path) -> None:
    codes = _codes(tmp_path, [_entry(location="gone/away.py")])
    assert codes == [PortsCheckErrorCode.ERR_MISSING_LOCATION]


def test_escaping_location_flagged(tmp_path: Path) -> None:
    codes = _codes(tmp_path, [_entry(location="../outside")])
    assert codes == [PortsCheckErrorCode.ERR_MISSING_LOCATION]


def test_duplicate_id_and_feature_flagged(tmp_path: Path) -> None:
    codes = _codes(tmp_path, [_entry(), _entry()])
    assert codes.count(PortsCheckErrorCode.ERR_DUPLICATE) == 2


def test_pending_needs_slug(tmp_path: Path) -> None:
    codes = _codes(tmp_path, [_entry(status="pending", location=None)])
    assert codes == [PortsCheckErrorCode.ERR_INCOMPLETE_ENTRY]


def test_schema_violation_flagged(tmp_path: Path) -> None:
    codes = _codes(tmp_path, [_entry(status="done")])
    assert PortsCheckErrorCode.ERR_SCHEMA_INVALID in codes


def test_cli_exit_codes(tmp_path: Path, capsys) -> None:
    ledger = _write(tmp_path, [_entry(location="gone")])
    args = ["--repo", str(tmp_path), "--ledger", str(ledger)]
    assert main(args) == 1
    assert main([*args, "--warn-only"]) == 0
    assert "WARN:ERR_MISSING_LOCATION" in capsys.readouterr().out
