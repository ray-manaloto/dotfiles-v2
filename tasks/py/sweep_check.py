"""Validate toolchain sweep reports against the report schema."""

# ruff: noqa: T201 -- this task prints its named failures.

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sweep_families

SCHEMA = "dotfiles-v2/sweep-check/1"
REQUIRED_SECTIONS = ("pins", "gaps", "risks")
FENCE = re.compile(r"^\s*(```|~~~)")
SECTION = re.compile(r"^##\s+(.+?)\s*$")
D_ID = re.compile(r"\bD(\d+)\b")
DECISION_ROW = re.compile(r"^\|\s*(D\d+)\s*\|", re.M)
PLACEHOLDER = re.compile(r"\b(TBD|TODO)\b")
SEPARATOR = re.compile(r"^\s*\|?\s*:?-{3,}")
ROW = re.compile(r"^\s*\|")
BULLET = re.compile(r"^\s*[-*]\s+\S")
ORDERED = re.compile(r"^\s*\d+\.\s+\S")
SECTION_KINDS = {
    "pins": ("pin", "version table", "snapshot"),
    "gaps": ("gap",),
    "risks": ("risk",),
}


class InputError(Exception):
    """A caller-supplied input cannot be validated."""


def failure(code: str, detail: str) -> dict:
    """Build one named failure."""
    return {"code": code, "detail": detail}


def without_fences(text: str) -> str:
    """Drop fenced code blocks so quoted upstream markers are not placeholders."""
    lines = []
    fenced = False
    for line in text.splitlines():
        if FENCE.match(line):
            fenced = not fenced
            continue
        if not fenced:
            lines.append(line)
    return "\n".join(lines)


def split_sections(text: str) -> list:
    """Split a report on level-2 headings; level-3 headings stay in the body."""
    sections = []
    current = None
    body: list[str] = []
    for line in text.splitlines():
        match = SECTION.match(line)
        if match:
            if current is not None:
                sections.append((current, "\n".join(body)))
            current = match.group(1).strip().lower()
            body = []
        elif current is not None:
            body.append(line)
    if current is not None:
        sections.append((current, "\n".join(body)))
    return sections


def has_section(text: str, kind: str) -> bool:
    """True when any heading carries one of the kind's aliases."""
    aliases = SECTION_KINDS[kind]
    for heading, _body in split_sections(text):
        normalized = re.sub(r"^\d+\.\s*", "", heading)
        if any(alias in normalized for alias in aliases):
            return True
    return False


def matched(text: str, kind: str) -> str:
    """Merge every section whose heading carries one of the kind's aliases."""
    aliases = SECTION_KINDS[kind]
    bodies = []
    for heading, body in split_sections(text):
        normalized = re.sub(r"^\d+\.\s*", "", heading)
        if any(alias in normalized for alias in aliases):
            bodies.append(body)
    return "\n".join(bodies)


def cells(line: str) -> list:
    """Split one Markdown table line into stripped cells."""
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def tables(body: str) -> list:
    """Return (header, data rows) for every Markdown table in a body."""
    found = []
    lines = body.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        if (
            ROW.match(line)
            and index + 1 < len(lines)
            and SEPARATOR.match(lines[index + 1])
        ):
            header = cells(line)
            data = []
            index += 2
            while index < len(lines) and ROW.match(lines[index]):
                data.append(cells(lines[index]))
                index += 1
            found.append((header, data))
            continue
        index += 1
    return found


def has_ranked_gap(body: str) -> bool:
    """Ranked gaps are a | Rank | table or an ordered list."""
    for header, data in tables(body):
        if data and any("rank" in cell.lower() for cell in header):
            return True
    return any(ORDERED.match(line) for line in body.splitlines())


def has_bullet(body: str) -> bool:
    """True when the body holds at least one non-empty list item."""
    return any(BULLET.match(line) for line in body.splitlines())


def decision_ids(repo: Path) -> set:
    """Read every D-id row from the owner decisions log."""
    log = repo / "docs" / "decisions" / "decisions-log.md"
    if not log.is_file():
        raise InputError(f"decisions log not found: {log}")
    return set(DECISION_ROW.findall(log.read_text(encoding="utf-8")))


