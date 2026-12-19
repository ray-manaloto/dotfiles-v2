"""Offline safety tests for publishing selected mise lock sidecars."""

from __future__ import annotations

import hashlib
import json
import shutil
import signal
import subprocess
from pathlib import Path

import pytest
from tasks_py_loader import load_module

sidecars = load_module("deps_bulk_sidecars")


def _sidecar(config: Path, kind: str, relative: str, payload: str) -> str:
    directory = config / relative
    directory.mkdir(parents=True, exist_ok=True)
    package_dir = relative.split("/")[1]
    package = package_dir.removeprefix("npm-").removeprefix("pypi-")
    version = relative.split("/")[-1].split("~", 1)[0]
    if kind == "aube":
        (directory / "package.json").write_text(
            json.dumps({"name": "mise-npm-install", "dependencies": {package: version}})
            + "\n"
        )
        filename = "aube-lock.yaml"
        payload = (
            "importers:\n"
            "  .:\n"
            "    dependencies:\n"
            f"      {package}:\n"
            f"        specifier: {version}\n"
            f"        version: {version}\n\n"
            "packages:\n"
            f"  {package}@{version}:\n"
            "    resolution: {integrity: sha512-fixture}\n\n"
            "snapshots:\n"
            f"  {package}@{version}: {{}}\n\n" + payload
        )
    else:
        (directory / "pyproject.toml").write_text(
            '[project]\nname = "mise-pypi-tool-environment"\n'
            f'dependencies = ["{package}=={version}"]\n'
        )
        filename = "uv.lock"
        payload += (
            '\n[[package]]\nname = "mise-pypi-tool-environment"\n'
            'version = "0.0.0"\nsource = { virtual = "." }\n'
            f'dependencies = [{{ name = "{package}" }}]\n'
            "\n[package.metadata]\n"
            f'requires-dist = [{{ name = "{package}", specifier = "=={version}" }}]\n'
            f'\n[[package]]\nname = "{package}"\nversion = "{version}"\n'
            'source = { registry = "https://pypi.org/simple/" }\n'
        )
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

    obsolete_identities: list[tuple] = []
    obsolete, _created = sidecars.publish_sidecars(
        target,
        scratch,
        {"npm:tool", "pypi:tool"},
        obsolete_directories=obsolete_identities,
    )

    assert (target / npm_old).exists()
    assert (target / py_old).exists()
    assert (target / npm_new / "aube-lock.yaml").read_text().endswith("name: new npm\n")
    shutil.copyfile(scratch / "mise.lock", target / "mise.lock")
    assert {item[0] for item in obsolete_identities} == set(obsolete)
    sidecars.prune_obsolete_sidecars(target, obsolete_identities)
    assert not (target / npm_old).exists()
    assert not (target / py_old).exists()
    assert (target / npm_new / "aube-lock.yaml").read_text().endswith("name: new npm\n")
    assert (
        (target / py_new / "uv.lock")
        .read_text()
        .startswith('version = 1\nname = "new py"\n')
    )
    assert (target / keep_dir / "aube-lock.yaml").read_text().endswith("name: kept\n")


def test_obsolete_cleanup_preserves_new_descendant_added_after_publication(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    npm_old, _, keep_dir = _seed_old(target, scratch)
    npm_new = "locks/npm-tool/1.1.0"
    npm_digest = _sidecar(scratch, "aube", npm_new, "name: new npm\n")
    keep_digest = _sidecar(scratch, "aube", keep_dir, "name: kept\n")
    _locks(
        scratch,
        _entry("npm:tool", "1.1.0", "aube", npm_new, npm_digest),
        _entry("npm:kept", "3.0.0", "aube", keep_dir, keep_digest),
    )
    obsolete: list[tuple] = []
    sidecars.publish_sidecars(
        target,
        scratch,
        {"npm:tool"},
        obsolete_directories=obsolete,
    )
    shutil.copyfile(scratch / "mise.lock", target / "mise.lock")
    owner_path = target / npm_old / "owner-note.txt"
    owner_path.write_text("created after publication\n")

    with pytest.warns(RuntimeWarning, match="changed during trial and was preserved"):
        sidecars.prune_obsolete_sidecars(target, obsolete)

    assert owner_path.read_text() == "created after publication\n"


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
        (target / "locks/npm-tool/1.0.0/aube-lock.yaml")
        .read_text()
        .endswith("name: old npm\n")
    )
    assert (
        (target / "locks/npm-kept/3.0.0/aube-lock.yaml")
        .read_text()
        .endswith("name: kept\n")
    )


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


def test_lock_ref_read_io_error_remains_typed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    lock = config / "mise.lock"
    lock.write_text("[tools]\n", encoding="utf-8")
    original = Path.read_text

    def fail_lock_read(path: Path, *args, **kwargs):
        if path == lock:
            raise OSError(5, "input/output error")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_lock_read)
    with pytest.raises(OSError):
        sidecars._lock_refs(config)


