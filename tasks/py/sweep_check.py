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
FENCE_OPEN = re.compile(r"^(\s{0,3})(`{3,}|~{3,})(.*)$")
SECTION = re.compile(r"^##\s+(.+?)\s*$")
D_ID = re.compile(r"\bD(\d+)\b")
DECISION_ROW = re.compile(r"^\|\s*(D\d+)\s*\|", re.M)
PLACEHOLDER = re.compile(r"\b(TBD|TODO)\b")
SEPARATOR = re.compile(r"^\s*\|?\s*:?-{3,}")
ROW = re.compile(r"^\s*\|")
BULLET = re.compile(r"^\s*[-*]\s+\S")
ORDERED = re.compile(r"^\s*\d+\.\s+\S")
RANK_TERM = re.compile(r"\brank\b")
SECTION_KINDS = {
    "pins": re.compile(r"\b(?:pins?|version table|snapshot)\b"),
    "gaps": re.compile(r"\bgaps?\b"),
    "risks": re.compile(r"\brisks?\b"),
}
HARNESS_REV = re.compile(r"^harness_rev:[ \t]*(\S.*?)[ \t]*$", re.M)
RESEARCH_CHECKED = re.compile(r"^Research checked:[ \t]*(\S.*?)[ \t]*$", re.M)
STREAM_SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")


class InputError(Exception):
    """A caller-supplied input cannot be validated."""


def failure(code: str, detail: str) -> dict:
    """Build one named failure."""
    return {"code": code, "detail": detail}


def _fence_transition(line: str, state):
    """Advance fence state across one line.

    ``state`` is None outside a fence or ``(marker, length)`` inside one.
    A fence closes only on a line whose marker is the same character, at
    least as long as the opening marker, and followed by nothing but
    whitespace -- so a short fence nested inside a longer one is content,
    never a heading. Returns ``(new_state, is_fence_line)``.
    """
    if state is None:
        match = FENCE_OPEN.match(line)
        if match is None:
            return None, False
        marker, info = match.group(2), match.group(3)
        if marker[0] == "`" and "`" in info:
            return None, False
        return (marker[0], len(marker)), True
    marker, length = state
    closer = re.match(rf"^\s{{0,3}}{re.escape(marker)}{{{length},}}[ \t]*$", line)
    if closer:
        return None, True
    return state, False


def _visible_lines(text: str) -> list:
    """Lines outside fenced code blocks (fence delimiters dropped)."""
    visible = []
    state = None
    for line in text.splitlines():
        was_fenced = state is not None
        state, is_fence_line = _fence_transition(line, state)
        if was_fenced or is_fence_line:
            continue
        visible.append(line)
    return visible


def without_fences(text: str) -> str:
    """Drop fenced code blocks so quoted upstream markers are not placeholders."""
    return "\n".join(_visible_lines(text))


def read_named(path: Path) -> str:
    """Read a UTF-8 text file, naming the path on any failure."""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise InputError(f"{path}: not valid UTF-8 ({exc.reason})") from exc
    except OSError as exc:
        raise InputError(f"{path}: unreadable ({exc.strerror or exc})") from exc


def split_sections(text: str) -> list:
    """Split a report on level-2 headings; level-3 headings stay in the body.

    Fenced code blocks are ignored entirely: a heading or table inside a
    fence is an example, never report content, so it cannot satisfy a
    required section.
    """
    sections = []
    current = None
    body: list[str] = []
    for line in _visible_lines(text):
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


def _matches_heading(heading: str, kind: str) -> bool:
    """True when a heading names the kind as a whole word, not a substring."""
    normalized = re.sub(r"^\d+\.\s*", "", heading)
    return SECTION_KINDS[kind].search(normalized) is not None


def has_section(text: str, kind: str) -> bool:
    """True when any heading names the kind as a whole word."""
    return any(
        _matches_heading(heading, kind) for heading, _body in split_sections(text)
    )


def matched(text: str, kind: str) -> str:
    """Merge every section whose heading names the kind as a whole word."""
    bodies = [
        body
        for heading, body in split_sections(text)
        if _matches_heading(heading, kind)
    ]
    return "\n".join(bodies)


def cells(line: str) -> list:
    """Split one Markdown table line into stripped cells.

    Only unescaped ``|`` delimiters split cells; ``\\|`` and ``\\\\`` inside
    a cell are preserved as literal characters (valid GFM cell content).
    """
    text = line.strip()
    parts = []
    buf: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text) and text[index + 1] in ("|", "\\"):
            buf.append(text[index + 1])
            index += 2
            continue
        if char == "|":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(char)
        index += 1
    parts.append("".join(buf))
    if text.startswith("|") and parts and parts[0] == "":
        parts.pop(0)
    if text.endswith("|") and parts and parts[-1] == "":
        parts.pop()
    return [part.strip() for part in parts]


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
    """Ranked gaps are a | Rank | table or an ordered list.

    ``rank`` must be a distinct header term: a cell like ``Unranked
    feature`` does not count.
    """
    for header, data in tables(body):
        if data and any(RANK_TERM.search(cell.lower()) for cell in header):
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
    return set(DECISION_ROW.findall(read_named(log)))


