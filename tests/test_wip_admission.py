"""Resource-based WIP admission (D137): pure evaluate() over fixture signals + CLI/doctor wiring.

No test reads real host pressure: evaluate() takes a signals dict in the
gate_slot.signals() shape, and the subprocess tests stub every gate_slot signal
through its DOTFILES_GATE_* test hooks.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from tasks_py_loader import load_module

ROOT = Path(__file__).resolve().parents[1]
WIP = ROOT / "tasks/py/wip_admission.py"
DOCTOR_CHECKS = ROOT / "tasks/py/doctor_checks.py"


def base_signals(**overrides: float | None) -> dict[str, float | None]:
    """A calm host on 10 cores: load 4.0 (0.4/core), every pressure signal low."""
    signals: dict[str, float | None] = {
        "load": 4.0,
        "psi_cpu": 10.0,
        "psi_mem": 5.0,
        "mem_level": 1.0,
        "cpu_available": 40.0,
    }
    signals.update(overrides)
    return signals


def evaluate(signals: dict[str, float | None], cores: int = 10, **kwargs):
    return load_module("wip_admission").evaluate(signals, cores, **kwargs)


def test_thresholds_are_the_gate_slot_constants() -> None:
    """One source of truth: wip admission must not drift from gate:slot's limits."""
    wip = load_module("wip_admission")
    gate_slot = load_module("gate_slot")
    limits = wip.Thresholds()
    assert limits.psi_cpu_max == gate_slot.PSI_CPU_MAX
    assert limits.psi_mem_max == gate_slot.PSI_MEM_MAX
    assert limits.mem_level_max == gate_slot.MEM_LEVEL_MAX
    # Same load factor as the warn-only host-load doctor check.
    assert limits.load_per_core_max == 2.0


def test_calm_host_admits_mutating_work() -> None:
    admission = evaluate(base_signals())
    assert admission.admitted and admission.verdict == "ADMIT"
    assert admission.reasons == ()


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"load": 25.0}, "load 25.0 = 2.5/core > 2/core"),
        ({"psi_cpu": 95.0}, "cpu pressure 95.0% >= 90%"),
        ({"psi_mem": 30.0}, "memory pressure 30.0% >= 25%"),
        ({"mem_level": 4.0}, "memory pressure level 4 >= 4"),
        ({"cpu_available": 2.0}, "CPU idle+nice 2.0% < 8%"),
    ],
)
def test_each_tripped_threshold_holds_mutating_work(
    overrides: dict[str, float | None], needle: str
) -> None:
    admission = evaluate(base_signals(**overrides))
    assert not admission.admitted and admission.verdict == "HOLD"
    assert any(needle in reason for reason in admission.reasons)


@pytest.mark.parametrize(
    ("overrides", "cores"),
    [
        ({"load": 20.0}, 10),  # exactly 2.0/core admits, like host-load's <= limit
        ({"psi_cpu": 89.9}, 10),
        ({"psi_mem": 24.9}, 10),
        ({"mem_level": 2.0}, 10),
        ({"cpu_available": 8.0}, 10),
    ],
)
def test_threshold_boundaries_admit(
    overrides: dict[str, float | None], cores: int
) -> None:
    admission = evaluate(base_signals(**overrides), cores)
    assert admission.admitted, admission.reasons


def test_every_tripped_threshold_is_named() -> None:
    admission = evaluate(
        base_signals(load=99.0, psi_cpu=99.0, psi_mem=99.0, cpu_available=1.0)
    )
    assert not admission.admitted
    assert len(admission.reasons) == 4


def test_disk_guard_reason_holds() -> None:
    admission = evaluate(base_signals(), disk_reason="disk is 97% used (fail at 95%)")
    assert not admission.admitted
    assert admission.reasons == ("disk is 97% used (fail at 95%)",)


def test_readonly_always_admits_with_notes() -> None:
    admission = evaluate(
        base_signals(load=999.0, psi_cpu=100.0, psi_mem=100.0, mem_level=4.0),
        kind="readonly",
        disk_reason="disk is 99% used",
    )
    assert admission.admitted and admission.verdict == "ADMIT"
    assert admission.reasons  # tripped thresholds ride along as notes


def test_unreadable_load_fails_closed_for_mutating() -> None:
    """Load exists on Linux and macOS: None names a failed read, not a platform gap."""
    admission = evaluate(
        {
            "load": None,
            "psi_cpu": None,
            "psi_mem": None,
            "mem_level": None,
            "cpu_available": None,
        }
    )
    assert not admission.admitted
    assert any("load average unreadable" in reason for reason in admission.reasons)
    # Platform-unavailable pressure signals still never block on their own.
    assert len(admission.reasons) == 1


def test_platform_unavailable_pressure_does_not_block_when_load_readable() -> None:
    admission = evaluate(
        base_signals(psi_cpu=None, psi_mem=None, mem_level=None, cpu_available=None)
    )
    assert admission.admitted


