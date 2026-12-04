from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github/scripts/buildkit-cache-mount-budget.sh"


def _require_gnu_find():
    result = subprocess.run(
        ["find", ".", "-maxdepth", "0", "-printf", "%p\n"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.skip("cache budget helper uses GNU find in its Ubuntu build container")


def test_mise_empty_blob_store_drops_stale_indexes(tmp_path: Path):
    _require_gnu_find()
    root = tmp_path / "root"
    cas = root / "opt/mise/cache/downloads-cas"
    (cas / "pins/sha256").mkdir(parents=True)
    (cas / "urls").mkdir()
    (cas / "pins.lock").touch()
    (cas / "pins/sha256/abc.json").write_text("{}", encoding="utf-8")
    (cas / "urls/request.json").write_text("{}", encoding="utf-8")
    interrupted = cas / "blobs/.building-interrupted"
    interrupted.mkdir(parents=True)
    (interrupted / "partial").write_text("part", encoding="utf-8")

    result = subprocess.run(
        ["bash", str(SCRIPT), "mise", str(root), "1048576"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "before_bytes=4 after_bytes=0" in result.stdout
    assert not list((cas / "blobs").iterdir())
    assert not list((cas / "pins").rglob("*.json"))
    assert not list((cas / "urls").rglob("*.json"))
    # The root lock file is not part of the paths actions/cache archives.
    assert (cas / "pins.lock").exists()


def test_mise_hash_directory_blob_keeps_indexes_and_discards_staging(tmp_path: Path):
    _require_gnu_find()
    root = tmp_path / "root"
    cas = root / "opt/mise/cache/downloads-cas"
    pins = cas / "pins/sha256"
    urls = cas / "urls"
    blob = cas / "blobs" / ("a" * 64)
    staging = cas / "blobs/.building-interrupted"
    pins.mkdir(parents=True)
    urls.mkdir()
    blob.mkdir(parents=True)
    staging.mkdir()
    (pins / "abc.json").write_text("{}", encoding="utf-8")
    (urls / "request.json").write_text("{}", encoding="utf-8")
    (blob / "tool.tar").write_text("blob", encoding="utf-8")
    (staging / "tool.tar").write_text("stage", encoding="utf-8")

    result = subprocess.run(
        ["bash", str(SCRIPT), "mise", str(root), "1048576"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "before_bytes=8 after_bytes=8" in result.stdout
    assert (blob / "tool.tar").exists()
    assert (pins / "abc.json").exists()
    assert (urls / "request.json").exists()
    assert not staging.exists()


def test_uv_empty_archive_bucket_ignores_cache_metadata(tmp_path: Path):
    _require_gnu_find()
    root = tmp_path / "root"
    cache = root / "home/dev/.cache/uv"
    cache.mkdir(parents=True)
    (cache / "CACHEDIR.TAG").touch()
    (cache / ".gitignore").touch()

    result = subprocess.run(
        ["bash", str(SCRIPT), "uv", str(root), "1048576"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "before_bytes=0 after_bytes=0" in result.stdout
    assert not list((cache / "archive-v0").rglob("*"))


def test_uv_cache_requires_archive_and_wheel_record(tmp_path: Path):
    _require_gnu_find()
    root = tmp_path / "root"
    cache = root / "home/dev/.cache/uv"
    archive = cache / "archive-v0/pkg"
    wheel_index = cache / "wheels-v8/pypi/example"
    archive.mkdir(parents=True)
    wheel_index.mkdir(parents=True)
    (archive / "wheel.py").write_text("wheel", encoding="utf-8")
    (wheel_index / "example.whl.http").write_text("pointer", encoding="utf-8")
    (cache / "wheels-v8/pypi/example/example.lock").touch()

    result = subprocess.run(
        ["bash", str(SCRIPT), "uv", str(root), "1048576"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "after_bytes=12" in result.stdout
    assert (archive / "wheel.py").exists()
    assert (wheel_index / "example.whl.http").exists()
    assert (wheel_index / "example.lock").exists()


def test_uv_archive_without_pointer_is_not_cached(tmp_path: Path):
    _require_gnu_find()
    root = tmp_path / "root"
    cache = root / "home/dev/.cache/uv"
    archive = cache / "archive-v0/pkg"
    archive.mkdir(parents=True)
    (archive / "wheel.py").write_text("orphan", encoding="utf-8")

    result = subprocess.run(
        ["bash", str(SCRIPT), "uv", str(root), "1048576"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "before_bytes=6 after_bytes=0" in result.stdout
    assert not list((cache / "archive-v0").rglob("*"))


def test_uv_pointer_without_archive_is_not_cached(tmp_path: Path):
    _require_gnu_find()
    root = tmp_path / "root"
    cache = root / "home/dev/.cache/uv"
    pointer = cache / "wheels-v8/pypi/example/example.whl.http"
    pointer.parent.mkdir(parents=True)
    pointer.write_text("stale", encoding="utf-8")

    result = subprocess.run(
        ["bash", str(SCRIPT), "uv", str(root), "1048576"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "before_bytes=5 after_bytes=0" in result.stdout
    assert not list(cache.rglob("*.http"))


def test_mise_over_budget_discards_store_and_still_exits_zero(tmp_path: Path):
    _require_gnu_find()
    root = tmp_path / "root"
    cas = root / "opt/mise/cache/downloads-cas"
    blob = cas / "blobs" / ("b" * 64)
    (cas / "pins/sha256").mkdir(parents=True)
    blob.mkdir(parents=True)
    (cas / "pins/sha256/abc.json").write_text("{}", encoding="utf-8")
    (blob / "big.tar").write_bytes(b"x" * 2000)

    result = subprocess.run(
        ["bash", str(SCRIPT), "mise", str(root), "1000"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "store discarded" in result.stderr
    assert "after_bytes=0" in result.stdout


def test_budget_rejects_zero_padded_octal(tmp_path: Path):
    result = subprocess.run(
        ["bash", str(SCRIPT), "apt-main", str(tmp_path), "010"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    assert "budget must be bytes" in result.stderr


def test_apt_lists_over_budget_drops_indexes_but_keeps_lock_and_partial(tmp_path: Path):
    _require_gnu_find()
    root = tmp_path / "root"
    lists = root / "var/lib/apt/lists"
    (lists / "partial").mkdir(parents=True)
    (lists / "lock").touch()
    (lists / "snapshot.ubuntu.com_Packages.lz4").write_bytes(b"x" * 2000)

    result = subprocess.run(
        ["bash", str(SCRIPT), "apt-lists", str(root), "1000"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "store discarded" in result.stderr
    assert "after_bytes=0" in result.stdout
    assert (lists / "lock").exists() and (lists / "partial").is_dir()
    assert not list(lists.glob("*_*"))


def test_apt_archives_over_budget_keep_newest_files_that_fit(tmp_path: Path):
    _require_gnu_find()
    root = tmp_path / "root"
    archives = root / "var/cache/apt/archives"
    archives.mkdir(parents=True)
    for index, size in enumerate((100, 100, 300, 100, 100)):
        deb = archives / f"p{index}.deb"
        deb.write_bytes(b"x" * size)
        # Higher index is newer.
        os.utime(deb, (1_000_000 + index, 1_000_000 + index))

    result = subprocess.run(
        ["bash", str(SCRIPT), "apt-main", str(root), "250"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "before_bytes=700 after_bytes=200" in result.stdout
    assert sorted(path.name for path in archives.glob("*.deb")) == ["p3.deb", "p4.deb"]
