#!/usr/bin/env python3
"""Audit canonical skill upstream metadata against the allowlist asset.

Every skill under `unix/home/.agents/skills/` declares in its SKILL.md
frontmatter `metadata.upstream-kind` (original|wrapper|mirror|marketplace).
Non-original skills also declare `upstream`, `upstream-justification` and
`upstream-reviewed`, and must appear in
`unix/home/.config/mise/assets/skills-upstream.json` (schema
`schemas/skills-upstream.schema.json`). A marketplace skill always fails:
install the plugin from `assets/reviewer-plugins.json` instead of vendoring
a copy here. A skill whose name collides with a known unrelated third-party
skill is INFO only, never an error. See docs/skills-upstream.md.

Default mode checks; `--write` regenerates the allowlist from frontmatter;
`--warn-only` prints findings as WARN lines and always exits 0.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

SKILLS_REL = Path("unix/home/.agents/skills")
ALLOWLIST_REL = Path("unix/home/.config/mise/assets/skills-upstream.json")
ALLOWLIST_SCHEMA_REF = "../../../../../schemas/skills-upstream.schema.json"
KINDS = ("original", "wrapper", "mirror", "marketplace")
ENTRY_FIELDS = ("kind", "upstream", "reason", "reviewed")
REQUIRED_NON_ORIGINAL = ("upstream", "upstream-justification", "upstream-reviewed")
NAMED_METADATA = frozenset(
    {
        "upstream-kind",
        "upstream",
        "upstream-justification",
        "upstream-reviewed",
        "upstream-note",
    }
)
# Names also used by unrelated third-party skills (2026-12-08 audit). The
# local skills are original; the collision is reported as INFO so nobody
# mistakes a namesake for a copy (or vice versa).
KNOWN_NAME_COLLISIONS = {
    "apify-ultimate-scraper": "an unrelated third-party Apify scraper skill",
    "colab-operator": "an unrelated third-party Colab operator skill",
}
DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
TOP_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+):\s*(.*)$")
META_KEY_RE = re.compile(r"^\s+([A-Za-z0-9_-]+):\s*(.+?)\s*$")


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def parse_skill_md(text: str) -> dict:
    """Return {"name": str, "metadata": {key: value}} or raise ValueError."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("missing opening `---` frontmatter fence")
    close = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            close = idx
            break
    if close is None:
        raise ValueError("missing closing `---` frontmatter fence")
    name = ""
    metadata: dict = {}
    in_metadata = False
    for line in lines[1:close]:
        if line.strip() == "":
            continue
        if line[0] not in " \t":
            match = TOP_KEY_RE.match(line)
            key = match.group(1) if match else ""
            in_metadata = key == "metadata"
            if key == "name" and match:
                name = _unquote(match.group(2))
            continue
        if in_metadata:
            match = META_KEY_RE.match(line)
            if match:
                metadata[match.group(1)] = _unquote(match.group(2))
    return {"name": name, "metadata": metadata}