def test_live_thresholds_honor_gate_slot_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One source of truth includes runtime overrides, exactly as blocked_reason reads them."""
    mod = load_module("wip_admission")
    monkeypatch.setenv("DOTFILES_GATE_PSI_CPU_MAX", "50")
    monkeypatch.setenv("DOTFILES_GATE_PSI_MEM_MAX", "10")
    monkeypatch.setenv("DOTFILES_GATE_MEMLEVEL_MAX", "2")
    monkeypatch.setenv("DOTFILES_GATE_CPU_AVAILABLE_MIN", "25")
    limits = mod.live_thresholds()
    assert limits.psi_cpu_max == 50.0
    assert limits.psi_mem_max == 10.0
    assert limits.mem_level_max == 2.0
    assert limits.cpu_available_min == 25.0


def test_unknown_kind_is_rejected() -> None:
    with pytest.raises(ValueError, match="kind"):
        evaluate(base_signals(), kind="everything")


def stub_env(**extra: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("usage_", "DOTFILES_GATE", "DOTFILES_DOCTOR"))
        and k not in ("CI", "PLAN_ID")
    }
    env.update(
        DOTFILES_GATE_LOAD="5",
        DOTFILES_GATE_POLL="0.1",
        DOTFILES_GATE_PSI_CPU="1",
        DOTFILES_GATE_PSI_MEM="1",
        DOTFILES_GATE_MEMPRESSURE="1",
        DOTFILES_GATE_CPU_AVAILABLE="50",
        DOTFILES_GATE_NCPU="10",
        DOTFILES_GATE_DISK_USED="10",
        DOTFILES_GATE_TEST_HOOKS="1",
    )
    env.update(extra)
    return env


def run_cli(*args: str, **extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(WIP), *args],
        env=stub_env(**extra),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_cli_admits_on_calm_stubbed_host() -> None:
    res = run_cli()
    assert res.returncode == 0, res.stderr
    assert "wip-admission: ADMIT" in res.stdout


def test_cli_holds_with_reason_and_exit_75_on_cpu_pressure() -> None:
    res = run_cli(DOTFILES_GATE_PSI_CPU="95")
    assert res.returncode == 75
    assert "wip-admission: HOLD" in res.stdout
    assert "cpu pressure 95.0%" in res.stdout


def test_cli_readonly_admits_despite_pressure() -> None:
    res = run_cli("--kind", "readonly", DOTFILES_GATE_PSI_CPU="95")
    assert res.returncode == 0, res.stderr
    assert "ADMIT" in res.stdout and "cpu pressure 95.0%" in res.stdout


def test_cli_readonly_admits_despite_unreadable_signals() -> None:
    """Read-only is uncapped even when gate_slot cannot read its signals (no exit 70)."""
    res = run_cli("--kind", "readonly", DOTFILES_GATE_PSI_CPU_MAX="garbage")
    assert res.returncode == 0, res.stderr
    assert "ADMIT" in res.stdout
    assert "read-only research is uncapped" in res.stdout


def test_cli_mutating_fails_closed_on_unreadable_threshold_env() -> None:
    res = run_cli(DOTFILES_GATE_PSI_CPU_MAX="garbage")
    assert res.returncode == 64
    assert "must be a finite number" in res.stderr


def test_cli_json_verdict() -> None:
    res = run_cli("--json", DOTFILES_GATE_LOAD="500")
    assert res.returncode == 75
    assert '"verdict": "HOLD"' in res.stdout
    assert "load 500.0 = 50.0/core" in res.stdout


def test_canary_seam_fails_closed_on_missing_or_malformed_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under DOTFILES_DOCTOR_CANARY=1 in a fixtures tree, a missing/malformed
    recorded fixture HOLDs (fail-closed) instead of falling through to live
    host state or evaluating empty signals as ADMIT."""
    doctor = load_module("doctor_checks")
    monkeypatch.setenv("DOTFILES_DOCTOR_CANARY", "1")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    tree = tmp_path / "tests/fixtures/doctor-canaries/wip-admission/tree"
    tree.mkdir(parents=True)

    warnings, _ = doctor.check_wip_admission(tree)
    assert warnings and "missing or malformed" in warnings[0]

    fixture_dir = tree / ".wip-admission"
    fixture_dir.mkdir()
    (fixture_dir / "signals.json").write_text("{not json")
    warnings, _ = doctor.check_wip_admission(tree)
    assert warnings and "missing or malformed" in warnings[0]

    (fixture_dir / "signals.json").write_text('{"cores": 10, "signals": [1, 2]}')
    warnings, _ = doctor.check_wip_admission(tree)
    assert warnings and "missing or malformed" in warnings[0]

    (fixture_dir / "signals.json").write_text(
        '{"cores": 10, "signals": {"load": 5, "psi_mem": 80}}'
    )
    warnings, _ = doctor.check_wip_admission(tree)
    assert warnings and "memory pressure 80.0%" in warnings[0]


def test_doctor_check_is_warn_only_admit_and_hold() -> None:
    """doctor_checks wip-admission exits 0 either way; HOLD is a WARN line (like host-load)."""
    calm = subprocess.run(
        [sys.executable, "-I", "-B", str(DOCTOR_CHECKS), "wip-admission"],
        env=stub_env(),
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert calm.returncode == 0, calm.stderr
    assert "ADMIT new mutating work" in calm.stdout

    pressed = subprocess.run(
        [sys.executable, "-I", "-B", str(DOCTOR_CHECKS), "wip-admission"],
        env=stub_env(DOTFILES_GATE_PSI_MEM="80"),
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert pressed.returncode == 0, pressed.stderr
    assert "WARN" in pressed.stdout and "wip-admission: HOLD" in pressed.stdout
    assert "memory pressure 80.0%" in pressed.stdout