@pytest.mark.parametrize("kind", ["aube", "uv"])
def test_sidecar_manifest_read_io_error_remains_typed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    manifest = tmp_path / ("package.json" if kind == "aube" else "pyproject.toml")
    lock = tmp_path / ("aube-lock.yaml" if kind == "aube" else "uv.lock")
    original = Path.read_text

    def fail_manifest_read(path: Path, *args, **kwargs):
        if path == manifest:
            raise OSError(5, "input/output error")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_manifest_read)
    with pytest.raises(OSError):
        if kind == "aube":
            sidecars._verify_npm_identity(
                manifest, lock, "tool", "1.0", "locks/npm-tool/1.0"
            )
        else:
            sidecars._verify_pypi_identity(
                manifest, lock, "tool", "1.0", "locks/pypi-tool/1.0"
            )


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


def test_git_backed_pypi_pin_does_not_require_a_uv_sidecar(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    commit = "6eec09e90f98d53190662fef4519432c840fde71"
    _locks(
        config,
        f'[[tools."pypi:ray-manaloto/cpp-standard#subdirectory=python/repo"]]\n'
        f'version = "{commit}"\n'
        'backend = "pypi:ray-manaloto/cpp-standard#subdirectory=python/repo"\n'
        f'specifiers = ["{commit}"]\n',
    )

    assert sidecars._lock_refs(config) == []


def test_git_backed_pypi_entry_survives_unrelated_uv_publication(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    target.mkdir()
    py_old = "locks/pypi-ruff/0.15.1"
    py_new = "locks/pypi-ruff/0.15.2"
    old_digest = _sidecar(target, "uv", py_old, 'version = 1\nname = "old"\n')
    _sidecar(scratch, "uv", py_new, 'version = 1\nname = "new"\n')
    new_digest = hashlib.sha256((scratch / py_new / "uv.lock").read_bytes()).hexdigest()
    commit = "6eec09e90f98d53190662fef4519432c840fde71"
    git_pin = (
        '[[tools."pypi:ray-manaloto/cpp-standard#subdirectory=python/repo"]]\n'
        f'version = "{commit}"\n'
        'backend = "pypi:ray-manaloto/cpp-standard#subdirectory=python/repo"\n'
        f'specifiers = ["{commit}"]\n'
    )
    _locks(
        target,
        _entry("pypi:ruff", "0.15.1", "uv", py_old, old_digest),
        git_pin,
    )
    _locks(
        scratch,
        _entry("pypi:ruff", "0.15.2", "uv", py_new, f"sha256:{new_digest}"),
        git_pin,
    )

    obsolete_identities: list[tuple] = []
    _obsolete, _created = sidecars.publish_sidecars(
        target,
        scratch,
        {"pypi:ruff"},
        obsolete_directories=obsolete_identities,
    )

    assert (target / py_old).exists()
    assert (target / py_new / "uv.lock").exists()
    shutil.copyfile(scratch / "mise.lock", target / "mise.lock")
    sidecars.prune_obsolete_sidecars(target, obsolete_identities)
    assert not (target / py_old).exists()
    lock_text = (target / "mise.lock").read_text()
    assert f'version = "{commit}"' in lock_text
    assert f'specifiers = ["{commit}"]' in lock_text


def test_publish_rejects_mismatched_preexisting_unreferenced_sidecar_before_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    _seed_old(target, scratch)
    npm_new = "locks/npm-tool/1.1.0"
    py_new = "locks/pypi-tool/2.1.0~22222222"
    py_orphan = _sidecar(target, "uv", py_new, 'version = 1\nname = "local orphan"\n')
    npm_digest = _sidecar(scratch, "aube", npm_new, "name: new npm\n")
    py_digest = _sidecar(scratch, "uv", py_new, 'version = 1\nname = "new py"\n')
    keep_digest = _sidecar(scratch, "aube", "locks/npm-kept/3.0.0", "name: kept\n")
    _locks(
        scratch,
        _entry("npm:tool", "1.1.0", "aube", npm_new, npm_digest),
        _entry("pypi:tool", "2.1.0", "uv", py_new, py_digest),
        _entry("npm:kept", "3.0.0", "aube", "locks/npm-kept/3.0.0", keep_digest),
    )
    orphan_bytes = (target / py_new / "uv.lock").read_bytes()
    calls: list[str] = []

    def record_copy(_source: Path, destination: Path) -> None:
        calls.append(str(destination))

    monkeypatch.setattr(sidecars, "_copy_directory_into_fd", record_copy)
    with pytest.raises(ValueError, match="pre-existing unreferenced sidecar"):
        sidecars.publish_sidecars(target, scratch, {"npm:tool", "pypi:tool"})

    assert calls == []
    assert (target / py_new / "uv.lock").read_bytes() == orphan_bytes
    assert not (target / npm_new).exists()
    assert py_orphan != py_digest


def test_publish_reuses_identical_preexisting_unreferenced_sidecar_without_rewrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    npm_old, pypi_old, _keep_dir = _seed_old(target, scratch)
    npm_new = "locks/npm-tool/1.1.0"
    payload = "name: new npm\n"
    target_digest = _sidecar(target, "aube", npm_new, payload)
    scratch_digest = _sidecar(scratch, "aube", npm_new, payload)
    keep_digest = _sidecar(scratch, "aube", "locks/npm-kept/3.0.0", "name: kept\n")
    pypi_old_digest = (
        "sha256:"
        + hashlib.sha256((scratch / pypi_old / "uv.lock").read_bytes()).hexdigest()
    )
    _locks(
        scratch,
        _entry("npm:tool", "1.1.0", "aube", npm_new, scratch_digest),
        _entry("pypi:tool", "2.0.0", "uv", pypi_old, pypi_old_digest),
        _entry("npm:kept", "3.0.0", "aube", "locks/npm-kept/3.0.0", keep_digest),
    )
    before = (target / npm_new / "aube-lock.yaml").read_bytes()

    def fail_copy(*_args: Path) -> None:
        raise AssertionError("identical graph was rewritten")

    monkeypatch.setattr(sidecars, "_copy_directory_into_fd", fail_copy)

    obsolete, created = sidecars.publish_sidecars(target, scratch, {"npm:tool"})

    assert target_digest == scratch_digest
    assert obsolete == [npm_old]
    assert created == []
    assert (target / npm_new / "aube-lock.yaml").read_bytes() == before


@pytest.mark.parametrize("interrupted", [False, True])
def test_publish_rolls_back_partially_copied_new_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted: bool
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    npm_old, py_old, _ = _seed_old(target, scratch)
    npm_new = "locks/npm-tool/1.1.0"
    py_new = "locks/pypi-tool/2.1.0~22222222"
    npm_digest = _sidecar(scratch, "aube", npm_new, "name: new npm\n")
    py_digest = _sidecar(scratch, "uv", py_new, 'version = 1\nname = "new py"\n')
    keep_digest = _sidecar(scratch, "aube", "locks/npm-kept/3.0.0", "name: kept\n")
    _locks(
        scratch,
        _entry("npm:tool", "1.1.0", "aube", npm_new, npm_digest),
        _entry("pypi:tool", "2.1.0", "uv", py_new, py_digest),
        _entry("npm:kept", "3.0.0", "aube", "locks/npm-kept/3.0.0", keep_digest),
    )
    original = sidecars._copy_directory_into_fd
    calls = 0

    def fail_after_copy(source: Path, destination_fd: int) -> None:
        nonlocal calls
        calls += 1
        original(source, destination_fd)
        if calls == 2:
            if interrupted:
                signal.raise_signal(signal.SIGTERM)
            raise OSError("copy failed")

    monkeypatch.setattr(sidecars, "_copy_directory_into_fd", fail_after_copy)
    expected = sidecars.cancellation.CancellationRequested if interrupted else OSError
    with pytest.raises(expected), sidecars.cancellation.cancellation_boundary():
        sidecars.publish_sidecars(target, scratch, {"npm:tool", "pypi:tool"})

    assert not list(target.rglob(".deps-bulk-stage-*"))
    assert (target / npm_old).exists()
    assert (target / py_old).exists()
    assert not (target / npm_new).exists()
    assert not (target / py_new).exists()


def test_publish_rechecks_installed_digest_and_rolls_back_scratch_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    npm_old, _, keep_dir = _seed_old(target, scratch)
    npm_new = "locks/npm-tool/1.1.0"
    npm_digest = _sidecar(scratch, "aube", npm_new, "name: new npm\n")
    keep_digest = _sidecar(scratch, "aube", keep_dir, "name: kept\n")
    _locks(
        scratch,
        _entry("npm:tool", "1.1.0", "aube", npm_new, npm_digest),
        _entry("npm:kept", "3.0.0", "aube", keep_dir, keep_digest),
    )
    original_copy = sidecars._copy_directory_into_fd
    changed_source = False

    def mutate_after_preflight(source: Path, destination_fd: int) -> None:
        nonlocal changed_source
        lock = source / "aube-lock.yaml"
        lock.write_text(
            lock.read_text(encoding="utf-8") + "# changed after preflight\n"
        )
        changed_source = True
        original_copy(source, destination_fd)

    monkeypatch.setattr(sidecars, "_copy_directory_into_fd", mutate_after_preflight)

    with pytest.raises(ValueError, match="digest mismatch"):
        sidecars.publish_sidecars(target, scratch, {"npm:tool"})

    assert changed_source
    assert (target / npm_old / "aube-lock.yaml").exists()
    assert not (target / npm_new).exists()


def test_publish_does_not_delete_racing_unowned_sidecar_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    npm_old, _, _ = _seed_old(target, scratch)
    npm_new = "locks/npm-tool/1.1.0"
    digest = _sidecar(scratch, "aube", npm_new, "name: new npm\n")
    _locks(scratch, _entry("npm:tool", "1.1.0", "aube", npm_new, digest))
    original_rename = sidecars._rename_noreplace
    raced = False
    racing_identity: tuple[int, int] | None = None

    def create_racing_destination(source_fd, source, destination_fd, destination):
        nonlocal raced, racing_identity
        if destination == "1.1.0" and not raced:
            path = target / npm_new
            path.mkdir()
            raced_identity = path.stat(follow_symlinks=False)
            racing_identity = (raced_identity.st_dev, raced_identity.st_ino)
            raced = True
        return original_rename(source_fd, source, destination_fd, destination)

    monkeypatch.setattr(sidecars, "_rename_noreplace", create_racing_destination)
    with pytest.raises(FileExistsError):
        sidecars.publish_sidecars(target, scratch, {"npm:tool"})

    assert raced
    assert (target / npm_old / "aube-lock.yaml").read_text().endswith("name: old npm\n")
    destination_identity = (target / npm_new).stat(follow_symlinks=False)
    assert (destination_identity.st_dev, destination_identity.st_ino) == (
        racing_identity
    )
    assert list((target / npm_new).iterdir()) == []


def test_publish_rollback_keeps_replaced_sidecar_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    npm_old, _, _ = _seed_old(target, scratch)
    npm_new = "locks/npm-tool/1.1.0"
    digest = _sidecar(scratch, "aube", npm_new, "name: new npm\n")
    _locks(scratch, _entry("npm:tool", "1.1.0", "aube", npm_new, digest))
    replaced = False

    def replace_owned_destination(source: Path, destination_fd: int) -> None:
        nonlocal replaced
        if not replaced:
            path = target / npm_new
            path.mkdir()
            (path / "owner.txt").write_text("replacement writer\n")
            replaced = True
        # The graph is copied into an isolated staging directory; the competing
        # final path is never opened or modified by the publisher.
        original(source, destination_fd)

    original = sidecars._copy_directory_into_fd

    monkeypatch.setattr(sidecars, "_copy_directory_into_fd", replace_owned_destination)
    owned_directories: list[tuple] = []
    with pytest.raises((FileNotFoundError, ValueError, FileExistsError)):
        sidecars.publish_sidecars(
            target,
            scratch,
            {"npm:tool"},
            owned_directories=owned_directories,
        )

    assert owned_directories == []
    sidecars.discard_staged_sidecars(target, owned_directories)
    assert replaced
    assert (target / npm_old / "aube-lock.yaml").read_text().endswith("name: old npm\n")
    assert (target / npm_new / "owner.txt").read_text() == "replacement writer\n"


def test_caller_registered_identity_preserves_replacement_after_publish_returns(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    _seed_old(target, scratch)
    npm_new = "locks/npm-tool/1.1.0"
    digest = _sidecar(scratch, "aube", npm_new, "name: new npm\n")
    _locks(scratch, _entry("npm:tool", "1.1.0", "aube", npm_new, digest))
    owned_directories: list[tuple] = []

    _, created_names = sidecars.publish_sidecars(
        target,
        scratch,
        {"npm:tool"},
        owned_directories=owned_directories,
    )

    assert created_names == [npm_new]
    assert owned_directories and owned_directories[0][0] == npm_new
    path = target / npm_new
    shutil.rmtree(path)
    path.mkdir()
    (path / "owner.txt").write_text("replacement after return\n")
    with pytest.raises(ValueError, match="changed since publication"):
        sidecars.discard_staged_sidecars(target, owned_directories)

    assert (path / "owner.txt").read_text() == "replacement after return\n"


def test_publish_revalidates_destination_created_after_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    npm_old, _, _ = _seed_old(target, scratch)
    npm_new = "locks/npm-tool/1.1.0"
    digest = _sidecar(scratch, "aube", npm_new, "name: new npm\n")
    _locks(scratch, _entry("npm:tool", "1.1.0", "aube", npm_new, digest))
    original_directory = sidecars._directory
    created = False
    target_calls = 0

    def create_after_preflight(config: Path, relative: str) -> Path:
        nonlocal created, target_calls
        destination = original_directory(config, relative)
        if config == target and relative == npm_new:
            target_calls += 1
        if config == target and relative == npm_new and target_calls == 2:
            _sidecar(target, "aube", npm_new, "name: competing graph\n")
            created = True
        return destination

    monkeypatch.setattr(sidecars, "_directory", create_after_preflight)
    with pytest.raises(ValueError, match="digest mismatch"):
        sidecars.publish_sidecars(target, scratch, {"npm:tool"})

    assert created
    assert (target / npm_old / "aube-lock.yaml").exists()
    assert (
        (target / npm_new / "aube-lock.yaml")
        .read_text()
        .endswith("name: competing graph\n")
    )


def test_retired_graph_cleanup_failure_stays_in_ignored_planning_area(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".gitignore").write_text(".planning/\n")
    planning = repo / ".planning"
    planning.mkdir()
    target = repo / "unix/home/.config/mise"
    target.mkdir(parents=True)
    (target / "mise.lock").write_text("lockfile_version = 5\n")
    old_directory = target / "locks/npm-tool/1.0.0"
    old_directory.mkdir(parents=True)
    (old_directory / "aube-lock.yaml").write_text("old graph\n")
    (old_directory / "tracked-debris.txt").write_text("keep on cleanup failure\n")
    kept_directory = target / "locks/npm-kept/3.0.0"
    kept_directory.mkdir(parents=True)
    (kept_directory / "aube-lock.yaml").write_text("unrelated tracked graph\n")
    subprocess.run(
        ["git", "add", ".gitignore", "unix/home/.config/mise"], cwd=repo, check=True
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "seed",
        ],
        cwd=repo,
        check=True,
    )
    identity = old_directory.stat(follow_symlinks=False)
    manifest = sidecars._graph_manifest(old_directory)

    def fail_retired_cleanup(_directory_fd: int) -> None:
        raise OSError("injected retired graph cleanup failure")

    monkeypatch.setattr(sidecars, "_clear_directory_fd", fail_retired_cleanup)
    with pytest.warns(RuntimeWarning, match="replacement locks were published"):
        sidecars.prune_obsolete_sidecars(
            target,
            [("locks/npm-tool/1.0.0", identity.st_dev, identity.st_ino, manifest)],
        )

    retired = list(planning.glob("deps-bulk-retired-*"))
    assert len(retired) == 1
    retired_graph = retired[0] / "graph"
    assert retired_graph.joinpath("aube-lock.yaml").read_text() == "old graph\n"
    assert retired_graph.joinpath("tracked-debris.txt").read_text() == (
        "keep on cleanup failure\n"
    )
    assert (kept_directory / "aube-lock.yaml").read_text() == (
        "unrelated tracked graph\n"
    )
    relative = retired[0].relative_to(repo).as_posix()
    subprocess.run(["git", "check-ignore", "-q", relative], cwd=repo, check=True)
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert relative not in untracked.splitlines()
    changed = subprocess.run(
        ["git", "status", "--short"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    assert changed == [
        " D unix/home/.config/mise/locks/npm-tool/1.0.0/aube-lock.yaml",
        " D unix/home/.config/mise/locks/npm-tool/1.0.0/tracked-debris.txt",
    ]


def test_prune_does_not_remove_replacement_directory_after_identity_change(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    lock = target / "mise.lock"
    lock.write_text("lockfile_version = 5\n")
    old = target / "locks/npm-tool/1.0.0"
    old.mkdir(parents=True)
    (old / "aube-lock.yaml").write_text("old graph\n")

    identity = old.stat(follow_symlinks=False)
    manifest = sidecars._graph_manifest(old)
    shutil.rmtree(old)
    old.mkdir()
    (old / "owner.txt").write_text("replacement graph\n")

    with pytest.warns(RuntimeWarning, match="changed during trial and was preserved"):
        sidecars.prune_obsolete_sidecars(
            target,
            [("locks/npm-tool/1.0.0", identity.st_dev, identity.st_ino, manifest)],
        )

    assert (old / "owner.txt").read_text() == "replacement graph\n"


def test_prune_retains_legacy_identity_without_graph_manifest(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "mise.lock").write_text("lockfile_version = 5\n")
    old = target / "locks/npm-tool/1.0.0"
    old.mkdir(parents=True)
    (old / "aube-lock.yaml").write_text("original graph\n")
    identity = old.stat(follow_symlinks=False)

    with pytest.warns(
        RuntimeWarning, match="no captured graph manifest and was retained"
    ):
        sidecars.prune_obsolete_sidecars(
            target,
            [("locks/npm-tool/1.0.0", identity.st_dev, identity.st_ino)],
        )

    assert (old / "aube-lock.yaml").read_text() == "original graph\n"


def test_prune_restores_directory_replaced_between_check_and_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "mise.lock").write_text("lockfile_version = 5\n")
    old = target / "locks/npm-tool/1.0.0"
    old.mkdir(parents=True)
    (old / "aube-lock.yaml").write_text("original graph\n")
    identity = old.stat(follow_symlinks=False)
    manifest = sidecars._graph_manifest(old)
    original_rename = sidecars._rename_noreplace
    raced = False

    def replace_before_quarantine(source_fd, source, destination_fd, destination):
        nonlocal raced
        if source == "1.0.0" and not raced:
            shutil.rmtree(old)
            old.mkdir()
            (old / "owner.txt").write_text("replacement graph\n")
            raced = True
        return original_rename(source_fd, source, destination_fd, destination)

    monkeypatch.setattr(sidecars, "_rename_noreplace", replace_before_quarantine)
    sidecars.prune_obsolete_sidecars(
        target,
        [("locks/npm-tool/1.0.0", identity.st_dev, identity.st_ino, manifest)],
    )

    assert raced
    assert (old / "owner.txt").read_text() == "replacement graph\n"
    assert not list(target.glob("deps-bulk-retired-*/graph"))


def test_prune_retains_mismatched_quarantine_if_restore_destination_is_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "mise.lock").write_text("lockfile_version = 5\n")
    old = target / "locks/npm-tool/1.0.0"
    old.mkdir(parents=True)
    (old / "aube-lock.yaml").write_text("original graph\n")
    identity = old.stat(follow_symlinks=False)
    manifest = sidecars._graph_manifest(old)
    original_rename = sidecars._rename_noreplace
    raced = False

    def replace_and_occupy_restore(source_fd, source, destination_fd, destination):
        nonlocal raced
        if source == "1.0.0" and not raced:
            shutil.rmtree(old)
            old.mkdir()
            (old / "owner.txt").write_text("moved competing graph\n")
            raced = True
        elif source == "graph" and destination == "1.0.0" and raced:
            old.mkdir()
            (old / "owner.txt").write_text("new path owner\n")
        return original_rename(source_fd, source, destination_fd, destination)

    monkeypatch.setattr(sidecars, "_rename_noreplace", replace_and_occupy_restore)
    with pytest.warns(RuntimeWarning, match="cleanup failed"):
        sidecars.prune_obsolete_sidecars(
            target,
            [("locks/npm-tool/1.0.0", identity.st_dev, identity.st_ino, manifest)],
        )

    retired = list(target.glob("deps-bulk-retired-*"))
    assert raced
    assert len(retired) == 1
    assert (retired[0] / "graph/owner.txt").read_text() == "moved competing graph\n"
    assert (old / "owner.txt").read_text() == "new path owner\n"


def test_retired_cleanup_keeps_replacement_after_graph_fd_is_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "mise.lock").write_text("lockfile_version = 5\n")
    old = target / "locks/npm-tool/1.0.0"
    old.mkdir(parents=True)
    (old / "aube-lock.yaml").write_text("original graph\n")
    identity = old.stat(follow_symlinks=False)
    manifest = sidecars._graph_manifest(old)
    original_clear = sidecars._clear_directory_fd
    replaced = False

    def replace_quarantined_graph_after_open(directory_fd: int) -> None:
        nonlocal replaced
        if not replaced:
            graph = next(target.glob("deps-bulk-retired-*/graph"))
            aside = graph.with_name("original-graph")
            graph.rename(aside)
            graph.mkdir()
            (graph / "owner.txt").write_text("replacement graph\n")
            replaced = True
        original_clear(directory_fd)

    monkeypatch.setattr(
        sidecars, "_clear_directory_fd", replace_quarantined_graph_after_open
    )
    sidecars.prune_obsolete_sidecars(
        target,
        [("locks/npm-tool/1.0.0", identity.st_dev, identity.st_ino, manifest)],
    )

    quarantine = next(target.glob("deps-bulk-retired-*"))
    assert replaced
    assert (quarantine / "graph/owner.txt").read_text() == "replacement graph\n"
    assert list((quarantine / "original-graph").iterdir()) == []


def test_stage_cleanup_keeps_replacement_after_stage_identity_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    target.mkdir()
    scratch.mkdir()
    old_digest = _sidecar(target, "aube", "locks/npm-tool/1.0.0", "name: old\n")
    new_digest = _sidecar(scratch, "aube", "locks/npm-tool/1.1.0", "name: new\n")
    _locks(
        target,
        _entry("npm:tool", "1.0.0", "aube", "locks/npm-tool/1.0.0", old_digest),
    )
    _locks(
        scratch,
        _entry("npm:tool", "1.1.0", "aube", "locks/npm-tool/1.1.0", new_digest),
    )
    original_remove = sidecars._remove_empty_directory_at
    replaced = False

    def replace_stage_before_final_remove(
        parent_fd: int, name: str, identity: tuple[int, int]
    ) -> bool:
        nonlocal replaced
        if name.startswith(".deps-bulk-stage-") and not replaced:
            stage = next(target.glob("locks/npm-tool/.deps-bulk-stage-*"))
            aside = stage.with_name("stage-original")
            stage.rename(aside)
            stage.mkdir()
            (stage / "owner.txt").write_text("replacement stage\n")
            replaced = True
        return original_remove(parent_fd, name, identity)

    monkeypatch.setattr(
        sidecars, "_remove_empty_directory_at", replace_stage_before_final_remove
    )
    sidecars.publish_sidecars(target, scratch, {"npm:tool"})

    replacement = target / "locks/npm-tool"
    assert replaced
    stage = next(replacement.glob(".deps-bulk-stage-*"))
    assert (stage / "owner.txt").read_text() == "replacement stage\n"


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
            "backend": "npm:openwiki",
            "kind": "aube",
            "path": relative,
            "version": "0.9.0",
            "digest": digest,
            "lock": "mise.lock",
        }
    ]


