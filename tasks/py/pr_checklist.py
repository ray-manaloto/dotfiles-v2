#!/usr/bin/env python3
"""Validate a PWF plan file's PR checklist section against templates/pr-checklist.md.

The checklist section is the text between `<!-- pr-checklist:start -->` and
`<!-- pr-checklist:end -->`, or (fallback) the `## PR checklist` section up to the
next level-2 heading. Item lines look like:

    - [ ] `PW4` Delegate all execution work ... — status: pending; evidence: ; reason:

Validation (exit 2 on any error): every template id present exactly once under its
template phase heading, every template phase heading present, status one of
pending|done|n-a, `done` items carry ref-style evidence (a `key:value` ref, a
`.planning/...` path, a `PR #n` or a 40-hex sha), `n-a` items carry a reason.
`--strict` also fails on `pending` items. `--write-pr-block` prints the
`<!-- pr-checklist:start/end -->` markdown block for a PR body instead of validating.

The parsed report is validated against schemas/pr_checklist.schema.json via the
generated Pydantic model when pydantic is importable; under `python3 -I` without
the project environment it falls back to the same field checks in stdlib.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TEMPLATE = REPO_ROOT / "templates" / "pr-checklist.md"
SCHEMA_ID = "dotfiles-v2/pr-checklist/1"
STATUSES = ("pending", "done", "n-a")
PHASE_RE = re.compile(r"^###\s+(.+?)\s*$")
ITEM_RE = re.compile(
    r"^-\s+\[(?P<box>[ xX])\]\s+`(?P<id>[A-Z][A-Z0-9]*)`\s+"
    r"(?P<desc>.+?)\s+—\s+status:\s*(?P<status>[A-Za-z-]+)\s*;\s*"
    r"evidence:\s*(?P<evidence>.*?)\s*(?:;\s*reason:\s*(?P<reason>.*))?$"
)
REF_RE = re.compile(r"[A-Za-z0-9_./-]+:[^\s]+|\.planning/\S+|PR #\d+|\b[0-9a-f]{40}\b")
START_MARKER = "<!-- pr-checklist:start -->"
END_MARKER = "<!-- pr-checklist:end -->"


def extract_section(text: str) -> str:
    """The checklist section text, or '' when the plan carries no checklist."""
    start = text.find(START_MARKER)
    if start != -1:
        end = text.find(END_MARKER, start)
        return text[start:end] if end != -1 else text[start:]
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if line.strip() == "## PR checklist":
            section = []
            for follow in lines[idx + 1 :]:
                if follow.startswith("## "):
                    break
                section.append(follow)
            return "\n".join(section)
    return ""


def parse_items(section: str) -> tuple[list[dict[str, Any]], list[str]]:
    """(items, parse errors) for one checklist section's lines."""
    items: list[dict[str, Any]] = []
    errors: list[str] = []
    phase = ""
    for lineno, line in enumerate(section.splitlines(), start=1):
        heading = PHASE_RE.match(line)
        if heading:
            phase = heading.group(1).strip()
            continue
        stripped = line.strip()
        if not stripped.startswith("- ["):
            continue
        match = ITEM_RE.match(stripped)
        if not match or not phase:
            errors.append(
                f"line {lineno}: malformed checklist item (need a phase heading and "
                f"`- [ ] `ID` description — status: X; evidence: Y; reason: Z`): {stripped[:80]}"
            )
            continue
        items.append(
            {
                "id": match.group("id"),
                "phase": phase,
                "description": match.group("desc").strip(),
                "status": match.group("status"),
                "evidence": (match.group("evidence") or "").strip(),
                "reason": (match.group("reason") or "").strip(),
            }
        )
    return items, errors


def parse_template(text: str) -> tuple[list[str], dict[str, str]]:
    """(ordered phase names, id -> phase) for a template file."""
    section = extract_section(text)
    items, errors = parse_items(section)
    if errors:
        raise ValueError(f"template checklist is malformed: {errors[0]}")
    if not items:
        raise ValueError("template checklist has no items")
    phases: list[str] = []
    for item in items:
        if item["phase"] not in phases:
            phases.append(item["phase"])
    return phases, {item["id"]: item["phase"] for item in items}


def has_ref(evidence: str) -> bool:
    """True when evidence is plan-error-ref style (carries a citable ref)."""
    return bool(evidence and evidence != "TODO" and REF_RE.search(evidence))


def _model_errors(report: dict[str, Any]) -> list[str]:
    """Schema-shape errors via the generated model; [] when it is unavailable.

    Status values outside the enum are reported by validate() itself so the
    message names the item; here only the shape (fields, types, patterns) is
    re-checked, and enum-invalid rows are skipped rather than double-reported.
    """
    lib = REPO_ROOT / "unix/home/.config/mise/lib"
    if str(lib) not in sys.path:
        sys.path.insert(0, str(lib))
    try:
        from dotfiles_py.generated.pr_checklist_schema import PrChecklistReport
    except Exception:  # stdlib fallback keeps the CLI usable under -I
        return []
    shaped = {
        **report,
        "items": [
            item if item["status"] in STATUSES else {**item, "status": "pending"}
            for item in report["items"]
        ],
    }
    try:
        PrChecklistReport.model_validate({**shaped, "schema": shaped["schema"]})
    except Exception as exc:  # surfaced as a validation error line
        return [f"schema: {exc}"]
    return []


