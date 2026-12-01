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
import lzma
import re
import time
import tomllib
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
_FETCH_WORKERS = 8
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
    last: OSError | None = None
    for attempt in range(_FETCH_ATTEMPTS):
        try:
            with _OPENER.open(req, timeout=120) as resp:
                return resp.read()
        except AptPinIndexError:
            raise
        except OSError as exc:  # URLError, HTTPError and timeouts; snapshot.ubuntu.com returns sporadic 5xx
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
    )


def _release_text(raw: bytes) -> str:
    text = raw.decode("utf-8")
    if text.startswith("-----BEGIN PGP SIGNED MESSAGE-----"):
        body = text.split("\n\n", 1)[1]
        return body.split("\n-----BEGIN PGP SIGNATURE-----", 1)[0]
    return text


def parse_release(
    raw: bytes, url: str
) -> tuple[datetime, str, dict[str, tuple[str, int]]]:
    """Return the Date, the strongest hash's name and its `{path: (digest, size)}`."""
    fields: dict[str, list[str]] = {}
    current = ""
    for line in _release_text(raw).splitlines():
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


def read_index(
    src: Source,
    wanted: Collection[str] | None = None,
    get: Callable[[str], bytes] = fetch,
) -> Index:
    """Read and checksum-verify every Packages index of *src* (suites x components x arches)."""
    index = Index({arch: {} for arch in ARCHES})
    with ThreadPoolExecutor(max_workers=_FETCH_WORKERS) as pool:
        release_urls = [f"{src.base}dists/{suite}/InRelease" for suite in src.suites]
        releases = list(pool.map(get, release_urls))
        jobs: list[tuple[str, str, str, str, int, str]] = []
        for suite, url, raw in zip(src.suites, release_urls, releases, strict=True):
            date, algo, sums = parse_release(raw, url)
            index.date = max(index.date or date, date)
            for comp in src.components:
                for arch in ARCHES:
                    path = next(
                        (
                            f"{comp}/binary-{arch}/{n}"
                            for n in PACKAGES_FILES
                            if f"{comp}/binary-{arch}/{n}" in sums
                        ),
                        None,
                    )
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
            chosen = indexes_dir / sub
            if not chosen.is_dir():
                chosen = indexes_dir / src.name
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

    A source that cannot be read refuses only its own group. A package in no index, in both, or
    missing for one architecture refuses its group. Every refusal lands in `problems`.
    """
    wanted = set(packages)
    sources = build_sources(
        llvm,
        indexes_dir=indexes_dir,
        ubuntu_snapshot_id=ubuntu_snapshot_id,
        snapshot_view=snapshot_view,
    )
    problems: list[tuple[str | None, str]] = []
    refused: set[str] = set()
    skipped: set[str] = set()
    indexes: dict[str, Index] = {}
    other: dict[str, Index] = {}
    for name, src in sources.items():
        if name not in groups:
            # Read only to classify pins of an unasked group; an unreadable one stays unknown.
            try:
                other[name] = read_index(src, wanted, get)
            except AptPinIndexError, OSError, ValueError, lzma.LZMAError, EOFError:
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
            problems.append(
                (
                    None,
                    f"{pkg}: in {'no index' if not where else 'both ' + ' and '.join(where)}; refused",
                )
            )
            refused.update(groups)
            continue
        group = where[0]
        group_of[pkg] = group
        for arch in ARCHES:
            versions = indexes[group].packages[arch].get(pkg)
            if not versions:
                problems.append(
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
    )
