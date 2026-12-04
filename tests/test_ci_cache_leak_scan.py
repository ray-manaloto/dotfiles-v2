"""The one-time GHCR layer-cache leak scan fails closed and never prints secret values."""

from __future__ import annotations

import argparse
import ast
import base64
import gzip
import hashlib
import io
import json
import re
import shutil
import tarfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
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


def _desc(media: str, digest: str = "ab" * 32, size: int = 3) -> dict[str, object]:
    return {"mediaType": media, "digest": f"sha256:{digest}", "size": size}


def test_layer_descriptors_reads_image_manifests_and_rejects_anything_unscannable() -> (
    None
):
    blob = _desc("application/vnd.oci.image.layer.v1.tar+gzip")
    config = _desc("application/vnd.buildkit.cacheconfig.v0", "cd" * 32)
    assert scan_mod.layer_descriptors({"config": config, "layers": [blob]}) == [blob]
    # G17 review F5: promotion copies the whole manifest, so every descriptor must be scannable.
    bad_layer = {**blob, "digest": "sha512:" + "ab" * 64}
    no_size = {k: v for k, v in blob.items() if k != "size"}
    for manifest in (
        {"config": config, "layers": [blob, bad_layer]},
        {"config": config, "layers": [blob, no_size]},
        {"config": {**config, "digest": "sha256:aa"}, "layers": [blob]},
        {"layers": [blob]},
        {"config": config, "layers": []},
        {"config": config, "manifests": [blob]},
        {"config": config, "layers": [blob, "not-a-descriptor"]},
    ):
        with pytest.raises(scan_mod.ScanError):
            scan_mod.layer_descriptors(manifest)