def test_env_lock_sidecars_live_under_their_lock_directory(tmp_path: Path) -> None:
    """mise lock puts an env lock's sidecars at locks/mise.<env>/<tool>/<version>."""
    config = tmp_path / "config"
    config.mkdir()
    relative = "locks/mise.container/npm-tool/1.0.0~a6f29761"
    digest = _sidecar(config, "aube", relative, "name: tool\n")
    (config / "mise.container.lock").write_text(
        _entry("npm:tool", "1.0.0", "aube", relative, digest), encoding="utf-8"
    )

    refs = sidecars._lock_refs(config)

    assert [(r["path"], r["lock"]) for r in refs] == [(relative, "mise.container.lock")]

    # The env directory must name the lock that records it, and mise.lock keeps the flat layout.
    (config / "mise.container.lock").write_text(
        _entry("npm:tool", "1.0.0", "aube", "locks/mise.other/npm-tool/1.0.0", digest),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="must name a version directory"):
        sidecars._lock_refs(config)
    (config / "mise.container.lock").unlink()
    _locks(config, _entry("npm:tool", "1.0.0", "aube", relative, digest))
    with pytest.raises(ValueError, match="must name a version directory"):
        sidecars._lock_refs(config)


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
    assert (target / new_dir / "aube-lock.yaml").read_text().endswith("name: new npm\n")


