"""Direct-index resolver for `deps:apt-pin`.

Ported from the sunset cpp-standard `apt_bump.py`. It reads the Ubuntu archive and apt.llvm.org
indexes straight from their mirrors for amd64 and arm64, verifies every index against the strongest
checksum and the size its release file lists (SHA512 on Ubuntu, SHA256 on apt.llvm.org), and returns
the newest version of each pinned package. The same indexes are what `APT::Snapshot` serves, so the
pins and the snapshot ID cannot disagree. Only https is read (plus `file:` for the offline vectors).
"""

from __future__ import annotations

import gzip
import hashlib
import http.client
import lzma
import os
import re
import shutil
import subprocess
import tempfile
import time
import tomllib
import urllib.parse
import urllib.request
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

ARCHES = ("amd64", "arm64")
UBUNTU_URI = "https://archive.ubuntu.com/ubuntu/"
UBUNTU_SNAPSHOT_URI = "https://snapshot.ubuntu.com/ubuntu/"
UBUNTU_SUITES = ("stonking", "stonking-updates", "stonking-security")
UBUNTU_COMPONENTS = ("main", "universe")
GROUPS = ("llvm", "ubuntu")

# Strongest first; a release file that lists neither is refused.
HASHES = ("SHA512", "SHA256")
# Compressed first: the smallest download whose checksum the release file lists.
PACKAGES_FILES = ("Packages.xz", "Packages.gz", "Packages")

SNAPSHOT_RE = re.compile(r'^APT::Snapshot "(?P<ts>[0-9]{8}T[0-9]{6}Z)";$', re.MULTILINE)
USER_AGENT = "dotfiles-v2-deps-apt-pin"
UBUNTU_KEYRING = Path(
    "/usr/share/keyrings/ubuntu-archive-keyring.gpg"
)  # package ubuntu-keyring
KEYRING_ENV_PREFIX = (
    "DEPS_APT_PIN_KEYRING_"  # + UBUNTU / LLVM: an absolute keyring path override
)
_FETCH_WORKERS = 8
_KEY_RECORD = "fp" + "r:"  # the colon-listing record that carries a key fingerprint
_FETCH_ATTEMPTS = 4


class AptPinIndexError(Exception):
    """An index that cannot be read or trusted; nothing derived from it is used."""


@dataclass  # schema-first-ignore: in-memory working state holding datetimes and sets, never serialized; the wire models are generated
class Source:
    """One apt source (`name` is its group)."""

    name: str
    base: str  # ends in "/"
    suites: tuple[str, ...]
    components: tuple[str, ...]
    key_url: str | None = (
        None  # the repo's `signed-by` key, fetched and fingerprint-checked
    )
    fingerprint: str | None = None


@dataclass  # schema-first-ignore: in-memory working state holding datetimes and sets, never serialized; the wire models are generated
class Index:
    """One source's packages per architecture and the newest Date of its release files."""

    packages: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    date: datetime | None = None


@dataclass  # schema-first-ignore: in-memory working state holding datetimes and sets, never serialized; the wire models are generated
class DirectResult:
    """What the direct resolver learned for one set of pinned packages."""

    candidates: dict[str, dict[str, str]]
    groups: dict[str, str]
    present: dict[str, dict[str, list[str]]]
    ubuntu_date: datetime | None
    problems: list[tuple[str | None, str]]
    refused_groups: set[str]
    availability_problems: list[tuple[str | None, str]] = field(default_factory=list)


class _HttpsRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to another https URL, so no index is ever read in the clear."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        if not newurl.startswith("https://"):
            msg_ = (
                f"{req.full_url}: redirected to {newurl}, which is not https; refused"
            )
            raise AptPinIndexError(msg_)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_HttpsRedirects)


def fetch(url: str) -> bytes:
    """GET *url* over https (or `file:` for offline vectors)."""
    if not url.startswith(("https://", "file:")):
        msg = f"{url}: only https (or the vectors' file: indexes) is read"
        raise AptPinIndexError(msg)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    last: Exception | None = None
    for attempt in range(_FETCH_ATTEMPTS):
        try:
            with _OPENER.open(req, timeout=120) as resp:
                return resp.read()
        except AptPinIndexError:
            raise
        except (
            OSError,
            http.client.HTTPException,
        ) as exc:  # URLError, HTTPError, timeouts, IncompleteRead; snapshot.ubuntu.com returns sporadic 5xx
            last = exc
            if url.startswith("file:") or attempt == _FETCH_ATTEMPTS - 1:
                break
            time.sleep(2.0 * (attempt + 1))
    msg = f"{url}: {last}"
    raise AptPinIndexError(msg) from last


