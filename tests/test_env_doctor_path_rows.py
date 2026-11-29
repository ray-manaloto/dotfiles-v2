"""env:doctor path-dups rows: warn-only, red on repeated or unexpanded-~ guest PATH entries."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

DOCTOR = Path(__file__).resolve().parents[1] / "tasks/env/doctor"


def _rows(probe_out: str) -> list[str]:
    text = DOCTOR.read_text(encoding="utf-8")
    fn = re.search(r"^path_rows\(\) \{\n.*?^\}\n", text, re.MULTILINE | re.DOTALL)
    assert fn, "path_rows() not found"
    out = subprocess.run(
        ["bash", "-c", fn.group(0) + 'path_rows mac "$1"', "_", probe_out],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    return out.stdout.splitlines()


def test_clean_probe_has_no_rows() -> None:
    assert _rows("bash -l||\nzsh -i||") == []


def test_repeats_and_literal_tilde_each_warn() -> None:
    rows = _rows("bash -l|/usr/bin|~/.local/bin\nzsh -i||")
    assert rows == [
        "WARN  mac     path-dups: bash -l PATH repeats /usr/bin "
        "(an installer rc block duplicates a managed entry)",
        "WARN  mac     path-dups: bash -l PATH has unexpanded ~/.local/bin "
        "(a quoted ~ never resolves)",
    ]


def test_broken_probe_is_a_warn_not_a_pass() -> None:
    assert _rows("") == [
        "WARN  mac     path-dups probe unavailable (no output from the guest)"
    ]
    assert _rows("zsh -i|?|") == ["WARN  mac     path-dups: zsh -i printed no PATH"]


def test_rows_run_beside_parity_before_the_gates() -> None:
    text = DOCTOR.read_text(encoding="utf-8")
    for check in ("check_container", "check_vm"):
        body = text[text.index(f"{check}() {{") :]
        parity = body.index("parity_rows ")
        assert body.index("path_rows ") > parity
        gate = 'doctor_out="$(' if check == "check_container" else "tart exec -i"
        assert body.index("path_rows ") < body.index(gate)
