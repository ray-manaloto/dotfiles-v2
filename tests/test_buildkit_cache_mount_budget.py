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
    (cas / "blobs/.building-interrupted").touch()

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
