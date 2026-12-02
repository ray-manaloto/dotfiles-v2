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

    result = subprocess.run(
        ["bash", str(SCRIPT), "mise", str(root), "1048576"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "before_bytes=0 after_bytes=0" in result.stdout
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
