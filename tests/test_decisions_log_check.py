"""decisions-log: the owner decisions log validator goes red on malformed fixtures and green on the real log."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "tasks/py/decisions_log_check.py"
HEADER = (
    "| ID | Date | Status | Scope | Ruling | Owner quote | Source | Amends | Supersedes |\n"
    "|---|---|---|---|---|---|---|---|---|\n"
)


def row(
    rid="D1",
    date="2026-11-01",
    status="active",
    quote='"words"',
    amends="-",
    sup="-",
    scope="s",
    ruling="r",
    src="x",
):
    return f"| {rid} | {date} | {status} | {scope} | {ruling} | {quote} | {src} | {amends} | {sup} |\n"


def run(
    tmp_path: Path, log: str, ledger: str | None = None
) -> subprocess.CompletedProcess:
    d = tmp_path / "docs/decisions"
    d.mkdir(parents=True)
    (d / "decisions-log.md").write_text(log, encoding="utf-8")
    if ledger is not None:
        (d / "owner-directives.md").write_text(ledger, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-I", "-B", str(CHECK), "--root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_real_log_is_green() -> None:
    r = subprocess.run(
        [sys.executable, "-I", "-B", str(CHECK)],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
    )
    assert r.returncode == 0, r.stdout


def test_valid_fixture_is_green(tmp_path: Path) -> None:
    log = (
        HEADER
        + row("D1", status="superseded")
        + row("D2", date="2026-11-02", sup="D1")
        + row("D3", date="2026-11-03", amends="D2", quote="n/a")
    )
    ledger = '## 2026-11-02 (D2)\n\n> "words"\n\nSource: test\n'
    assert run(tmp_path, log, ledger).returncode == 0


@pytest.mark.parametrize(
    ("name", "log", "expect"),
    [
        ("duplicate id", HEADER + row("D1") + row("D1"), "duplicate ID D1"),
        ("bad id", HEADER + row("X1"), "not D<number>"),
        ("bad date", HEADER + row(date="2026-13-40"), "not YYYY-MM-DD"),
        ("bad status", HEADER + row(status="maybe"), "status 'maybe'"),
        ("empty source", HEADER + row(src="-"), "empty Source"),
        ("unquoted quote", HEADER + row(quote="bare words"), "double-quoted"),
        ("unknown amends", HEADER + row(amends="D9"), "unknown D9"),
        ("self supersede", HEADER + row(status="superseded", sup="D1"), "names itself"),
        (
            "supersede target not marked",
            HEADER + row("D1") + row("D2", date="2026-11-02", sup="D1"),
            "status is not superseded",
        ),
        (
            "superseded but orphan",
            HEADER + row("D1", status="superseded"),
            "no row Supersedes it",
        ),
        (
            "forward ref",
            HEADER + row("D1", amends="D2") + row("D2", date="2026-11-02"),
            "dated after",
        ),
        ("short row", HEADER + "| D1 | 2026-11-01 | active |\n", "cells, expected 9"),
        ("wrong header", "| ID | Date |\n|---|---|\n", "header must be exactly"),
        ("home path", HEADER + row(src="/Users/someone/file"), "home path"),
    ],
)
def test_malformed_log_is_red(tmp_path: Path, name: str, log: str, expect: str) -> None:
    r = run(tmp_path, log)
    assert r.returncode == 1, name
    assert expect in r.stdout, r.stdout


def test_ledger_unknown_id_and_missing_quote_are_red(tmp_path: Path) -> None:
    log = HEADER + row("D1")
    r = run(tmp_path, log, "## 2026-11-01 (D7)\n\nno quote here\n")
    assert r.returncode == 1
    assert "unknown D7" in r.stdout
    assert "no `> ` verbatim quote" in r.stdout
    assert "no `Source: `" in r.stdout


@pytest.mark.parametrize(
    ("name", "log", "expect"),
    [
        ("header only, zero rows", HEADER, "no ruling rows"),
        (
            "second header row",
            HEADER + row("D1") + HEADER.splitlines()[0] + "\n",
            "duplicate header",
        ),
        (
            "all-empty row",
            HEADER + "|" + " |" * 9 + "\n" + row("D1"),
            "is not D<number>",
        ),
        (
            "empty cells row",
            HEADER + "|  |  |  |  |  |  |  |  |  |\n",
            "is not D<number>",
        ),
        (
            "colon-only separator",
            HEADER + "| : | : | : | : | : | : | : | : | : |\n" + row("D1"),
            "is not D<number>",
        ),
        ("pipe inside a cell", HEADER + row(ruling="a | b"), "cells, expected 9"),
        ("supersedes missing target", HEADER + row("D1", sup="D9"), "unknown D9"),
    ],
)
def test_fail_closed_cases_are_red(
    tmp_path: Path, name: str, log: str, expect: str
) -> None:
    r = run(tmp_path, log, '## 2026-11-01 (D1)\n\n> "w"\n\nSource: t\n')
    assert r.returncode == 1, name
    assert expect in r.stdout, r.stdout


def test_missing_ledger_is_red(tmp_path: Path) -> None:
    r = run(tmp_path, HEADER + row("D1"))
    assert r.returncode == 1
    assert "missing docs/decisions/owner-directives.md" in r.stdout


@pytest.mark.parametrize(
    "log",
    [
        HEADER + row("D1").rstrip("\n") + "   \n",
        HEADER + "\n" + row("D1") + "\n\n" + row("D2", date="2026-11-02"),
    ],
)
def test_whitespace_and_blank_lines_are_green(tmp_path: Path, log: str) -> None:
    ledger = '## 2026-11-01 (D1)\n\n> "w"\n\nSource: t\n'
    assert run(tmp_path, log, ledger).returncode == 0


@pytest.mark.parametrize(
    ("name", "ledger", "expect"),
    [
        (
            "empty quote line",
            "## 2026-11-01 (D1)\n\n> \n\nSource: t\n",
            "no `> ` verbatim quote",
        ),
        (
            "malformed heading",
            '## November (D1)\n\n> "w"\n\nSource: t\n',
            "heading must be",
        ),
        (
            "bad heading date",
            '## 2026-13-45 (D1)\n\n> "w"\n\nSource: t\n',
            "heading must be",
        ),
        ("no sections", "just text\n", "no `## YYYY-MM-DD"),
    ],
)
def test_ledger_malformed_is_red(
    tmp_path: Path, name: str, ledger: str, expect: str
) -> None:
    r = run(tmp_path, HEADER + row("D1"), ledger)
    assert r.returncode == 1, name
    assert expect in r.stdout, r.stdout


def test_root_without_value_is_usage_error() -> None:
    r = subprocess.run(
        [sys.executable, "-I", "-B", str(CHECK), "--root"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 2
    assert "usage:" in r.stderr


def test_indented_row_is_not_dropped(tmp_path: Path) -> None:
    ledger = '## 2026-11-01 (D1)\n\n> "w"\n\nSource: t\n'
    r = run(tmp_path, HEADER + row("D1") + "  " + row("D1"), ledger)
    assert r.returncode == 1
    assert "duplicate ID D1" in r.stdout


def test_unpadded_date_is_red(tmp_path: Path) -> None:
    ledger = '## 2026-11-01 (D1)\n\n> "w"\n\nSource: t\n'
    r = run(tmp_path, HEADER + row(date="2026-1-5"), ledger)
    assert r.returncode == 1
    assert "not YYYY-MM-DD" in r.stdout


@pytest.mark.parametrize("args", [["--rot", "x"], ["--root", "x", "extra"], ["stray"]])
def test_unknown_arguments_are_usage_errors(args: list[str]) -> None:
    r = subprocess.run(
        [sys.executable, "-I", "-B", str(CHECK), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 2
    assert "usage:" in r.stderr
