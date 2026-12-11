"""renovate-canary-ignores: the check reads ignorePaths like JSON5 and matches like Renovate."""

from __future__ import annotations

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
