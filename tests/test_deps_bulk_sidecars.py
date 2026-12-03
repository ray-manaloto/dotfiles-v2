"""Offline safety tests for publishing selected mise lock sidecars."""

from __future__ import annotations

import hashlib
import json
import shutil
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
            f"        version: {version}\n\n" + payload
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

    obsolete, _created = sidecars.publish_sidecars(
        target, scratch, {"npm:tool", "pypi:tool"}
    )

    assert (target / npm_old).exists()
    assert (target / py_old).exists()
    assert (target / npm_new / "aube-lock.yaml").read_text().endswith("name: new npm\n")
    shutil.copyfile(scratch / "mise.lock", target / "mise.lock")
    recovery = sidecars.cleanup_old_sidecars(target, obsolete)
    assert not (target / npm_old).exists()
    assert not (target / py_old).exists()
    assert (target / npm_new / "aube-lock.yaml").read_text().endswith("name: new npm\n")
    assert (
        (target / py_new / "uv.lock")
        .read_text()
        .startswith('version = 1\nname = "new py"\n')
    )
    sidecars.finalize_retired_sidecars(recovery)
    assert (target / keep_dir / "aube-lock.yaml").read_text().endswith("name: kept\n")
    assert not list(target.glob("deps-bulk-staged-*"))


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

    obsolete, _created = sidecars.publish_sidecars(target, scratch, {"pypi:ruff"})

    assert (target / py_old).exists()
    assert (target / py_new / "uv.lock").exists()
    shutil.copyfile(scratch / "mise.lock", target / "mise.lock")
    recovery = sidecars.cleanup_old_sidecars(target, obsolete)
    assert not (target / py_old).exists()
    lock_text = (target / "mise.lock").read_text()
    assert f'version = "{commit}"' in lock_text
    assert f'specifiers = ["{commit}"]' in lock_text
    sidecars.finalize_retired_sidecars(recovery)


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

    monkeypatch.setattr(sidecars, "_copy_directory", record_copy)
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

    monkeypatch.setattr(sidecars, "_copy_directory", fail_copy)

    obsolete, created = sidecars.publish_sidecars(target, scratch, {"npm:tool"})

    assert target_digest == scratch_digest
    assert obsolete == [npm_old]
    assert created == []
    assert (target / npm_new / "aube-lock.yaml").read_bytes() == before


def test_publish_rolls_back_partially_copied_new_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
    original = sidecars._copy_directory
    calls = 0

    def fail_after_copy(source: Path, destination: Path) -> None:
        nonlocal calls
        calls += 1
        original(source, destination)
        if calls == 2:
            raise OSError("copy failed")

    monkeypatch.setattr(sidecars, "_copy_directory", fail_after_copy)
    with pytest.raises(OSError, match="copy failed"):
        sidecars.publish_sidecars(target, scratch, {"npm:tool", "pypi:tool"})

    assert (target / npm_old).exists()
    assert (target / py_old).exists()
    assert not (target / npm_new).exists()
    assert not (target / py_new).exists()


def test_publish_does_not_delete_racing_unowned_sidecar_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    npm_old, _, _ = _seed_old(target, scratch)
    npm_new = "locks/npm-tool/1.1.0"
    digest = _sidecar(scratch, "aube", npm_new, "name: new npm\n")
    _locks(scratch, _entry("npm:tool", "1.1.0", "aube", npm_new, digest))
    original = sidecars._copy_directory
    raced = False

    def create_racing_destination(source: Path, destination: Path) -> None:
        nonlocal raced
        original(source, destination)
        if not raced:
            external = target / npm_new
            external.mkdir(parents=True)
            (external / "owner.txt").write_text("other writer\n")
            raced = True

    monkeypatch.setattr(sidecars, "_copy_directory", create_racing_destination)
    with pytest.raises(FileExistsError):
        sidecars.publish_sidecars(target, scratch, {"npm:tool"})

    assert raced
    assert (target / npm_old / "aube-lock.yaml").read_text().endswith("name: old npm\n")
    assert (target / npm_new / "owner.txt").read_text() == "other writer\n"


def test_publish_rollback_keeps_replaced_sidecar_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    npm_old, _, _ = _seed_old(target, scratch)
    npm_new = "locks/npm-tool/1.1.0"
    digest = _sidecar(scratch, "aube", npm_new, "name: new npm\n")
    _locks(scratch, _entry("npm:tool", "1.1.0", "aube", npm_new, digest))
    original = sidecars._copy_directory
    calls = 0

    def replace_owned_destination(source: Path, destination: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            shutil.rmtree(destination)
            destination.mkdir()
            (destination / "owner.txt").write_text("replacement writer\n")
            raise OSError("injected publication failure")
        original(source, destination)

    monkeypatch.setattr(sidecars, "_copy_directory", replace_owned_destination)
    owned_directories: list[tuple[str, int, int]] = []
    with pytest.raises(OSError, match="injected publication failure"):
        sidecars.publish_sidecars(
            target,
            scratch,
            {"npm:tool"},
            owned_directories=owned_directories,
        )

    assert owned_directories and owned_directories[0][0] == npm_new
    sidecars.discard_staged_sidecars(target, owned_directories)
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
    owned_directories: list[tuple[str, int, int]] = []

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
    original_rmtree = shutil.rmtree

    def fail_retired_cleanup(path: str | Path) -> None:
        if Path(path).parent == planning:
            raise OSError("injected retired graph cleanup failure")
        original_rmtree(path)

    monkeypatch.setattr(shutil, "rmtree", fail_retired_cleanup)
    with pytest.warns(RuntimeWarning, match="replacement locks were published"):
        recovery = sidecars.cleanup_old_sidecars(target, ["locks/npm-tool/1.0.0"])

    retired = list(planning.glob("deps-bulk-retired-*"))
    assert len(retired) == 1
    assert len(list(retired[0].iterdir())) == 1
    assert next(retired[0].iterdir()).joinpath("aube-lock.yaml").read_text() == (
        "old graph\n"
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
    monkeypatch.setattr(shutil, "rmtree", original_rmtree)
    sidecars.finalize_retired_sidecars(recovery)


def test_retired_graph_recovery_copy_lives_until_explicit_finalization(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    lock = target / "mise.lock"
    lock.write_text("lockfile_version = 5\n")
    old = target / "locks/npm-tool/1.0.0"
    old.mkdir(parents=True)
    (old / "aube-lock.yaml").write_text("old graph\n")

    recovery = sidecars.cleanup_old_sidecars(target, ["locks/npm-tool/1.0.0"])

    assert recovery is not None and recovery.is_dir()
    assert not old.exists()
    backups = list(recovery.iterdir())
    assert len(backups) == 1
    assert (backups[0] / "aube-lock.yaml").read_text() == "old graph\n"

    sidecars.finalize_retired_sidecars(recovery)
    assert not recovery.exists()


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

    with pytest.raises(ValueError, match="root dependency does not match"):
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
