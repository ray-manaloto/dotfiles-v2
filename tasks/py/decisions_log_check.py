"""Validate the owner decisions log and directive ledger under docs/decisions/.

The log (`decisions-log.md`) is one table, one row per owner ruling. Columns, in order:
`ID | Date | Status | Scope | Ruling | Owner quote | Source | Amends | Supersedes`.

Rules (each failure prints `path:line: decisions-log: <reason>` and the exit code is 1):

* the header row names exactly those columns, and every row has that many cells;
* IDs are `D<number>` and unique; the date is a real `YYYY-MM-DD`;
* status is `active` or `superseded`; Scope, Ruling, Owner quote and Source are not empty;
* Owner quote is a double-quoted verbatim string or `n/a` (no verbatim words located);
* Amends and Supersedes are `-` or comma-separated IDs that exist, are not the row itself and are
  not dated after the row;
* a `superseded` row is named by some Supersedes cell, and every Supersedes target is `superseded`;
* the table has at least one ruling row and exactly one header row; separator rows contain only
  `-`, `:` and spaces (with at least one `-`);
* no `/Users/` home path anywhere in either file.

The ledger (`owner-directives.md`, required) holds verbatim blocks. Each `## YYYY-MM-DD (D1, D2)` section names
IDs that exist in the log, carries a `> ` quote line and a `Source:` line.

Runs under the mise-managed python3 (repo target): stdlib only.
Usage: decisions_log_check.py [--root DIR]  (default: the repo root; any positional argument exits 2).
"""

import datetime
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOG_REL = "docs/decisions/decisions-log.md"
LEDGER_REL = "docs/decisions/owner-directives.md"
RULE = "decisions-log"
COLUMNS = [
    "ID",
    "Date",
    "Status",
    "Scope",
    "Ruling",
    "Owner quote",
    "Source",
    "Amends",
    "Supersedes",
]
STATUSES = ("active", "superseded")
ID_RE = re.compile(r"^D[0-9]+$")
HOME_PATH = "/Users/"
SEPARATOR_CELL_RE = re.compile(r"^:?-+:?$")


def _date(text: str):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        return None
    try:
        return datetime.datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _refs(cell: str) -> list[str]:
    return [] if cell == "-" else [r.strip() for r in cell.split(",")]


