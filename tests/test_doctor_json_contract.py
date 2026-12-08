"""Pin the `mise doctor project --json` contract and the D138 gate semantics.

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
    # Root cause is reported once, by the failing dependency's own entry.
    assert "root cause reported once by that dependency's own entry" in blocked_lines[0]
    assert any("SKIP skipped-check" in i for i in verdict.info)


def test_gate_bypass_is_loud_and_needs_owner_approval() -> None:
    mod = _gate()
    report = mod.parse_doctor_json(FIXTURE.read_text(encoding="utf-8"))
    bypass = {
        "bypassed-check": {
            "reason": "wedged upstream probe",
            "d_id": "D138",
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
            "d_id": "D138",
            "expiry": "2099-01-01",
        }
    }
    verdict = mod.evaluate(report, _ledger(mod, unapproved), today=TODAY)
    assert any("bypassed-check" in b for b in verdict.blocking)


def test_gate_no_ledger_entry_and_expired_bypass() -> None:
    mod = _gate()
    report = mod.parse_doctor_json(
        {
            "checks": [
                {"name": "unledgered", "status": "fail", "message": "boom"},
                {"name": "stale-bypass", "status": "fail", "message": "boom"},
            ]
        }
    )
    ledger = mod.Ledger(
        levels={"stale-bypass": "fail"},
        bypass={
            "stale-bypass": {
                "reason": "wedged",
                "d_id": "D138",
                "expiry": "2000-01-01",
                "approved_by": "owner",
            }
        },
    )
    verdict = mod.evaluate(report, ledger, today=TODAY)
    assert any(
        "ADVISORY unledgered: fail with no ledger entry" in a for a in verdict.advisory
    )
    assert any("stale-bypass" in b for b in verdict.blocking)
    assert verdict.bypassed == []


def test_load_ledger_corrupt_entry_fails_closed(tmp_path) -> None:
    mod = _gate()
    for payload in (
        {"checks": {"x": "warn"}, "bypass": {}},
        {"checks": {"x": {"level": 3}}, "bypass": {}},
        {"checks": {"x": {"level": "block"}}, "bypass": {}},
        {"checks": {}, "bypass": {"x": "nope"}},
        {"checks": {}, "bypass": []},
    ):
        path = tmp_path / "ledger.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(ValueError, match=r"x|bypass|checks"):
            mod.load_ledger(path)


def _declare(root: Path, name: str, run: str) -> None:
    path = root / "mise.toml"
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    text += f'[doctor.checks.{name}]\nrun = "{run}"\ntimeout = "10s"\n'
    path.write_text(text, encoding="utf-8")


def test_retry_errors_reruns_declared_commands(tmp_path) -> None:
    mod = _gate()
    _declare(tmp_path, "retry-pass", "true")
    _declare(tmp_path, "retry-fail", "false")
    verdict = mod.GateVerdict(retry=["retry-pass", "retry-fail"])
    lines = mod.retry_errors(tmp_path, verdict)
    assert any("retry-pass: error retried once -> pass" in line for line in lines)
    assert any(
        "retry-fail: error retried once -> still error" in line for line in lines
    )


def test_gate_cli_exit_codes_retry_and_advisory_escape(tmp_path, monkeypatch) -> None:
    mod = _gate()
    _declare(tmp_path, "flaky", "true")
    ledger_path = tmp_path / "ledger.json"
    ledger_path.write_text(
        json.dumps(
            {
                "checks": {
                    "flaky": {"level": "fail", "expiry": "2099-01-01", "d_id": "D138"}
                },
                "bypass": {},
            }
        ),
        encoding="utf-8",
    )
    report_path = tmp_path / "report.json"
    argv = [
        "--json",
        str(report_path),
        "--ledger",
        str(ledger_path),
        "--repo-root",
        str(tmp_path),
        "--retry-errors",
    ]
    monkeypatch.delenv("DOTFILES_DOCTOR_GATE", raising=False)
    report_path.write_text(
        json.dumps({"errors": [], "checks": [{"name": "flaky", "status": "error"}]}),
        encoding="utf-8",
    )
    assert mod.main(argv) == 0  # error retried once, passes
    report_path.write_text(
        json.dumps({"errors": [], "checks": [{"name": "flaky", "status": "fail"}]}),
        encoding="utf-8",
    )
    assert mod.main(argv) == 1  # fail at level fail blocks
    monkeypatch.setenv("DOTFILES_DOCTOR_GATE", "advisory")
    assert mod.main(argv) == 0  # documented local escape


def test_gate_empty_or_error_only_report_fails_closed(tmp_path) -> None:
    mod = _gate()
    ledger_path = tmp_path / "ledger.json"
    ledger_path.write_text(json.dumps({"checks": {}, "bypass": {}}), encoding="utf-8")
    report_path = tmp_path / "report.json"
    argv = ["--json", str(report_path), "--ledger", str(ledger_path)]
    report_path.write_text(
        json.dumps({"errors": ["config not trusted"], "checks": []}),
        encoding="utf-8",
    )
    assert mod.main(argv) == 2
    report_path.write_text(json.dumps({"errors": [], "checks": []}), encoding="utf-8")
    assert mod.main(argv) == 2
    report_path.write_text(
        json.dumps(
            {"errors": ["one config"], "checks": [{"name": "x", "status": "pass"}]}
        ),
        encoding="utf-8",
    )
    assert mod.main(argv) == 0


# altitude-ok: M1 wiring fact about ci.yml/config.toml, asserted as text like other wiring tests
def test_ci_and_prepush_wire_the_gate() -> None:
    repo = Path(__file__).resolve().parent.parent
    ci = (repo / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "mise doctor project --json" in ci
    assert "doctor_gate.py --json" in ci
    assert "--retry-errors" in ci
    hook_cfg = (repo / "unix/home/.config/mise/config.toml").read_text(encoding="utf-8")
    assert "doctor_gate.py --json" in hook_cfg
    assert "DOTFILES_DOCTOR_SCOPE=repo" in hook_cfg
