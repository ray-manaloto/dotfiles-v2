"""The one-time GHCR layer-cache leak scan fails closed and never prints secret values."""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import io
import json
import shutil
import subprocess
import tarfile
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
from tasks_py_loader import load_module

scan_mod = load_module("ci_cache_leak_scan")

ROOT = Path(__file__).resolve().parents[1]
# Built from pieces so the repository's own leak scan never sees a literal key.
FAKE_KEY = "ghp_" + "Zq8Lr2Vx9Nc4Tb7Hm1Kd6Wy3Pa5Se0Jf" + "Ug2X"
PRIVATE = "/home/" + "owner-not-real/"


def layer(
    files: dict[str, bytes] | list[tuple[str, bytes]],
    *,
    extra: tuple[tarfile.TarInfo, ...] = (),
) -> bytes:
    raw = io.BytesIO()
    entries = files.items() if isinstance(files, dict) else files
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, data in entries:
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
    assert hits == {
        "private": ["opt/tool/config"],
        "mac-home": ["usr/lib/vendor.so"],
    }
    assert not (tmp_path.parent / "escape").exists()
    assert not list(tmp_path.glob("*/etc/link"))


def test_private_names_and_link_targets_are_flagged_and_redacted(
    tmp_path: Path,
) -> None:
    link = tarfile.TarInfo("etc/home")
    link.type = tarfile.SYMTYPE
    link.linkname = PRIVATE + "cfg"
    data = layer({PRIVATE.lstrip("/") + "notes.txt": b"clean\n"}, extra=(link,))
    _, hits = scan_mod.extract_layer(
        gzip.GzipFile(fileobj=io.BytesIO(data)), tmp_path, [PRIVATE.encode()]
    )
    assert hits["private"] == [
        "member #0 (name redacted: holds a private pattern)",
        "etc/home",
    ]
    assert all(PRIVATE not in label for label in hits["private"])


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _fake_registry(
    monkeypatch: pytest.MonkeyPatch,
    blobs: list[bytes],
    *,
    config: bytes = b'{"layers": []}',
    served: dict[str, bytes] | None = None,
) -> None:
    layers = [
        {
            "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
            "digest": _digest(data),
            "size": len(data),
        }
        for data in blobs
    ]
    manifest = {
        "config": {
            "mediaType": "application/vnd.buildkit.cacheconfig.v0",
            "digest": _digest(config),
            "size": len(config),
        },
        "layers": layers,
    }
    store = {_digest(data): data for data in [*blobs, config]}
    store.update(served or {})

    def fake_open(url: str, _headers: dict[str, str]) -> Any:
        if "/token?" in url:
            return io.BytesIO(json.dumps({"token": "t"}).encode())
        if "/manifests/" in url:
            return io.BytesIO(json.dumps(manifest).encode())
        return io.BytesIO(store[url.rsplit("/", 1)[1]])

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
        [
            layer({"etc/clean.txt": b"hello\n"}),
            layer(
                {"home/dev/.config/token.env": f"GITHUB_TOKEN={FAKE_KEY}\n".encode()}
            ),
        ],
    )
    assert scan_mod.scan(_args(tmp_path)) == 1
    out = capsys.readouterr().out
    assert "FAIL" in out and "home/dev/.config/token.env" in out
    assert FAKE_KEY not in out
    assert FAKE_KEY not in (tmp_path / "summary.md").read_text(encoding="utf-8")
    # Each layer's extraction is removed after its scan.
    assert not list((tmp_path / "work").glob("layer-*"))


def test_scan_passes_clean_layers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_registry(monkeypatch, [layer({"etc/clean.txt": b"hello\n"})])
    monkeypatch.setenv("IMAGE_CACHE_PRIVATE_PATTERNS", PRIVATE)
    assert scan_mod.scan(_args(tmp_path)) == 0
    assert "PASS" in capsys.readouterr().out


def test_missing_dispatch_export_never_falls_back_to_a_shared_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    args = _args(tmp_path)
    args.ref += "-123-2"
    monkeypatch.setenv("IMAGE_CACHE_PRIVATE_PATTERNS", PRIVATE)
    _fake_registry(monkeypatch, [layer({"etc/clean.txt": b"hello\n"})])
    shared = scan_mod._open

    def open_manifest(url, headers):
        if url.endswith("/manifests/image-amd64-123-2"):
            raise urllib.error.HTTPError(url, 404, "missing", Message(), None)
        return shared(url, headers)

    monkeypatch.setattr(scan_mod, "_open", open_manifest)
    assert scan_mod.main(vars_to_argv(args)) == 1
    output = capsys.readouterr()
    assert "image-amd64-123-2 (HTTP 404)" in output.err
    assert "PASS" not in output.out and not Path(args.summary).exists()


