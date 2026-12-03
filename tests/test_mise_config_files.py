"""Tests for the shared repository mise config reader."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from mise_config_files import global_config_paths, merged_config, project_config_paths


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("environments", "expected_precedence"),
    [(False, "base"), (True, "role")],
)
def test_global_config_reader_merges_flat_folder_base_and_role_files(
    tmp_path: Path, environments: bool, expected_precedence: str
) -> None:
    config_dir = tmp_path / "global-mise"
    flat = _write(
        config_dir / "conf.d" / "90-flat.toml",
        '[env]\nPRECEDENCE = "flat"\n'
        '[tools]\nshared = "flat"\n'
        "[settings.python]\nuv_venv_auto = false\ncompile = false\n"
        '[doctor.checks.shared]\nrun = "flat"\nhint = "stale"\ndepends = "stale"\n',
    )
    folder = _write(
        config_dir / "conf.d" / "01-topic" / "mise.toml",
        '[env]\nFOLDER_DECLARATION = "loaded"\n'
        '[tools]\nnested = "folder"\n'
        '[doctor.checks.folder]\nrun = "folder"\n',
    )
    base = _write(
        config_dir / "config.toml",
        '[env]\nPRECEDENCE = "base"\n'
        '[tools]\nshared = "base"\n'
        "[settings.python]\ncompile = true\n"
        '[doctor.checks.shared]\nrun = "base"\nhint = "base"\n',
    )
    role = _write(
        config_dir / "config.pc.toml",
        '[env]\nPRECEDENCE = "role"\n'
        '[tools]\nshared = "role"\n'
        '[doctor.checks.shared]\nrun = "role"\nhint = "role"\n',
    )
    hidden_file = _write(
        config_dir / "conf.d" / ".hidden.toml", '[env]\nHIDDEN_FILE = "loaded"\n'
    )
    hidden_folder = _write(
        config_dir / "conf.d" / ".hidden" / "mise.toml",
        '[env]\nHIDDEN_FOLDER = "loaded"\n',
    )

    paths_without_roles = global_config_paths(config_dir)
    paths = global_config_paths(config_dir, environments=environments)
    merged = merged_config(paths)

    assert paths_without_roles == [flat, folder, base]
    assert paths == (
        [flat, folder, base, role] if environments else [flat, folder, base]
    )
    assert hidden_file not in paths
    assert hidden_folder not in paths
    assert merged["env"]["FOLDER_DECLARATION"] == "loaded"
    assert merged["env"]["PRECEDENCE"] == expected_precedence
    assert merged["settings"]["python"] == {"uv_venv_auto": False, "compile": True}
    assert merged["tools"] == {"shared": expected_precedence, "nested": "folder"}
    assert merged["doctor"]["checks"]["shared"] == {
        "run": expected_precedence,
        "hint": expected_precedence,
    }


def test_project_config_reader_uses_flat_fragments_then_root_and_replaces_checks(
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"
    flat = _write(
        root / "mise" / "conf.d" / "05-flat.toml",
        '[env]\nPRECEDENCE = "flat"\n'
        '[doctor.checks.shared]\nrun = "flat"\nhint = "must be replaced"\n',
    )
    nested = _write(
        root / "mise" / "conf.d" / "topic" / "mise.toml",
        '[env]\nNESTED_FRAGMENT = "ignored"\n',
    )
    root_config = _write(
        root / "mise.toml",
        '[env]\nPRECEDENCE = "root"\n[doctor.checks.shared]\nrun = "root"\n',
    )
    hidden = _write(
        root / "mise" / "conf.d" / ".hidden.toml",
        '[env]\nHIDDEN_FRAGMENT = "ignored"\n',
    )

    paths = project_config_paths(root)
    merged = merged_config(paths)

    assert paths == [flat, root_config]
    assert nested not in paths
    assert hidden not in paths
    assert merged["env"]["PRECEDENCE"] == "root"
    assert "NESTED_FRAGMENT" not in merged["env"]
    assert "HIDDEN_FRAGMENT" not in merged["env"]
    assert merged["doctor"]["checks"]["shared"] == {"run": "root"}


def test_project_reader_precedence_matches_isolated_mise_cli(tmp_path: Path) -> None:
    mise = shutil.which("mise")
    if mise is None:
        pytest.skip("mise is unavailable")

    root = tmp_path / "project"
    global_config = tmp_path / "global-mise"
    precedence_key = "DOTFILES_MISE_READER_REGRESSION"
    _write(global_config / "config.toml", "")
    _write(
        root / "mise" / "conf.d" / "10-fragment.toml",
        f'[env]\n{precedence_key} = "fragment"\n',
    )
    _write(
        root / "mise.toml",
        f'[env]\n{precedence_key} = "root"\n',
    )

    environment = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path / "home"),
        "MISE_CONFIG_DIR": str(global_config),
        "MISE_TRUSTED_CONFIG_PATHS": str(root),
        "MISE_AUTO_INSTALL": "0",
        "MISE_NOT_FOUND_AUTO_INSTALL": "0",
        "MISE_YES": "1",
    }
    result = subprocess.run(
        [mise, "-C", str(root), "exec", "--", "printenv", precedence_key],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    expected = merged_config(project_config_paths(root))["env"][precedence_key]

    assert result.stdout.strip() == expected == "root"
