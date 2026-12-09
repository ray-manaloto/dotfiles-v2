"""Print the canonical toolchain sweep stream brief for one family."""

# ruff: noqa: T201 -- this task prints the brief.

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sweep_families

SCHEMA = "dotfiles-v2/sweep-brief/1"


def report_path(family_name: str, plan_id: str) -> str:
    """Return the report path, keeping the placeholder when no plan is pinned."""
    if plan_id:
        return f".planning/{plan_id}/reports/{family_name}.md"
    return f".planning/<PLAN_ID>/reports/{family_name}.md"


def render_brief(family_name: str, entry: dict, plan_id: str) -> str:
    """Render the deterministic stream brief for one family."""
    report = report_path(family_name, plan_id)
    lines = [
        f"# Toolchain sweep stream brief: {family_name}",
        "",
        f"Mission: {entry['title']}. One bounded stream, one report file.",
        f"Plan id: {plan_id or '<PLAN_ID>'}",
        f"Report path: {report}",
        f"Register this report before checking: add `{family_name}` to "
        f"`{report.rsplit('/', 1)[0]}/requested.txt`, or pass "
        f"`--families {family_name}` to sweep:check. Unregistered reports "
        "are not validated.",
        "",
        "Anti-compaction rule: write every finding to the report file as you",
        "make it. Never carry sweep state only in session memory.",
        "",
        "## Route order (upstream releases)",
        "",
        "1. `gh release list --repo <repo>` then `gh release view <tag> --repo <repo>`.",
        "2. `webfetch` the project release notes or docs when gh is unavailable or thin.",
        "3. ctx7 (find-docs skill) only when available: a missing ctx7 is a recorded",
        "   gap, never a blocker.",
        "",
        "Upstream sources:",
        *[f"- {source}" for source in entry["upstream"]],
        "",
        "## Preset gap",
        "",
        f"Compare against: {entry['preset']}",
        "",
        "Record each gap as: feature | upstream reference | our state | "
        "adopt-now / later / skip.",
        "",
        "Focus for this family:",
        *[f"- {item}" for item in entry["focus"]],
        "",
        "## Session history mining",
        "",
        'Per query: `agentsview session search "<term>" --server <hub-url> '
        "--server-token-file <path>` (the agentsview-finding-history skill",
        "documents the exact server flags).",
        f"Terms for this family: {', '.join(entry['history_terms'])}",
        "Use agy-history-fallback only for an identified agy-only miss.",
        "",
        "## Current-state audit (pins)",
        "",
        *[f"- {pin}" for pin in entry["pins"]],
        "",
        "Run `mise run deps:audit --offline --json` first (local parity,",
        "digests, locks), then the online scan for upstream latest versions.",
        "",
        "## Decisions log first",
        "",
        "Search docs/decisions/decisions-log.md for this family's D-ids BEFORE",
        "proposing anything. A planned-but-unlogged D-id is a known failure:",
        "verify the row exists before citing it (sweep:check fails an unknown D-id).",
        "",
        "## Report schema",
        "",
        "(Example rows are TODO placeholders: `sweep:check` fails a verbatim copy.)",
        "",
        f"# {family_name} sweep",
        "",
        "## Pins",
        "",
        "| Pin | Current | Upstream latest | Outdated |",
        "| --- | --- | --- | --- |",
        "| TODO | TODO | TODO | TODO |",
        "",
        "## Gaps",
        "",
        "| Rank | Feature / gap | Source | Recommendation |",
        "| --- | --- | --- | --- |",
        "| 1 | TODO gap | TODO | TODO |",
        "",
        "## Recommendations",
        "",
        "- adopt-now: ...",
        "- later: ...",
        "- skip: ...",
        "",
        "## Risks",
        "",
        "- TODO risk: ...",
    ]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(prog="sweep:brief")
    parser.add_argument("family", nargs="?")
    parser.add_argument("--plan-id", default=os.environ.get("PLAN_ID", ""))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.family is None:
        print("Known sweep families:")
        for name in sweep_families.FAMILY_ORDER:
            print(f"- {name}: {sweep_families.FAMILIES[name]['title']}")
        return 0

    entry = sweep_families.family(args.family)
    if entry is None:
        print(
            f"sweep:brief: unknown family {args.family!r}; choose from: "
            f"{', '.join(sweep_families.FAMILY_ORDER)}",
            file=sys.stderr,
        )
        return 2

    if args.plan_id and not sweep_families.valid_segment(args.plan_id):
        print(f"sweep:brief: invalid plan id {args.plan_id!r}", file=sys.stderr)
        return 2

    if args.json:
        payload = {
            "schema": SCHEMA,
            "plan_id": args.plan_id,
            "family": args.family,
            "report_path": report_path(args.family, args.plan_id),
            **entry,
        }
        print(json.dumps(payload, indent=2))
        return 0

    print(render_brief(args.family, entry, args.plan_id))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
