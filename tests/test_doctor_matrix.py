"""Fail-closed advisory output handling for doctor:matrix."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MATRIX = ROOT / "tasks/doctor/matrix"
DOCTOR_CHECKS = ROOT / "tasks/py/doctor_checks.py"


def test_list_advisories_matches_the_ordered_registry() -> None:
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(DOCTOR_CHECKS), "list-advisories"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.splitlines() == [
        "reviewer-plugins-auth",
        "main-checkout-plan-pin",
        "apt-snapshot-age",
        "native-status-coverage",
        "landed-plan-open-phases",
        "host-dns",
        "stale-workaround",
    ]


@pytest.fixture
def matrix_env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").write_text(
        "#!/bin/sh\n"
        'if [ "${4:-}" = "list-advisories" ]; then\n'
        '  printf "%b" "${MATRIX_ADVISORY_OUTPUT-advisory-one\\n}"\n'
        "  exit 0\n"
        "fi\n"
        'if [ -n "${MATRIX_FAIL_ADVISORY:-}" ] && '
        '[ "${4:-}" = "${MATRIX_FAIL_ADVISORY}" ]; then\n'
        '  echo "synthetic advisory failure" >&2\n'
        "  exit 17\n"
        "fi\n"
        'printf "WARN synthetic advisory warning\\n"\n',
        encoding="utf-8",
    )
    (bin_dir / "mise").write_text(
        "#!/bin/sh\n"
        'case "${1:-} ${2:-}" in\n'
        '  "doctor project") echo "4 passed, 0 failed" ;;\n'
        '  "which shipkit") exit 1 ;;\n'
        '  "run -q") exit 0 ;;\n'
        "  *) exit 0 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    for name in ("sh", "dirname", "grep", "sed", "tail"):
        executable = shutil.which(name)
        assert executable
        (bin_dir / name).symlink_to(executable)
    (bin_dir / "python3").chmod(0o755)
    (bin_dir / "mise").chmod(0o755)
    return {
        **os.environ,
        "PATH": str(bin_dir),
        "HOME": str(tmp_path),
        "MATRIX_ADVISORY_OUTPUT": "advisory-one\\n",
    }


def _run_matrix(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/bash", str(MATRIX)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def test_matrix_prints_advisory_warnings_and_preserves_success(
    matrix_env: dict[str, str],
) -> None:
    result = _run_matrix(matrix_env)

    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert "WARN synthetic advisory warning" in result.stderr
    assert "doctor:matrix: 1 of 4 shells ran and passed" in result.stdout


@pytest.mark.parametrize(
    ("advisory_output", "fail_advisory", "diagnostic"),
    [
        ("", "", "list-advisories returned no checks"),
        ("advisory-one\\n\\nadvisory-two\\n", "", "returned a blank check"),
        ("advisory-one\\n\\n", "", "returned a blank check"),
        (
            "advisory-one\\n",
            "advisory-one",
            "advisory advisory-one failed with exit 17",
        ),
    ],
)
def test_matrix_fails_closed_for_bad_advisory_results(
    matrix_env: dict[str, str],
    advisory_output: str,
    fail_advisory: str,
    diagnostic: str,
) -> None:
    matrix_env["MATRIX_ADVISORY_OUTPUT"] = advisory_output
    matrix_env["MATRIX_FAIL_ADVISORY"] = fail_advisory

    result = _run_matrix(matrix_env)

    assert result.returncode != 0
    assert diagnostic in result.stderr
