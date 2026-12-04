"""The one-time GHCR layer-cache leak scan fails closed and never prints secret values."""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import io
import json
import shutil
import tarfile
import urllib.request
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


def test_parse_refs_and_patterns() -> None:
    digest = "sha256:" + "ab" * 32
    assert scan_mod.parse_digest_ref(f"ghcr.io/o/r-cache@{digest}") == (
        "ghcr.io",
        "o/r-cache",
        digest,
    )
    # F3: a tag is mutable and is never scannable; neither is a short or non-sha256 digest.
    for bad in (
        "ghcr.io/o/r-cache:image-amd64",
        "ghcr.io/o/r-cache",
        "ghcr.io/o/r-cache@sha256:aa",
        "ghcr.io/o/r-cache@sha512:" + "ab" * 32,
    ):
        with pytest.raises(scan_mod.ScanError):
            scan_mod.parse_digest_ref(bad)
    assert scan_mod.parse_tag_ref("ghcr.io/o/r-cache:stage-1") == (
        "ghcr.io",
        "o/r-cache",
        "stage-1",
    )
    with pytest.raises(scan_mod.ScanError):
        scan_mod.parse_tag_ref("ghcr.io/o/r-cache")
    assert scan_mod.private_patterns("\n" + PRIVATE + "\n\n") == [PRIVATE.encode()]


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
    # Unsafe names (`..`, whiteouts) are still scanned, under generated filenames.
    assert files == 5
    assert hits == {
        "private": ["opt/tool/config"],
        "mac-home": ["usr/lib/vendor.so"],
    }
    assert len(list(tmp_path.glob("*/unsafe-member.txt"))) == 2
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


class FakeRegistry:
    """In-memory registry behind ``_open``: manifests by digest and tag, blobs, PUT records."""

    def __init__(self, manifest: bytes, store: dict[str, bytes]) -> None:
        self.manifest = manifest
        self.digest = _digest(manifest)
        self.store = store
        self.tags: dict[str, bytes] = {}
        self.puts: list[tuple[str, str, bytes]] = []

    def open(
        self,
        url: str,
        headers: dict[str, str],
        method: str = "GET",
        data: bytes | None = None,
    ) -> Any:
        if "/token?" in url:
            return io.BytesIO(json.dumps({"token": "t"}).encode())
        if "/manifests/" in url:
            ref = url.rsplit("/", 1)[1]
            if method == "PUT":
                assert data is not None
                self.puts.append((ref, headers.get("Content-Type", ""), data))
                self.tags[ref] = data
                return io.BytesIO(b"")
            body = self.tags.get(ref, self.manifest)
            return io.BytesIO(body)
        return io.BytesIO(self.store[url.rsplit("/", 1)[1]])


def _fake_registry(
    monkeypatch: pytest.MonkeyPatch,
    blobs: list[bytes],
    *,
    config: bytes = b'{"layers": []}',
    served: dict[str, bytes] | None = None,
) -> FakeRegistry:
    layers = [
        {
            "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
            "digest": _digest(data),
            "size": len(data),
        }
        for data in blobs
    ]
    manifest = {
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {
            "mediaType": "application/vnd.buildkit.cacheconfig.v0",
            "digest": _digest(config),
            "size": len(config),
        },
        "layers": layers,
    }
    store = {_digest(data): data for data in [*blobs, config]}
    store.update(served or {})
    registry = FakeRegistry(json.dumps(manifest).encode(), store)
    monkeypatch.setattr(scan_mod, "_open", registry.open)
    _CURRENT["digest"] = registry.digest
    return registry


_CURRENT: dict[str, str] = {}