def test_scanner_source_parses_on_the_runner_python() -> None:
    """The resolve, promote and cleanup steps run on the runner's system python3 (3.12).

    PEP 758 (``except A, B:``) is a SyntaxError there, and ruff rewrites parenthesized
    tuples to it unless the file's target version is pinned (pyproject per-file target).
    """
    source = (ROOT / "tasks/py/ci_cache_leak_scan.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ExceptHandler) and isinstance(node.type, ast.Tuple):
            text = ast.get_source_segment(source, node.type) or ""
            assert text.startswith("("), f"line {node.lineno}: unparenthesized except"
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"tasks/py/ci_cache_leak_scan.py" = "py312"' in pyproject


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


SRC_REPO = "o/r-cache"
DEST_REPO = "o/r-public"


class _Response(io.BytesIO):
    def __init__(
        self,
        body: bytes = b"",
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(body)
        self.status = status
        self.headers = headers or {}


class FakeRegistry:
    """In-memory registry behind ``_open``: per-repo manifests and blobs, PUT records."""

    def __init__(self, manifest: bytes, store: dict[str, bytes]) -> None:
        self.manifest = manifest
        self.digest = _digest(manifest)
        self.blobs: dict[str, dict[str, bytes]] = {SRC_REPO: store, DEST_REPO: {}}
        self.tags: dict[tuple[str, str], bytes] = {}
        self.puts: list[tuple[str, str, bytes]] = []
        self.mount_supported = True
        self.mounts: list[tuple[str, str]] = []
        self.uploads: list[str] = []

    def open(
        self,
        url: str,
        headers: dict[str, str],
        method: str = "GET",
        data: Any = None,
    ) -> Any:
        if "/token?" in url:
            return _Response(json.dumps({"token": "t"}).encode())
        path = urllib.parse.urlsplit(url)
        match = re.match(r"/v2/(.+?)/(manifests|blobs)/(.*)", path.path)
        assert match, url
        repo, kind, ref = match.groups()
        if kind == "manifests":
            if method == "PUT":
                assert data is not None
                self.puts.append((ref, headers.get("Content-Type", ""), data))
                self.tags[(repo, ref)] = data
                return _Response()
            body = self.tags.get((repo, ref))
            if body is None and repo == SRC_REPO:
                body = self.manifest
            if body is None:
                raise urllib.error.HTTPError(url, 404, "nf", Message(), None)
            return _Response(body)
        if ref == "uploads/":
            query = urllib.parse.parse_qs(path.query)
            digest = query["mount"][0]
            if self.mount_supported and digest in self.blobs[query["from"][0]]:
                self.blobs[repo][digest] = self.blobs[query["from"][0]][digest]
                self.mounts.append((repo, digest))
                return _Response(status=201)
            return _Response(
                status=202, headers={"Location": f"/v2/{repo}/blobs/uploads/u1"}
            )
        if ref.startswith("uploads/"):
            digest = urllib.parse.parse_qs(path.query)["digest"][0]
            body = data.read()
            assert _digest(body) == digest, "the target registry rejects a wrong digest"
            self.blobs[repo][digest] = body
            self.uploads.append(digest)
            return _Response(status=201)
        if ref not in self.blobs[repo]:
            raise urllib.error.HTTPError(url, 404, "nf", Message(), None)
        return _Response(self.blobs[repo][ref] if method == "GET" else b"")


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
    assert "layer blobs" in capsys.readouterr().err


def _promote_argv(registry: FakeRegistry, **over: str) -> list[str]:
    opts = {
        "ref": f"ghcr.io/{SRC_REPO}@{registry.digest}",
        "dest": f"ghcr.io/{DEST_REPO}",
        "expect-digest": registry.digest,
        "tag": "image-amd64",
        **over,
    }
    return ["promote", *(f"--{k}={v}" for k, v in opts.items())]


def test_g17_promote_mounts_every_blob_then_tags_the_scanned_digest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    registry = _fake_registry(monkeypatch, [layer({"etc/clean.txt": b"hello\n"})])
    assert scan_mod.main(_promote_argv(registry)) == 0
    out = capsys.readouterr().out
    assert f"scanned digest:  {registry.digest}" in out
    assert f"promoted digest: {registry.digest}" in out
    assert "2 mounted" in out
    assert registry.uploads == []
    assert registry.puts == [
        (
            "image-amd64",
            "application/vnd.oci.image.manifest.v1+json",
            registry.manifest,
        )
    ]
    assert set(registry.blobs[DEST_REPO]) == set(registry.blobs[SRC_REPO])


def test_g17_promote_copies_blobs_when_the_registry_cannot_mount(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    registry = _fake_registry(monkeypatch, [layer({"etc/clean.txt": b"hello\n"})])
    registry.mount_supported = False
    assert scan_mod.main(_promote_argv(registry)) == 0
    assert "2 copied" in capsys.readouterr().out
    assert sorted(registry.uploads) == sorted(registry.blobs[SRC_REPO])
    # A second promote finds every blob already present and uploads nothing.
    registry.uploads.clear()
    assert scan_mod.main(_promote_argv(registry)) == 0
    assert "2 present" in capsys.readouterr().out
    assert registry.uploads == []


def test_g17_promote_refuses_unscanned_digests_and_unsafe_targets(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    registry = _fake_registry(monkeypatch, [layer({"etc/clean.txt": b"hello\n"})])
    other = "sha256:" + "1" * 64
    for argv in (
        _promote_argv(registry, **{"expect-digest": other}),
        _promote_argv(registry, tag="stage-9"),
        # The cache package is never the staging package: a same-repo retag would publish it.
        _promote_argv(registry, dest=f"ghcr.io/{SRC_REPO}"),
        _promote_argv(registry, dest="example.com/o/r-public"),
    ):
        assert scan_mod.main(argv) == 1, argv
    assert registry.puts == [] and registry.blobs[DEST_REPO] == {}
    capsys.readouterr()


def test_g17_promote_aborts_before_tagging_when_a_blob_does_not_match_its_digest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    registry = _fake_registry(monkeypatch, [layer({"etc/clean.txt": b"hello\n"})])
    registry.mount_supported = False
    victim = next(iter(registry.blobs[SRC_REPO]))
    registry.blobs[SRC_REPO][victim] = b"tampered after the scan"
    assert scan_mod.main(_promote_argv(registry)) == 1
    assert "failed its digest or size check" in capsys.readouterr().err
    assert registry.puts == []


def test_g17_promote_fails_when_the_tag_does_not_resolve_to_the_scanned_digest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    registry = _fake_registry(monkeypatch, [layer({"etc/clean.txt": b"hello\n"})])
    real_open = registry.open

    def swapping(
        url: str, headers: dict[str, str], method: str = "GET", data: Any = None
    ) -> Any:
        result = real_open(url, headers, method, data)
        if method == "PUT" and "/manifests/" in url:
            registry.tags[(DEST_REPO, url.rsplit("/", 1)[1])] = b'{"layers": []}'
        return result

    monkeypatch.setattr(scan_mod, "_open", swapping)
    assert scan_mod.main(_promote_argv(registry)) == 1
    assert "does not resolve to the scanned digest" in capsys.readouterr().err


def _version(vid: int, tags: list[str], created: str) -> dict[str, Any]:
    return {
        "id": vid,
        "created_at": created,
        "metadata": {"container": {"tags": tags}},
    }


def _fake_api(
    monkeypatch: pytest.MonkeyPatch, versions: list[dict[str, Any]]
) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    def fake_open(
        url: str, headers: dict[str, str], method: str = "GET", data: Any = None
    ) -> Any:
        calls.append((method, url))
        if method == "GET":
            page = int(
                urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["page"][0]
            )
            chunk = versions[(page - 1) * 100 : page * 100]
            return _Response(json.dumps(chunk).encode())
        return _Response(status=204)

    monkeypatch.setattr(scan_mod, "_open", fake_open)
    return calls


def test_g17_cleanup_deletes_this_runs_and_stale_staging_versions_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    fresh = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    old = "2020-01-01T00:00:00Z"
    calls = _fake_api(
        monkeypatch,
        [
            _version(1, ["stage-77-1-image-amd64"], fresh),
            _version(2, ["stage-77-2-image-arm64"], fresh),
            _version(3, ["stage-78-1-image-amd64"], fresh),
            _version(4, ["stage-79-1-image-amd64"], old),
            _version(5, ["image-amd64"], old),
            _version(6, [], old),
        ],
    )
    argv = ["cleanup", "--repo=ghcr.io/o/r-staging", "--run-id=77"]
    assert scan_mod.main(argv) == 0
    deleted = [u.rsplit("/", 1)[1] for m, u in calls if m == "DELETE"]
    # This run's tags (any attempt), a stale staging tag and an old untagged leftover go;
    # another live run's staging tag and a promoted cache tag stay.
    assert deleted == ["1", "2", "4", "6"]
    assert "deleted 4" in capsys.readouterr().out
    # Cleanup only ever touches a staging package.
    assert scan_mod.main(["cleanup", "--repo=ghcr.io/o/r-cache", "--run-id=77"]) == 1


def test_g17_cleanup_pages_through_every_version_or_fails_loudly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    fresh = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    versions = [_version(i, ["image-amd64"], fresh) for i in range(1, 251)]
    versions.append(_version(999, ["stage-77-1-image-amd64"], fresh))
    calls = _fake_api(monkeypatch, versions)
    assert scan_mod.main(["cleanup", "--repo=ghcr.io/o/r-staging", "--run-id=77"]) == 0
    assert [u.rsplit("/", 1)[1] for m, u in calls if m == "DELETE"] == ["999"]
    monkeypatch.setattr(scan_mod, "MAX_PAGES", 2)
    assert scan_mod.main(["cleanup", "--repo=ghcr.io/o/r-staging", "--run-id=77"]) == 1
