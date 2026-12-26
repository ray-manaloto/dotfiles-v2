"""Legacy ~/.gemini/config/skills mirror predicate shared by host:sync-gemini and skills-6harness-parity."""

from __future__ import annotations

import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

import gemini_legacy_skills as gemini
from gemini_legacy_skills import legacy_entries
from mise_config_files import global_config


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
    _refuse(tmp_path, cleanup=cleanup, match="unverified shared APM")
    assert mirror.is_symlink()

    manifest.unlink()
    (base / "apm.lock.yaml").write_text("stale: true\n")
    user_file = root / "notes"
    user_file.write_text("keep")
    _refuse(tmp_path, cleanup=cleanup, match="unverified shared APM")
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

    _refuse(tmp_path, cleanup=cleanup, match="missing skill file")
    assert not skill.exists()
    skill.write_bytes(b"altered")
    _refuse(tmp_path, cleanup=cleanup, match="changed Gemini skill file")
    assert skill.read_bytes() == b"altered"
    skill.write_bytes(data)
    omarchy = "/usr/share/omarchy/default/agents/skills/omarchy"
    distro = skill.parents[1] / "omarchy"
    distro.symlink_to(omarchy)
    (skill.parent / ".DS_Store").write_text("finder")
    gemini.manage(tmp_path, cleanup=cleanup)
    assert skill.read_bytes() == data and distro.is_symlink()
    for bad in (f"/x{omarchy}", f"{omarchy}/../../../tmp/omarchy", f"{omarchy[:-7]}x"):
        distro.unlink()
        distro.symlink_to(bad)
        _refuse(tmp_path, cleanup=cleanup)
    distro.unlink()
    distro.symlink_to(omarchy)

    # Distro links alone are no deployment; empty dir or Gemini lock fails closed.
    (base / "apm.yml").write_text("name: unrelated\n")
    (base / "apm.lock.yaml").unlink()
    _refuse(tmp_path, cleanup=cleanup, match="unverified shared APM")
    skill.parent.rename(tmp_path / "saved")
    gemini.manage(tmp_path, cleanup=cleanup)
    for bad_lock, reason in (
        (b"    .gemini/config/skills/x: sha256:0\n", "unverified shared APM"),
        (b"\xff", "unreadable APM lock"),
    ):
        (base / "apm.lock.yaml").write_bytes(bad_lock)
        _refuse(tmp_path, cleanup=cleanup, match=reason)
    (base / "apm.lock.yaml").unlink()
    distro.unlink()
    _refuse(tmp_path, cleanup=cleanup)

    # Without APM files, Finder metadata beside distro links is no reason to refuse.
    (base / "apm.yml").unlink()
    distro.symlink_to(omarchy)
    (distro.parent / ".DS_Store").write_text("finder")
    gemini.manage(tmp_path, cleanup=cleanup)
    assert distro.is_symlink()


def test_mirror_reaching_a_distro_skill_is_still_retired(tmp_path: Path) -> None:
    agents, _, root = _layout(tmp_path)
    checkout = tmp_path / "dev/omarchy"
    skill = checkout / "default/agents/skills/omarchy"
    skill.mkdir(parents=True)
    share = tmp_path / ".local/share"
    share.mkdir(parents=True)
    (share / "omarchy").symlink_to(checkout)
    (root / "omarchy").symlink_to(skill)
    gemini.manage(tmp_path)

    (root / "omarchy").unlink()
    (agents / "omarchy").symlink_to(skill)
    (root / "omarchy").symlink_to("../../../.agents/skills/omarchy")
    _refuse(tmp_path, match="unverified Gemini skill")
    wrapper = root / "alpha"
    (wrapper / ".DS_Store").mkdir(parents=True)
    (wrapper / "SKILL.md").symlink_to(agents / "alpha/SKILL.md")
    _refuse(tmp_path, cleanup=True, match="expected a regular file")
    assert (root / "omarchy").is_symlink()
    (wrapper / ".DS_Store").rmdir()
    gemini.manage(tmp_path, cleanup=True)
    assert not root.exists()
    gemini.manage(tmp_path)


def test_refusal_preserves_skills_and_allows_later_dotfiles(tmp_path: Path) -> None:
    agents, _, root = _layout(tmp_path)
    (root / "alpha").symlink_to(agents / "alpha")
    (root / "notes").write_text("keep")
    config = Path(gemini.__file__).parent.parent
    hook = (
        global_config(config)["bootstrap"]["hooks"]["pre-dotfiles"]["run"]
        .replace("{{ config_root }}", str(tmp_path))
        .replace("{{ mise_config_dir }}", str(config))
    )
    env = {
        "HOME": str(tmp_path),
        "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
        "CLAUDE_CONFIG_DIR": str(tmp_path / ".claude"),
        "CODEX_HOME": str(tmp_path / ".codex"),
    }
    result = subprocess.run(
        ["sh", "-ec", hook],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "WARN" in result.stderr and "notes" in result.stderr
    assert (root.parent / "mcp_config.json").is_file()
    assert (root / "alpha").readlink() == agents / "alpha"
    assert {entry.name for entry in root.iterdir()} == {"alpha", "notes"}
    assert (root / "notes").read_text() == "keep"
    _refuse(tmp_path)
    (root / "notes").unlink()
    (root / ".DS_Store").mkdir()
    _refuse(tmp_path, cleanup=True)
    assert (root / "alpha").is_symlink()
    (root / ".DS_Store").rmdir()
    (tmp_path / ".apm").write_text("file")
    _refuse(tmp_path, cleanup=True)
    (tmp_path / ".apm").unlink()
    gemini.manage(tmp_path, cleanup=True)
    cmd = [sys.executable, "-I", "-B", gemini.__file__, "--check"]
    out = subprocess.check_output(cmd, env=env, text=True)
    assert out.strip() == "OK: gemini-legacy-skills"


def _refuse(home: Path, *, cleanup: bool = False, match: str | None = None) -> None:
    with pytest.raises(gemini.InventoryRefusal, match=match):
        gemini.manage(home, cleanup=cleanup)
