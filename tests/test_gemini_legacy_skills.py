"""Legacy ~/.gemini/config/skills mirror predicate shared by host:sync-gemini and skills-6harness-parity."""

from __future__ import annotations

from pathlib import Path

from gemini_legacy_skills import legacy_entries


def _layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    agents = tmp_path / ".agents" / "skills"
    (agents / "alpha").mkdir(parents=True)
    foreign = tmp_path / "usr-share" / "omarchy"
    foreign.mkdir(parents=True)
    gemini = tmp_path / ".gemini" / "config" / "skills"
    gemini.mkdir(parents=True)
    return agents, foreign, gemini


def test_foreign_links_are_not_legacy(tmp_path: Path) -> None:
    agents, foreign, gemini = _layout(tmp_path)
    (gemini / "omarchy").symlink_to(foreign)
    assert legacy_entries(gemini, agents) == []


def test_link_into_agents_skills_is_legacy(tmp_path: Path) -> None:
    agents, foreign, gemini = _layout(tmp_path)
    (gemini / "omarchy").symlink_to(foreign)
    (gemini / "alpha").symlink_to(agents / "alpha")
    assert legacy_entries(gemini, agents) == [gemini / "alpha"]


def test_wrapper_dir_with_legacy_skill_md_is_legacy(tmp_path: Path) -> None:
    agents, _, gemini = _layout(tmp_path)
    (agents / "alpha" / "SKILL.md").write_text("x", encoding="utf-8")
    wrapper = gemini / "alpha"
    wrapper.mkdir()
    (wrapper / "SKILL.md").symlink_to(agents / "alpha" / "SKILL.md")
    assert legacy_entries(gemini, agents) == [wrapper]


def test_whole_dir_symlink_and_absent_dir(tmp_path: Path) -> None:
    agents, foreign, gemini = _layout(tmp_path)
    gemini.rmdir()
    assert legacy_entries(gemini, agents) == []
    gemini.symlink_to(agents)
    assert legacy_entries(gemini, agents) == [gemini]
    gemini.unlink()
    gemini.symlink_to(foreign)
    assert legacy_entries(gemini, agents) == []
