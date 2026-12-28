"""Tests for the shared repository mise config reader."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from mise_config_files import (
    check_doctor_names,
    dotfile_source,
    global_config_paths,
    merged_config,
    project_config_paths,
)


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_duplicate_doctor_names_are_compared_as_toml_keys(tmp_path: Path) -> None:
    config = tmp_path / "unix/home/.config/mise"
    _write(tmp_path / "mise.toml", "")
    _write(config / "config.toml", "")
    _write(tmp_path / "mise/conf.d/a.toml", "[doctor.checks.same]")
    nested = _write(config / "conf.d/b/mise.toml", '[doctor.checks."same"]')
    with pytest.raises(ValueError, match=r"same: .*a.toml and .*b/mise.toml"):
        check_doctor_names(tmp_path)
    nested.write_text('[doctor.checks."same.other"]')
    check_doctor_names(tmp_path)


def test_dotfile_source_respects_its_declared_root(tmp_path: Path) -> None:
    config = tmp_path / "mise"
    fragment = _write(config / "conf.d" / "example.toml", "")
    prefix = "{{ mise_config_dir }}/"
    assert dotfile_source(config, fragment, "local") == fragment.parent / "local"
    assert dotfile_source(config, fragment, prefix + "data/x") == config / "data/x"
    (config / "link").symlink_to(tmp_path)
    for source in (str(tmp_path), "../x", prefix + "../x", prefix + "link/x"):
        with pytest.raises(ValueError):
            dotfile_source(config, fragment, source)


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
        "[settings]\njobs = 4\n"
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
    assert merged["settings"]["jobs"] == 4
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


def test_global_reader_precedence_matches_isolated_mise_cli(tmp_path: Path) -> None:
    mise = shutil.which("mise")
    if mise is None:
        pytest.skip("mise is unavailable")

    config_dir = tmp_path / "global-mise"
    root = tmp_path / "project"
    root.mkdir()
    shared_key = "DOTFILES_MISE_GLOBAL_READER_REGRESSION"
    folder_key = "DOTFILES_MISE_GLOBAL_FOLDER_REGRESSION"
    _write(
        config_dir / "conf.d" / "10-flat.toml",
        f'[env]\n{shared_key} = "flat"\n',
    )
    folder = _write(
        config_dir / "conf.d" / "sdk.toml" / "mise.toml",
        f'[env]\n{shared_key} = "folder"\n{folder_key} = "visible"\n',
    )
    _write(config_dir / "config.toml", f'[env]\n{shared_key} = "base"\n')

    environment = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path / "home"),
        "MISE_CONFIG_DIR": str(config_dir),
        "MISE_TRUSTED_CONFIG_PATHS": str(root),
        "MISE_AUTO_INSTALL": "0",
        "MISE_NOT_FOUND_AUTO_INSTALL": "0",
        "MISE_YES": "1",
    }
    shared_result = subprocess.run(
        [mise, "-C", str(root), "exec", "--", "printenv", shared_key],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    folder_result = subprocess.run(
        [mise, "-C", str(root), "exec", "--", "printenv", folder_key],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    loaded_configs = subprocess.run(
        [mise, "-C", str(root), "config", "ls", "--no-header"],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )

    expected = merged_config(global_config_paths(config_dir))["env"][shared_key]
    assert str(folder) in loaded_configs.stdout
    assert shared_result.stdout.strip() == expected == "base"
    assert folder_result.stdout.strip() == "visible"


@pytest.mark.parametrize(
    ("content", "expected_section"),
    [
        ('tools = "malformed"\n', "[tools]"),
        ('doctor = "malformed"\n', "[doctor]"),
        ('[doctor]\nchecks = "malformed"\n', "[doctor.checks]"),
        ('[doctor.checks]\nprobe = "malformed"\n', "[doctor.checks.probe]"),
        ("[dotfiles]\nshared = 4\n", "[dotfiles.shared]"),
        ('[dotfile_groups]\nshared = "malformed"\n', "[dotfile_groups.shared]"),
    ],
)
def test_merged_config_rejects_malformed_mapping_with_source(
    tmp_path: Path, content: str, expected_section: str
) -> None:
    source = _write(tmp_path / "conf.d" / "bad.toml", content)

    with pytest.raises(ValueError, match=rf"{source}.*{expected_section}"):
        merged_config([source])


@pytest.mark.parametrize("kind", ["flat", "folder", "base", "role"])
def test_global_config_paths_reports_dangling_config_symlink(
    tmp_path: Path, kind: str
) -> None:
    config_dir = tmp_path / "global-mise"
    config_dir.mkdir()
    if kind == "flat":
        source = config_dir / "conf.d" / "10-broken.toml"
    elif kind == "folder":
        source = config_dir / "conf.d" / "topic" / "mise.toml"
    elif kind == "base":
        source = config_dir / "config.toml"
    else:
        source = config_dir / "config.pc.toml"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.symlink_to(tmp_path / "missing-target.toml")

    with pytest.raises(FileNotFoundError, match=str(source)):
        global_config_paths(config_dir, environments=True)


def test_global_config_paths_reports_fragment_directory_read_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "global-mise"
    fragments = config_dir / "conf.d"
    fragments.mkdir(parents=True)
    real_scandir = os.scandir

    def broken_scandir(path: os.PathLike[str] | str):
        if Path(path) == fragments:
            raise PermissionError("injected unreadable directory")
        return real_scandir(path)

    monkeypatch.setattr("mise_config_files.os.scandir", broken_scandir)

    with pytest.raises(PermissionError, match=str(fragments)):
        global_config_paths(config_dir)


def test_merged_config_reports_source_when_file_read_fails(tmp_path: Path) -> None:
    source = tmp_path / "unreadable.toml"

    with pytest.raises(FileNotFoundError, match=str(source)):
        merged_config([source])


def test_global_config_paths_includes_folder_named_with_toml_suffix(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "global-mise"
    misleading = _write(
        config_dir / "conf.d" / "not-a-flat-file.toml" / "mise.toml",
        '[env]\nIGNORED = "yes"\n',
    )

    assert global_config_paths(config_dir) == [misleading]
    assert misleading.exists()


def test_merged_config_preserves_supported_scalar_and_list_shapes(
    tmp_path: Path,
) -> None:
    source = _write(
        tmp_path / "config.toml",
        "legacy_version_file = true\n"
        '[dotfiles]\nexample = ".config/example"\n'
        '[[env]]\nname = "supported-list-form"\n',
    )

    merged = merged_config([source])

    assert merged["legacy_version_file"] is True
    assert merged["dotfiles"]["example"] == ".config/example"
    assert merged["env"] == [{"name": "supported-list-form"}]
