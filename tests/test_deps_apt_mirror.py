"""Offline vectors for `deps:apt-mirror` (G26, D87): mirror verification, the pin guard, llvm packages.

Each test builds a tiny signed mirror tree (InRelease -> Packages.gz -> pool .deb) and runs the
verifier over it; any tampered, unsigned, unlisted or cross-architecture file must refuse the mirror.
"""

from __future__ import annotations

import gzip
import hashlib
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from deps_apt_pin import mirror

REPO = Path(__file__).resolve().parents[1]
GPG = shutil.which("gpg")
pytestmark = pytest.mark.skipif(
    GPG is None or shutil.which("gpgv") is None,
    reason="gpg and gpgv are needed to sign the InRelease fixtures",
)
PIN = "20261201T192657Z"
DIGEST = "sha256:" + "ab" * 32


class _Keys:
    """Two throwaway signing keys (good and wrong) in a short-path GNUPGHOME."""

    def __init__(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="gm", dir="/tmp"))
        self.home.chmod(0o700)
        self.rings: dict[str, Path] = {}
        for name in ("good", "wrong"):
            self.gpg(
                "--quick-generate-key",
                f"{name} <{name}@example.invalid>",
                "ed25519",
                "sign",
                "never",
            )
            ring = self.home / f"{name}.gpg"
            ring.write_bytes(self.gpg("--export", f"{name}@example.invalid").stdout)
            self.rings[name] = ring

    def gpg(
        self, *args: str, data: bytes | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [
                GPG or "gpg",
                "--homedir",
                str(self.home),
                "--batch",
                "--yes",
                "--pinentry-mode",
                "loopback",
                "--passphrase",
                "",
                *args,
            ],
            input=data,
            capture_output=True,
            check=True,
            timeout=60,
        )

    def sign(self, body: str, who: str = "good") -> bytes:
        return self.gpg(
            "--local-user", f"{who}@example.invalid", "--clearsign", data=body.encode()
        ).stdout


@pytest.fixture(scope="module")
def keys() -> Iterator[_Keys]:
    made = _Keys()
    yield made
    subprocess.run(
        ["gpgconf", "--homedir", str(made.home), "--kill", "all"],
        check=False,
        capture_output=True,
    )
    shutil.rmtree(made.home, ignore_errors=True)


DEB_REL = "pool/main/m/make-dfsg/make_4.4.1-3_arm64.deb"


def build_mirror(
    root: Path,
    keys: _Keys,
    *,
    deb_arch: str = "arm64",
    who: str = "good",
    suite: str = "stonking",
    date: str = "Tue, 01 Dec 2026 19:26:57 UTC",
    release_hash: str = "SHA512",
) -> Path:
    """A one-suite, one-package arm64 mirror signed by *who*; returns the snapshot tree."""
    tree = root / "ubuntu" / PIN
    deb = tree / DEB_REL
    deb.parent.mkdir(parents=True)
    deb.write_bytes(b"!<arch>\nnot-a-real-deb-but-hashed\n")
    stanza = (
        "Package: make\n"
        f"Architecture: {deb_arch}\n"
        "Version: 4.4.1-3\n"
        f"Filename: {DEB_REL}\n"
        f"Size: {deb.stat().st_size}\n"
        f"SHA256: {hashlib.sha256(deb.read_bytes()).hexdigest()}\n"
    )
    index = tree / "dists/stonking/main/binary-arm64/Packages.gz"
    index.parent.mkdir(parents=True)
    index.write_bytes(gzip.compress(stanza.encode(), mtime=0))
    algo = {"SHA512": "sha512", "SHA256": "sha256", "SHA1": "sha1", "MD5Sum": "md5"}[
        release_hash
    ]
    body = (
        f"Origin: Ubuntu\nSuite: {suite}\nCodename: stonking\nDate: {date}\n{release_hash}:\n"
        f" {hashlib.new(algo, index.read_bytes()).hexdigest()} {index.stat().st_size} "
        "main/binary-arm64/Packages.gz\n"
    )
    (tree / "dists/stonking/InRelease").write_bytes(keys.sign(body, who))
    (root / mirror.MARKER).write_text(f"format=1\nsnapshot={PIN}\narch=arm64\n")
    return tree


def _verify(root: Path, keys: _Keys) -> list[tuple[str, str]]:
    return mirror.verify_mirror(root, keys.rings["good"])


def test_verified_mirror_lists_every_file(tmp_path: Path, keys: _Keys) -> None:
    build_mirror(tmp_path, keys)
    sums = _verify(tmp_path, keys)
    rels = [rel for _, rel in sums]
    assert f"ubuntu/{PIN}/{DEB_REL}" in rels
    assert f"ubuntu/{PIN}/dists/stonking/InRelease" in rels
    assert mirror.MARKER in rels
    assert (
        mirror.main(["verify", str(tmp_path), "--keyring", str(keys.rings["good"])])
        == 0
    )
    assert (tmp_path / mirror.SUMS).read_text().count("\n") == len(sums)


