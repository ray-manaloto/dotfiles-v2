"""Unit tests for the PEP 758 guard (`tasks/py/pep758_guard.py`)."""

from __future__ import annotations

from pathlib import Path

from tasks_py_loader import load_module

pep758_guard = load_module("pep758_guard")

UNPAREN = "try:\n    pass\nexcept OSError, ValueError:\n    pass\n"
PAREN = "try:\n    pass\nexcept (OSError, ValueError):\n    pass\n"


def test_single_line_tuple_is_a_site() -> None:
    assert len(pep758_guard.find_sites(UNPAREN)) == 1


def test_parenthesized_tuple_is_not_a_site() -> None:
    assert pep758_guard.find_sites(PAREN) == []


def test_multiline_parenthesized_tuple_is_not_a_site() -> None:
    source = "try:\n    pass\nexcept (\n    OSError,\n    ValueError,\n):\n    pass\n"
    assert pep758_guard.find_sites(source) == []


def test_except_star_is_a_site() -> None:
    source = "try:\n    pass\nexcept* OSError, ValueError:\n    pass\n"
    assert len(pep758_guard.find_sites(source)) == 1


def test_as_clause_is_not_a_site() -> None:
    source = "try:\n    pass\nexcept OSError as exc:\n    pass\n"
    assert pep758_guard.find_sites(source) == []


def test_comma_inside_subscript_does_not_count() -> None:
    source = "try:\n    pass\nexcept foo[KeyError, IndexError], ValueError:\n    pass\n"
    assert len(pep758_guard.find_sites(source)) == 1


def test_backslash_continuation_is_a_site() -> None:
    source = "try:\n    pass\nexcept OSError, \\\n        ValueError:\n    pass\n"
    assert len(pep758_guard.find_sites(source)) == 1


def test_scan_reports_the_except_line(tmp_path: Path) -> None:
    path = tmp_path / "bad.py"
    path.write_text(UNPAREN, encoding="utf-8")
    assert pep758_guard.scan(path) == [3]


def test_scan_skips_untokenizable_files(tmp_path: Path) -> None:
    path = tmp_path / "broken.py"
    path.write_text("def broken(:\n", encoding="utf-8")
    assert pep758_guard.scan(path) == []


def test_main_fails_on_unparenthesized_and_passes_on_parenthesized(
    tmp_path: Path,
) -> None:
    bad = tmp_path / "bad.py"
    good = tmp_path / "good.py"
    bad.write_text(UNPAREN, encoding="utf-8")
    good.write_text(PAREN, encoding="utf-8")
    assert pep758_guard.main([str(bad)]) == 1
    assert pep758_guard.main([str(good)]) == 0


def test_is_python_accepts_py_extension(tmp_path: Path) -> None:
    path = tmp_path / "x.py"
    path.write_text("", encoding="utf-8")
    assert pep758_guard.is_python(path)


def test_is_python_accepts_extensionless_python_shebang(tmp_path: Path) -> None:
    path = tmp_path / "launcher"
    path.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    assert pep758_guard.is_python(path)


def test_is_python_rejects_shell_script(tmp_path: Path) -> None:
    path = tmp_path / "hook"
    path.write_text("#!/bin/sh\nexcept A, B\n", encoding="utf-8")
    assert not pep758_guard.is_python(path)


def test_main_skips_non_python_file(tmp_path: Path) -> None:
    path = tmp_path / "run"
    path.write_text("#!/bin/sh\nexcept A, B\n", encoding="utf-8")
    assert pep758_guard.main([str(path)]) == 0
