#!/usr/bin/env python3
"""Draft 2020-12 JSON Schema contract gate for schemas/**/*.schema.json."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

DRAFT_2020_12 = "https://json-schema.org/draft/2020-12/schema"
NS_PATTERN = "^[0-9]{8}T[0-9]{6}\\.[0-9]{9}(?:Z|[+-][0-9]{4})$"
ENVELOPE_SUFFIXES = ("Response", "Outcome", "RunRecord", "Summary")
REQUIRED_ENVELOPE_FIELDS = ("timestamp", "timestamp_unix_ns", "errors", "returns")


def _check_object_additional_properties(
    node: Any,
    *,
    location: str,
    violations: list[str],
) -> None:
    if not isinstance(node, dict):
        return
    node_type = node.get("type")
    is_object_type = (
        node_type == "object"
        or (isinstance(node_type, list) and "object" in node_type)
        or (node_type is None and ("properties" in node or "patternProperties" in node))
    )
    if (
        is_object_type
        and not location.endswith(".properties.detail")
        and node.get("additionalProperties") is not False
    ):
        violations.append(
            f'{location}: object definition must set `"additionalProperties": false`'
        )

    # The metaschema has already checked the shapes of all these keywords.
    def visit(sub: Any, suffix: str) -> None:
        _check_object_additional_properties(
            sub, location=f"{location}.{suffix}", violations=violations
        )

    for key in ("$defs", "properties", "patternProperties", "dependentSchemas"):
        for name, sub in node.get(key, {}).items():
            visit(sub, f"{key}.{name}")
    for key in ("prefixItems", "anyOf", "oneOf", "allOf"):
        for index, sub in enumerate(node.get(key, [])):
            visit(sub, f"{key}[{index}]")
    for key in (
        "items",
        "contains",
        "additionalProperties",
        "unevaluatedProperties",
        "unevaluatedItems",
        "propertyNames",
        "not",
        "if",
        "then",
        "else",
    ):
        if key in node:
            visit(node[key], key)


def check_schema_file(path: Path, repo_root: Path) -> list[str]:
    """Validate Draft 2020-12, `additionalProperties: false`, and envelope fields on *path*."""
    from jsonschema import Draft202012Validator, SchemaError

    try:
        rel = path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        rel = path.as_posix()

    violations: list[str] = []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"{rel}: invalid JSON: {exc}"]

    if not isinstance(data, dict):
        return [f"{rel}: top-level schema must be a JSON object"]

    if data.get("$schema") != DRAFT_2020_12:
        violations.append(f"{rel}: `$schema` must equal {DRAFT_2020_12!r}")

    if not isinstance(data.get("$id"), str) or not data["$id"].strip():
        violations.append(f"{rel}: missing non-empty `$id`")

    try:
        Draft202012Validator.check_schema(data)
    except SchemaError as exc:
        return [*violations, f"{rel}: invalid Draft 2020-12 schema at {exc.json_path}"]

    _check_object_additional_properties(data, location=rel, violations=violations)
    defs = data.get("$defs", {})
    if rel.endswith("common/envelope.schema.json"):
        ns_def = defs.get("NanosecondTimestamp")
        if not isinstance(ns_def, dict) or ns_def.get("pattern") != NS_PATTERN:
            violations.append(
                f"{rel}: NanosecondTimestamp must enforce pattern {NS_PATTERN!r}"
            )
        unix_def = defs.get("UnixTimestampNs")
        if (
            not isinstance(unix_def, dict)
            or unix_def.get("type") != "integer"
            or unix_def.get("minimum") != 0
        ):
            violations.append(f"{rel}: UnixTimestampNs must be integer with minimum 0")

    for def_name, def_schema in defs.items():
        if def_name.endswith(ENVELOPE_SUFFIXES) and isinstance(def_schema, dict):
            required = set(def_schema.get("required") or [])
            props = def_schema.get("properties") or {}
            for field_name in REQUIRED_ENVELOPE_FIELDS:
                if field_name not in required or field_name not in props:
                    violations.append(
                        f"{rel}#/$defs/{def_name}: envelope model missing required field `{field_name}`"
                    )

    return violations


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    repo_root = Path.cwd().resolve()
    schemas_dir = repo_root / "schemas"

    if args:
        targets = [Path(arg) for arg in args if arg.endswith(".schema.json")]
        if not targets:
            sys.stdout.write(
                "schema-contract-check: 0 schema file(s) matched arguments\n"
            )
            return 0
    else:
        targets = sorted(schemas_dir.rglob("*.schema.json"))

    if not (schemas_dir / "common" / "envelope.schema.json").is_file():
        sys.stderr.write("schemas/common/envelope.schema.json is missing\n")
        return 1

    violations: list[str] = []
    for target in targets:
        violations.extend(check_schema_file(target, repo_root))

    if violations:
        sys.stderr.write("\n".join(violations) + "\n")
        return 1

    sys.stdout.write(
        f"schema-contract-check: {len(targets)} schema file(s) valid Draft 2020-12\n"
    )
    return 0


if __name__ == "__main__":
    # Both hk and doctor start with isolated system Python. Use the same locked
    # environment as the other schema gates, preserving the caller's file paths.
    if sys.prefix == sys.base_prefix:
        project = Path(__file__).resolve().parents[2]
        runner = ["uv", "run", "--offline", "--locked", "--project", str(project)]
        os.execvp("uv", [*runner, "python", "-IB", __file__, *sys.argv[1:]])
    raise SystemExit(main())
