from __future__ import annotations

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

    assert "before_bytes=8 after_bytes=0" in result.stdout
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

    assert "before_bytes=13 after_bytes=8" in result.stdout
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