def _flip(path: Path, offset: int = 3) -> None:
    data = bytearray(path.read_bytes())
    data[offset] ^= 0x01
    path.write_bytes(bytes(data))


def test_tampered_deb_is_refused(tmp_path: Path, keys: _Keys) -> None:
    tree = build_mirror(tmp_path, keys)
    _flip(tree / DEB_REL)
    with pytest.raises(mirror.MirrorError, match="does not match an index"):
        _verify(tmp_path, keys)
    assert (
        mirror.main(["verify", str(tmp_path), "--keyring", str(keys.rings["good"])])
        == 1
    )
    assert not (tmp_path / mirror.SUMS).exists()


def test_tampered_index_is_refused(tmp_path: Path, keys: _Keys) -> None:
    tree = build_mirror(tmp_path, keys)
    _flip(tree / "dists/stonking/main/binary-arm64/Packages.gz", 20)
    with pytest.raises(mirror.MirrorError, match="does not match its InRelease"):
        _verify(tmp_path, keys)


def test_tampered_inrelease_is_refused(tmp_path: Path, keys: _Keys) -> None:
    tree = build_mirror(tmp_path, keys)
    path = tree / "dists/stonking/InRelease"
    path.write_bytes(path.read_bytes().replace(b"Origin: Ubuntu", b"Origin: Ubuntx"))
    with pytest.raises(mirror.MirrorError, match="no valid signature"):
        _verify(tmp_path, keys)


def test_wrong_key_is_refused(tmp_path: Path, keys: _Keys) -> None:
    build_mirror(tmp_path, keys, who="wrong")
    with pytest.raises(mirror.MirrorError, match="no valid signature"):
        _verify(tmp_path, keys)


def test_unlisted_deb_is_refused(tmp_path: Path, keys: _Keys) -> None:
    tree = build_mirror(tmp_path, keys)
    extra = tree / "pool/main/e/evil/evil_1_arm64.deb"
    extra.parent.mkdir(parents=True)
    extra.write_bytes(b"evil")
    with pytest.raises(mirror.MirrorError, match="not listed in any verified index"):
        _verify(tmp_path, keys)


def test_unlisted_index_and_stray_files_are_refused(
    tmp_path: Path, keys: _Keys
) -> None:
    tree = build_mirror(tmp_path, keys)
    (tree / "dists/stonking/main/binary-arm64/Packages").write_text("Package: x\n")
    with pytest.raises(mirror.MirrorError, match="not listed in its InRelease"):
        _verify(tmp_path, keys)
    (tree / "dists/stonking/main/binary-arm64/Packages").unlink()
    (tmp_path / "notes.txt").write_text("x")
    with pytest.raises(mirror.MirrorError, match="not part of an apt mirror"):
        _verify(tmp_path, keys)


def test_cross_architecture_package_is_refused(tmp_path: Path, keys: _Keys) -> None:
    build_mirror(tmp_path, keys, deb_arch="amd64")
    with pytest.raises(mirror.MirrorError, match="not arm64"):
        _verify(tmp_path, keys)


def test_marker_must_name_snapshot_and_arch(tmp_path: Path, keys: _Keys) -> None:
    build_mirror(tmp_path, keys)
    (tmp_path / mirror.MARKER).write_text("format=1\nsnapshot=latest\narch=arm64\n")
    with pytest.raises(mirror.MirrorError, match="format=1"):
        _verify(tmp_path, keys)


@pytest.mark.parametrize(
    "kind", ["symlink-out", "broken-symlink", "fifo", "dir-link", "empty-dir"]
)
def test_links_special_files_and_empty_dirs_are_refused(
    tmp_path: Path, keys: _Keys, kind: str
) -> None:
    root = tmp_path / "m"
    tree = build_mirror(root, keys)
    pool = tree / "pool/main"
    if kind == "symlink-out":
        outside = tmp_path / "outside.deb"
        deb = tree / DEB_REL
        outside.write_bytes(deb.read_bytes())  # same bytes: hashing alone would pass
        deb.unlink()
        deb.symlink_to(outside)
    elif kind == "broken-symlink":
        (pool / "gone.deb").symlink_to(tmp_path / "missing")
    elif kind == "fifo":
        os.mkfifo(pool / "pipe")
    elif kind == "dir-link":
        (tree / "pool/link").symlink_to(pool)
    else:
        (pool / "empty").mkdir()
    with pytest.raises(mirror.MirrorError, match=r"regular file|empty directory"):
        _verify(root, keys)


def test_inrelease_must_name_its_directory_suite(tmp_path: Path, keys: _Keys) -> None:
    build_mirror(tmp_path, keys, suite="stonking-security")
    with pytest.raises(mirror.MirrorError, match="signed Suite"):
        _verify(tmp_path, keys)


def test_inrelease_dated_after_the_snapshot_is_refused(
    tmp_path: Path, keys: _Keys
) -> None:
    build_mirror(tmp_path, keys, date="Wed, 02 Dec 2026 00:00:00 UTC")
    with pytest.raises(mirror.MirrorError, match="after the snapshot"):
        _verify(tmp_path, keys)


