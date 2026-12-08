"""Registry mechanics for doctor_families (D138): logic tests on tmp trees."""

from __future__ import annotations

import sys
from pathlib import Path

TASKS_PY = Path(__file__).resolve().parent.parent / "tasks" / "py"
if str(TASKS_PY) not in sys.path:
    sys.path.insert(0, str(TASKS_PY))

from doctor_families import CheckResult, run_family  # noqa: E402


def _skewed_tree(tmp_path: Path) -> None:
    dockerfile = tmp_path / "docker/ubuntu/Dockerfile"
    dockerfile.parent.mkdir(parents=True)
    dockerfile.write_text(
        "FROM ghcr.io/jdx/mise:2026.01.1@sha256:abc\n", encoding="utf-8"
    )
    (tmp_path / "mise.toml").write_text('min_version = "2026.02.2"\n', encoding="utf-8")


def test_pin_parity_family_registered_and_reports_skew(tmp_path) -> None:
    _skewed_tree(tmp_path)
    result = run_family("mise-version-parity", tmp_path)
    assert isinstance(result, CheckResult)
    assert result.name == "mise-version-parity"
    assert not result.ok and result.exit_code == 1
    assert any("version skew" in e for e in result.errors)


def test_pin_parity_family_empty_tree_is_clean(tmp_path) -> None:
    result = run_family("mise-version-parity", tmp_path)
    assert result.ok and result.exit_code == 0
    assert result.message == "mise version parity verified"


def test_doctor_checks_imports_without_sibling_package(tmp_path) -> None:
    # Fixture trees copy doctor_checks.py alone; importing it must not crash,
    # and only the family-backed check may fail (loudly) without the package.
    import subprocess
    import sys

    lone = tmp_path / "doctor_checks.py"
    lone.write_bytes((TASKS_PY / "doctor_checks.py").read_bytes())
    other = subprocess.run(
        [sys.executable, "-I", "-B", str(lone), "doctor-config"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert "missing severity ledger" in other.stderr + other.stdout
    family = subprocess.run(
        [sys.executable, "-I", "-B", str(lone), "mise-version-parity"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert family.returncode != 0
    assert "doctor_families package is missing" in family.stderr + family.stdout


def test_unknown_family_is_an_error_result(tmp_path) -> None:
    result = run_family("no-such-family", tmp_path)
    assert not result.ok
    assert any("no doctor family registered" in e for e in result.errors)
