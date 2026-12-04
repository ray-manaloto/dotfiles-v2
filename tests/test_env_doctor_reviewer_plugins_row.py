"""env:doctor reviewer-plugins rows: a DEGRADED check line is a WARN row, never a PASS (G13)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

DOCTOR = Path(__file__).resolve().parents[1] / "tasks/env/doctor"


def _rows(rc: int, out: str) -> list[str]:
    text = DOCTOR.read_text(encoding="utf-8")
    fns = [
        re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, re.MULTILINE | re.DOTALL)
        for name in ("pass_row", "fail_row", "reviewer_plugins_row")
    ]
    assert all(fns), "env:doctor row helpers not found"
    script = "fail_count=0\n" + "".join(f.group(0) for f in fns if f)
    proc = subprocess.run(
        [
            "bash",
            "-c",
            script + 'reviewer_plugins_row pc-host "$1" "$2" "drift"',
            "_",
            str(rc),
            out,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    return proc.stdout.splitlines()


def test_degraded_is_a_warn_and_drift_still_fails() -> None:
    out = "DEGRADED: x unreachable\ncodex plugin missing/disabled: p@m"
    assert _rows(1, out) == [
        "WARN  pc-host  reviewer plugins: x unreachable",
        "FAIL  pc-host  drift",
    ]
