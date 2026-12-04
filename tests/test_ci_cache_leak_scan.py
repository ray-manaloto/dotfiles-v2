"""The one-time GHCR layer-cache leak scan fails closed and never prints secret values."""

from __future__ import annotations

import argparse
import gzip
import io
import json
import shutil
import tarfile
from pathlib import Path
from typing import Any

import pytest
from tasks_py_loader import load_module

scan_mod = load_module("ci_cache_leak_scan")

ROOT = Path(__file__).resolve().parents[1]
# Built from pieces so the repository's own leak scan never sees a literal key.
FAKE_KEY = "ghp_" + "Zq8Lr2Vx9Nc4Tb7Hm1Kd6Wy3Pa5Se0Jf" + "Ug2X"
PRIVATE = "/home/" + "owner-not-real/"


def layer(files: dict[str, bytes], *, extra: tuple[tarfile.TarInfo, ...] = ()) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for info in extra:
            tar.addfile(info)
    return gzip.compress(raw.getvalue())


def test_parse_ref_and_patterns() -> None:
    assert scan_mod.parse_ref("ghcr.io/o/r-cache:image-amd64") == (
        "ghcr.io",
        "o/r-cache",
        "image-amd64",
    )
    with pytest.raises(scan_mod.ScanError):
        scan_mod.parse_ref("ghcr.io/o/r-cache")
    # Short values would match ordinary text and are dropped.
    assert scan_mod.private_patterns("short\n" + PRIVATE + "\n\n") == [PRIVATE.encode()]


def test_layer_descriptors_reads_image_manifests_and_indexes() -> None:
    blob = {
        "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
        "digest": "sha256:aa",
    }
    config = {
        "mediaType": "application/vnd.buildkit.cacheconfig.v0",
        "digest": "sha256:bb",
    }
    assert scan_mod.layer_descriptors({"layers": [blob]}) == [blob]
    assert scan_mod.layer_descriptors({"manifests": [blob, config]}) == [blob]
    with pytest.raises(scan_mod.ScanError):
        scan_mod.layer_descriptors({"manifests": [config]})


def test_extract_layer_flags_private_paths_and_skips_unsafe_members(
    tmp_path: Path,
) -> None:
    link = tarfile.TarInfo("etc/link")
    link.type = tarfile.SYMTYPE
    link.linkname = "/etc/passwd"
    data = layer(
        {
            "opt/tool/config": b"cache_dir=" + PRIVATE.encode() + b"x\n",
            "usr/lib/vendor.so": b"\x00built at /Users/vendor-dev/src\x00",
            "usr/lib/ci.so": b"\x00/Users/runner/work\x00",
            "../escape": b"nope",
            "etc/.wh.removed": b"",
        },
        extra=(link,),
    )
    files, hits = scan_mod.extract_layer(
        gzip.GzipFile(fileobj=io.BytesIO(data)), tmp_path, [PRIVATE.encode()]
    )
    assert files == 3
    assert hits == {"private": ["opt/tool/config"], "mac-home": ["usr/lib/vendor.so"]}
    assert not (tmp_path.parent / "escape").exists()
    assert not (tmp_path / "etc" / "link").exists()


def _fake_registry(monkeypatch: pytest.MonkeyPatch, blobs: dict[str, bytes]) -> None:
    layers = [
        {
            "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
            "digest": digest,
            "size": len(data),
        }
        for digest, data in blobs.items()
    ]

    def fake_open(url: str, _headers: dict[str, str]) -> Any:
        if "/token?" in url:
            return io.BytesIO(json.dumps({"token": "t"}).encode())
        if "/manifests/" in url:
            return io.BytesIO(json.dumps({"layers": layers}).encode())
        return io.BytesIO(blobs[url.rsplit("/", 1)[1]])

    monkeypatch.setattr(scan_mod, "_open", fake_open)


def _args(tmp_path: Path) -> argparse.Namespace:
    binary = shutil.which("betterleaks")
    if binary is None:
        pytest.skip("betterleaks is not on PATH")
    return argparse.Namespace(
        ref="ghcr.io/o/r-cache:image-amd64",
        workdir=str(tmp_path / "work"),
        betterleaks=binary,
        config=str(ROOT / ".betterleaks.toml"),
        summary=str(tmp_path / "summary.md"),
    )


def test_scan_fails_closed_on_a_secret_and_never_prints_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("IMAGE_CACHE_PRIVATE_PATTERNS", PRIVATE)
    _fake_registry(
        monkeypatch,
        {
            "sha256:" + "1" * 64: layer({"etc/clean.txt": b"hello\n"}),
            "sha256:" + "2" * 64: layer(
                {"home/dev/.config/token.env": f"GITHUB_TOKEN={FAKE_KEY}\n".encode()}
            ),
        },
    )
    assert scan_mod.scan(_args(tmp_path)) == 1
    out = capsys.readouterr().out
    assert "FAIL" in out and "home/dev/.config/token.env" in out
    assert FAKE_KEY not in out
    assert FAKE_KEY not in (tmp_path / "summary.md").read_text(encoding="utf-8")
    # Each layer's extraction is removed after its scan.
    assert not list((tmp_path / "work").glob("layer-*"))


def test_scan_passes_clean_layers_and_refuses_without_private_patterns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_registry(
        monkeypatch, {"sha256:" + "3" * 64: layer({"etc/clean.txt": b"hello\n"})}
    )
    monkeypatch.setenv("IMAGE_CACHE_PRIVATE_PATTERNS", PRIVATE)
    assert scan_mod.scan(_args(tmp_path)) == 0
    assert "PASS" in capsys.readouterr().out
    monkeypatch.setenv("IMAGE_CACHE_PRIVATE_PATTERNS", "")
    assert scan_mod.scan(_args(tmp_path)) == 1
    assert "IMAGE_CACHE_PRIVATE_PATTERNS is unset" in capsys.readouterr().err
