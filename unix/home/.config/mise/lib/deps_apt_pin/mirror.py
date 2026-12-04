"""Verify, pin and describe the hermetic apt mirror (`deps:apt-mirror`, G26, D87).

The mirror is one directory per architecture, laid out like snapshot.ubuntu.com::

    .dotfiles-apt-mirror           format=1, snapshot=<APT::Snapshot ID>, arch=<dpkg arch>
    SHA256SUMS                     written by `verify` (every other file, sorted)
    ubuntu/<id>/dists/<suite>/InRelease              verbatim, signed by the Ubuntu archive key
    ubuntu/<id>/dists/<suite>/<component>/binary-<arch>/Packages.gz   listed in that InRelease
    ubuntu/<id>/pool/...           each .deb at the Filename its index gives

`verify` trusts nothing in the tree: each InRelease must carry a valid signature from the pinned
Ubuntu keyring (`direct.verify_inrelease`, gpgv), each index must match the InRelease checksum and
size, and each .deb must match the checksum and size an index lists for its Filename. Any extra,
missing-from-index or mismatched file fails the whole mirror; nothing is published from it.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import lzma
import os
import re
import stat
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from deps_apt_pin.direct import (
    KEYRING_ENV_PREFIX,
    UBUNTU_KEYRING,
    AptPinIndexError,
    parse_release,
    read_snapshot_id,
    verify_inrelease,
)

MARKER = ".dotfiles-apt-mirror"
SUMS = "SHA256SUMS"
IMAGE_REPO = "ghcr.io/ray-manaloto/dotfiles-v2-apt-mirror"
MIRROR_ARG_RE = re.compile(
    r"^ARG APT_MIRROR_IMAGE=(?P<ref>\S+)$",
    re.MULTILINE,
)
MIRROR_REF_RE = re.compile(
    r"^"
    + re.escape(IMAGE_REPO)
    + r":(?P<tag>[0-9]{8}T[0-9]{6}Z)@sha256:(?P<digest>[0-9a-f]{64})$"
)
# Strongest first, as hashlib names, for Packages stanzas.
_DEB_HASHES = (("SHA512", "sha512"), ("SHA256", "sha256"))
_LLVM_STAGE_RE = re.compile(
    r"^FROM \S+ AS llvm-tarball$(?P<body>.*?)^FROM ", re.MULTILINE | re.DOTALL
)
_APT_INSTALL_RE = re.compile(r"\bapt-get install\b(?P<rest>[^&]*)")


class MirrorError(Exception):
    """The mirror tree cannot be trusted; nothing derived from it is used."""


def _digest(path: Path, algo: str) -> str:
    h = hashlib.new(algo)
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_marker(root: Path) -> tuple[str, str]:
    """Return (snapshot, arch) from the mirror marker, refusing anything malformed."""
    marker = root / MARKER
    if not marker.is_file():
        msg = f"{root}: no {MARKER} marker"
        raise MirrorError(msg)
    fields = dict(
        line.split("=", 1)
        for line in marker.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    snapshot, arch = fields.get("snapshot", ""), fields.get("arch", "")
    if (
        fields.get("format") != "1"
        or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", snapshot)
        or not re.fullmatch(r"[a-z0-9]+", arch)
    ):
        msg = f"{marker}: expected format=1, snapshot=<YYYYmmddTHHMMSSZ> and arch=<dpkg arch>"
        raise MirrorError(msg)
    return snapshot, arch


def _packages_text(path: Path) -> str:
    data = path.read_bytes()
    if path.name.endswith(".gz"):
        data = gzip.decompress(data)
    elif path.name.endswith(".xz"):
        data = lzma.decompress(data)
    return data.decode("utf-8")


def _pool_entries(text: str, where: str, arch: str) -> dict[str, tuple[str, str, int]]:
    """`{Filename: (hashlib algo, digest, size)}` for each stanza of a Packages file."""
    entries: dict[str, tuple[str, str, int]] = {}
    for stanza in text.split("\n\n"):
        fields: dict[str, str] = {}
        for line in stanza.splitlines():
            if line and not line.startswith(" ") and ":" in line:
                key, _, value = line.partition(":")
                fields[key] = value.strip()
        if "Filename" not in fields:
            continue
        name = fields["Filename"]
        if fields.get("Architecture") not in (arch, "all"):
            msg = f"{where}: {name} is for {fields.get('Architecture')!r}, not {arch}"
            raise MirrorError(msg)
        for field, algo in _DEB_HASHES:
            if field in fields:
                try:
                    entries[name] = (algo, fields[field].lower(), int(fields["Size"]))
                except (KeyError, ValueError) as exc:
                    msg = f"{where}: {name} has no valid Size"
                    raise MirrorError(msg) from exc
                break
        else:
            msg = f"{where}: {name} lists no SHA512 or SHA256"
            raise MirrorError(msg)
    return entries


def _refuse_odd_entries(root: Path) -> None:
    """Only regular files and non-empty directories: no symlink, FIFO, device or empty dir.

    Hashing follows symlinks and the stray-file walk only sees regular files, so a link (whose
    target can change after it is hashed) or a special file would otherwise slip through.
    """
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        if not dirnames and not filenames:
            msg = f"{Path(dirpath).relative_to(root)}: empty directory in the mirror"
            raise MirrorError(msg)
        for name in (*dirnames, *filenames):
            mode = os.lstat(Path(dirpath) / name).st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                rel = (Path(dirpath) / name).relative_to(root)
                msg = (
                    f"{rel}: not a regular file or directory (symlink or special file)"
                )
                raise MirrorError(msg)


_SNAPSHOT_SKEW = timedelta(days=14)


def _check_release_binding(
    text: bytes, date: datetime, suite: str, snapshot: str, where: str
) -> str:
    """The signed Suite must be the directory's and Date no later than the snapshot; return Codename."""
    fields = dict(
        (m.group(1), m.group(2).strip())
        for m in re.finditer(r"^(Suite|Codename):(.*)$", text.decode("utf-8"), re.M)
    )
    if fields.get("Suite") != suite:
        msg = f"{where}: signed Suite {fields.get('Suite')!r} is not the directory's {suite!r}"
        raise MirrorError(msg)
    taken = datetime.strptime(snapshot, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    if date > taken:
        msg = f"{where}: signed Date {date:%Y-%m-%dT%H:%M:%SZ} is after the snapshot {snapshot}"
        raise MirrorError(msg)
    return fields.get("Codename", "")


def verify_mirror(root: Path, keyring: Path) -> list[tuple[str, str]]:
    """Verify a mirror tree; return sorted `(sha256, relative path)` for every file but SHA256SUMS."""
    _refuse_odd_entries(root)
    snapshot, arch = read_marker(root)
    tree = root / "ubuntu" / snapshot
    dists = tree / "dists"
    if not keyring.is_file():
        msg = f"no Ubuntu archive keyring at {keyring}; set {KEYRING_ENV_PREFIX}UBUNTU"
        raise MirrorError(msg)
    inreleases = sorted(dists.glob("*/InRelease")) if dists.is_dir() else []
    if not inreleases:
        msg = f"{tree}: no dists/<suite>/InRelease"
        raise MirrorError(msg)
    covered: set[Path] = {root / MARKER}
    # Every index entry for a Filename: the file must satisfy all of them.
    pool: dict[str, list[tuple[str, str, int]]] = {}
    codenames: set[str] = set()
    newest: datetime | None = None
    with tempfile.TemporaryDirectory(prefix="aptm", dir="/tmp") as work:
        for inrelease in inreleases:
            suite_dir = inrelease.parent
            where = f"dists/{suite_dir.name}/InRelease"
            try:
                text = verify_inrelease(
                    inrelease.read_bytes(), where, keyring, Path(work)
                )
                date, algo, sums = parse_release(text, where)
            except AptPinIndexError as exc:
                raise MirrorError(str(exc)) from exc
            codenames.add(
                _check_release_binding(text, date, suite_dir.name, snapshot, where)
            )
            newest = date if newest is None or date > newest else newest
            covered.add(inrelease)
            for path in sorted(p for p in suite_dir.rglob("*") if p.is_file()):
                if path == inrelease:
                    continue
                rel = path.relative_to(suite_dir).as_posix()
                listed = sums.get(rel)
                if listed is None:
                    msg = f"dists/{suite_dir.name}/{rel} is not listed in its InRelease"
                    raise MirrorError(msg)
                want_digest, want_size = listed
                if (
                    path.stat().st_size != want_size
                    or _digest(path, algo.lower()) != want_digest
                ):
                    msg = f"dists/{suite_dir.name}/{rel}: {algo} or size does not match its InRelease"
                    raise MirrorError(msg)
                covered.add(path)
                if re.fullmatch(r"[^/]+/binary-[^/]+/Packages(\.gz|\.xz)?", rel):
                    if f"/binary-{arch}/" not in f"/{rel}":
                        msg = (
                            f"dists/{suite_dir.name}/{rel} is not a binary-{arch} index"
                        )
                        raise MirrorError(msg)
                    for name, entry in _pool_entries(
                        _packages_text(path), f"dists/{suite_dir.name}/{rel}", arch
                    ).items():
                        pool.setdefault(name, []).append(entry)
    if len(codenames) != 1:
        msg = (
            f"{tree}: the InRelease files name different codenames {sorted(codenames)}"
        )
        raise MirrorError(msg)
    taken = datetime.strptime(snapshot, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    if newest is None or taken - newest > _SNAPSHOT_SKEW:
        msg = (
            f"{tree}: the newest signed InRelease Date is more than "
            f"{_SNAPSHOT_SKEW.days} days before the snapshot {snapshot}; a stale archive state?"
        )
        raise MirrorError(msg)
    debs = 0
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        if path in covered or path == root / SUMS:
            continue
        rel = path.relative_to(tree).as_posix() if path.is_relative_to(tree) else ""
        if not rel.startswith("pool/"):
            msg = f"{path.relative_to(root)}: not part of an apt mirror"
            raise MirrorError(msg)
        entries = pool.get(rel)
        if not entries:
            msg = f"{rel} is not listed in any verified index"
            raise MirrorError(msg)
        for algo, want, size in entries:
            if path.stat().st_size != size or _digest(path, algo) != want:
                msg = f"{rel}: {algo.upper()} or size does not match an index that lists it"
                raise MirrorError(msg)
        covered.add(path)
        debs += 1
    if debs == 0:
        msg = f"{tree}: no pool .deb files"
        raise MirrorError(msg)
    return sorted(
        (_digest(p, "sha256"), p.relative_to(root).as_posix()) for p in covered
    )


def write_sums(root: Path, sums: list[tuple[str, str]]) -> None:
    (root / SUMS).write_text(
        "".join(f"{digest}  {rel}\n" for digest, rel in sums), encoding="utf-8"
    )


def llvm_stage_packages(dockerfile: str) -> list[str]:
    """The package names the llvm-tarball stage installs with `apt-get install`."""
    stage = _LLVM_STAGE_RE.search(dockerfile)
    if stage is None:
        msg = "docker/ubuntu/Dockerfile has no llvm-tarball stage"
        raise MirrorError(msg)
    joined = re.sub(r"\\\n\s*", " ", stage.group("body"))
    found = _APT_INSTALL_RE.search(joined)
    if found is None:
        msg = "the llvm-tarball stage has no apt-get install"
        raise MirrorError(msg)
    words = found.group("rest").split()
    names: list[str] = []
    skip = False
    for word in words:
        if skip:
            skip = False
        elif word in ("-o", "-c", "-t"):
            skip = True
        elif not word.startswith("-"):
            names.append(word)
    if not names:
        msg = "the llvm-tarball stage installs no packages"
        raise MirrorError(msg)
    return names


def pinned_mirror_ref(dockerfile: str) -> str:
    """The `ARG APT_MIRROR_IMAGE=` default of docker/ubuntu/Dockerfile."""
    found = MIRROR_ARG_RE.findall(dockerfile)
    if len(found) != 1:
        msg = f"docker/ubuntu/Dockerfile needs exactly one ARG APT_MIRROR_IMAGE= line, found {len(found)}"
        raise MirrorError(msg)
    return found[0]


def pin_errors(dockerfile: str, snapshot_conf: str) -> list[str]:
    """Why the Dockerfile's mirror pin does not match `APT::Snapshot` (empty when it does)."""
    try:
        ref = pinned_mirror_ref(dockerfile)
    except MirrorError as exc:
        return [str(exc)]
    snapshot = read_snapshot_id(snapshot_conf)
    if snapshot is None:
        return ["apt-snapshot.conf has no APT::Snapshot line"]
    m = MIRROR_REF_RE.match(ref)
    if m is None:
        return [
            f"APT_MIRROR_IMAGE {ref!r} is not {IMAGE_REPO}:<snapshot>@sha256:<64 hex>"
        ]
    if m.group("tag") != snapshot:
        return [
            f"APT_MIRROR_IMAGE tag {m.group('tag')} != APT::Snapshot {snapshot}: "
            "publish a mirror for the new snapshot (apt-mirror workflow) and run "
            "'mise run deps:apt-mirror pin --digest <sha256:...>'"
        ]
    return []


def _keyring() -> Path:
    override = os.environ.get(f"{KEYRING_ENV_PREFIX}UBUNTU")
    return Path(override) if override else UBUNTU_KEYRING


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="deps:apt-mirror")
    sub = parser.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("verify", help="verify a captured mirror and write SHA256SUMS")
    v.add_argument("dir", type=Path)
    v.add_argument("--keyring", type=Path, default=None)
    sub.add_parser(
        "llvm-packages", help="print the llvm-tarball stage packages"
    ).add_argument("--repo", type=Path, required=True)
    p = sub.add_parser("pin", help="pin APT_MIRROR_IMAGE to the published digest")
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--digest", required=True)
    c = sub.add_parser(
        "check", help="fail unless APT_MIRROR_IMAGE matches APT::Snapshot"
    )
    c.add_argument("--repo", type=Path, required=True)
    sub.add_parser("image-repo", help="print the mirror's image repository")
    args = parser.parse_args(argv)
    if args.cmd == "image-repo":
        sys.stdout.write(IMAGE_REPO + "\n")
        return 0
    try:
        if args.cmd == "verify":
            sums = verify_mirror(args.dir, args.keyring or _keyring())
            write_sums(args.dir, sums)
            snapshot, arch = read_marker(args.dir)
            debs = sum(1 for _, rel in sums if "/pool/" in rel)
            sys.stdout.write(
                f"deps:apt-mirror: {arch} {snapshot}: {len(sums)} files verified "
                f"({debs} .deb); wrote {SUMS}\n"
            )
            return 0
        dockerfile_path = args.repo / "docker" / "ubuntu" / "Dockerfile"
        dockerfile = dockerfile_path.read_text(encoding="utf-8")
        conf = (
            args.repo / "unix/home/.config/mise/assets/container/apt-snapshot.conf"
        ).read_text(encoding="utf-8")
        if args.cmd == "llvm-packages":
            sys.stdout.write(" ".join(llvm_stage_packages(dockerfile)) + "\n")
            return 0
        if args.cmd == "pin":
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", args.digest):
                sys.stderr.write("deps:apt-mirror: --digest must be sha256:<64 hex>\n")
                return 2
            old = pinned_mirror_ref(dockerfile)
            snapshot = read_snapshot_id(conf)
            if snapshot is None:
                msg = "apt-snapshot.conf has no APT::Snapshot line"
                raise MirrorError(msg)
            new = f"{IMAGE_REPO}:{snapshot}@{args.digest}"
            dockerfile_path.write_text(
                dockerfile.replace(
                    f"ARG APT_MIRROR_IMAGE={old}\n", f"ARG APT_MIRROR_IMAGE={new}\n"
                ),
                encoding="utf-8",
            )
            sys.stdout.write(f"deps:apt-mirror: APT_MIRROR_IMAGE={new}\n")
            return 0
        errors = pin_errors(dockerfile, conf)
        for err in errors:
            sys.stderr.write(f"deps:apt-mirror: {err}\n")
        return 1 if errors else 0
    except MirrorError as exc:
        sys.stderr.write(f"deps:apt-mirror: {exc}; refused\n")
        return 1
