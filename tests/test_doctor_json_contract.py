"""Pin the `mise doctor project --json` contract and the D126 gate semantics.

Logic in our own code (parser + gate classification) gets unit tests; the
fixture JSON is test input, never the live tree, so no altitude-ok needed.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from tasks_py_loader import load_module

FIXTURE = Path(__file__).parent / "fixtures" / "doctor" / "project.json"
TODAY = date(2026, 12, 8)


def _gate():
    return load_module("doctor_gate")


def _ledger(mod, bypass=None):
    return mod.Ledger(
        levels={
            "passing-check": "fail",
            "blocking-check": "fail",
            "warn-check": "warn",
            "bypassed-check": "fail",
        },
        bypass=bypass or {},
    )


def test_fixture_pins_verified_shape() -> None:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert set(data) == {"errors", "checks"}
    assert isinstance(data["errors"], list)
    for entry in data["checks"]:
        assert set(entry) == {
            "name",
            "description",
            "source",
            "status",
            "message",
            "hint",
        }
        assert entry["status"] in {"pass", "fail", "error", "skipped", "blocked"}


def test_parser_treats_every_field_nullable_and_unknown_status_as_error() -> None:
    mod = _gate()
    report = mod.parse_doctor_json(
        {"checks": [{"name": "x"}, {"name": "y", "status": "weird", "hint": 3}]}
    )
    assert report.checks[0].status == "error"
    assert report.checks[0].description is None
    assert report.checks[1].status == "error"
    assert report.checks[1].hint is None
    with pytest.raises(ValueError):
        mod.parse_doctor_json({"nope": []})
    with pytest.raises(ValueError):
        mod.parse_doctor_json({"checks": [{"status": "pass"}]})


def test_gate_blocks_only_fail_at_level_fail_never_by_description() -> None:
    mod = _gate()
    report = mod.parse_doctor_json(FIXTURE.read_text(encoding="utf-8"))
    verdict = mod.evaluate(report, _ledger(mod), today=TODAY)
    # blocking-check's description claims warn-only; the ledger (fail) wins.
    assert [b.split(":")[0] for b in verdict.blocking] == [
        "BLOCK blocking-check",
        "BLOCK bypassed-check",
    ]
    assert verdict.exit_code == 1
    assert any("ADVISORY warn-check: fail at level warn" in a for a in verdict.advisory)


def test_gate_error_blocked_and_skipped_are_not_blocking() -> None:
    mod = _gate()
    report = mod.parse_doctor_json(FIXTURE.read_text(encoding="utf-8"))
    verdict = mod.evaluate(report, _ledger(mod), today=TODAY)
    assert verdict.retry == ["timed-out-check"]
    blocked_lines = [a for a in verdict.advisory if a.startswith("ADVISORY blocked:")]
    assert len(blocked_lines) == 1
    assert "blocked-one" in blocked_lines[0] and "blocked-two" in blocked_lines[0]
    assert any("SKIP skipped-check" in i for i in verdict.info)


def test_gate_bypass_is_loud_and_needs_owner_approval() -> None:
    mod = _gate()
    report = mod.parse_doctor_json(FIXTURE.read_text(encoding="utf-8"))
    bypass = {
        "bypassed-check": {
            "reason": "wedged upstream probe",
            "d_id": "D126",
            "expiry": "2099-01-01",
            "approved_by": "owner",
        }
    }
    verdict = mod.evaluate(report, _ledger(mod, bypass), today=TODAY)
    assert verdict.bypassed == ["bypassed-check"]
    assert any(line.startswith("BYPASS bypassed-check:") for line in verdict.advisory)
    assert not any("bypassed-check" in b for b in verdict.blocking)

    unapproved = {
        "bypassed-check": {
            "reason": "wedged",
            "d_id": "D126",
            "expiry": "2099-01-01",
        }
    }
    verdict = mod.evaluate(report, _ledger(mod, unapproved), today=TODAY)
    assert any("bypassed-check" in b for b in verdict.blocking)
