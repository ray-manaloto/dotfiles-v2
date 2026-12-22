"""Legacy ~/.gemini/config/skills mirror predicate shared by host:sync-gemini and skills-6harness-parity."""

from __future__ import annotations

import subprocess
import sys
import tomllib
from hashlib import sha256
from pathlib import Path

import pytest

import gemini_legacy_skills as gemini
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


@pytest.mark.parametrize("cleanup", [False, True])
def test_unverified_inventory_never_authorizes_cleanup(
    tmp_path: Path, cleanup: bool
) -> None:
    agents, _, root = _layout(tmp_path)
    mirror = root / "alpha"
    mirror.symlink_to(agents / "alpha")
    base = tmp_path / ".apm"
    base.mkdir()
    manifest = base / "apm.yml"
    manifest.write_text("name: unrelated\n")
    with pytest.raises(ValueError, match="unverified shared APM"):
        gemini.manage(tmp_path, cleanup=cleanup)
    assert mirror.is_symlink()

    manifest.unlink()
    (base / "apm.lock.yaml").write_text("stale: true\n")
    user_file = root / "notes"
    user_file.write_text("keep")
    with pytest.raises(ValueError, match="unverified shared APM"):
        gemini.manage(tmp_path, cleanup=cleanup)
    assert mirror.is_symlink() and user_file.read_text() == "keep"


@pytest.mark.parametrize("cleanup", [False, True])
def test_pinned_inventory_requires_every_vendor_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleanup: bool
) -> None:
    base = tmp_path / ".apm"
    base.mkdir()
    name = ".gemini/config/skills/apm-usage/SKILL.md"
    skill = tmp_path / name
    skill.parent.mkdir(parents=True)
    data = b"# usage"
    manifest = b"name: test\n"
    lock = f"    {name}: sha256:{sha256(data).hexdigest()}\n".encode()
    (base / "apm.yml").write_bytes(manifest)
    (base / "apm.lock.yaml").write_bytes(lock)
    monkeypatch.setattr(gemini, "_MANIFEST", sha256(manifest).hexdigest())
    monkeypatch.setattr(gemini, "_LOCK", sha256(lock).hexdigest())

    with pytest.raises(ValueError, match="missing skill file"):
        gemini.manage(tmp_path, cleanup=cleanup)
    assert not skill.exists()
    skill.write_bytes(b"altered")
    with pytest.raises(ValueError, match="changed Gemini skill file"):
        gemini.manage(tmp_path, cleanup=cleanup)
    assert skill.read_bytes() == b"altered"
    skill.write_bytes(data)
    distro = skill.parents[1] / "omarchy"
    distro.symlink_to("/x/omarchy/default/agents/skills/omarchy")
    (skill.parent / ".DS_Store").write_text("finder")
    gemini.manage(tmp_path, cleanup=cleanup)
    assert skill.read_bytes() == data and distro.is_symlink()

    # Distro links alone are no deployment, so an unrelated APM project is fine.
    (base / "apm.yml").write_text("name: unrelated\n")
    (base / "apm.lock.yaml").unlink()
    with pytest.raises(ValueError, match="unverified shared APM"):
        gemini.manage(tmp_path, cleanup=cleanup)
    skill.parent.rename(tmp_path / "saved")
    gemini.manage(tmp_path, cleanup=cleanup)
    assert distro.is_symlink()


def test_refusal_preserves_skills_and_allows_later_dotfiles(tmp_path: Path) -> None:
    agents, _, root = _layout(tmp_path)
    (root / "alpha").symlink_to(agents / "alpha")
    (root / "notes").write_text("keep")
    config = Path(gemini.__file__).parent.parent
    hook = tomllib.loads((config / "config.toml").read_text())["bootstrap"]["hooks"][
        "pre-dotfiles"
    ]["run"]
    hook = hook.replace("{{ config_root }}", str(tmp_path))
    result = subprocess.run(
        ["sh", "-ec", hook.replace("{{ mise_config_dir }}", str(config))],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
            "CLAUDE_CONFIG_DIR": str(tmp_path / ".claude"),
            "CODEX_HOME": str(tmp_path / ".codex"),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "WARN" in result.stderr and "notes" in result.stderr
    assert (root.parent / "mcp_config.json").is_file()
    assert {entry.name for entry in root.iterdir()} == {"alpha", "notes"}
    assert (root / "alpha").readlink() == agents / "alpha"
    assert (root / "notes").read_text() == "keep"
    with pytest.raises(gemini.InventoryRefusal):
        gemini.manage(tmp_path)
