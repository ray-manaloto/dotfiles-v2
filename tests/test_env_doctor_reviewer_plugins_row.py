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


def test_clean_check_is_a_pass() -> None:
    assert _rows(0, "reviewer-plugins: applicable checks passed") == [
        "PASS  pc-host  reviewer plugins: every declared plugin is installed"
    ]


def test_each_degraded_line_is_its_own_warn_row() -> None:
    out = "DEGRADED: codex remote marketplace a unreachable\nDEGRADED: codex remote marketplace b unreachable"
    assert _rows(0, out) == [
        "WARN  pc-host  reviewer plugins: codex remote marketplace a unreachable",
        "WARN  pc-host  reviewer plugins: codex remote marketplace b unreachable",
    ]


def test_a_failing_check_is_a_fail_row() -> None:
    assert _rows(1, "codex plugin missing/disabled: p@m") == ["FAIL  pc-host  drift"]


def test_a_failing_check_still_shows_its_degraded_warn() -> None:
    out = "DEGRADED: x unreachable\ncodex plugin missing/disabled: p@m"
    assert _rows(1, out) == [
        "WARN  pc-host  reviewer plugins: x unreachable",
        "FAIL  pc-host  drift",
    ]


def test_info_line_is_shown_on_pass_row_not_as_warn() -> None:
    out = "INFO: codex remote marketplace openai-curated-remote: verified from local install records (coderabbit@openai-curated-remote); remote catalog not queried"
    assert _rows(0, out) == [
        "PASS  pc-host  reviewer plugins: every declared plugin is installed (codex remote marketplace openai-curated-remote: verified from local install records (coderabbit@openai-curated-remote); remote catalog not queried)"
    ]
