"""decisions-log: the checker is green on the real log and red on each class of malformed input."""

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
LEDGER = '## 2026-11-01 (D1)\n\n> "w"\n\nSource: t\n'


def row(
    rid="D1",
    date="2026-11-01",
    status="active",
    quote='"w"',
    amends="-",
    sup="-",
    src="x",
):
    return (
        f"| {rid} | {date} | {status} | s | r | {quote} | {src} | {amends} | {sup} |\n"
    )


def run(
    tmp_path: Path, log: str, ledger: str | None = LEDGER, args=()
) -> subprocess.CompletedProcess:
    d = tmp_path / "docs/decisions"
    d.mkdir(parents=True)
    (d / "decisions-log.md").write_text(log, encoding="utf-8")
    if ledger is not None:
        (d / "owner-directives.md").write_text(ledger, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-I", "-B", str(CHECK), "--root", str(tmp_path), *args],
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


RED = [
    ("duplicate id", HEADER + row() + row(), LEDGER, "duplicate ID D1"),
    (
        "indented duplicate row",
        HEADER + row() + "  " + row(),
        LEDGER,
        "duplicate ID D1",
    ),
    ("bad id", HEADER + row("X1"), LEDGER, "not D<number>"),
    ("bad date", HEADER + row(date="2026-13-40"), LEDGER, "not YYYY-MM-DD"),
    ("unpadded date", HEADER + row(date="2026-1-5"), LEDGER, "not YYYY-MM-DD"),
    ("bad status", HEADER + row(status="maybe"), LEDGER, "status 'maybe'"),
    ("empty source", HEADER + row(src="-"), LEDGER, "empty Source"),
    ("unquoted quote", HEADER + row(quote="bare"), LEDGER, "double-quoted"),
    ("unknown amends", HEADER + row(amends="D9"), LEDGER, "unknown D9"),
    ("blank amends", HEADER + row(amends=""), LEDGER, "blank Amends"),
    (
        "self supersede",
        HEADER + row(status="superseded", sup="D1"),
        LEDGER,
        "names itself",
    ),
    (
        "supersede target not marked",
        HEADER + row() + row("D2", date="2026-11-02", sup="D1"),
        LEDGER,
        "status is not superseded",
    ),
    (
        "orphan superseded",
        HEADER + row(status="superseded"),
        LEDGER,
        "no row Supersedes it",
    ),
    (
        "forward ref",
        HEADER + row(amends="D2") + row("D2", date="2026-11-02"),
        LEDGER,
        "dated after",
    ),
    (
        "short row",
        HEADER + "| D1 | 2026-11-01 | active |\n",
        LEDGER,
        "cells, expected 9",
    ),
    ("pipe in a cell", HEADER + row(src="a | b"), LEDGER, "cells, expected 9"),
    ("one-cell separator", HEADER + row() + "|---|\n", LEDGER, "cells, expected 9"),
    ("wrong header", "| ID | Date |\n|---|---|\n", LEDGER, "header must be exactly"),
    (
        "second header",
        HEADER + row() + HEADER.splitlines()[0] + "\n",
        LEDGER,
        "duplicate header",
    ),
    ("zero rows", HEADER, LEDGER, "no ruling rows"),
    (
        "row without leading pipe",
        HEADER + row() + row("D2")[1:],
        LEDGER,
        "start with a pipe",
    ),
    (
        "row prefixed with quote marker",
        HEADER + row() + "> " + row("D2"),
        LEDGER,
        "start with a pipe",
    ),
    ("blank-quote cell", HEADER + row(quote='"  "'), LEDGER, "double-quoted"),
    (
        "no separator row",
        HEADER.splitlines()[0] + "\n" + row(),
        LEDGER,
        "no separator row",
    ),
    (
        "separator after data",
        HEADER + row() + "|" + "---|" * 9 + "\n",
        LEDGER,
        "unexpected separator",
    ),
    ("all-empty row", HEADER + "|" + " |" * 9 + "\n", LEDGER, "is not D<number>"),
    (
        "colon-only row",
        HEADER + "|" + " : |" * 9 + "\n" + row(),
        LEDGER,
        "is not D<number>",
    ),
    ("supersedes unknown", HEADER + row(sup="D9"), LEDGER, "unknown D9"),
    ("ledger no sections", HEADER + row(), "just text\n", "no `## YYYY-MM-DD"),
    (
        "ledger bad heading date",
        HEADER + row(),
        LEDGER.replace("2026-11-01", "2026-13-45"),
        "heading must be",
    ),
    ("home path", HEADER + row(src="/Users/someone/f"), LEDGER, "home path"),
    (
        "missing ledger",
        HEADER + row(),
        None,
        "missing docs/decisions/owner-directives.md",
    ),
    ("ledger unknown id", HEADER + row(), LEDGER.replace("D1", "D7"), "unknown D7"),
    (
        "ledger blank quote",
        HEADER + row(),
        LEDGER.replace('> "w"', "> "),
        "no `> ` verbatim quote",
    ),
    (
        "ledger blank source",
        HEADER + row(),
        LEDGER.replace("Source: t", "Source:  "),
        "no `Source: `",
    ),
    (
        "ledger bad heading",
        HEADER + row(),
        LEDGER.replace("2026-11-01", "November"),
        "heading must be",
    ),
]


@pytest.mark.parametrize(
    ("name", "log", "ledger", "expect"), RED, ids=[c[0] for c in RED]
)
def test_malformed_input_is_red(
    tmp_path: Path, name: str, log: str, ledger: str | None, expect: str
) -> None:
    r = run(tmp_path, log, ledger)
    assert r.returncode == 1, name
    assert expect in r.stdout, r.stdout


@pytest.mark.parametrize("args", [["--rot", "x"], ["stray"], ["--root"]])
def test_bad_arguments_exit_2(args: list[str]) -> None:
    r = subprocess.run(
        [sys.executable, "-I", "-B", str(CHECK), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 2
    assert "usage:" in r.stderr


def test_valid_fixture_is_green(tmp_path: Path) -> None:
    log = (
        HEADER
        + row("D1", status="superseded").rstrip("\n")
        + "   \n\n"
        + row("D2", date="2026-11-02", sup="D1", quote="n/a")
        + row("D3", date="2026-11-03", amends="D2")
    )
    r = run(tmp_path, log)
    assert r.returncode == 0, r.stdout