def snapshot_id_from_date(date: datetime) -> str:
    return date.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def read_snapshot_id(text: str) -> str | None:
    match = SNAPSHOT_RE.search(text)
    return match["ts"] if match else None


def llvm_source(config_text: str) -> Source | None:
    """The `[bootstrap.apt.sources.llvm]` source of a config, or None when it has none."""
    data = tomllib.loads(config_text)
    llvm = data.get("bootstrap", {}).get("apt", {}).get("sources", {}).get("llvm")
    if not llvm:
        return None
    return Source(
        "llvm",
        str(llvm["uris"]),
        (str(llvm["suites"]),),
        tuple(str(llvm["components"]).split()),
        key_url=str(llvm["key"]) if llvm.get("key") else None,
        fingerprint=str(llvm["fingerprint"]) if llvm.get("fingerprint") else None,
    )


def _gpg_env(home: str) -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", ""), "GNUPGHOME": home, "LC_ALL": "C"}


def _run_gpg(
    args: list[str], home: str, data: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            args,
            input=data,
            capture_output=True,
            check=False,
            env=_gpg_env(home),
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        msg = f"{args[0]} could not run ({exc}); refused"
        raise AptPinIndexError(msg) from exc


def _primary_fingerprints(listing: str) -> set[str]:
    """Fingerprints of primary keys only: the record right after each `pub:` line."""
    out: set[str] = set()
    expect = False
    for line in listing.splitlines():
        kind = line.split(":", 1)[0]
        if kind == "pub":
            expect = True
        elif kind == "sub":
            expect = False
        elif line.startswith(_KEY_RECORD) and expect:
            out.add(line.split(":")[9].upper())
            expect = False
    return out


def _llvm_keyring(src: Source, get: Callable[[str], bytes], workdir: Path) -> Path:
    """Fetch the repo's `signed-by` key over https; keep only the key with the pinned fingerprint.

    The key blob is served from the package origin, so it is never trusted whole: it is imported
    into a scratch home and just the pinned primary key (and its subkeys) is exported as the ring.
    """
    if not src.key_url or not src.fingerprint:
        msg = (
            f"{src.name}: no keyring: set {KEYRING_ENV_PREFIX}{src.name.upper()} or give "
            "the source a key URL and fingerprint; refused"
        )
        raise AptPinIndexError(msg)
    pinned = src.fingerprint.upper()
    armored = get(src.key_url)
    # gpg's agent socket needs a short GNUPGHOME path, which the usual temp dir may not give
    scratch = Path(
        tempfile.mkdtemp(prefix="gk", dir="/tmp" if Path("/tmp").is_dir() else None)
    )
    try:
        return _export_pinned_key(src, armored, pinned, str(scratch), workdir)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _export_pinned_key(
    src: Source, armored: bytes, pinned: str, home: str, workdir: Path
) -> Path:
    listing = _run_gpg(
        ["gpg", "--batch", "--show-keys", "--with-colons", "--fingerprint"],
        home,
        armored,
    )
    primaries = _primary_fingerprints(listing.stdout.decode("utf-8", "replace"))
    if listing.returncode != 0 or pinned not in primaries:
        msg = (
            f"{src.key_url}: no primary key with fingerprint {src.fingerprint}; refused"
        )
        raise AptPinIndexError(msg)
    imported = _run_gpg(["gpg", "--batch", "--no-autostart", "--import"], home, armored)
    exported = _run_gpg(
        [
            "gpg",
            "--batch",
            "--no-autostart",
            "--export",
            "--export-options",
            "export-minimal",
            pinned,
        ],
        home,
    )
    if imported.returncode != 0 or exported.returncode != 0 or not exported.stdout:
        msg = f"{src.key_url}: the pinned key cannot be exported; refused"
        raise AptPinIndexError(msg)
    ring = workdir / f"{src.name}.gpg"
    ring.write_bytes(exported.stdout)
    return ring


def source_keyring(src: Source, get: Callable[[str], bytes], workdir: Path) -> Path:
    """The pinned keyring that must have signed *src*'s `InRelease` files."""
    override = os.environ.get(f"{KEYRING_ENV_PREFIX}{src.name.upper()}")
    if override:
        ring = Path(override)
    elif src.name == "ubuntu":
        ring = UBUNTU_KEYRING
    else:
        return _llvm_keyring(src, get, workdir)
    if not ring.is_absolute() or not ring.is_file():
        msg = f"{src.name}: keyring {ring} is not an existing absolute path; refused"
        raise AptPinIndexError(msg)
    return ring


_BAD_STATUS = (
    "BADSIG",
    "ERRSIG",
    "EXPSIG",
    "EXPKEYSIG",
    "REVKEYSIG",
    "NO_PUBKEY",
    "NODATA",
)


def _signature_ok(status: str) -> bool:
    """True only if every signature is good: a GOODSIG and VALIDSIG, no bad/expired/revoked."""
    kinds = [
        ln[len("[GNUPG:] ") :].split(" ", 1)[0]
        for ln in status.splitlines()
        if ln.startswith("[GNUPG:] ")
    ]
    return (
        "GOODSIG" in kinds
        and "VALIDSIG" in kinds
        and not any(k in _BAD_STATUS for k in kinds)
    )


def verify_inrelease(raw: bytes, url: str, keyring: Path, workdir: Path) -> bytes:
    """Return the signed text of a clearsigned `InRelease`, only if *keyring* signed it.

    `gpgv` (apt's own verifier) gives the verdict; `gpg --decrypt` over the same file and keyring
    then yields the cleartext, and must report a valid signature too. Unsigned, tampered, expired-key, revoked-key
    and wrong-key files all raise, so nothing is parsed that was not signed.
    """
    signed = workdir / "InRelease.in"
    signed.write_bytes(raw)
    done = _run_gpg(
        ["gpgv", "--status-fd", "1", "--keyring", str(keyring), str(signed)],
        str(workdir),
    )
    if done.returncode != 0 or not _signature_ok(
        done.stdout.decode("utf-8", "replace")
    ):
        detail = done.stderr.decode("utf-8", "replace").strip().splitlines()
        msg = (
            f"{url}: no valid signature from {keyring.name} "
            f"({detail[-1] if detail else 'gpgv failed'}); refused"
        )
        raise AptPinIndexError(msg)
    text = _run_gpg(
        [
            "gpg",
            "--batch",
            "--no-default-keyring",
            "--keyring",
            str(keyring),
            "--status-fd",
            "2",
            "--decrypt",
            str(signed),
        ],
        str(workdir),
    )
    if text.returncode != 0 or not _signature_ok(
        text.stderr.decode("utf-8", "replace")
    ):
        msg = f"{url}: the signed text could not be read back under {keyring.name}; refused"
        raise AptPinIndexError(msg)
    return text.stdout


def parse_release(
    raw: bytes, url: str
) -> tuple[datetime, str, dict[str, tuple[str, int]]]:
    """Return the Date, the strongest hash's name and its `{path: (digest, size)}`.

    *raw* must already be the signature-verified text (`verify_inrelease`); armor is refused.
    """
    text = raw.decode("utf-8")
    if text.lstrip().startswith("-----BEGIN PGP"):
        msg = f"{url}: unverified PGP-armored release text; refused"
        raise AptPinIndexError(msg)
    fields: dict[str, list[str]] = {}
    current = ""
    for line in text.splitlines():
        if line.startswith(" ") and current:
            fields[current].append(line.strip())
        elif ":" in line:
            current, _, value = line.partition(":")
            fields[current] = [value.strip()] if value.strip() else []
    if not fields.get("Date"):
        msg = f"{url}: the release file has no Date"
        raise AptPinIndexError(msg)
    try:
        date = parsedate_to_datetime(fields["Date"][0]).astimezone(UTC)
    except (TypeError, ValueError) as exc:
        msg = f"{url}: the release file's Date is malformed: {exc}"
        raise AptPinIndexError(msg) from exc
    for algo in HASHES:
        if algo in fields:
            sums: dict[str, tuple[str, int]] = {}
            for entry in fields[algo]:
                try:
                    digest, size, path = entry.split()
                    sums[path] = (digest.lower(), int(size))
                except ValueError as exc:
                    msg = f"{url}: malformed {algo} line {entry!r}; refused"
                    raise AptPinIndexError(msg) from exc
            return date, algo, sums
    msg = f"{url}: the release file lists no {' or '.join(HASHES)} checksums; refused"
    raise AptPinIndexError(msg)


def _decompress(name: str, data: bytes) -> str:
    if name.endswith(".xz"):
        data = lzma.decompress(data)
    elif name.endswith(".gz"):
        data = gzip.decompress(data)
    return data.decode("utf-8")


def parse_packages(
    text: str, wanted: Collection[str] | None = None
) -> dict[str, list[str]]:
    """`{package: [versions]}` of a Packages file, limited to *wanted* names when given."""
    found: dict[str, list[str]] = {}
    for stanza in text.split("\n\n"):
        name = version = None
        for line in stanza.splitlines():
            if line.startswith("Package:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("Version:"):
                version = line.split(":", 1)[1].strip()
        if name and version and (wanted is None or name in wanted):
            found.setdefault(name, []).append(version)
    return found


def _file_url_path(url: str) -> Path:
    """The local path a `file:` URL names (the --indexes vectors and an extracted mirror)."""
    return Path(urllib.request.url2pathname(urllib.parse.urlparse(url).path))


def _index_path(
    base: str, suite: str, comp: str, arch: str, sums: dict[str, tuple[str, int]]
) -> str | None:
    """The Packages index to read, or None when the release file lists none.

    A `file:` base (the OCI apt mirror extracted to a tree) may hold only some of the
    compressions its verbatim InRelease lists: the mirror stores what the snapshot served
    (for example Packages.gz), while the InRelease lists every name it published, Packages.xz
    first. So for `file:` a listed name that is absent on disk falls through to the next one
    instead of fetching a path the tree does not have.
    """
    listed = [
        f"{comp}/binary-{arch}/{name}"
        for name in PACKAGES_FILES
        if f"{comp}/binary-{arch}/{name}" in sums
    ]
    if not listed or not base.startswith("file:"):
        return listed[0] if listed else None
    for path in listed:
        if _file_url_path(f"{base}dists/{suite}/{path}").is_file():
            return path
    msg = (
        f"{base}dists/{suite}/{comp}/binary-{arch}: the mirror holds none of the listed "
        f"Packages indexes ({', '.join(listed)}); refused"
    )
    raise AptPinIndexError(msg)


def read_index(
    src: Source,
    wanted: Collection[str] | None = None,
    get: Callable[[str], bytes] = fetch,
) -> Index:
    """Read and checksum-verify every Packages index of *src* (suites x components x arches)."""
    index = Index({arch: {} for arch in ARCHES})
    with (
        tempfile.TemporaryDirectory(prefix="apt-pin-gpg-") as tmp,
        ThreadPoolExecutor(max_workers=_FETCH_WORKERS) as pool,
    ):
        workdir = Path(tmp)
        keyring = source_keyring(src, get, workdir)
        release_urls = [f"{src.base}dists/{suite}/InRelease" for suite in src.suites]
        releases = list(pool.map(get, release_urls))
        jobs: list[tuple[str, str, str, str, int, str]] = []
        for suite, url, raw in zip(src.suites, release_urls, releases, strict=True):
            date, algo, sums = parse_release(
                verify_inrelease(raw, url, keyring, workdir), url
            )
            index.date = max(index.date or date, date)
            for comp in src.components:
                for arch in ARCHES:
                    path = _index_path(src.base, suite, comp, arch, sums)
                    if path is None:
                        msg = f"{url}: no {comp}/binary-{arch} Packages index listed"
                        raise AptPinIndexError(msg)
                    digest, size = sums[path]
                    jobs.append(
                        (
                            arch,
                            f"{src.base}dists/{suite}/{path}",
                            algo,
                            digest,
                            size,
                            path,
                        )
                    )
        blobs = list(pool.map(get, [j[1] for j in jobs]))
    for (arch, purl, algo, digest, size, path), data in zip(jobs, blobs, strict=True):
        if len(data) != size or hashlib.new(algo.lower(), data).hexdigest() != digest:
            msg = (
                f"{purl}: does not match the {algo} checksum and size in its release "
                "file; refused"
            )
            raise AptPinIndexError(msg)
        for name, versions in parse_packages(_decompress(path, data), wanted).items():
            index.packages[arch].setdefault(name, []).extend(versions)
    return index


def build_sources(
    llvm: Source | None,
    *,
    indexes_dir: Path | None,
    ubuntu_snapshot_id: str | None = None,
    snapshot_view: bool = False,
) -> dict[str, Source]:
    """The sources to read. *snapshot_view* points Ubuntu at the pinned snapshot's indexes."""
    if snapshot_view and ubuntu_snapshot_id is None and indexes_dir is None:
        msg = "snapshot view needs the current APT::Snapshot ID"
        raise AptPinIndexError(msg)
    base = UBUNTU_URI
    if snapshot_view and ubuntu_snapshot_id:
        base = f"{UBUNTU_SNAPSHOT_URI}{ubuntu_snapshot_id}/"
    ubuntu = Source("ubuntu", base, UBUNTU_SUITES, UBUNTU_COMPONENTS)
    found: dict[str, Source] = {"ubuntu": ubuntu}
    if llvm is not None:
        found["llvm"] = llvm
    for src in found.values():
        if indexes_dir is not None:
            sub = (
                "ubuntu-snapshot"
                if (snapshot_view and src.name == "ubuntu")
                else src.name
            )
            chosen = (
                indexes_dir / sub
            )  # the snapshot view never falls back to the live tree
            src.base = chosen.resolve().as_uri()
        src.base = src.base.rstrip("/") + "/"
    return found


def newest(versions: list[str], compare: Callable[[str, str], int]) -> str:
    best = versions[0]
    for v in versions[1:]:
        if compare(v, best) > 0:
            best = v
    return best


def resolve_direct(
    packages: Collection[str],
    *,
    llvm: Source | None,
    indexes_dir: Path | None,
    groups: tuple[str, ...],
    compare: Callable[[str, str], int],
    get: Callable[[str], bytes] = fetch,
    ubuntu_snapshot_id: str | None = None,
    snapshot_view: bool = False,
) -> DirectResult:
    """Newest version per `{arch: {package}}` from the verified indexes of the asked groups.

    A source that cannot be read refuses only its own group. A package unavailable from the
    selected indexes also refuses its group; index failures and valid-index availability
    refusals are kept separate in `problems` and `availability_problems`.
    """
    wanted = set(packages)
    sources = build_sources(
        llvm,
        indexes_dir=indexes_dir,
        ubuntu_snapshot_id=ubuntu_snapshot_id,
        snapshot_view=snapshot_view,
    )
    problems: list[tuple[str | None, str]] = []
    availability_problems: list[tuple[str | None, str]] = []
    refused: set[str] = set()
    skipped: set[str] = set()
    indexes: dict[str, Index] = {}
    other: dict[str, Index] = {}
    for name, src in sources.items():
        if name not in groups:
            # Read only to classify pins of an unasked group; an unreadable one stays unknown.
            try:
                other[name] = read_index(src, wanted, get)
            except (AptPinIndexError, OSError, ValueError, lzma.LZMAError, EOFError):
                skipped.add(name)
            continue
        try:
            indexes[name] = read_index(src, wanted, get)
        except (AptPinIndexError, OSError, ValueError, lzma.LZMAError, EOFError) as exc:
            refused.add(name)
            problems.append((name, f"{name}: index unreadable: {exc}"))
    candidates: dict[str, dict[str, str]] = {arch: {} for arch in ARCHES}
    present: dict[str, dict[str, list[str]]] = {arch: {} for arch in ARCHES}
    group_of: dict[str, str] = {}
    for pkg in sorted(wanted):
        where = [
            g
            for g, idx in indexes.items()
            if any(pkg in idx.packages[a] for a in ARCHES)
        ]
        if len(where) != 1:
            if not where and (
                refused
                or skipped
                or any(
                    any(pkg in idx.packages[a] for a in ARCHES)
                    for idx in other.values()
                )
            ):
                # A package of a source that was not asked for or could not be read.
                continue
            availability_problems.append(
                (
                    None,
                    f"{pkg}: in {'no index' if not where else 'both ' + ' and '.join(where)}; refused",
                )
            )
            refused.update(groups)
            continue
        group = where[0]
        twin = [
            n for n, idx in other.items() if any(pkg in idx.packages[a] for a in ARCHES)
        ]
        if twin:
            # Published by an unasked source too: which one a pin means is not decidable by the filter.
            availability_problems.append(
                (
                    None,
                    f"{pkg}: in both {group} and {' and '.join(twin)}; refused",
                )
            )
            refused.update(groups)
            continue
        group_of[pkg] = group
        for arch in ARCHES:
            versions = indexes[group].packages[arch].get(pkg)
            if not versions:
                availability_problems.append(
                    (group, f"{pkg}: not in the {group} index for {arch}; refused")
                )
                refused.add(group)
                break
            present[arch][pkg] = versions
            candidates[arch][pkg] = newest(versions, compare)
    ubuntu = indexes.get("ubuntu")
    return DirectResult(
        candidates=candidates,
        groups=group_of,
        present=present,
        ubuntu_date=ubuntu.date if ubuntu else None,
        problems=problems,
        refused_groups=refused,
        availability_problems=availability_problems,
    )