def check_report(report_path: Path, decisions: set) -> list:
    """Validate one family report and return its named failures."""
    if not report_path.is_file():
        return [failure("missing-report", report_path.name)]
    text = report_path.read_text(encoding="utf-8")
    failures = []
    for kind in REQUIRED_SECTIONS:
        if not has_section(text, kind):
            failures.append(failure("missing-section", kind))
            continue
        body = matched(text, kind)
        if kind == "pins" and not any(
            data and len(header) >= 2 for header, data in tables(body)
        ):
            failures.append(
                failure("pin-table-missing", "## Pins needs a table with data rows")
            )
        if kind == "gaps" and not has_ranked_gap(body):
            failures.append(
                failure(
                    "gap-rank-missing",
                    "## Gaps needs a | Rank | table or an ordered list",
                )
            )
        if kind == "risks" and not has_bullet(body):
            failures.append(
                failure("risks-empty", "## Risks needs at least one bullet")
            )
    cited = sorted({f"D{number}" for number in D_ID.findall(text)})
    for cited_id in cited:
        if cited_id not in decisions:
            failures.append(failure("unknown-d-id", cited_id))
    for number, line in enumerate(without_fences(text).splitlines(), start=1):
        for match in PLACEHOLDER.finditer(line):
            failures.append(
                failure("placeholder", f"{match.group(1)} at line {number}")
            )
    return failures


def requested_families(option: str | None, reports_dir: Path) -> list | None:
    """Resolve the requested family list from the flag or requested.txt."""
    raw = option
    if raw is None:
        requested = reports_dir / "requested.txt"
        if not requested.is_file():
            return None
        raw = requested.read_text(encoding="utf-8")
    names: list[str] = []
    for line in raw.splitlines():
        line = line.split("#", 1)[0]
        for token in re.split(r"[\s,]+", line):
            if token and token not in names:
                names.append(token)
    return names


def check_reviews(reviews_dir: Path) -> list:
    """Validate EGM reprioritization reports stamped by sweep:reprioritize --run."""
    results = []
    if not reviews_dir.is_dir():
        return results
    for path in sorted(reviews_dir.glob("reprioritize-*.md")):
        text = path.read_text(encoding="utf-8")
        failures = []
        if "harness_rev:" not in text:
            failures.append(failure("reprioritize-stamp", "missing harness_rev:"))
        if "Research checked:" not in text:
            failures.append(
                failure("reprioritize-research", "missing Research checked: line")
            )
        results.append({"report": str(path), "failures": failures})
    return results


def render_text(results: list, reviews: list) -> str:
    """Render named failures, or the OK line."""
    lines = []
    failures = 0
    failed_families = 0
    for result in results:
        if result["failures"]:
            failed_families += 1
        for item in result["failures"]:
            failures += 1
            lines.append(
                f"sweep:check {result['family']}: {item['code']}: {item['detail']}"
            )
    for review in reviews:
        for item in review["failures"]:
            failures += 1
            lines.append(
                f"sweep:check {review['report']}: {item['code']}: {item['detail']}"
            )
    if failures:
        lines.append(
            f"sweep:check: FAIL {failures} failure(s) across "
            f"{failed_families} family(ies)"
        )
    else:
        lines.append(f"sweep:check: OK {len(results)} family(ies)")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    """CLI entry point: 0 clean, 1 named failures, 2 unreadable input."""
    parser = argparse.ArgumentParser(prog="sweep:check")
    parser.add_argument("--repo", default=os.getcwd())
    parser.add_argument("--plan-id", default=os.environ.get("PLAN_ID", ""))
    parser.add_argument("--families", help="Comma list of families to validate")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    if not args.plan_id:
        print(
            "sweep:check: --plan-id or PLAN_ID is required",
            file=sys.stderr,
        )
        return 2
    plan_dir = repo / ".planning" / args.plan_id
    reports_dir = plan_dir / "reports"
    families = requested_families(args.families, reports_dir)
    if families is None:
        print(
            f"sweep:check: pass --families or write {reports_dir}/requested.txt",
            file=sys.stderr,
        )
        return 2
    unknown = [name for name in families if name not in sweep_families.FAMILIES]
    if unknown:
        print(
            f"sweep:check: unknown family {', '.join(unknown)}; choose from: "
            f"{', '.join(sweep_families.FAMILY_ORDER)}",
            file=sys.stderr,
        )
        return 2
    try:
        decisions = decision_ids(repo)
    except InputError as exc:
        print(f"sweep:check: {exc}", file=sys.stderr)
        return 2

    results = []
    for family_name in families:
        path = reports_dir / f"{family_name}.md"
        results.append(
            {
                "family": family_name,
                "report": str(path),
                "failures": check_report(path, decisions),
            }
        )
    reviews = check_reviews(plan_dir / "reviews")
    ok = not any(result["failures"] for result in results) and not any(
        review["failures"] for review in reviews
    )

    if args.json:
        print(
            json.dumps(
                {
                    "schema": SCHEMA,
                    "plan_id": args.plan_id,
                    "ok": ok,
                    "families": results,
                    "reviews": reviews,
                },
                indent=2,
            )
        )
    else:
        print(render_text(results, reviews))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
