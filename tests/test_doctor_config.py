"""Unit tests for the doctor-config meta-check and severity ledger (D138).

Logic in our own code (ledger parsing/validation) gets tmp-tree unit tests; the
real tree is covered by the doctor-config check itself plus its canary. The
repo-scope fact ("every declared check is ledgered") is NOT asserted here.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from tasks_py_loader import load_module

TODAY = date(2026, 12, 8)


def _tree(tmp_path: Path, checks: dict, bypass: dict | None = None) -> Path:
    (tmp_path).mkdir(parents=True, exist_ok=True)
    ledger_dir = tmp_path / "unix/home/.config/mise/assets"
    ledger_dir.mkdir(parents=True, exist_ok=True)
    (ledger_dir / "doctor-severity.json").write_text(
        json.dumps({"version": 1, "checks": checks, "bypass": bypass or {}}),
        encoding="utf-8",
    )
    return tmp_path


def _declare(root: Path, name: str, where: str = "mise.toml") -> None:
    path = root / where
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    text += f'\n[doctor.checks.{name}]\nrun = "true"\n'
    path.write_text(text, encoding="utf-8")


def _entry(level: str = "fail", expiry: str = "2099-01-01", d_id: str = "D138") -> dict:
    return {"level": level, "expiry": expiry, "d_id": d_id}


def test_doctor_config_passes_on_complete_ledger(tmp_path) -> None:
    mod = load_module("doctor_checks")
    _declare(tmp_path, "alpha")
    _tree(tmp_path, {"alpha": _entry("warn", "2099-01-01")})
    assert mod.check_doctor_config(tmp_path, today=TODAY) == []


def test_doctor_config_flags_missing_entry_and_unknown_ledger_name(tmp_path) -> None:
    mod = load_module("doctor_checks")
    _declare(tmp_path, "alpha")
    _tree(tmp_path, {"ghost": _entry()})
    errors = mod.check_doctor_config(tmp_path, today=TODAY)
    assert any(
        "'alpha' declared in mise.toml has no severity-ledger" in e for e in errors
    )
    assert any("ledger entry 'ghost' names no declared" in e for e in errors)


def test_doctor_config_flags_expired_bad_level_and_bad_d_id(tmp_path) -> None:
    mod = load_module("doctor_checks")
    _declare(tmp_path, "alpha")
    _tree(tmp_path, {"alpha": _entry("blocking", "2000-01-01", "soon")})
    errors = mod.check_doctor_config(tmp_path, today=TODAY)
    assert any("level 'blocking' is not warn or fail" in e for e in errors)
    assert any("expiry 2000-01-01 is past" in e for e in errors)
    assert any("d_id 'soon' is not a D<id>" in e for e in errors)


def test_doctor_config_scans_conf_d_fragments(tmp_path) -> None:
    mod = load_module("doctor_checks")
    _declare(tmp_path, "frag-check", "mise/conf.d/doctor/mise.toml")
    _tree(tmp_path, {})
    errors = mod.check_doctor_config(tmp_path, today=TODAY)
    assert any("mise/conf.d/doctor/mise.toml" in e for e in errors)


def test_doctor_config_invalid_toml_fails_closed(tmp_path) -> None:
    mod = load_module("doctor_checks")
    (tmp_path / "mise.toml").write_text("[doctor.checks.broken\n", encoding="utf-8")
    _tree(tmp_path, {})
    errors = mod.check_doctor_config(tmp_path, today=TODAY)
    assert any("doctor-config: cannot read mise.toml" in e for e in errors)


def test_doctor_config_bypass_needs_owner_reason_and_future_expiry(tmp_path) -> None:
    mod = load_module("doctor_checks")
    _declare(tmp_path, "alpha")
    good = {
        "alpha": {
            "reason": "wedged upstream probe",
            "d_id": "D138",
            "expiry": "2099-01-01",
            "approved_by": "owner",
        }
    }
    _tree(tmp_path, {"alpha": _entry()}, bypass=good)
    assert mod.check_doctor_config(tmp_path, today=TODAY) == []

    bad = {"alpha": {"reason": "", "d_id": "D138", "expiry": "2000-01-01"}}
    _tree(tmp_path, {"alpha": _entry()}, bypass=bad)
    errors = mod.check_doctor_config(tmp_path, today=TODAY)
    assert any("bypass 'alpha' needs a non-empty reason" in e for e in errors)
    assert any("bypass 'alpha' needs approved_by \"owner\"" in e for e in errors)
    assert any("bypass alpha: expiry 2000-01-01 is past" in e for e in errors)
