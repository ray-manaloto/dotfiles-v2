"""renovate-canary-ignores: the check reads ignorePaths like JSON5 and matches like Renovate."""

from __future__ import annotations

from pathlib import Path

import pytest
from tasks_py_loader import load_module

doctor = load_module("doctor_checks")


@pytest.mark.parametrize(
    ("path", "pattern", "expected"),
    [
        # `**` spans segments; `*` stays inside one segment (Renovate/minimatch).
        (
            "tests/fixtures/doctor-canaries/x/tree/a.yml",
            "tests/fixtures/doctor-canaries/**",
            True,
        ),
        (
            "tests/fixtures/doctor-canaries/x/tree/a.yml",
            "tests/fixtures/doctor-canaries/*",
            False,
        ),
        ("tests/fixtures/doctor-canaries/x/tree/a.yml", "**/doctor-canaries/**", True),
        ("vendor/pkg/a.yml", "vendor/**", True),
        ("vendor/pkg/a.yml", "**/vendor/**", True),
        ("a/b/c", "a/**/c", True),
        ("a/c", "a/**/c", True),
        ("a/b/d", "a/**/c", False),
        ("x/y", "x/y", True),
        ("x/y/z", "x/y", False),
    ],
)
def test_renovate_glob_match(path: str, pattern: str, expected: bool) -> None:
    assert doctor._renovate_glob_match(path, pattern) is expected


def test_renovate_ignore_paths_skips_comments() -> None:
    text = '{\n  // ignorePaths: ["tests/**"]\n  ignorePaths: ["vendor/**"],\n}\n'
    assert doctor._renovate_ignore_paths(text) == ["vendor/**"]


def test_renovate_ignores_matches_plain_substring_like_renovate() -> None:
    # Renovate ignores on `file.includes(ignorePath) || minimatch(ignorePath).match(file)`.
    path = "tests/fixtures/doctor-canaries/x/tree/a.yml"
    assert doctor._renovate_ignores(path, ["tests/fixtures/doctor-canaries/"]) is True
    assert doctor._renovate_ignores(path, ["tests/fixtures/doctor-canaries/*"]) is False
    assert doctor._renovate_ignores(path, ["vendor/**"]) is False


def test_renovate_ignore_paths_none_when_absent() -> None:
    assert doctor._renovate_ignore_paths("{ extends: [] }") is None


def test_renovate_ignore_paths_reads_only_the_top_level_key() -> None:
    text = '{\n  ignorePaths: ["vendor/**"],\n  packageRules: [{ ignorePaths: ["nested/**"] }],\n}\n'
    assert doctor._renovate_ignore_paths(text) == ["vendor/**"]


def test_renovate_ignore_paths_keeps_the_last_duplicate() -> None:
    # JSON5 keeps the last duplicate key, so the check must read that one.
    text = '{\n  ignorePaths: ["first/**"],\n  ignorePaths: ["last/**"],\n}\n'
    assert doctor._renovate_ignore_paths(text) == ["last/**"]


def test_renovate_ignore_paths_accepts_a_quoted_key() -> None:
    # JSON5 allows a quoted key; Renovate reads it the same as the bare spelling.
    text = '{\n  "ignorePaths": ["vendor/**"],\n}\n'
    assert doctor._renovate_ignore_paths(text) == ["vendor/**"]


def test_renovate_ignore_paths_handles_a_bracket_in_a_string() -> None:
    text = '{\n  ignorePaths: ["a]b/**"],\n  other: ["x"],\n}\n'
    assert doctor._renovate_ignore_paths(text) == ["a]b/**"]


def _canary_repo(tmp_path: Path, text: str, canary_files: list[str]) -> Path:
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github/renovate.json5").write_text(text, encoding="utf-8")
    for rel in canary_files:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
    return tmp_path


def test_check_errors_when_a_canary_has_no_tree_files(tmp_path: Path) -> None:
    root = _canary_repo(
        tmp_path, '{ ignorePaths: ["tests/fixtures/doctor-canaries/**"] }', []
    )
    (root / "tests/fixtures/doctor-canaries/empty").mkdir(parents=True)
    assert doctor.check_renovate_canary_ignores(root) == [
        "renovate-canary-ignores: tests/fixtures/doctor-canaries/empty/tree has no files"
    ]


def test_renovate_ignore_paths_needs_an_identifier_boundary() -> None:
    # `fooignorePaths` is a different key; Renovate does not read it.
    assert doctor._renovate_ignore_paths('{ fooignorePaths: ["x/**"] }') is None