def check_log(path: Path) -> tuple[list[str], dict[str, dict[str, str]]]:
    errors: list[str] = []
    rows: dict[str, dict[str, str]] = {}
    line_of: dict[str, int] = {}
    date_of: dict[str, datetime.date | None] = {}
    text = path.read_text(encoding="utf-8")
    header_seen = False
    sep_pending = False
    for no, line in enumerate(text.splitlines(), 1):
        if HOME_PATH in line:
            errors.append(f"{path}:{no}: {RULE}: contains a {HOME_PATH} home path")
        line = line.lstrip()
        if not line.startswith("|"):
            if header_seen and "|" in line:
                errors.append(
                    f"{path}:{no}: {RULE}: table row must start with a pipe, or be a non-table line without one"
                )
            continue
        cells = _cells(line)
        if cells and cells[0] == "ID":
            if header_seen:
                errors.append(f"{path}:{no}: {RULE}: duplicate header row")
                continue
            header_seen = True
            sep_pending = True
            if cells != COLUMNS:
                errors.append(
                    f"{path}:{no}: {RULE}: header must be exactly {' | '.join(COLUMNS)}"
                )
            continue
        if not header_seen:
            errors.append(f"{path}:{no}: {RULE}: table row before the header row")
            continue
        if len(cells) != len(COLUMNS):
            errors.append(
                f"{path}:{no}: {RULE}: {len(cells)} cells, expected {len(COLUMNS)}"
            )
            continue
        is_sep = all(SEPARATOR_CELL_RE.match(c) for c in cells)
        if is_sep and sep_pending:
            sep_pending = False
            continue
        if is_sep:
            errors.append(f"{path}:{no}: {RULE}: unexpected separator row")
            continue
        if sep_pending:
            errors.append(f"{path}:{no}: {RULE}: no separator row after the header")
            sep_pending = False
        rec = dict(zip(COLUMNS, cells, strict=True))
        rid = rec["ID"]
        if not ID_RE.match(rid):
            errors.append(f"{path}:{no}: {RULE}: ID {rid!r} is not D<number>")
            continue
        if rid in rows:
            errors.append(f"{path}:{no}: {RULE}: duplicate ID {rid}")
            continue
        d = _date(rec["Date"])
        if d is None:
            errors.append(
                f"{path}:{no}: {RULE}: {rid} date {rec['Date']!r} is not YYYY-MM-DD"
            )
        if rec["Status"] not in STATUSES:
            errors.append(
                f"{path}:{no}: {RULE}: {rid} status {rec['Status']!r} not in {STATUSES}"
            )
        for col in ("Scope", "Ruling", "Owner quote", "Source"):
            if not rec[col] or rec[col] == "-":
                errors.append(f"{path}:{no}: {RULE}: {rid} has an empty {col}")
        q = rec["Owner quote"]
        if q != "n/a" and not (
            len(q) > 2 and q.startswith('"') and q.endswith('"') and q[1:-1].strip()
        ):
            errors.append(
                f"{path}:{no}: {RULE}: {rid} Owner quote must be a double-quoted string or n/a"
            )
        rows[rid] = rec
        line_of[rid] = no
        date_of[rid] = d
    if not header_seen:
        errors.append(f"{path}:1: {RULE}: no table header row found")
    elif not rows:
        errors.append(f"{path}:1: {RULE}: the table has no ruling rows")
    superseded_by: dict[str, list[str]] = {}
    for rid, rec in rows.items():
        where = f"{path}:{line_of[rid]}: {RULE}: {rid}"
        for col in ("Amends", "Supersedes"):
            if not rec[col]:
                errors.append(f"{where} has a blank {col} (write - for none)")
                continue
            for ref in _refs(rec[col]):
                if ref == rid:
                    errors.append(f"{where} {col} names itself")
                elif ref not in rows:
                    errors.append(f"{where} {col} names unknown {ref}")
                else:
                    td, rd = date_of[ref], date_of[rid]
                    if td and rd and td > rd:
                        errors.append(f"{where} {col} {ref} is dated after it")
                    if col == "Supersedes":
                        superseded_by.setdefault(ref, []).append(rid)
                        if rows[ref]["Status"] != "superseded":
                            errors.append(
                                f"{where} supersedes {ref}, whose status is not superseded"
                            )
    for rid, rec in rows.items():
        if rec["Status"] == "superseded" and rid not in superseded_by:
            errors.append(
                f"{path}:{line_of[rid]}: {RULE}: {rid} is superseded but no row Supersedes it"
            )
    return errors, rows


def check_ledger(path: Path, ids: dict[str, dict[str, str]]) -> list[str]:
    errors: list[str] = []
    sections: list[tuple[int, str, list[str]]] = []
    for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if HOME_PATH in line:
            errors.append(f"{path}:{no}: {RULE}: contains a {HOME_PATH} home path")
        if line.startswith("## "):
            sections.append((no, line, []))
        elif sections:
            sections[-1][2].append(line)
    if not sections:
        errors.append(f"{path}:1: {RULE}: no `## YYYY-MM-DD (D<n>)` sections")
    for no, head, body in sections:
        m = re.match(r"^## (\d{4}-\d{2}-\d{2}) \((D[0-9]+(?:, D[0-9]+)*)\)\s*$", head)
        if not m or _date(m.group(1)) is None:
            errors.append(
                f"{path}:{no}: {RULE}: heading must be `## YYYY-MM-DD (D<n>[, D<n>])`"
            )
            continue
        for ref in m.group(2).split(", "):
            if ref not in ids:
                errors.append(f"{path}:{no}: {RULE}: heading names unknown {ref}")
        if not any(b.startswith("> ") and b[2:].strip() for b in body):
            errors.append(
                f"{path}:{no}: {RULE}: section has no `> ` verbatim quote line"
            )
        if not any(b.startswith("Source: ") and b[8:].strip() for b in body):
            errors.append(f"{path}:{no}: {RULE}: section has no `Source: ` line")
    return errors


def main(argv: list[str]) -> int:
    root = ROOT
    args = list(argv)
    if args and (args[0] != "--root" or len(args) != 2):
        sys.stderr.write("usage: decisions_log_check.py [--root DIR]\n")
        return 2
    if args:
        root = Path(args[1]).resolve()
    log, ledger = root / LOG_REL, root / LEDGER_REL
    if not log.is_file():
        sys.stdout.write(f"{log}:1: {RULE}: missing {LOG_REL}" + "\n")
        return 1
    errors, rows = check_log(log)
    if ledger.is_file():
        errors += check_ledger(ledger, rows)
    else:
        errors.append(f"{ledger}:1: {RULE}: missing {LEDGER_REL}")
    for e in errors:
        sys.stdout.write(e + "\n")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
