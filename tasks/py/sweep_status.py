"""Family x report-present x outdated-count table for a toolchain sweep."""

# ruff: noqa: T201 -- this task prints the table.

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sweep_check
import sweep_families

SCHEMA = "dotfiles-v2/sweep-status/1"
OUTDATED_VALUES = {"yes", "true", "outdated"}


def pin_rows(report_path: Path) -> list:
    """Return the data rows of a report's pin table."""
    if not report_path.is_file():
        return []
    body = sweep_check.matched(report_path.read_text(encoding="utf-8"), "pins")
    for _header, data in sweep_check.tables(body):
        if data:
            return data
    return []


def outdated_from_report(report_path: Path) -> int | None:
    """Count outdated pins in a report, or None when it has no pin table."""
    rows = pin_rows(report_path)
    if not rows:
        return None
    count = 0
    for cells in rows:
        if len(cells) >= 4:
            value = cells[3].lower()
            if value in OUTDATED_VALUES or value.startswith("\u26a0"):
                count += 1
        elif len(cells) >= 3:
            current, latest = cells[1].lower(), cells[2].lower()
            if (
                current
                and latest
                and current != latest
                and latest not in {"-", "n/a", "unknown"}
            ):
                count += 1
    return count


def tool_names(data) -> list | None:
    """Accept the mise outdated JSON shapes we can identify, else None."""
    if isinstance(data, dict):
        return [str(key) for key in data]
    if isinstance(data, list):
        names = []
        for item in data:
            if isinstance(item, str):
                names.append(item)
            elif isinstance(item, dict):
                for key in ("name", "tool", "short"):
                    if isinstance(item.get(key), str):
                        names.append(item[key])
                        break
                else:
                    return None
            else:
                return None
        return names
    return None


def mise_outdated(repo: Path) -> tuple:
    """Return (tool names, source label) from `mise outdated --json`."""
    executable = shutil.which("mise")
    if not executable:
        return None, "mise not on PATH"
    try:
        proc = subprocess.run(
            [executable, "outdated", "--json"],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"mise outdated failed: {exc}"
    if proc.returncode != 0:
        return None, f"mise outdated exited {proc.returncode}"
    try:
        data = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return None, "mise outdated did not print JSON"
    names = tool_names(data)
    if names is None:
        return None, "unrecognized mise outdated JSON shape"
    return names, "mise outdated --json"


def family_counts(tools: list, families: list) -> tuple:
    """Map outdated tool names onto families; return (counts, unmapped)."""
    counts = dict.fromkeys(families, 0)
    unmapped = []
    for tool in tools:
        family_name = sweep_families.family_for_tool(tool)
        if family_name in counts:
            counts[family_name] += 1
        else:
            unmapped.append(tool)
    return counts, unmapped


def build_rows(repo: Path, plan_id: str, families: list, use_mise: bool) -> dict:
    """Collect one row per family and the data-source label."""
    reports_dir = repo / ".planning" / plan_id / "reports" if plan_id else None
    tools, source = (None, "disabled (--no-mise)")
    if use_mise:
        tools, source = mise_outdated(repo)
    counts, unmapped = family_counts(tools, families) if tools is not None else ({}, [])
    rows = []
    for family_name in families:
        report_path = (
            reports_dir / f"{family_name}.md" if reports_dir is not None else None
        )
        present = bool(report_path and report_path.is_file())
        if tools is not None:
            outdated = counts.get(family_name, 0)
            row_source = "mise"
        else:
            outdated = outdated_from_report(report_path) if report_path else None
            row_source = "report" if outdated is not None else "-"
        rows.append(
            {
                "family": family_name,
                "report": present,
                "outdated": outdated,
                "source": row_source,
            }
        )
    return {
        "schema": SCHEMA,
        "plan_id": plan_id,
        "source": source,
        "families": rows,
        "unmapped": unmapped,
        "shared_tools": sweep_families.shared_tools(),
    }


def render_table(payload: dict) -> str:
    """Render the plain table plus an honest data-source note."""
    lines = [
        f"{'family':<12} {'report':<7} {'outdated':<9} source",
    ]
    for row in payload["families"]:
        present = "yes" if row["report"] else "no"
        outdated = "-" if row["outdated"] is None else str(row["outdated"])
        lines.append(f"{row['family']:<12} {present:<7} {outdated:<9} {row['source']}")
    if payload["unmapped"]:
        lines.append("unmapped tools: " + ", ".join(sorted(payload["unmapped"])))
    for tool, owners in payload.get("shared_tools", {}).items():
        lines.append(
            f"shared tool {tool}: counted in {owners[0]} only "
            f"(also in {', '.join(owners[1:])})"
        )
    lines.append("")
    lines.append(f"data source: {payload['source']}")
    if payload["source"] == "mise outdated --json":
        lines.append(
            "note: mise outdated covers this checkout's config only; "
            "OS-specific configs need `mise run deps:audit`"
        )
    if payload["plan_id"]:
        lines.append(f"plan: {payload['plan_id']}")
    else:
        lines.append("plan: none (pass --plan-id or run through mise)")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(prog="sweep:status")
    parser.add_argument("--repo", default=os.getcwd())
    parser.add_argument("--plan-id", default=os.environ.get("PLAN_ID", ""))
    parser.add_argument("--families", help="Comma list of families to show")
    parser.add_argument("--no-mise", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.families:
        families = [name for name in re.split(r"[\s,]+", args.families) if name]
        unknown = [name for name in families if name not in sweep_families.FAMILIES]
        if unknown:
            print(
                f"sweep:status: unknown family {', '.join(unknown)}; choose from: "
                f"{', '.join(sweep_families.FAMILY_ORDER)}",
                file=sys.stderr,
            )
            return 2
    else:
        families = list(sweep_families.FAMILY_ORDER)

    payload = build_rows(
        Path(args.repo).resolve(),
        args.plan_id,
        families,
        use_mise=not args.no_mise,
    )
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(render_table(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