def test_stale_archive_state_is_refused(tmp_path: Path, keys: _Keys) -> None:
    # A genuinely signed but months-older InRelease replayed under this snapshot's ID.
    build_mirror(tmp_path, keys, date="Thu, 15 Oct 2026 12:18:34 UTC")
    with pytest.raises(mirror.MirrorError, match="stale archive state"):
        _verify(tmp_path, keys)


@pytest.mark.parametrize("weak", ["SHA1", "MD5Sum"])
def test_weak_release_hashes_are_refused(
    tmp_path: Path, keys: _Keys, weak: str
) -> None:
    build_mirror(tmp_path, keys, release_hash=weak)
    with pytest.raises(mirror.MirrorError):
        _verify(tmp_path, keys)


def test_sha256_release_hash_is_accepted(tmp_path: Path, keys: _Keys) -> None:
    build_mirror(tmp_path, keys, release_hash="SHA256")
    assert any(rel.endswith(".deb") for _, rel in _verify(tmp_path, keys))


def test_deb_must_match_every_index_that_lists_it(tmp_path: Path, keys: _Keys) -> None:
    tree = build_mirror(tmp_path, keys)
    deb = tree / DEB_REL
    second = tree / "dists/stonking/universe/binary-arm64/Packages.gz"
    second.parent.mkdir(parents=True)
    second.write_bytes(
        gzip.compress(
            (
                "Package: make\nArchitecture: arm64\nVersion: 4.4.1-3\n"
                f"Filename: {DEB_REL}\nSize: {deb.stat().st_size}\n"
                f"SHA512: {'0' * 128}\n"
            ).encode(),
            mtime=0,
        )
    )
    first = tree / "dists/stonking/main/binary-arm64/Packages.gz"
    body = (
        "Origin: Ubuntu\nSuite: stonking\nCodename: stonking\nDate: Tue, 01 Dec 2026 19:26:57 UTC\nSHA512:\n"
        + "".join(
            f" {hashlib.sha512(p.read_bytes()).hexdigest()} {p.stat().st_size} {p.relative_to(tree / 'dists/stonking').as_posix()}\n"
            for p in (first, second)
        )
    )
    (tree / "dists/stonking/InRelease").write_bytes(keys.sign(body, "good"))
    with pytest.raises(mirror.MirrorError, match="does not match an index"):
        _verify(tmp_path, keys)


def test_pin_refuses_a_conf_without_apt_snapshot(tmp_path: Path) -> None:
    good = f"ARG APT_MIRROR_IMAGE={mirror.IMAGE_REPO}:{PIN}@{DIGEST}\n"
    assert "no APT::Snapshot" in mirror.pin_errors(good, "# nothing\n")[0]


def _conf(pin: str = PIN) -> str:
    return f'APT::Snapshot "{pin}";\n'


def test_pin_guard() -> None:
    good = f"FROM x AS mise\nARG APT_MIRROR_IMAGE={mirror.IMAGE_REPO}:{PIN}@{DIGEST}\n"
    assert mirror.pin_errors(good, _conf()) == []
    assert (
        "APT::Snapshot 20261202T000000Z"
        in mirror.pin_errors(good, _conf("20261202T000000Z"))[0]
    )
    floating = f"ARG APT_MIRROR_IMAGE={mirror.IMAGE_REPO}:{PIN}\n"
    assert "sha256" in mirror.pin_errors(floating, _conf())[0]
    assert "exactly one" in mirror.pin_errors("FROM x\n", _conf())[0]


def test_pin_rewrites_the_dockerfile(tmp_path: Path) -> None:
    (tmp_path / "docker/ubuntu").mkdir(parents=True)
    conf = tmp_path / "unix/home/.config/mise/assets/container/apt-snapshot.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text(_conf())
    df = tmp_path / "docker/ubuntu/Dockerfile"
    df.write_text(
        f"ARG APT_MIRROR_IMAGE={mirror.IMAGE_REPO}:20261101T000000Z@sha256:{'0' * 64}\n"
    )
    assert mirror.main(["check", "--repo", str(tmp_path)]) == 1
    assert mirror.main(["pin", "--repo", str(tmp_path), "--digest", DIGEST]) == 0
    assert (
        df.read_text() == f"ARG APT_MIRROR_IMAGE={mirror.IMAGE_REPO}:{PIN}@{DIGEST}\n"
    )
    assert mirror.main(["check", "--repo", str(tmp_path)]) == 0
    assert mirror.main(["pin", "--repo", str(tmp_path), "--digest", "latest"]) == 2


def test_repo_pin_and_llvm_stage_packages() -> None:
    dockerfile = (REPO / "docker/ubuntu/Dockerfile").read_text()
    conf = (
        REPO / "unix/home/.config/mise/assets/container/apt-snapshot.conf"
    ).read_text()
    assert mirror.llvm_stage_packages(dockerfile) == ["ca-certificates", "curl", "zstd"]
    assert mirror.pin_errors(dockerfile, conf) == []
