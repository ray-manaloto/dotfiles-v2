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
    assert _rows("bash -l\tok\t\t\nzsh -i\tok\t\t") == []


def test_repeats_and_literal_tilde_each_warn() -> None:
    rows = _rows("bash -l\tok\t$HOME/.local/bin\t~/.local/bin\nzsh -i\tok\t\t")
    assert rows == [
        "WARN  mac     path-dups: bash -l PATH repeats $HOME/.local/bin "
        "(likely an installer rc block re-adding an entry)",
        "WARN  mac     path-dups: bash -l PATH has unexpanded ~/.local/bin "
        "(a quoted ~ never resolves)",
    ]


def test_a_pipe_in_an_entry_does_not_shift_fields() -> None:
    rows = _rows("bash -l\tok\t/opt/a|b\t")
    assert rows == [
        "WARN  mac     path-dups: bash -l PATH repeats /opt/a|b "
        "(likely an installer rc block re-adding an entry)"
    ]


def test_degraded_probe_is_a_named_warn_not_a_pass() -> None:
    assert _rows("") == [
        "WARN  mac     path-dups probe unavailable (no output from the guest)"
    ]
    assert _rows("zsh -i\tnopath\t\t") == [
        "WARN  mac     path-dups: zsh -i printed no PATH"
    ]
    assert _rows("zsh -i\ttimeout\t\t") == [
        "WARN  mac     path-dups: zsh -i timed out after 20s before printing PATH"
    ]
    assert _rows("timeout\tnotimeout\t\t") == [
        "WARN  mac     path-dups: guest has no timeout command; shells ran unbounded"
    ]


def test_probe_starts_each_shell_from_a_clean_environment() -> None:
    text = DOCTOR.read_text(encoding="utf-8")
    probe = text[text.index('path_probe="$(') : text.index("PROBE\n)")]
    assert "env -i HOME=" in probe
    assert "@@PATH=" in probe


def test_rows_run_beside_parity_before_the_gates() -> None:
    text = DOCTOR.read_text(encoding="utf-8")
    for check in ("check_container", "check_vm"):
        body = text[text.index(f"{check}() {{") :]
        parity = body.index("parity_rows ")
        assert body.index("path_rows ") > parity
        gate = 'doctor_out="$(' if check == "check_container" else "tart exec -i"
        assert body.index("path_rows ") < body.index(gate)
