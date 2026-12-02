"""Offline safety tests for publishing selected mise lock sidecars."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest
from tasks_py_loader import load_module

sidecars = load_module("deps_bulk_sidecars")


def _sidecar(config: Path, kind: str, relative: str, payload: str) -> str:
    directory = config / relative
    directory.mkdir(parents=True, exist_ok=True)
    if kind == "aube":
        (directory / "package.json").write_text('{"name":"fixture"}\n')
        filename = "aube-lock.yaml"
    else:
        (directory / "pyproject.toml").write_text('[project]\nname = "fixture"\n')
        filename = "uv.lock"
    (directory / filename).write_text(payload)
    digest = hashlib.sha256((directory / filename).read_bytes()).hexdigest()
    return f"sha256:{digest}"


def _entry(tool: str, version: str, kind: str, relative: str, digest: str) -> str:
    return (
        f'[[tools."{tool}"]]\n'
        f'version = "{version}"\n'
        f'{kind} = {{ path = "{relative}", digest = "{digest}" }}\n'
    )


def _locks(config: Path, *entries: str) -> None:
    config.mkdir(parents=True, exist_ok=True)
    (config / "mise.lock").write_text("\n".join(entries), encoding="utf-8")


def _seed_old(target: Path, scratch: Path) -> tuple[str, str, str]:
    npm_old = "locks/npm-tool/1.0.0"
    py_old = "locks/pypi-tool/2.0.0~11111111"
    keep_dir = "locks/npm-kept/3.0.0"
    npm_digest = _sidecar(target, "aube", npm_old, "name: old npm\n")
    py_digest = _sidecar(target, "uv", py_old, 'version = 1\nname = "old py"\n')
    keep_digest = _sidecar(target, "aube", keep_dir, "name: kept\n")
    _locks(
        target,
        _entry("npm:tool", "1.0.0", "aube", npm_old, npm_digest),
        _entry("pypi:tool", "2.0.0", "uv", py_old, py_digest),
        _entry("npm:kept", "3.0.0", "aube", keep_dir, keep_digest),
    )
    shutil.copytree(target, scratch)
    return npm_old, py_old, keep_dir


def test_publish_copies_selected_aube_and_uv_dirs_and_removes_only_old_selected(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    npm_old, py_old, keep_dir = _seed_old(target, scratch)
    npm_new = "locks/npm-tool/1.1.0"
    py_new = "locks/pypi-tool/2.1.0~22222222"
    npm_digest = _sidecar(scratch, "aube", npm_new, "name: new npm\n")
    py_digest = _sidecar(scratch, "uv", py_new, 'version = 1\nname = "new py"\n')
    keep_digest = _sidecar(scratch, "aube", keep_dir, "name: kept\n")
    _locks(
        scratch,
        _entry("npm:tool", "1.1.0", "aube", npm_new, npm_digest),
        _entry("pypi:tool", "2.1.0", "uv", py_new, py_digest),
        _entry("npm:kept", "3.0.0", "aube", keep_dir, keep_digest),
    )

    sidecars.publish_sidecars(target, scratch, {"npm:tool", "pypi:tool"})

    assert not (target / npm_old).exists()
    assert not (target / py_old).exists()
    assert (target / npm_new / "aube-lock.yaml").read_text() == "name: new npm\n"
    assert (target / py_new / "uv.lock").read_text() == 'version = 1\nname = "new py"\n'
    assert (target / keep_dir / "aube-lock.yaml").read_text() == "name: kept\n"


def test_publish_rejects_unselected_sidecar_changes_without_mutating_target(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    _seed_old(target, scratch)
    kept = scratch / "locks/npm-kept/3.0.0/aube-lock.yaml"
    kept.write_text("name: changed without selection\n")

    with pytest.raises(ValueError, match="unselected sidecar files"):
        sidecars.publish_sidecars(target, scratch, {"npm:tool"})

    assert (
        target / "locks/npm-tool/1.0.0/aube-lock.yaml"
    ).read_text() == "name: old npm\n"
    assert (
        target / "locks/npm-kept/3.0.0/aube-lock.yaml"
    ).read_text() == "name: kept\n"


def test_publish_checks_new_digest_before_copying_or_deleting(tmp_path: Path) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    npm_old, _, keep_dir = _seed_old(target, scratch)
    npm_new = "locks/npm-tool/1.1.0"
    digest = _sidecar(scratch, "aube", npm_new, "name: new npm\n")
    keep_digest = _sidecar(scratch, "aube", keep_dir, "name: kept\n")
    _locks(
        scratch,
        _entry("npm:tool", "1.1.0", "aube", npm_new, "sha256:" + "0" * 64),
        _entry("npm:kept", "3.0.0", "aube", keep_dir, keep_digest),
    )
    assert digest != "sha256:" + "0" * 64

    with pytest.raises(ValueError, match="digest mismatch"):
        sidecars.publish_sidecars(target, scratch, {"npm:tool"})

    assert (target / npm_old / "aube-lock.yaml").exists()
    assert not (target / npm_new).exists()


@pytest.mark.parametrize(
    ("kind", "relative"),
    [("aube", "locks/other/1.1.0"), ("uv", "locks/pypi-tool/9.0.0~abcdef12")],
)
def test_publish_rejects_sidecar_path_for_wrong_version(
    tmp_path: Path, kind: str, relative: str
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    with (config / "mise.lock").open("w", encoding="utf-8") as lock:
        lock.write(_entry("tool", "1.0.0", kind, relative, "sha256:" + "0" * 64))

    with pytest.raises(ValueError, match="version directory does not match"):
        sidecars._lock_refs(config)


@pytest.mark.parametrize(
    ("tool", "backend", "required"),
    [
        ("npm:tool", "npm:tool", "aube"),
        ("pypi:tool", "pypi:tool", "uv"),
    ],
)
def test_publish_rejects_lock_entries_missing_required_sidecar_reference(
    tmp_path: Path, tool: str, backend: str, required: str
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    _locks(
        config,
        f'[[tools."{tool}"]]\nversion = "1.0.0"\nbackend = "{backend}"\n',
    )

    with pytest.raises(
        ValueError, match=f"missing required {required} sidecar metadata"
    ):
        sidecars._lock_refs(config)


def test_publish_accepts_aube_version_directory_with_hash_suffix(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    relative = "locks/npm-openwiki/0.9.0~db21a3e0"
    digest = _sidecar(config, "aube", relative, "name: openwiki\n")
    _locks(config, _entry("npm:openwiki", "0.9.0", "aube", relative, digest))

    refs = sidecars._lock_refs(config)

    assert refs == [
        {
            "tool": "npm:openwiki",
            "kind": "aube",
            "path": relative,
            "version": "0.9.0",
            "digest": digest,
            "lock": "mise.lock",
        }
    ]


@pytest.mark.parametrize("suffix", ["abcdefg", "ABCDEFGH", "abcdefghi"])
def test_publish_rejects_malformed_version_directory_hash_suffix(
    tmp_path: Path, suffix: str
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    relative = f"locks/npm-tool/1.0.0~{suffix}"
    _locks(
        config,
        _entry("npm:tool", "1.0.0", "aube", relative, "sha256:" + "0" * 64),
    )

    with pytest.raises(ValueError, match="version directory does not match"):
        sidecars._lock_refs(config)


def test_publish_rejects_path_traversal_and_symlinked_sidecars(tmp_path: Path) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    target.mkdir()
    scratch.mkdir()
    _locks(
        target,
        _entry(
            "npm:tool", "1.0.0", "aube", "locks/../outside/1.0.0", "sha256:" + "0" * 64
        ),
    )
    _locks(
        scratch,
        _entry(
            "npm:tool", "1.1.0", "aube", "locks/npm-tool/1.1.0", "sha256:" + "1" * 64
        ),
    )

    with pytest.raises(ValueError, match="under locks/"):
        sidecars.publish_sidecars(target, scratch, {"npm:tool"})

    (target / "mise.lock").write_text(
        _entry(
            "npm:tool", "1.0.0", "aube", "locks/npm-tool/1.0.0", "sha256:" + "0" * 64
        )
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    link = target / "locks/npm-tool"
    link.parent.mkdir(parents=True)
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        sidecars.publish_sidecars(target, scratch, {"npm:tool"})


def test_publish_keeps_old_dir_when_an_unselected_tool_still_references_it(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    npm_old, _, keep_dir = _seed_old(target, scratch)
    new_dir = "locks/npm-tool/1.1.0"
    new_digest = _sidecar(scratch, "aube", new_dir, "name: new npm\n")
    old_digest = _sidecar(scratch, "aube", npm_old, "name: old npm\n")
    keep_digest = _sidecar(scratch, "aube", keep_dir, "name: kept\n")
    _locks(
        scratch,
        _entry("npm:tool", "1.1.0", "aube", new_dir, new_digest),
        _entry("npm:observer", "1.0.0", "aube", npm_old, old_digest),
        _entry("npm:kept", "3.0.0", "aube", keep_dir, keep_digest),
    )

    sidecars.publish_sidecars(target, scratch, {"npm:tool"})

    assert (target / npm_old / "aube-lock.yaml").exists()
    assert (target / new_dir / "aube-lock.yaml").read_text() == "name: new npm\n"


def test_publish_rejects_unselected_owner_of_changed_shared_sidecar(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    shared = "locks/npm-tool/1.0.0"
    digest = _sidecar(target, "aube", shared, "name: shared old\n")
    _locks(
        target,
        _entry("npm:selected", "1.0.0", "aube", shared, digest),
        _entry("npm:other", "1.0.0", "aube", shared, digest),
    )
    shutil.copytree(target, scratch)
    digest_new = _sidecar(scratch, "aube", shared, "name: shared new\n")
    _locks(
        scratch,
        _entry("npm:selected", "1.0.0", "aube", shared, digest_new),
        _entry("npm:other", "1.0.0", "aube", shared, digest),
    )

    with pytest.raises(ValueError, match="also referenced by unselected"):
        sidecars.publish_sidecars(target, scratch, {"npm:selected"})

    assert (target / shared / "aube-lock.yaml").read_text() == "name: shared old\n"