def _valid_reviewed(value: str) -> bool:
    if not DATE_RE.match(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def scan_skills(repo_root: Path) -> tuple[dict, list[str], list[str]]:
    """Scan canonical skills; return (skills, errors, infos).

    `skills` maps each skill name to its metadata dict plus the parsed
    `name`, for skills whose frontmatter parsed far enough to classify.
    """
    label = "skills-upstream-audit"
    skills_dir = repo_root / SKILLS_REL
    skills: dict = {}
    errors: list[str] = []
    infos: list[str] = []
    if not skills_dir.is_dir():
        return skills, [f"{label}: missing skills directory {SKILLS_REL}"], infos
    for entry in sorted(p for p in skills_dir.iterdir() if p.is_dir()):
        name = entry.name
        skill_md = entry / "SKILL.md"
        rel = f"{SKILLS_REL.as_posix()}/{name}/SKILL.md"
        if name in KNOWN_NAME_COLLISIONS:
            infos.append(
                f"INFO {label}: {name}: name collides with "
                f"{KNOWN_NAME_COLLISIONS[name]}; this skill is original, no action"
            )
        if not skill_md.is_file():
            errors.append(f"{label}: {rel}: skill directory without SKILL.md")
            continue
        try:
            parsed = parse_skill_md(skill_md.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            errors.append(f"{label}: {rel}: {exc}")
            continue
        meta = parsed["metadata"]
        skills[name] = meta
        if not parsed["name"]:
            errors.append(f"{label}: {rel}: frontmatter `name` is missing")
        elif parsed["name"] != name:
            errors.append(
                f"{label}: {rel}: frontmatter name {parsed['name']!r} "
                f"does not match directory {name!r}"
            )
        for key in sorted(meta):
            if key.startswith("upstream") and key not in NAMED_METADATA:
                errors.append(f"{label}: {rel}: unknown metadata key {key!r}")
        kind = meta.get("upstream-kind", "")
        if not kind:
            errors.append(
                f"{label}: {rel}: missing `metadata.upstream-kind` "
                "(declare original, wrapper, mirror or marketplace)"
            )
            continue
        if kind not in KINDS:
            errors.append(
                f"{label}: {rel}: upstream-kind {kind!r} is not one of {KINDS}"
            )
            continue
        if kind == "marketplace":
            upstream = meta.get("upstream", "") or "unspecified upstream"
            errors.append(
                f"{label}: {rel}: upstream-kind=marketplace ({upstream}); "
                f"install the plugin instead ({upstream}) and delete this copy"
            )
            continue
        if kind == "original":
            for key in REQUIRED_NON_ORIGINAL:
                if meta.get(key):
                    errors.append(
                        f"{label}: {rel}: original skill must not declare "
                        f"`metadata.{key}` (upstream fields belong to "
                        "wrapper, mirror and marketplace skills only)"
                    )
            continue
        for key in REQUIRED_NON_ORIGINAL:
            if not meta.get(key):
                errors.append(
                    f"{label}: {rel}: upstream-kind={kind} requires `metadata.{key}`"
                )
        reviewed = meta.get("upstream-reviewed", "")
        if reviewed and not _valid_reviewed(reviewed):
            errors.append(
                f"{label}: {rel}: upstream-reviewed {reviewed!r} is not YYYY-MM-DD"
            )
    return skills, errors, infos


def expected_allowlist(skills: dict) -> dict:
    """Allowlist `skills` map derived from frontmatter (non-original only)."""
    expected: dict = {}
    for name in sorted(skills):
        meta = skills[name]
        kind = meta.get("upstream-kind", "")
        if kind in ("wrapper", "mirror"):
            expected[name] = {
                "kind": kind,
                "upstream": meta.get("upstream", ""),
                "reason": meta.get("upstream-justification", ""),
                "reviewed": meta.get("upstream-reviewed", ""),
            }
    return expected


def render_allowlist(expected: dict) -> str:
    """Render the allowlist asset JSON for an expected `skills` map."""
    payload = {"$schema": ALLOWLIST_SCHEMA_REF, "skills": expected}
    return json.dumps(payload, indent=2) + "\n"


def load_allowlist(repo_root: Path) -> tuple[dict, list[str]]:
    """Load and structurally validate the allowlist; return (skills_map, errors)."""
    label = "skills-upstream-audit"
    path = repo_root / ALLOWLIST_REL
    if not path.is_file():
        return {}, [f"{label}: missing allowlist {ALLOWLIST_REL.as_posix()}"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {}, [f"{label}: {ALLOWLIST_REL.as_posix()}: invalid JSON: {exc}"]
    errors: list[str] = []
    if not isinstance(data, dict) or set(data) != {"$schema", "skills"}:
        return {}, [
            f"{label}: {ALLOWLIST_REL.as_posix()}: top level must be exactly "
            "`$schema` and `skills` (see schemas/skills-upstream.schema.json)"
        ]
    skills = data.get("skills")
    if not isinstance(skills, dict):
        return {}, [f"{label}: {ALLOWLIST_REL.as_posix()}: `skills` must be an object"]
    for name in sorted(skills):
        entry = skills[name]
        where = f"{label}: {ALLOWLIST_REL.as_posix()}: skill {name!r}"
        if not isinstance(entry, dict) or set(entry) != set(ENTRY_FIELDS):
            errors.append(f"{where}: entry must have exactly {list(ENTRY_FIELDS)}")
            continue
        if entry.get("kind") == "marketplace":
            errors.append(
                f"{where}: marketplace skills are never allowlisted; "
                f"install the plugin instead ({entry.get('upstream', '')})"
            )
        elif entry.get("kind") not in KINDS:
            errors.append(f"{where}: kind {entry.get('kind')!r} is not one of {KINDS}")
        elif entry.get("kind") == "original":
            errors.append(
                f"{where}: original skills are not allowlisted "
                "(only wrapper and mirror entries belong here)"
            )
        upstream = entry.get("upstream")
        if not isinstance(upstream, str) or not upstream or " " in upstream:
            errors.append(f"{where}: upstream must be one non-empty token")
        if not isinstance(entry.get("reason"), str) or not entry.get("reason"):
            errors.append(f"{where}: reason must be a non-empty string")
        reviewed = entry.get("reviewed")
        if not isinstance(reviewed, str) or not _valid_reviewed(reviewed):
            errors.append(f"{where}: reviewed {reviewed!r} is not YYYY-MM-DD")
    return skills, errors


def audit_repo(repo_root: Path) -> tuple[list[str], list[str], str]:
    """Check-mode audit; return (errors, infos, summary)."""
    skills, errors, infos = scan_skills(repo_root)
    allowlisted, allow_errors = load_allowlist(repo_root)
    errors = [*errors, *allow_errors]
    expected = expected_allowlist(skills)
    for name in sorted(expected):
        if name not in allowlisted:
            errors.append(
                f"skills-upstream-audit: {name}: non-original skill "
                f"({expected[name]['kind']}, {expected[name]['upstream']}) is "
                f"not in {ALLOWLIST_REL.as_posix()}; run "
                "`mise run skills:audit --write` or declare it original"
            )
    for name in sorted(allowlisted):
        if name not in expected:
            errors.append(
                f"skills-upstream-audit: {name}: allowlist entry has no "
                "matching non-original SKILL.md frontmatter (stale entry); "
                "run `mise run skills:audit --write`"
            )
            continue
        for field in ENTRY_FIELDS:
            if allowlisted[name].get(field) != expected[name][field]:
                errors.append(
                    f"skills-upstream-audit: {name}: allowlist {field} "
                    f"{allowlisted[name].get(field)!r} does not match "
                    f"frontmatter {expected[name][field]!r}; run "
                    "`mise run skills:audit --write`"
                )
    counts = {kind: 0 for kind in KINDS}
    for meta in skills.values():
        if meta.get("upstream-kind") in counts:
            counts[meta["upstream-kind"]] += 1
    summary = (
        f"skills-upstream-audit: {len(skills)} skills checked "
        f"(original={counts['original']} wrapper={counts['wrapper']} "
        f"mirror={counts['mirror']} marketplace={counts['marketplace']}), "
        f"{len(expected)} allowlisted in {ALLOWLIST_REL.as_posix()}"
    )
    return errors, infos, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument(
        "--write",
        action="store_true",
        help="Regenerate the allowlist from SKILL.md frontmatter (default: check)",
    )
    parser.add_argument(
        "--warn-only",
        action="store_true",
        help="Print findings as WARN lines but always exit 0",
    )
    args = parser.parse_args(argv)
    repo_root = args.repo.resolve()
    if args.write:
        skills, errors, infos = scan_skills(repo_root)
        for info in infos:
            sys.stdout.write(info + "\n")
        if errors:
            for error in errors:
                sys.stderr.write(
                    ("WARN " if args.warn_only else "FAIL ") + error + "\n"
                )
            return 0 if args.warn_only else 1
        expected = expected_allowlist(skills)
        path = repo_root / ALLOWLIST_REL
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_allowlist(expected), encoding="utf-8")
        sys.stdout.write(
            f"skills-upstream-audit: wrote {ALLOWLIST_REL.as_posix()} "
            f"({len(expected)} allowlisted)\n"
        )
        return 0
    errors, infos, summary = audit_repo(repo_root)
    for info in infos:
        sys.stdout.write(info + "\n")
    if errors:
        for error in errors:
            if args.warn_only:
                sys.stdout.write("WARN " + error + "\n")
            else:
                sys.stderr.write("FAIL " + error + "\n")
        return 0 if args.warn_only else 1
    sys.stdout.write(summary + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