def validate_report(
    plan_path: Path,
    template: Path = DEFAULT_TEMPLATE,
    *,
    strict: bool = False,
) -> dict[str, Any]:
    """The PrChecklistReport dict for *plan_path*; `errors` empty means valid."""
    template_text = template.read_text(encoding="utf-8")
    phases, required = parse_template(template_text)
    plan_text = plan_path.read_text(encoding="utf-8")
    section = extract_section(plan_text)
    errors: list[str] = []
    items: list[dict[str, Any]] = []
    if not section.strip():
        errors.append(
            "no PR checklist section found (need the pr-checklist markers or a "
            "`## PR checklist` heading; copy templates/pr-checklist.md into the plan)"
        )
    else:
        items, parse_errors = parse_items(section)
        errors.extend(parse_errors)
        present_phases = []
        for line in section.splitlines():
            heading = PHASE_RE.match(line)
            if heading and heading.group(1).strip() not in present_phases:
                present_phases.append(heading.group(1).strip())
        for phase in phases:
            if phase not in present_phases:
                errors.append(f"missing phase heading: ### {phase}")
        seen: dict[str, int] = {}
        for item in items:
            seen[item["id"]] = seen.get(item["id"], 0) + 1
            if item["id"] not in required:
                errors.append(
                    f"{item['id']}: not in the template (add new items to "
                    "templates/pr-checklist.md first)"
                )
            elif item["phase"] != required[item["id"]]:
                errors.append(
                    f"{item['id']}: under ### {item['phase']}, template phase is "
                    f"### {required[item['id']]}"
                )
            if item["status"] not in STATUSES:
                errors.append(
                    f"{item['id']}: invalid status {item['status']!r} (want pending|done|n-a)"
                )
            elif item["status"] == "done" and not has_ref(item["evidence"]):
                errors.append(
                    f"{item['id']}: done without ref-style evidence (want a command, "
                    "a .planning/... path, a PR #n or a receipt ref like file:.planning/…)"
                )
            elif item["status"] == "n-a" and (
                not item["reason"] or item["reason"] == "TODO"
            ):
                errors.append(f"{item['id']}: n-a without a reason")
            elif strict and item["status"] == "pending":
                errors.append(f"{item['id']}: still pending (--strict)")
        for item_id, count in sorted(seen.items()):
            if count > 1:
                errors.append(f"{item_id}: listed {count} times")
        for item_id in required:
            if item_id not in seen:
                errors.append(f"{item_id}: missing from the plan checklist")
    report: dict[str, Any] = {
        "schema": SCHEMA_ID,
        "plan_path": str(plan_path),
        "strict": strict,
        "items": items,
        "errors": errors,
    }
    report["errors"] = errors + _model_errors(report)
    return report


def render_pr_block(
    items: list[dict[str, Any]], template: Path = DEFAULT_TEMPLATE
) -> str:
    """The `<!-- pr-checklist:start/end -->` markdown block for a PR body."""
    phases, _required = parse_template(template.read_text(encoding="utf-8"))
    lines = [START_MARKER, "## PR checklist", ""]
    for phase in phases:
        lines.append(f"### {phase}")
        lines.append("")
        for item in items:
            if item["phase"] != phase:
                continue
            box = "x" if item["status"] in ("done", "n-a") else " "
            lines.append(
                f"- [{box}] `{item['id']}` {item['description']} — status: {item['status']}; "
                f"evidence: {item['evidence']}; reason: {item['reason']}"
            )
        lines.append("")
    lines.append(END_MARKER)
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", required=True, help="Plan file to validate")
    parser.add_argument(
        "--template",
        default=str(DEFAULT_TEMPLATE),
        help="Checklist template (default: templates/pr-checklist.md)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Also fail on pending items",
    )
    parser.add_argument(
        "--write-pr-block",
        action="store_true",
        help="Emit the pr-checklist markdown block for a PR body and exit 0",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the full report dict as JSON",
    )
    args = parser.parse_args(argv)
    plan = Path(args.plan)
    template = Path(args.template)
    try:
        report = validate_report(plan, template, strict=args.strict)
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"pr-checklist: {exc}\n")
        return 1
    if args.write_pr_block:
        if report["errors"]:
            for error in report["errors"]:
                sys.stderr.write(f"pr-checklist: {error}\n")
            sys.stderr.write(
                "pr-checklist: refusing to emit a PR block for an incomplete plan\n"
            )
            return 2
        sys.stdout.write(render_pr_block(report["items"], template))
        return 0
    if args.json:
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
    else:
        counts: dict[str, int] = {}
        for item in report["items"]:
            counts[item["status"]] = counts.get(item["status"], 0) + 1
        sys.stdout.write(
            f"pr-checklist: {plan} items={len(report['items'])} "
            f"pending={counts.get('pending', 0)} done={counts.get('done', 0)} "
            f"n-a={counts.get('n-a', 0)} errors={len(report['errors'])}\n"
        )
        for error in report["errors"]:
            sys.stderr.write(f"pr-checklist: {error}\n")
    return 2 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