def _args(tmp_path: Path) -> argparse.Namespace:
    binary = shutil.which("betterleaks")
    if binary is None:
        pytest.skip("betterleaks is not on PATH")
    return argparse.Namespace(
        ref=f"ghcr.io/o/r-cache@{_CURRENT['digest']}",
        workdir=str(tmp_path / "work"),
        betterleaks=binary,
        config=str(ROOT / ".betterleaks.toml"),
        summary=str(tmp_path / "summary.md"),
        output_name="",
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


def test_scan_passes_clean_layers_and_refuses_without_private_patterns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_registry(monkeypatch, [layer({"etc/clean.txt": b"hello\n"})])
    monkeypatch.setenv("IMAGE_CACHE_PRIVATE_PATTERNS", PRIVATE)
    assert scan_mod.scan(_args(tmp_path)) == 0
    assert "PASS" in capsys.readouterr().out
    monkeypatch.setenv("IMAGE_CACHE_PRIVATE_PATTERNS", "")
    assert scan_mod.scan(_args(tmp_path)) == 1
    assert "IMAGE_CACHE_PRIVATE_PATTERNS is unset" in capsys.readouterr().err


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
    return ["scan"] + [
        f"--{key.replace('_', '-')}={value}"
        for key, value in vars(args).items()
        if value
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

    def fake_open(url: str, headers: dict[str, str], **_kw: Any) -> Any:
        seen.update(headers)
        return io.BytesIO(json.dumps({"token": "t"}).encode())

    monkeypatch.setattr(scan_mod, "_open", fake_open)
    assert scan_mod.registry_token("ghcr.io", "o/r", "secret", "octo-actor") == "t"
    sent = base64.b64decode(seen["Authorization"].split()[1]).decode()
    assert sent == "octo-actor:secret"


# --- G17 red tests: F2 (unsafe member names), F5 (report schema), F6 (short literals) ---


def test_g17_f2_unsafe_member_names_are_still_scanned_and_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Regular `.wh.*` files, `..` escapes and absolute names are readable payloads: scan them all.
    monkeypatch.setenv("IMAGE_CACHE_PRIVATE_PATTERNS", PRIVATE)
    secret = f"GITHUB_TOKEN={FAKE_KEY}\n".encode()
    crafted = layer(
        [
            ("etc/.wh.hidden-secret", secret),
            ("../escape/token.cfg", secret),
            ("etc/clean.txt", b"hello\n"),
        ]
    )
    _fake_registry(monkeypatch, [crafted])
    assert scan_mod.scan(_args(tmp_path)) == 1
    out = capsys.readouterr().out
    assert FAKE_KEY not in out
    assert ".wh.hidden-secret" not in out and "escape" not in out
    assert out.count("unsafe name redacted") >= 2
    assert not (tmp_path.parent / "escape").exists()


def test_g17_f2_unsafe_member_with_a_private_pattern_is_flagged(
    tmp_path: Path,
) -> None:
    data = layer([("etc/.wh.cfg", b"dir=" + PRIVATE.encode() + b"x\n")])
    files, hits = scan_mod.extract_layer(
        gzip.GzipFile(fileobj=io.BytesIO(data)), tmp_path, [PRIVATE.encode()]
    )
    assert files == 1
    assert len(hits["private"]) == 1 and "wh." not in hits["private"][0]


@pytest.mark.parametrize(
    "report",
    ['{"findings": []}', "", "null", '"[]"', '[{"File": "a"}]', "[1]", "{"],
)
def test_g17_f5_unexpected_report_shapes_fail_closed(
    tmp_path: Path, report: str
) -> None:
    fake = tmp_path / "fake-betterleaks"
    fake.write_text(
        '#!/bin/sh\nwhile [ "$#" -gt 0 ]; do [ "$1" = --report-path ] && p="$2"; shift; done\n'
        f"printf '%s' '{report}' > \"$p\"\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    with pytest.raises((scan_mod.ScanError, ValueError)):
        scan_mod.betterleaks_findings(
            str(fake), "cfg", tmp_path, tmp_path / "report.json"
        )


def test_g17_f5_missing_report_fails_closed(tmp_path: Path) -> None:
    fake = tmp_path / "fake-betterleaks"
    fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake.chmod(0o755)
    with pytest.raises(scan_mod.ScanError):
        scan_mod.betterleaks_findings(
            str(fake), "cfg", tmp_path, tmp_path / "report.json"
        )


def test_g17_f6_short_literals_reject_the_config_with_a_count_only_error() -> None:
    with pytest.raises(scan_mod.ScanError) as excinfo:
        scan_mod.private_patterns("tiny\n" + PRIVATE + "\nabc\n")
    message = str(excinfo.value)
    assert "2" in message and "tiny" not in message and "abc" not in message
    assert PRIVATE not in message


# --- G17 F1/F3: stage -> scan -> promote by digest ---


def test_g17_f3_scan_refuses_a_tag_and_a_digest_that_does_not_match_the_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("IMAGE_CACHE_PRIVATE_PATTERNS", PRIVATE)
    registry = _fake_registry(monkeypatch, [layer({"etc/clean.txt": b"hello\n"})])
    args = _args(tmp_path)
    args.ref = "ghcr.io/o/r-cache:image-amd64"
    assert scan_mod.main(vars_to_argv(args)) == 1
    assert "not a tag" in capsys.readouterr().err
    # A registry that serves other bytes for the digest is a mutable-tag or tamper case.
    args.ref = "ghcr.io/o/r-cache@sha256:" + "0" * 64
    assert scan_mod.main(vars_to_argv(args)) == 1
    assert "do not hash to the requested digest" in capsys.readouterr().err
    assert registry.puts == []


def test_g17_scan_names_its_digest_only_on_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("IMAGE_CACHE_PRIVATE_PATTERNS", PRIVATE)
    registry = _fake_registry(monkeypatch, [layer({"etc/clean.txt": b"hello\n"})])
    args = _args(tmp_path)
    args.output_name = "scanned_amd64"
    assert scan_mod.scan(args) == 0
    assert out.read_text() == f"scanned_amd64={registry.digest}\n"
    out.unlink()
    _fake_registry(
        monkeypatch,
        [layer({"home/t.cfg": f"GITHUB_TOKEN={FAKE_KEY}\n".encode()})],
    )
    args = _args(tmp_path)
    args.output_name = "scanned_amd64"
    assert scan_mod.scan(args) == 1
    assert not out.exists()


def test_g17_resolve_confirms_the_export_and_prints_its_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    registry = _fake_registry(monkeypatch, [layer({"etc/clean.txt": b"hello\n"})])
    argv = [
        "resolve",
        "--ref=ghcr.io/o/r-cache:stage-1-1-image-amd64",
        "--output-name=digest_amd64",
    ]
    assert scan_mod.main(argv) == 0
    assert out.read_text() == f"digest_amd64={registry.digest}\n"
    # Only staging tags resolve: the cache tag is not a staging export.
    capsys.readouterr()
    assert scan_mod.main([argv[0], "--ref=ghcr.io/o/r-cache:image-amd64", argv[2]]) == 1
    assert "staging tags" in capsys.readouterr().err
    # An export that left no layers is not a confirmed export.
    empty = {
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {},
        "layers": [],
    }
    registry.manifest = json.dumps(empty).encode()
    assert scan_mod.main(argv) == 1
    assert "no layer blobs" in capsys.readouterr().err


def test_g17_promote_copies_the_scanned_digest_and_verifies_the_tag(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    registry = _fake_registry(monkeypatch, [layer({"etc/clean.txt": b"hello\n"})])
    base = ["promote", f"--ref=ghcr.io/o/r-cache@{registry.digest}"]
    argv = [*base, f"--expect-digest={registry.digest}", "--tag=image-amd64"]
    assert scan_mod.main(argv) == 0
    out = capsys.readouterr().out
    assert f"scanned digest:  {registry.digest}" in out
    assert f"promoted digest: {registry.digest}" in out
    assert registry.puts == [
        (
            "image-amd64",
            "application/vnd.oci.image.manifest.v1+json",
            registry.manifest,
        )
    ]
    # A scanned digest that is not the staged export, or a staging target, is refused.
    other = "sha256:" + "1" * 64
    assert scan_mod.main([*base, f"--expect-digest={other}", "--tag=image-amd64"]) == 1
    assert (
        scan_mod.main([*base, f"--expect-digest={registry.digest}", "--tag=stage-9"])
        == 1
    )
    assert len(registry.puts) == 1


def test_g17_promote_fails_when_the_tag_does_not_resolve_to_the_scanned_digest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    registry = _fake_registry(monkeypatch, [layer({"etc/clean.txt": b"hello\n"})])
    real_open = registry.open

    def swapping(
        url: str, headers: dict[str, str], method: str = "GET", data: Any = None
    ) -> Any:
        result = real_open(url, headers, method, data)
        if method == "PUT":
            registry.tags[url.rsplit("/", 1)[1]] = b'{"layers": []}'
        return result

    monkeypatch.setattr(scan_mod, "_open", swapping)
    argv = [
        "promote",
        f"--ref=ghcr.io/o/r-cache@{registry.digest}",
        f"--expect-digest={registry.digest}",
        "--tag=image-amd64",
    ]
    assert scan_mod.main(argv) == 1
    assert "does not resolve to the scanned digest" in capsys.readouterr().err


def test_g17_cleanup_deletes_unpromoted_staging_versions_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    versions = [
        {"id": 1, "metadata": {"container": {"tags": ["stage-77-1-image-amd64"]}}},
        {
            "id": 2,
            "metadata": {
                "container": {"tags": ["stage-77-1-image-arm64", "image-arm64"]}
            },
        },
        {"id": 3, "metadata": {"container": {"tags": ["stage-78-1-image-amd64"]}}},
        {"id": 4, "metadata": {"container": {"tags": ["image-amd64"]}}},
        {"id": 5, "metadata": {"container": {"tags": []}}},
    ]
    calls: list[tuple[str, str]] = []

    def fake_open(
        url: str, headers: dict[str, str], method: str = "GET", data: Any = None
    ) -> Any:
        calls.append((method, url))
        body = json.dumps(versions).encode() if method == "GET" else b""

        class Response(io.BytesIO):
            status = 204 if method == "DELETE" else 200

            def __enter__(self) -> Response:
                return self

        return Response(body)

    monkeypatch.setattr(scan_mod, "_open", fake_open)
    argv = ["cleanup", "--repo=ghcr.io/o/r-cache", "--run-id=77"]
    assert scan_mod.main(argv) == 0
    deleted = [u.rsplit("/", 1)[1] for m, u in calls if m == "DELETE"]
    assert deleted == ["1", "2"]
    calls.clear()
    assert scan_mod.main([*argv, "--keep-promoted"]) == 0
    assert [u.rsplit("/", 1)[1] for m, u in calls if m == "DELETE"] == ["1"]
    assert "deleted 1, kept 1" in capsys.readouterr().out
