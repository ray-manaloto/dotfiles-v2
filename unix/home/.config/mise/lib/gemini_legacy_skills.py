"""Recognize legacy `~/.gemini/config/skills` mirrors of `~/.agents/skills`.

`host:sync-gemini` retires these mirrors and the `skills-6harness-parity` doctor check
reports them; both share this predicate so the check never fails on state the sync task
deliberately leaves alone (for example links a distro such as Omarchy ships there).
"""

from __future__ import annotations

import os
from pathlib import Path

_MARKERS = ("/.agents/skills/", "../../.agents/skills/", "/mise/installs/")


def is_legacy_skill_target(
    raw_target: str, resolved_target: Path, agents_skills: Path
) -> bool:
    """True when a link target points into ~/.agents/skills or a mise install (a retired mirror)."""
    norm_raw = raw_target.replace("\\", "/")
    norm_res = str(resolved_target).replace("\\", "/")
    if any(m in norm_raw or m in norm_res for m in _MARKERS):
        return True
    agents_root = str(agents_skills.resolve(strict=False))
    return norm_res == agents_root or norm_res.startswith(agents_root + "/")


def legacy_entries(gemini_skills: Path, agents_skills: Path) -> list[Path]:
    """Legacy mirror entries under gemini_skills; foreign entries are ignored."""
    if gemini_skills.is_symlink():
        legacy = is_legacy_skill_target(
            os.readlink(gemini_skills),
            gemini_skills.resolve(strict=False),
            agents_skills,
        )
        return [gemini_skills] if legacy else []
    if not gemini_skills.is_dir():
        return []
    found: list[Path] = []
    for child in sorted(gemini_skills.iterdir()):
        if child.name == ".DS_Store":
            continue
        if child.is_symlink():
            if is_legacy_skill_target(
                os.readlink(child), child.resolve(strict=False), agents_skills
            ):
                found.append(child)
        elif child.is_dir():
            sub = [c.name for c in child.iterdir() if c.name != ".DS_Store"]
            skill_md = child / "SKILL.md"
            if (
                sub == ["SKILL.md"]
                and skill_md.is_symlink()
                and is_legacy_skill_target(
                    os.readlink(skill_md), skill_md.resolve(strict=False), agents_skills
                )
            ):
                found.append(child)
    return found