@pytest.mark.parametrize("value", ["", "short\n"])
def test_missing_patterns_fail_both_reports_before_registry_access(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    value: str,
) -> None:
    monkeypatch.setenv("IMAGE_CACHE_PRIVATE_PATTERNS", value)
    monkeypatch.setattr(scan_mod, "_open", lambda *_: pytest.fail("registry access"))
    args = _args(tmp_path)
    assert scan_mod.scan(args) == 1
    output = capsys.readouterr()
    assert "IMAGE_CACHE_PRIVATE_PATTERNS is unset" in output.err
    for report in (output.out, Path(args.summary).read_text()):
        assert "FAIL" in report and "PASS" not in report
        assert "IMAGE_CACHE_PRIVATE_PATTERNS" in report


def test_scan_fails_on_a_tampered_blob_or_private_cache_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("IMAGE_CACHE_PRIVATE_PATTERNS", PRIVATE)
    clean = layer({"etc/clean.txt": b"hello\n"})
    _fake_registry(
        monkeypatch, [clean], served={_digest(clean): layer({"etc/x": b"other\n"})}
    )
    assert scan_mod.main(vars_to_argv(_args(tmp_path))) == 1
    assert "failed its digest or size check" in capsys.readouterr().err

    _fake_registry(
        monkeypatch, [clean], config=b'{"source": "' + PRIVATE.encode() + b'"}'
    )
    assert scan_mod.scan(_args(tmp_path)) == 1
    assert "private pattern in cache config" in capsys.readouterr().out


def vars_to_argv(args: argparse.Namespace) -> list[str]:
    return [
        f"--{key}={value}" for key, value in vars(args).items() if value is not None
    ]


def test_redirect_to_another_host_drops_the_registry_token() -> None:
    handler = scan_mod._SameHostAuthRedirect()
    request = urllib.request.Request(
        "https://ghcr.io/v2/o/r/blobs/sha256:aa",
        headers={"Authorization": "Bearer t"},
    )
    cdn = handler.redirect_request(
        request,
        None,
        307,
        "Temporary Redirect",
        {},
        "https://pkg-cdn.example/blob?sig=1",
    )
    assert cdn is not None and not cdn.has_header("Authorization")
    same = handler.redirect_request(
        request, None, 307, "Temporary Redirect", {}, "https://ghcr.io/v2/o/r/blobs/x"
    )
    assert same is not None and same.get_header("Authorization") == "Bearer t"


def test_duplicate_tar_paths_are_all_scanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A later entry at the same path must not hide an earlier secret from betterleaks.
    monkeypatch.setenv("IMAGE_CACHE_PRIVATE_PATTERNS", PRIVATE)
    shadowed = layer(
        [
            ("etc/app.env", f"GITHUB_TOKEN={FAKE_KEY}\n".encode()),
            ("etc/app.env", b"clean\n"),
        ]
    )
    _fake_registry(monkeypatch, [shadowed])
    assert scan_mod.scan(_args(tmp_path)) == 1
    out = capsys.readouterr().out
    assert "etc/app.env" in out and FAKE_KEY not in out
    assert "manifest digest scanned: `sha256:" in out


def test_non_https_redirect_is_refused() -> None:
    handler = scan_mod._SameHostAuthRedirect()
    request = urllib.request.Request(
        "https://ghcr.io/v2/o/r/blobs/sha256:aa",
        headers={"Authorization": "Bearer t"},
    )
    with pytest.raises(scan_mod.ScanError):
        handler.redirect_request(
            request, None, 307, "Temporary Redirect", {}, "http://ghcr.io/v2/o/r/x"
        )


def test_registry_token_sends_the_given_user(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, str] = {}

    def fake_open(url: str, headers: dict[str, str]) -> Any:
        seen.update(headers)
        return io.BytesIO(json.dumps({"token": "t"}).encode())

    monkeypatch.setattr(scan_mod, "_open", fake_open)
    assert scan_mod.registry_token("ghcr.io", "o/r", "secret", "octo-actor") == "t"
    sent = base64.b64decode(seen["Authorization"].split()[1]).decode()
    assert sent == "octo-actor:secret"


@pytest.mark.parametrize(
    "body", ['{"schema_version": "1"}', "", "null", '{"findings": 3}']
)
def test_a_betterleaks_2_report_without_a_findings_list_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    def run(command: list[str], **kwargs: object):
        Path(command[command.index("--output") + 1]).write_text(body)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(scan_mod.betterleaks_cli, "major", lambda binary: 2)
    monkeypatch.setattr(scan_mod.subprocess, "run", run)
    with pytest.raises(scan_mod.ScanError):
        scan_mod.betterleaks_findings("bl", "cfg", tmp_path, tmp_path / "report.json")
