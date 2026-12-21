"""env:doctor must not count the here-string's blank line as a missing mise tool."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

DOCTOR = Path(__file__).resolve().parents[1] / "tasks/env/doctor"


def _count(out: str) -> int:
    text = DOCTOR.read_text(encoding="utf-8")
    fn = re.search(
        r"^count_missing_tools\(\) \{\n.*?^\}\n", text, re.MULTILINE | re.DOTALL
    )
    assert fn, "count_missing_tools() not found"
    res = subprocess.run(
        ["bash", "-c", fn.group(0) + 'count_missing_tools "$1"', "_", out],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    return int(res.stdout.strip())


def test_empty_output_is_zero() -> None:
    assert _count("") == 0


def test_header_only_and_blank_lines_are_zero() -> None:
    assert _count("Tool  Version  Source\n\n") == 0


def test_real_rows_are_counted() -> None:
    assert _count("Tool  Version\nnode  1.0 (missing)\njq  2.0 (missing)\n") == 2


def test_lazy_rows_are_not_counted() -> None:
    # mise 2026.12.14 lists an uninstalled lazy tool in `ls --missing` as `<version> (lazy)`.
    out = (
        "Tool  Version  Source  Requested\n"
        "npm:@tobilu/qmd  2.9.0 (lazy)  ~/.config/mise/config.container.toml  2.9.0\n"
        "jq  2.0 (missing)\n"
    )
    assert _count(out) == 1
    assert _count("npm:@tobilu/qmd  2.9.0 (lazy)\n") == 0


def test_no_bare_here_string_line_count_remains() -> None:
    assert not re.search(r"grep -vc '\^Tool", DOCTOR.read_text(encoding="utf-8"))
