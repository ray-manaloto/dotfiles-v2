"""env:doctor pc-host failure formatting must keep early FAIL/ERROR lines above trailing lines."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

DOCTOR = Path(__file__).resolve().parents[1] / "tasks/env/doctor"


def _format(out: str) -> str:
    text = DOCTOR.read_text(encoding="utf-8")
    fn = re.search(
        r"^format_pc_doctor_failure\(\) \{\n.*?^\}\n",
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert fn, "format_pc_doctor_failure() not found"
    res = subprocess.run(
        ["bash", "-c", fn.group(0) + 'format_pc_doctor_failure "$1"', "_", out],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    return res.stdout


def test_empty_output_produces_no_lines() -> None:
    assert _format("") == ""


def test_preserves_early_fail_and_error_lines_alongside_trailing_tail() -> None:
    early_fail = (
        "FAIL  docker-privileged-flag: could not determine the --privileged flag"
    )
    early_err = "ERROR fnox: provider timeout"
    trailing_diag = "detail line right before final summary"
    trailing_fail = "FAIL  pc:doctor (pc)"
    lines = (
        [early_fail]
        + [f"PASS  check-{i}: ok" for i in range(18)]
        + [early_err, trailing_diag, trailing_fail]
    )
    out = _format("\n".join(lines)).splitlines()
    assert f"        {early_fail}" in out
    assert f"        {early_err}" in out
    assert f"        {trailing_diag}" in out
    assert out.count(f"        {trailing_fail}") == 1
    assert "        PASS  check-0: ok" not in out