def test_publish_rejects_unselected_owner_of_changed_shared_sidecar(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    shared = "locks/npm-selected/1.0.0"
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

    assert (
        (target / shared / "aube-lock.yaml").read_text().endswith("name: shared old\n")
    )


@pytest.mark.parametrize("kind", ["aube", "uv"])
def test_publish_rejects_same_version_sidecar_for_a_different_package(
    tmp_path: Path, kind: str
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    tool = "npm:alpha" if kind == "aube" else "pypi:alpha"
    relative = f"locks/{'npm' if kind == 'aube' else 'pypi'}-alpha/1.0.0"
    _sidecar(
        config,
        kind,
        relative,
        'name = "foreign graph"\n' if kind == "uv" else "name: foreign graph\n",
    )
    directory = config / relative
    if kind == "aube":
        (directory / "package.json").write_text(
            '{"name":"mise-npm-install","dependencies":{"beta":"1.0.0"}}\n'
        )
        graph = directory / "aube-lock.yaml"
    else:
        (directory / "pyproject.toml").write_text(
            '[project]\nname = "mise-pypi-tool-environment"\n'
            'dependencies = ["beta==1.0.0"]\n'
        )
        graph = directory / "uv.lock"
        graph.write_text('[[package]]\nname = "beta"\nversion = "1.0.0"\n')
    digest = "sha256:" + hashlib.sha256(graph.read_bytes()).hexdigest()
    _locks(config, _entry(tool, "1.0.0", kind, relative, digest))

    with pytest.raises(ValueError, match="manifest identity does not match"):
        sidecars._verify_sidecar(config, sidecars._lock_refs(config)[0])


@pytest.mark.parametrize("kind", ["aube", "uv"])
def test_sidecar_lock_must_bind_selected_package_as_root_dependency(
    tmp_path: Path, kind: str
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    tool = "npm:alpha" if kind == "aube" else "pypi:alpha"
    relative = f"locks/{'npm' if kind == 'aube' else 'pypi'}-alpha/1.0.0"
    _sidecar(config, kind, relative, "")
    directory = config / relative
    if kind == "aube":
        (directory / "aube-lock.yaml").write_text(
            "importers:\n"
            "  .:\n"
            "    dependencies:\n"
            "      beta:\n"
            "        specifier: 1.0.0\n"
            "        version: 1.0.0\n",
            encoding="utf-8",
        )
        graph = directory / "aube-lock.yaml"
    else:
        (directory / "uv.lock").write_text(
            "version = 1\nrevision = 5\n"
            '\n[[package]]\nname = "mise-pypi-tool-environment"\n'
            'version = "0.0.0"\nsource = { virtual = "." }\n'
            'dependencies = [{ name = "beta" }]\n'
            "\n[package.metadata]\n"
            'requires-dist = [{ name = "beta", specifier = "==1.0.0" }]\n'
            '\n[[package]]\nname = "alpha"\nversion = "1.0.0"\n',
            encoding="utf-8",
        )
        graph = directory / "uv.lock"
    digest = "sha256:" + hashlib.sha256(graph.read_bytes()).hexdigest()
    _locks(config, _entry(tool, "1.0.0", kind, relative, digest))

    with pytest.raises(ValueError, match="root dependency"):
        sidecars._verify_sidecar(config, sidecars._lock_refs(config)[0])


def test_aube_dependency_in_later_top_level_section_is_not_root_dependency(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    relative = "locks/npm-alpha/1.0.0"
    _sidecar(config, "aube", relative, "")
    graph = config / relative / "aube-lock.yaml"
    graph.write_text(
        "importers:\n"
        "  .: {}\n"
        "metadata:\n"
        "    dependencies:\n"
        "      alpha:\n"
        "        specifier: 1.0.0\n"
        "        version: 1.0.0\n",
        encoding="utf-8",
    )
    digest = "sha256:" + hashlib.sha256(graph.read_bytes()).hexdigest()
    _locks(config, _entry("npm:alpha", "1.0.0", "aube", relative, digest))

    with pytest.raises(ValueError, match="root dependency does not match"):
        sidecars._verify_sidecar(config, sidecars._lock_refs(config)[0])


def test_aube_root_edge_must_resolve_to_package_and_snapshot_records(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    relative = "locks/npm-tool/1.2.0"
    _sidecar(config, "aube", relative, "")
    graph = config / relative / "aube-lock.yaml"
    graph.write_text(
        "importers:\n"
        "  .:\n"
        "    dependencies:\n"
        "      tool:\n"
        "        specifier: 1.2.0\n"
        "        version: 1.2.0\n"
        "packages:\n"
        "  unrelated@1.2.0:\n"
        "    resolution: {integrity: sha512-fixture}\n"
        "snapshots:\n"
        "  unrelated@1.2.0: {}\n",
        encoding="utf-8",
    )
    digest = "sha256:" + hashlib.sha256(graph.read_bytes()).hexdigest()
    _locks(config, _entry("npm:tool", "1.2.0", "aube", relative, digest))

    with pytest.raises(ValueError, match="package and snapshot records"):
        sidecars._verify_sidecar(config, sidecars._lock_refs(config)[0])


@pytest.mark.parametrize(
    ("edge_version", "edge_source", "message"),
    [
        ("0.9.0", '{ registry = "https://pypi.org/simple/" }', "resolves to"),
        (
            "1.2.0",
            '{ registry = "https://invalid.example/simple/" }',
            "edge does not uniquely resolve",
        ),
    ],
)
def test_uv_root_edge_must_match_resolved_version_and_source(
    tmp_path: Path,
    edge_version: str,
    edge_source: str,
    message: str,
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    relative = "locks/pypi-tool/1.2.0"
    _sidecar(config, "uv", relative, "")
    directory = config / relative
    (directory / "uv.lock").write_text(
        "version = 1\nrevision = 5\n"
        '\n[[package]]\nname = "mise-pypi-tool-environment"\n'
        'version = "0.0.0"\nsource = { virtual = "." }\n'
        f'dependencies = [{{ name = "tool", version = "{edge_version}", '
        f"source = {edge_source} }}]\n"
        "\n[package.metadata]\n"
        'requires-dist = [{ name = "tool", specifier = "==1.2.0" }]\n'
        '\n[[package]]\nname = "tool"\nversion = "1.2.0"\n'
        'source = { registry = "https://pypi.org/simple/" }\n'
        '\n[[package]]\nname = "tool"\nversion = "0.9.0"\n'
        'source = { registry = "https://pypi.org/simple/" }\n',
        encoding="utf-8",
    )
    graph = directory / "uv.lock"
    digest = "sha256:" + hashlib.sha256(graph.read_bytes()).hexdigest()
    _locks(config, _entry("pypi:tool", "1.2.0", "uv", relative, digest))

    with pytest.raises(ValueError, match=message):
        sidecars._verify_sidecar(config, sidecars._lock_refs(config)[0])


@pytest.mark.parametrize(
    ("edge", "expect_ambiguous"),
    [
        ('{ name = "tool" }', True),
        (
            '{ name = "tool", version = "1.2.0", '
            'source = { registry = "https://pypi.org/simple/" } }',
            False,
        ),
    ],
)
def test_uv_sidecar_resolves_edge_identity_before_selected_version(
    tmp_path: Path, edge: str, expect_ambiguous: bool
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    relative = "locks/pypi-tool/1.2.0"
    _sidecar(config, "uv", relative, "")
    directory = config / relative
    (directory / "uv.lock").write_text(
        "version = 1\nrevision = 5\n"
        '\n[[package]]\nname = "mise-pypi-tool-environment"\n'
        'version = "0.0.0"\nsource = { virtual = "." }\n'
        f"dependencies = [{edge}]\n"
        "\n[package.metadata]\n"
        'requires-dist = [{ name = "tool", specifier = "==1.2.0" }]\n'
        '\n[[package]]\nname = "tool"\nversion = "0.9.0"\n'
        'source = { registry = "https://pypi.org/simple/" }\n'
        '\n[[package]]\nname = "tool"\nversion = "1.2.0"\n'
        'source = { registry = "https://pypi.org/simple/" }\n',
        encoding="utf-8",
    )
    graph = directory / "uv.lock"
    digest = "sha256:" + hashlib.sha256(graph.read_bytes()).hexdigest()
    _locks(config, _entry("pypi:tool", "1.2.0", "uv", relative, digest))

    if expect_ambiguous:
        with pytest.raises(ValueError, match="edge does not uniquely resolve"):
            sidecars._verify_sidecar(config, sidecars._lock_refs(config)[0])
    else:
        sidecars._verify_sidecar(config, sidecars._lock_refs(config)[0])


@pytest.mark.parametrize(
    "qualifier",
    [
        "marker = \"sys_platform == 'linux'\"",
        "marker = \"sys_platform == 'darwin'\"",
        "marker = \"sys_platform == 'win32'\"",
        'extras = ["security"]',
    ],
)
def test_uv_sidecar_rejects_matching_conditional_or_extra_edges(
    tmp_path: Path, qualifier: str
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    relative = "locks/pypi-tool/1.2.0"
    _sidecar(config, "uv", relative, "")
    directory = config / relative
    (directory / "uv.lock").write_text(
        "version = 1\nrevision = 5\n"
        '\n[[package]]\nname = "mise-pypi-tool-environment"\n'
        'version = "0.0.0"\nsource = { virtual = "." }\n'
        f'dependencies = [{{ name = "tool", {qualifier} }}]\n'
        "\n[package.metadata]\n"
        f'requires-dist = [{{ name = "tool", specifier = "==1.2.0", {qualifier} }}]\n'
        '\n[[package]]\nname = "tool"\nversion = "1.2.0"\n'
        'source = { registry = "https://pypi.org/simple/" }\n',
        encoding="utf-8",
    )
    graph = directory / "uv.lock"
    digest = "sha256:" + hashlib.sha256(graph.read_bytes()).hexdigest()
    _locks(config, _entry("pypi:tool", "1.2.0", "uv", relative, digest))

    with pytest.raises(ValueError, match="root dependency does not match"):
        sidecars._verify_sidecar(config, sidecars._lock_refs(config)[0])


@pytest.mark.parametrize(
    "requirement",
    ["tool[security]==1.2.0", "tool==1.2.0; sys_platform == 'linux'"],
)
def test_uv_sidecar_manifest_requires_plain_unconditional_pin(
    tmp_path: Path, requirement: str
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    relative = "locks/pypi-tool/1.2.0"
    _sidecar(config, "uv", relative, "")
    manifest = config / relative / "pyproject.toml"
    manifest.write_text(
        '[project]\nname = "mise-pypi-tool-environment"\n'
        f'dependencies = ["{requirement}"]\n',
        encoding="utf-8",
    )
    _locks(
        config,
        _entry(
            "pypi:tool",
            "1.2.0",
            "uv",
            relative,
            "sha256:"
            + hashlib.sha256((config / relative / "uv.lock").read_bytes()).hexdigest(),
        ),
    )

    with pytest.raises(ValueError, match="manifest identity does not match"):
        sidecars._verify_sidecar(config, sidecars._lock_refs(config)[0])