def check_report(report_path: Path, decisions: set) -> list:
    """Validate one family report and return its named failures."""
    if not report_path.is_file():
        return [failure("missing-report", report_path.name)]
    text = read_named(report_path)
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
    cited = sorted({f"D{number}" for number in D_ID.findall(without_fences(text))})
    for cited_id in cited:
        if cited_id not in decisions:
            failures.append(failure("unknown-d-id", cited_id))
    for number, line in enumerate(without_fences(text).splitlines(), start=1):
        for match in PLACEHOLDER.finditer(line):
            failures.append(
                failure("placeholder", f"{match.group(1)} at line {number}")
            )
    return failures


def requested_tokens(option: str | None, reports_dir: Path) -> list | None:
    """Resolve raw requested report tokens from the flag or requested.txt."""
    raw = option
    if raw is None:
        requested = reports_dir / "requested.txt"
        if not requested.is_file():
            return None
        raw = read_named(requested)
    tokens: list[str] = []
    for line in raw.splitlines():
        line = line.split("#", 1)[0]
        for token in re.split(r"[\s,]+", line):
            if token and token not in tokens:
                tokens.append(token)
    return tokens


def resolve_requested(token: str) -> tuple[str, str] | None:
    """Map a token to (family, report filename), or None when unknown.

    Accepts ``<family>``, ``<family>.md``, ``<family>/<stream>`` and a split
    ``<family>-<stream>`` filename such as ``python-runtime.md``.
    """
    base = token[:-3] if token.endswith(".md") else token
    if "/" in base:
        family_name, _, stream = base.partition("/")
        if family_name in sweep_families.FAMILIES and STREAM_SLUG.fullmatch(stream):
            return family_name, f"{family_name}-{stream}.md"
        return None
    if base in sweep_families.FAMILIES:
        return base, f"{base}.md"
    for family_name in sorted(sweep_families.FAMILIES, key=len, reverse=True):
        prefix = family_name + "-"
        if base.startswith(prefix) and STREAM_SLUG.fullmatch(base[len(prefix) :]):
            return family_name, f"{base}.md"
    return None


def _stamped_value(text: str, pattern: re.Pattern) -> bool:
    """True when a line outside fences carries a real (non-placeholder) value."""
    match = pattern.search(without_fences(text))
    if match is None:
        return False
    value = match.group(1).strip()
    if not value or set(value) == {"."}:
        return False
    lowered = value.lower()
    if lowered in {"todo", "tbd", "<...>", "<value>"}:
        return False
    if re.match(r"(?:todo|tbd)\b", lowered):
        return False
    return not value.startswith("<")


def check_reviews(reviews_dir: Path) -> list:
    """Validate EGM reprioritization reports stamped by sweep:reprioritize --run."""
    results = []
    if not reviews_dir.is_dir():
        return results
    for path in sorted(reviews_dir.glob("reprioritize-*.md")):
        text = read_named(path)
        failures = []
        if not _stamped_value(text, HARNESS_REV):
            failures.append(
                failure("reprioritize-stamp", "missing or empty harness_rev:")
            )
        if not _stamped_value(text, RESEARCH_CHECKED):
            failures.append(
                failure(
                    "reprioritize-research",
                    "missing or empty Research checked: line",
                )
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
    if not sweep_families.valid_segment(args.plan_id):
        print(
            f"sweep:check: invalid plan id {args.plan_id!r}",
            file=sys.stderr,
        )
        return 2
    plan_dir = repo / ".planning" / args.plan_id
    reports_dir = plan_dir / "reports"
    try:
        tokens = requested_tokens(args.families, reports_dir)
    except InputError as exc:
        print(f"sweep:check: {exc}", file=sys.stderr)
        return 2
    if tokens is None:
        print(
            f"sweep:check: pass --families or write {reports_dir}/requested.txt",
            file=sys.stderr,
        )
        return 2
    if not tokens:
        source = (
            "--families"
            if args.families is not None
            else str(reports_dir / "requested.txt")
        )
        print(f"sweep:check: {source} names no reports", file=sys.stderr)
        return 2
    unknown = []
    specs = []
    seen = set()
    for token in tokens:
        resolved = resolve_requested(token)
        if resolved is None:
            unknown.append(token)
            continue
        family_name, filename = resolved
        if filename in seen:
            continue
        seen.add(filename)
        specs.append((token, family_name, filename))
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

    try:
        results = []
        for token, family_name, filename in specs:
            path = reports_dir / filename
            results.append(
                {
                    "family": family_name,
                    "requested": token,
                    "report": str(path),
                    "failures": check_report(path, decisions),
                }
            )
        reviews = check_reviews(plan_dir / "reviews")
    except InputError as exc:
        print(f"sweep:check: {exc}", file=sys.stderr)
        return 2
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
