"""skills_audit validates SKILL.md upstream metadata against the allowlist.

Every case builds a fixture repo tree under tmp_path and drives the real
audit functions (also exercised end to end by the hk step and the
agents-skills-upstream doctor canary).
"""

from __future__ import annotations

import json
from pathlib import Path

from tasks_py_loader import load_module

skills_audit = load_module("skills_audit")

REVIEWED = "2026-12-08"


def write_skill(root: Path, name: str, metadata: str | None) -> None:
    skill_dir = root / "unix/home/.agents/skills" / name
    skill_dir.mkdir(parents=True)
    lines = ["---", f"name: {name}", "description: Fixture skill."]
    if metadata is not None:
        lines.append(metadata)
    lines += ["---", "", f"# {name}", ""]
    (skill_dir / "SKILL.md").write_text("\n".join(lines), encoding="utf-8")


def write_allowlist(root: Path, skills: dict) -> None:
    path = root / "unix/home/.config/mise/assets/skills-upstream.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"$schema": "fixture", "skills": skills}, indent=2) + "\n",
        encoding="utf-8",
    )


def wrapper_metadata(name: str) -> str:
    return "\n".join(
        [
            "metadata:",
            "  upstream-kind: wrapper",
            "  upstream: example/upstream-skill",
            f"  upstream-justification: Fixture wrapper for {name}.",
            f"  upstream-reviewed: {REVIEWED}",
        ]
    )


def wrapper_entry(name: str) -> dict:
    return {
        "kind": "wrapper",
        "upstream": "example/upstream-skill",
        "reason": f"Fixture wrapper for {name}.",
        "reviewed": REVIEWED,
    }


def test_valid_original_passes(tmp_path: Path) -> None:
    write_skill(tmp_path, "plain-skill", "metadata:\n  upstream-kind: original")
    write_allowlist(tmp_path, {})
    errors, infos, summary = skills_audit.audit_repo(tmp_path)
    assert errors == []
    assert infos == []
    assert "1 skills checked (original=1" in summary


def test_missing_metadata_fails(tmp_path: Path) -> None:
    write_skill(tmp_path, "no-meta", None)
    write_allowlist(tmp_path, {})
    errors, _infos, _summary = skills_audit.audit_repo(tmp_path)
    assert any("missing `metadata.upstream-kind`" in e for e in errors)


def test_marketplace_fails_and_names_the_plugin(tmp_path: Path) -> None:
    write_skill(
        tmp_path,
        "vendored-copy",
        "\n".join(
            [
                "metadata:",
                "  upstream-kind: marketplace",
                "  upstream: example/marketplace-plugin",
                "  upstream-justification: Fixture marketplace copy.",
                f"  upstream-reviewed: {REVIEWED}",
            ]
        ),
    )
    write_allowlist(tmp_path, {})
    errors, _infos, _summary = skills_audit.audit_repo(tmp_path)
    assert any(
        "install the plugin instead (example/marketplace-plugin)" in e for e in errors
    )


def test_unlisted_wrapper_fails(tmp_path: Path) -> None:
    write_skill(tmp_path, "my-wrapper", wrapper_metadata("my-wrapper"))
    write_allowlist(tmp_path, {})
    errors, _infos, _summary = skills_audit.audit_repo(tmp_path)
    assert any(
        "non-original skill" in e and "example/upstream-skill" in e for e in errors
    )


def test_write_regenerates_allowlist_then_check_passes(tmp_path: Path) -> None:
    write_skill(tmp_path, "my-wrapper", wrapper_metadata("my-wrapper"))
    write_skill(tmp_path, "plain-skill", "metadata:\n  upstream-kind: original")
    assert skills_audit.main(["--repo", str(tmp_path), "--write"]) == 0
    errors, _infos, _summary = skills_audit.audit_repo(tmp_path)
    assert errors == []
    allowlist = json.loads(
        (tmp_path / "unix/home/.config/mise/assets/skills-upstream.json").read_text(
            encoding="utf-8"
        )
    )
    assert allowlist["skills"] == {"my-wrapper": wrapper_entry("my-wrapper")}


def test_name_collision_is_info_only(tmp_path: Path) -> None:
    write_skill(
        tmp_path,
        "apify-ultimate-scraper",
        "metadata:\n  upstream-kind: original\n"
        "  upstream-note: Name collides with an unrelated third-party skill.",
    )
    write_allowlist(tmp_path, {})
    errors, infos, _summary = skills_audit.audit_repo(tmp_path)
    assert errors == []
    assert any("INFO" in i and "collides" in i for i in infos)
    # INFO is not a downgrade of a hard error: check mode still exits 0.
    assert skills_audit.main(["--repo", str(tmp_path)]) == 0


def test_original_declaring_upstream_fails(tmp_path: Path) -> None:
    write_skill(
        tmp_path,
        "confused-skill",
        "metadata:\n  upstream-kind: original\n  upstream: example/upstream-skill",
    )
    write_allowlist(tmp_path, {})
    errors, _infos, _summary = skills_audit.audit_repo(tmp_path)
    assert any("original skill must not declare" in e for e in errors)
