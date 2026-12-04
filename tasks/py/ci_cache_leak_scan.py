#!/usr/bin/env python3
"""Stage, scan and promote the Image Build BuildKit layer cache (GHCR) by immutable digest.

No layer reaches the cache ref that PR builds import from (and that the public will read)
without having been leak-scanned. The flow, driven by ci.yml, is:

1. ``resolve``: confirm the per-run STAGING export exists and print its manifest digest.
2. ``scan``: scan that exact digest (never a tag) and fail closed:

   * betterleaks (``dir`` mode, redacted) over each extracted layer, one layer at a time so
     the largest layer fits on a hosted runner;
   * the private patterns from ``IMAGE_CACHE_PRIVATE_PATTERNS`` (one literal per line, held as
     an Actions secret so the values never enter the repository) over every regular tar
     member, including members whose names are unsafe to materialize;
   * a generic report of macOS home paths (``/Users/<name>/``), which third-party binaries
     carry from their own build hosts: listed for triage, not failed on.

0. ``visibility``: fail closed unless a package exists with the expected visibility.
3. ``promote``: copy only the scanned digest from the private STAGING package into the
   cache package (every blob by digest, then the manifest PUT to the cache tag) and verify
   the tag resolves to that digest. Staging lives in its own always-private package because
   GHCR visibility is per package: a staging tag in the public cache package would be
   readable before it was scanned.
4. ``cleanup``: delete this run's staging versions (and stale ones) from the staging package.

Only file paths, rule ids and counts are printed. Secret values and matched lines never are.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import hmac
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import IO, Any

ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
    )
)
MAC_HOME = re.compile(rb"/Users/(?!runner/|Shared/)[A-Za-z0-9._-]+/")
SHORTEST_PATTERN = 8
CHUNK = 1 << 20


class ScanError(RuntimeError):
    pass


DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def parse_digest_ref(ref: str) -> tuple[str, str, str]:
    """Split ``host/repo@sha256:<hex>``; a tag is mutable and is never scanned."""
    host, _, rest = ref.partition("/")
    repo, sep, digest = rest.rpartition("@")
    if not host or not sep or not repo or DIGEST.fullmatch(digest) is None:
        raise ScanError(
            "cache ref must be host/repository@sha256:<64 hex> (a digest, not a tag)"
        )
    return host, repo, digest


def parse_tag_ref(ref: str) -> tuple[str, str, str]:
    """Split ``host/repo:tag`` into its parts."""
    host, _, rest = ref.partition("/")
    repo, sep, tag = rest.rpartition(":")
    if not host or not sep or not repo or not tag or "/" in tag or "@" in rest:
        raise ScanError(f"cache ref must be host/repository:tag, got {ref!r}")
    return host, repo, tag


def private_patterns(raw: str) -> list[bytes]:
    """Literal patterns, one per line; a literal under 8 characters rejects the config."""
    patterns = [line.strip() for line in raw.splitlines() if line.strip()]
    short = sum(1 for p in patterns if len(p) < SHORTEST_PATTERN)
    if short:
        # Dropping a configured literal silently would let its leak through; scanning it would
        # match ordinary text on every layer. Reject the config so the owner fixes it. Count only.
        raise ScanError(
            f"IMAGE_CACHE_PRIVATE_PATTERNS holds {short} literal(s) shorter than "
            f"{SHORTEST_PATTERN} characters; refusing to scan (values are never printed)"
        )
    return [p.encode() for p in patterns]


class _SameHostAuthRedirect(urllib.request.HTTPRedirectHandler):
    """Follow https redirects only, keeping Authorization only on the same origin.

    GHCR answers blob reads with a redirect to a signed CDN URL; the registry
    bearer token must not travel there, nor over plaintext.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        target = urllib.parse.urlsplit(newurl)
        if target.scheme != "https":
            raise ScanError(f"refusing a non-https redirect to {target.netloc}")
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        source = urllib.parse.urlsplit(req.full_url)
        if new is not None and (target.scheme, target.netloc) != (
            source.scheme,
            source.netloc,
        ):
            new.remove_header("Authorization")
        return new


_OPENER = urllib.request.build_opener(_SameHostAuthRedirect())


def _open(
    url: str, headers: dict[str, str], method: str = "GET", data: Any = None
) -> Any:
    request = urllib.request.Request(url, headers=headers, method=method, data=data)
    return _OPENER.open(request, timeout=120)


class _Digesting:
    """Read-through wrapper that hashes and counts every byte of a blob."""

    def __init__(self, raw: IO[bytes]) -> None:
        self.raw = raw
        self.sha = hashlib.sha256()
        self.size = 0

    def read(self, n: int = -1) -> bytes:
        data = self.raw.read(n)
        self.sha.update(data)
        self.size += len(data)
        return data

    def verify(self, digest: str, size: int) -> None:
        while self.read(CHUNK):
            pass
        if f"sha256:{self.sha.hexdigest()}" != digest or (size and self.size != size):
            raise ScanError(f"blob {digest[:19]} failed its digest or size check")


def registry_token(
    host: str,
    repo: str,
    secret: str,
    user: str = "token",
    actions: str = "pull",
    also: tuple[str, ...] = (),
) -> str:
    """Bearer token for ``repo`` (plus extra ``repository:<repo>:<actions>`` scopes)."""
    query = urllib.parse.urlencode(
        [
            *(("scope", scope) for scope in (f"repository:{repo}:{actions}", *also)),
            ("service", host),
        ]
    )
    headers = {}
    if secret:
        basic = base64.b64encode(f"{user or 'token'}:{secret}".encode()).decode()
        headers["Authorization"] = f"Basic {basic}"
    with _open(f"https://{host}/token?{query}", headers) as response:
        token = json.load(response).get("token", "")
    if not token:
        raise ScanError(f"{host} returned no pull token for {repo}")
    return token


def download_blob(
    host: str,
    repo: str,
    descriptor: dict[str, Any],
    secret: str,
    user: str,
    dest: Path,
    attempts: int = 6,
) -> None:
    """Download one blob to ``dest``, resuming after a dropped or truncated stream.

    A multi-GB layer outlives a registry token and sometimes a connection; each attempt
    mints a fresh token and resumes with a Range request (or restarts when the server
    ignores it). The finished file must match the descriptor's digest and size.
    """
    digest = str(descriptor["digest"])
    size = int(descriptor.get("size", 0))
    have = 0
    dest.write_bytes(b"")
    last = "no attempt ran"
    for _ in range(attempts):
        token = registry_token(host, repo, secret, user)
        headers = {"Authorization": f"Bearer {token}"}
        if have:
            headers["Range"] = f"bytes={have}-"
        try:
            with _open(f"https://{host}/v2/{repo}/blobs/{digest}", headers) as response:
                if have and getattr(response, "status", 200) != 206:
                    have = 0
                with dest.open("r+b" if have else "wb") as out:
                    out.seek(have)
                    while chunk := response.read(CHUNK):
                        out.write(chunk)
                        have += len(chunk)
        except (OSError, http.client.HTTPException, urllib.error.URLError) as exc:
            last = type(exc).__name__
            have = dest.stat().st_size
            continue
        have = dest.stat().st_size
        if not size or have >= size:
            break
        last = f"stream ended at {have} of {size} bytes"
    sha = hashlib.sha256()
    with dest.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            sha.update(chunk)
    if f"sha256:{sha.hexdigest()}" != digest or (size and dest.stat().st_size != size):
        raise ScanError(f"blob {digest[:19]} failed its digest or size check ({last})")


def manifest_blobs(
    manifest: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The config and layer descriptors of a cache image manifest, every one scannable.

    Anything the scan could not read (an index, a non-sha256 digest, a missing size or
    config) is an error, never a skip: the promotion copies the whole manifest, so every
    descriptor in it must have been scanned.
    """
    layers = manifest.get("layers")
    config = manifest.get("config")
    if "manifests" in manifest or not isinstance(layers, list) or not layers:
        raise ScanError(
            "the cache manifest is not an image manifest listing layer blobs"
        )
    if not isinstance(config, dict):
        raise ScanError("the cache manifest has no config descriptor")
    for descriptor in (config, *layers):
        size = descriptor.get("size") if isinstance(descriptor, dict) else None
        if (
            not isinstance(descriptor, dict)
            or DIGEST.fullmatch(str(descriptor.get("digest", ""))) is None
            or not isinstance(size, int)
            or isinstance(size, bool)
            or size < 0
        ):
            raise ScanError(
                "the cache manifest has a descriptor that cannot be scanned "
                "(digest not sha256 or size missing)"
            )
    return config, layers


def layer_descriptors(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    return manifest_blobs(manifest)[1]


UNSAFE_PAYLOAD = "unsafe-member.txt"


def member_path(root: Path, index: int, name: str) -> tuple[Path, bool]:
    """Unique destination for tar member ``index`` and whether it keeps its own name.

    Each member gets its own directory, so a later entry at the same path cannot
    overwrite an earlier one before betterleaks reads it. A name that is unsafe to
    materialize (whiteout, ``..``, empty, over-long) still has a readable payload: it is
    written to a generated filename instead of being skipped.
    """
    parts = [p for p in PurePosixPath(name).parts if p not in ("/", ".")]
    generated = root / f"{index:07d}" / UNSAFE_PAYLOAD
    if not parts or ".." in parts or parts[-1].startswith(".wh."):
        return generated, False
    if any(len(p.encode(errors="surrogateescape")) > 200 for p in parts):
        return generated, False
    return root.joinpath(f"{index:07d}", *parts), True


def safe_label(index: int, name: str, patterns: list[bytes]) -> str:
    """A member name fit for logs: redacted when it holds a private pattern."""
    # Tar names carry no leading slash; absolute patterns must still match them.
    encoded = ("/" + name.lstrip("/")).encode(errors="surrogateescape")
    if any(p in encoded for p in patterns):
        return f"member #{index} (name redacted: holds a private pattern)"
    if member_path(Path("."), index, name)[1] is False:
        return f"member #{index} (unsafe name redacted)"
    return name


def extract_layer(
    stream: IO[bytes], root: Path, patterns: list[bytes]
) -> tuple[int, dict[str, list[str]]]:
    """Write regular files under ``root``; return file count and log-safe hit labels.

    ``private`` lists members whose content, name or link target holds a private
    pattern; ``mac-home`` lists files whose content holds a macOS home path.
    """
    hits: dict[str, list[str]] = {"private": [], "mac-home": []}
    files = 0
    tail = max([len(p) for p in patterns] + [256])
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for index, member in enumerate(tar):
            label = safe_label(index, member.name, patterns)
            named = "private pattern" in label or any(
                p in member.linkname.encode(errors="surrogateescape") for p in patterns
            )
            if named:
                hits["private"].append(label)
            if not member.isfile():
                continue
            dest, _kept = member_path(root, index, member.name)
            source = tar.extractfile(member)
            if source is None:
                continue
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                out = dest.open("wb")
            except (OSError, ValueError):
                # A name the filesystem refuses still has a payload to scan.
                dest = root / f"{index:07d}" / UNSAFE_PAYLOAD
                dest.parent.mkdir(parents=True, exist_ok=True)
                out = dest.open("wb")
                label = f"member #{index} (unsafe name redacted)"
            private = 0
            mac = False
            carry = b""
            with out:
                while chunk := source.read(CHUNK):
                    out.write(chunk)
                    window = carry + chunk
                    if not private:
                        private = next(
                            (i + 1 for i, p in enumerate(patterns) if p in window), 0
                        )
                    mac = mac or MAC_HOME.search(window) is not None
                    carry = window[-tail:]
            files += 1
            if private and not named:
                hits["private"].append(
                    f"{label} [pattern #{private} of {len(patterns)}]"
                )
            if mac:
                hits["mac-home"].append(label)
    return files, hits


def finding_label(root: Path, path: str, patterns: list[bytes]) -> str:
    """Map a betterleaks file path under ``root`` back to a log-safe member label."""
    try:
        rel = Path(path).relative_to(root)
    except ValueError:
        return "(outside the layer root)"
    index, *parts = rel.parts or ("?",)
    number = int(index) if index.isdigit() else -1
    if parts == [UNSAFE_PAYLOAD]:
        return f"member #{number} (unsafe name redacted)"
    return safe_label(number, "/".join(parts), patterns)


def _decompressed(response: Any, media_type: str) -> tuple[Any, Any]:
    if media_type.endswith("+zstd"):
        proc = subprocess.Popen(
            ["zstd", "-dc"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )

        def feed() -> None:
            assert proc.stdin is not None
            try:
                shutil.copyfileobj(response, proc.stdin, CHUNK)
            finally:
                proc.stdin.close()

        thread = threading.Thread(target=feed, daemon=True)
        thread.start()
        assert proc.stdout is not None
        return proc.stdout, (proc, thread)
    if media_type.endswith("+gzip") or media_type.endswith(".tar.gzip"):
        return gzip.GzipFile(fileobj=response), None
    if media_type.endswith(".tar") or media_type.endswith("tar"):
        return response, None
    raise ScanError(f"unsupported layer media type {media_type!r}")


def validate_report(text: str) -> list[dict[str, Any]]:
    """Parse a betterleaks JSON report; any shape but a list of findings is an error.

    betterleaks writes ``[]`` when nothing is found, so an empty file, an object, ``null``
    or a finding without a string ``RuleID`` and ``File`` is not evidence of zero findings.
    """
    if not text.strip():
        raise ScanError("betterleaks wrote an empty report")
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ScanError("betterleaks report is not valid JSON") from exc
    if not isinstance(data, list):
        raise ScanError(f"betterleaks report is a {type(data).__name__}, not a list")
    for position, item in enumerate(data):
        if not (
            isinstance(item, dict)
            and isinstance(item.get("RuleID"), str)
            and item["RuleID"]
            and isinstance(item.get("File"), str)
            and item["File"]
        ):
            raise ScanError(
                f"betterleaks report entry {position} has an unexpected shape"
            )
    return data


def betterleaks_findings(
    binary: str, config: str, root: Path, report: Path
) -> list[dict[str, Any]]:
    report.unlink(missing_ok=True)
    result = subprocess.run(
        [
            binary,
            "dir",
            str(root),
            "--config",
            config,
            "--redact",
            "--no-banner",
            "--log-level",
            "error",
            "--report-format",
            "json",
            "--report-path",
            str(report),
            "--exit-code",
            "0",
        ],
        check=False,
    )
    if result.returncode != 0:
        raise ScanError(f"betterleaks exited {result.returncode}")
    if not report.is_file():
        raise ScanError("betterleaks wrote no report")
    return validate_report(report.read_text(encoding="utf-8"))


POLICY_PATH = (
    Path(__file__).resolve().parents[2] / ".github" / "image-cache-leak-policy.json"
)


def load_policy(path: Path) -> frozenset[str]:
    """Rule ids whose findings block promotion; anything unlisted is report-only."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ScanError(f"leak scan policy {path.name} is unreadable") from exc
    ids = data.get("blocking_rule_ids") if isinstance(data, dict) else None
    if (
        not isinstance(ids, list)
        or not ids
        or not all(isinstance(i, str) and i for i in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ScanError(
            "leak scan policy needs a non-empty list of unique blocking_rule_ids"
        )
    return frozenset(ids)


def _glob_regex(glob: str) -> str | None:
    """A layer-path glob as a regex: `*` is one path segment's characters, a final `**` the rest."""
    parts = glob.split("/")
    if (
        glob.startswith("/")
        or len(parts) < 3
        or any(not part or part == ".." for part in parts)
        or any(
            "**" in part and (part != "**" or i != len(parts) - 1)
            for i, part in enumerate(parts)
        )
        or any(not re.fullmatch(r"[A-Za-z0-9._*+@-]+", part) for part in parts)
    ):
        return None
    body = [
        ".*" if part == "**" else re.escape(part).replace(r"\*", "[^/]*")
        for part in parts
    ]
    return "^" + "/".join(body) + "$"


def load_allowlist(path: Path) -> tuple[tuple[str, str], ...]:
    """(rule id, path regex) pairs that are report-only despite a blocking rule."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ScanError(f"leak scan policy {path.name} is unreadable") from exc
    entries = data.get("path_allowlist", []) if isinstance(data, dict) else None
    rules = (
        set(data.get("blocking_rule_ids") or []) if isinstance(data, dict) else set()
    )
    pairs: list[tuple[str, str]] = []
    for entry in entries if isinstance(entries, list) else [None]:
        rule = entry.get("rule_id") if isinstance(entry, dict) else None
        glob = entry.get("path_glob") if isinstance(entry, dict) else None
        reason = entry.get("reason") if isinstance(entry, dict) else None
        regex = _glob_regex(glob) if isinstance(glob, str) else None
        if (
            not isinstance(rule, str)
            or rule not in rules
            or regex is None
            or not (isinstance(reason, str) and reason.strip())
        ):
            raise ScanError(
                "leak scan policy path_allowlist entries need a blocking rule_id, "
                "a relative path_glob of 3 or more segments, and a reason"
            )
        pairs.append((rule, regex))
    return tuple(pairs)


def _is_allowlisted(
    item: dict[str, Any], root: Path | None, allow: tuple[tuple[str, str], ...]
) -> bool:
    if root is None or not allow:
        return False
    try:
        parts = Path(str(item["File"])).relative_to(root).parts
    except ValueError:
        return False
    # The first path part is the member index extract_layer prefixes to each file.
    rel = "/".join(parts[1:])
    return any(item["RuleID"] == rule and re.match(regex, rel) for rule, regex in allow)


def verify_policy_rules(binary: str, config: str, blocking: frozenset[str]) -> str:
    """Every blocking id must be a rule the resolved betterleaks config defines.

    A typo would otherwise silently downgrade a credential format to report-only.
    """
    shown = subprocess.run(
        [binary, "config", "show", "--config", config],
        check=False,
        capture_output=True,
        text=True,
    )
    if shown.returncode != 0:
        raise ScanError(f"betterleaks config show exited {shown.returncode}")
    known = set(re.findall(r"^id\s*=\s*['\"]([^'\"]+)['\"]", shown.stdout, re.M))
    missing = sorted(blocking - known)
    if missing:
        raise ScanError(
            "policy names rule ids the betterleaks config does not define: "
            + ", ".join(missing)
        )
    return shown.stdout


def split_findings(
    found: list[dict[str, Any]],
    blocking: frozenset[str],
    root: Path | None = None,
    allow: tuple[tuple[str, str], ...] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(blocking, report-only) findings by rule id; allowlisted paths are report-only."""
    hard = [
        item
        for item in found
        if item["RuleID"] in blocking and not _is_allowlisted(item, root, allow)
    ]
    return hard, [item for item in found if item not in hard]


CACHE_SCHEMA = 1


def _cache_material(
    binary: str, resolved_config: str, policy: Path, patterns: list[bytes]
) -> tuple[str, bytes]:
    """(public fingerprint, MAC key) for the per-layer clean cache.

    The fingerprint covers everything that decides a verdict except the secret patterns: the
    policy file, the resolved betterleaks rules, the betterleaks version and this scanner.
    The MAC key is stretched from the private patterns, so a cache entry written under other
    patterns, or forged by someone without them, fails verification and is ignored.
    """
    version = subprocess.run(
        [binary, "version"], check=False, capture_output=True, text=True
    )
    digest = hashlib.sha256()
    for part in (
        policy.read_bytes(),
        resolved_config.encode(),
        version.stdout.encode(),
        Path(__file__).read_bytes(),
    ):
        digest.update(hashlib.sha256(part).digest())
    key = hashlib.scrypt(
        b"\0".join(sorted(patterns)),
        salt=b"image-cache-layer-clean-v1",
        n=2**14,
        r=8,
        p=1,
        dklen=32,
    )
    return digest.hexdigest(), key


def _cache_mac(key: bytes, fingerprint: str, layers: dict[str, Any]) -> str:
    body = json.dumps(
        {"v": CACHE_SCHEMA, "fingerprint": fingerprint, "layers": layers},
        sort_keys=True,
    ).encode()
    return hmac.new(key, body, hashlib.sha256).hexdigest()


def load_layer_cache(path: Path, fingerprint: str, key: bytes) -> dict[str, Any]:
    """Clean-layer verdicts valid under this fingerprint and these patterns, else {}."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        layers = data["layers"]
        valid = (
            data["v"] == CACHE_SCHEMA
            and data["fingerprint"] == fingerprint
            and isinstance(layers, dict)
            and hmac.compare_digest(
                str(data["mac"]), _cache_mac(key, fingerprint, layers)
            )
        )
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    if not valid:
        return {}
    return {
        digest: entry
        for digest, entry in layers.items()
        if re.fullmatch(r"sha256:[0-9a-f]{64}", str(digest))
        and isinstance(entry, dict)
        and isinstance(entry.get("files"), int)
        and isinstance(entry.get("mac_home"), int)
        and isinstance(entry.get("reported"), dict)
    }


def save_layer_cache(
    path: Path, fingerprint: str, key: bytes, layers: dict[str, Any]
) -> None:
    body = {
        "v": CACHE_SCHEMA,
        "fingerprint": fingerprint,
        "layers": layers,
        "mac": _cache_mac(key, fingerprint, layers),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(body, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def fetch_manifest(
    host: str, repo: str, reference: str, auth: dict[str, str]
) -> tuple[bytes, str, str]:
    """Raw manifest bytes, their computed digest, and the registry's content type."""
    try:
        with _open(
            f"https://{host}/v2/{repo}/manifests/{reference}",
            {**auth, "Accept": ACCEPT},
        ) as response:
            raw = response.read()
            headers = getattr(response, "headers", None)
            media = headers.get("Content-Type", "") if headers is not None else ""
            claimed = (
                headers.get("Docker-Content-Digest", "") if headers is not None else ""
            )
    except urllib.error.HTTPError as exc:
        raise ScanError(
            f"no manifest at {host}/{repo}:{reference[:19]} (HTTP {exc.code})"
        ) from exc
    digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    if claimed and claimed != digest:
        raise ScanError(
            "the registry's digest header does not match the manifest bytes"
        )
    return raw, digest, media


def scan(args: argparse.Namespace) -> int:
    host, repo, digest = parse_digest_ref(args.ref)
    patterns = private_patterns(os.environ.get("IMAGE_CACHE_PRIVATE_PATTERNS", ""))
    if not patterns:
        sys.stderr.write(
            "cache-leak-scan: IMAGE_CACHE_PRIVATE_PATTERNS is unset; refusing to pass without them\n"
        )
        return 1
    token = registry_token(
        host,
        repo,
        os.environ.get("GHCR_TOKEN", ""),
        os.environ.get("GHCR_USER", ""),
    )
    auth = {"Authorization": f"Bearer {token}"}
    raw_manifest, manifest_digest, _ = fetch_manifest(host, repo, digest, auth)
    if manifest_digest != digest:
        raise ScanError("the manifest bytes do not hash to the requested digest")
    manifest = json.loads(raw_manifest)
    config, layers = manifest_blobs(manifest)
    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    lines = [
        f"### Cache leak scan: `{args.ref}`",
        "",
        f"- manifest digest scanned: `{manifest_digest}`",
        f"- layers: {len(layers)}; private patterns loaded: {len(patterns)}",
    ]
    blocking = load_policy(Path(getattr(args, "policy", "") or POLICY_PATH))
    allow = load_allowlist(Path(getattr(args, "policy", "") or POLICY_PATH))
    policy_path = Path(getattr(args, "policy", "") or POLICY_PATH)
    resolved = verify_policy_rules(args.betterleaks, args.config, blocking)
    cache_path = Path(args.layer_cache) if getattr(args, "layer_cache", "") else None
    fingerprint, mac_key = _cache_material(
        args.betterleaks, resolved, policy_path, patterns
    )
    clean_before = (
        load_layer_cache(cache_path, fingerprint, mac_key) if cache_path else {}
    )
    clean_now: dict[str, Any] = {}
    mac_home_skipped = 0
    skipped_layers = 0
    reported: dict[str, int] = {}
    failures: list[str] = []
    private_failures: list[str] = []
    mac_home: list[str] = []
    # The cache config names every cached step; scan it like a file.
    with _open(f"https://{host}/v2/{repo}/blobs/{config['digest']}", auth) as response:
        blob = _Digesting(response)
        data = blob.read()
        blob.verify(config["digest"], int(config.get("size", 0)))
    if any(p in data for p in patterns):
        failures.append(f"private pattern in cache config {config['digest'][:19]}")
    config_root = workdir / "cache-config"
    shutil.rmtree(config_root, ignore_errors=True)
    config_root.mkdir()
    (config_root / "cacheconfig.json").write_bytes(data)
    config_all = betterleaks_findings(
        args.betterleaks, args.config, config_root, workdir / "report-config.json"
    )
    config_found, config_soft = split_findings(config_all, blocking)
    for item in config_soft:
        reported[item["RuleID"]] = reported.get(item["RuleID"], 0) + 1
    shutil.rmtree(config_root, ignore_errors=True)
    failures.extend(
        f"betterleaks {item.get('RuleID', '?')} in cache config {config['digest'][:19]}"
        for item in config_found
    )
    lines.append(
        f"- cache config `{config['digest'][:19]}` {len(data)} bytes: "
        f"betterleaks blocking {len(config_found)}, report-only {len(config_soft)}"
    )
    for index, layer in enumerate(layers):
        digest = layer["digest"]
        root = workdir / f"layer-{index}"
        shutil.rmtree(root, ignore_errors=True)
        root.mkdir()
        known = clean_before.get(digest)
        if known is not None:
            # Same blob digest, same policy and patterns: it scanned clean, so it still is.
            skipped_layers += 1
            clean_now[digest] = known
            for rule, count in known["reported"].items():
                reported[rule] = reported.get(rule, 0) + int(count)
            mac_home_skipped += known["mac_home"]
            lines.append(
                f"- `{digest[:19]}` {int(layer.get('size', 0)) / 1e9:.2f} GB, "
                f"{known['files']} files: SKIPPED, clean under the current policy "
                f"fingerprint (report-only {sum(known['reported'].values())}, "
                f"mac-home {known['mac_home']})"
            )
            continue
        spool = workdir / f"layer-{index}.blob"
        download_blob(
            host,
            repo,
            layer,
            os.environ.get("GHCR_TOKEN", ""),
            os.environ.get("GHCR_USER", ""),
            spool,
        )
        with spool.open("rb") as response:
            stream, helper = _decompressed(response, str(layer.get("mediaType", "")))
            files, hits = extract_layer(stream, root, patterns)
            # Drain what follows the tar end marker so zstd sees the whole blob.
            while stream.read(CHUNK):
                pass
            if helper is not None:
                proc, thread = helper
                thread.join()
                if proc.wait() != 0:
                    raise ScanError(f"zstd failed on {digest}")
        spool.unlink()
        found_all = betterleaks_findings(
            args.betterleaks, args.config, root, workdir / f"report-{index}.json"
        )
        found, soft = split_findings(found_all, blocking, root, allow)
        layer_reported: dict[str, int] = {}
        for item in soft:
            reported[item["RuleID"]] = reported.get(item["RuleID"], 0) + 1
            layer_reported[item["RuleID"]] = layer_reported.get(item["RuleID"], 0) + 1
        shutil.rmtree(root, ignore_errors=True)
        size = int(layer.get("size", 0))
        lines.append(
            f"- `{digest[:19]}` {size / 1e9:.2f} GB, {files} files: "
            f"betterleaks blocking {len(found)}, report-only {len(soft)}, "
            f"private {len(hits['private'])}, mac-home {len(hits['mac-home'])}"
        )
        for item in found:
            where = finding_label(root, str(item.get("File", "")), patterns)
            failures.append(
                f"betterleaks {item.get('RuleID', '?')} in {digest[:19]}:{where}"
            )
        private_failures.extend(
            f"private pattern in {digest[:19]}:{name}" for name in hits["private"]
        )
        mac_home.extend(f"{digest[:19]}:{name}" for name in hits["mac-home"])
        if not found and not hits["private"]:
            clean_now[digest] = {
                "files": files,
                "reported": layer_reported,
                "mac_home": len(hits["mac-home"]),
            }
    if cache_path is not None:
        save_layer_cache(cache_path, fingerprint, mac_key, clean_now)
    lines.append(
        f"- layers skipped from the clean cache: {skipped_layers} of {len(layers)}"
    )
    if reported:
        top = sorted(reported.items(), key=lambda kv: (-kv[1], kv[0]))[:20]
        lines += [
            "",
            f"report-only betterleaks findings (never block): {sum(reported.values())} "
            + "("
            + ", ".join(f"{rule} {count}" for rule, count in top)
            + ")",
        ]
    lines += [
        "",
        f"macOS home path files (report-only): {len(mac_home) + mac_home_skipped}",
    ]
    if mac_home:
        lines += [
            "",
            "macOS home paths (triage; third-party build paths are expected):",
        ]
        lines += [f"- {name}" for name in mac_home[:200]]
    # Private-pattern hits first: the listing is capped, and they matter most.
    failures = private_failures + failures
    lines += ["", "FAIL" if failures else "PASS"]
    lines += [f"- {failure}" for failure in failures[:500]]
    text = "\n".join(lines) + "\n"
    sys.stdout.write(text)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as summary:
            summary.write(text)
    if failures:
        return 1
    # Only a clean scan names the digest it covered; the promote job reads exactly this value.
    if args.output_name:
        write_output(args.output_name, manifest_digest)
    return 0


def write_output(name: str, value: str) -> None:
    """Record ``name=value`` for later jobs (GITHUB_OUTPUT) and echo it to the log."""
    if (
        not re.fullmatch(r"[a-z][a-z0-9_]*", name or "")
        or DIGEST.fullmatch(value) is None
    ):
        raise ScanError(
            "refusing to write an output that is not a name and a sha256 digest"
        )
    sys.stdout.write(f"{name}={value}\n")
    target = os.environ.get("GITHUB_OUTPUT", "")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")


def _registry_auth(
    host: str, repo: str, actions: str, also: tuple[str, ...] = ()
) -> dict[str, str]:
    token = registry_token(
        host,
        repo,
        os.environ.get("GHCR_TOKEN", ""),
        os.environ.get("GHCR_USER", ""),
        actions,
        also,
    )
    return {"Authorization": f"Bearer {token}"}


def resolve(args: argparse.Namespace) -> int:
    """Confirm a staging export exists (it lists layer blobs) and print its digest."""
    host, repo, tag = parse_tag_ref(args.ref)
    if not tag.startswith(STAGE_PREFIX):
        raise ScanError(
            f"only {STAGE_PREFIX}* staging tags may be resolved for scanning"
        )
    raw, digest, _ = fetch_manifest(host, repo, tag, _registry_auth(host, repo, "pull"))
    layer_descriptors(json.loads(raw))
    write_output(args.output_name, digest)
    return 0


TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
STAGE_PREFIX = "stage-"


def _blob_exists(host: str, repo: str, digest: str, auth: dict[str, str]) -> bool:
    try:
        with _open(f"https://{host}/v2/{repo}/blobs/{digest}", auth, method="HEAD"):
            return True
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise


def copy_blob(
    host: str,
    source: str,
    target: str,
    descriptor: dict[str, Any],
    source_auth: dict[str, str],
    target_auth: dict[str, str],
) -> str:
    """Copy one blob between repositories of a registry by digest: present, mounted or copied."""
    digest = str(descriptor["digest"])
    if _blob_exists(host, target, digest, target_auth):
        return "present"
    query = urllib.parse.urlencode({"mount": digest, "from": source})
    with _open(
        f"https://{host}/v2/{target}/blobs/uploads/?{query}",
        target_auth,
        method="POST",
        data=b"",
    ) as response:
        status = getattr(response, "status", 202)
        location = response.headers.get("Location", "")
    if status == 201:
        if not _blob_exists(host, target, digest, target_auth):
            raise ScanError(f"blob {digest[:19]} did not appear after a mount")
        return "mounted"
    upload = urllib.parse.urlsplit(urllib.parse.urljoin(f"https://{host}/", location))
    if status != 202 or upload.scheme != "https" or upload.netloc != host:
        raise ScanError("the registry did not offer a same-host upload session")
    with tempfile.TemporaryFile() as spool:
        with _open(
            f"https://{host}/v2/{source}/blobs/{digest}", source_auth
        ) as response:
            blob = _Digesting(response)
            while chunk := blob.read(CHUNK):
                spool.write(chunk)
            blob.verify(digest, int(descriptor.get("size", 0)))
        size = spool.tell()
        spool.seek(0)
        target_url = upload.geturl() + ("&" if upload.query else "?")
        target_url += urllib.parse.urlencode({"digest": digest})
        with _open(
            target_url,
            {
                **target_auth,
                "Content-Type": "application/octet-stream",
                "Content-Length": str(size),
            },
            method="PUT",
            data=spool,
        ):
            pass
    return "copied"


def promote(args: argparse.Namespace) -> int:
    """Copy the scanned digest into the cache package and verify the tag resolves to it."""
    host, source, digest = parse_digest_ref(args.ref)
    dest_host, target, _ = parse_tag_ref(f"{args.dest}:x")
    if args.expect_digest != digest:
        raise ScanError("the scanned digest differs from the staged export digest")
    if dest_host != host or target == source:
        raise ScanError(
            "the promote target must be another package on the same registry"
        )
    if TAG.fullmatch(args.tag) is None or args.tag.startswith(STAGE_PREFIX):
        raise ScanError("the promote target must be a non-staging cache tag")
    source_auth = _registry_auth(host, source, "pull")
    target_auth = _registry_auth(
        host, target, "pull,push", also=(f"repository:{source}:pull",)
    )
    raw, got, media = fetch_manifest(host, source, digest, source_auth)
    if got != digest:
        raise ScanError("the manifest bytes do not hash to the scanned digest")
    manifest = json.loads(raw)
    config, layers = manifest_blobs(manifest)
    counts: dict[str, int] = {}
    for descriptor in (config, *layers):
        how = copy_blob(host, source, target, descriptor, source_auth, target_auth)
        counts[how] = counts.get(how, 0) + 1
    content_type = str(manifest.get("mediaType") or media)
    with _open(
        f"https://{host}/v2/{target}/manifests/{args.tag}",
        {**target_auth, "Content-Type": content_type},
        method="PUT",
        data=raw,
    ):
        pass
    tagged, promoted, _ = fetch_manifest(host, target, args.tag, target_auth)
    sys.stdout.write(
        f"blobs: {', '.join(f'{n} {how}' for how, n in sorted(counts.items()))}\n"
        f"scanned digest:  {digest}\npromoted digest: {promoted}\n"
    )
    if promoted != digest or tagged != raw:
        raise ScanError("the promoted tag does not resolve to the scanned digest")
    return 0


def _api(token: str, url: str, method: str = "GET") -> tuple[int, Any]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    with _open(url, headers, method=method) as response:
        body = response.read()
        status = getattr(response, "status", 200)
    return status, (json.loads(body) if body else None)


MAX_PAGES = 50


def stage_versions(
    owner: str, package: str, run_id: str, token: str, max_age_hours: int
) -> list[dict[str, Any]]:
    """Staging versions of this run (any attempt) and any staging version older than the cap."""
    cutoff = datetime.now(UTC) - timedelta(hours=max_age_hours)
    found: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        url = (
            f"https://api.github.com/users/{owner}/packages/container/{package}"
            f"/versions?per_page=100&page={page}"
        )
        _, versions = _api(token, url)
        if not isinstance(versions, list):
            raise ScanError("the package versions API returned an unexpected shape")
        for version in versions:
            tags = [
                str(t)
                for t in (
                    ((version.get("metadata") or {}).get("container") or {}).get("tags")
                    or []
                )
            ]
            created = str(version.get("created_at", ""))
            try:
                stale = datetime.fromisoformat(created.replace("Z", "+00:00")) < cutoff
            except ValueError:
                stale = False
            this_run = any(t.startswith(f"{STAGE_PREFIX}{run_id}-") for t in tags)
            if this_run or (stale and all(t.startswith(STAGE_PREFIX) for t in tags)):
                found.append({"id": version["id"], "tags": tags})
        if len(versions) < 100:
            return found
    raise ScanError(
        "the staging package has more versions than cleanup will page through"
    )


def cleanup(args: argparse.Namespace) -> int:
    """Delete this run's staging versions, and stale ones, from the staging package."""
    _host, repo, _ = parse_tag_ref(f"{args.repo}:x")
    owner, _, package = repo.partition("/")
    token = os.environ.get("GITHUB_TOKEN", "")
    if not (owner and package and token and args.run_id.isdigit()):
        raise ScanError("cleanup needs a repository, a numeric run id and GITHUB_TOKEN")
    if "staging" not in package:
        raise ScanError("cleanup only deletes versions of a staging package")
    deleted = 0
    for version in stage_versions(
        owner, package, args.run_id, token, args.max_age_hours
    ):
        status, _ = _api(
            token,
            f"https://api.github.com/users/{owner}/packages/container/{package}"
            f"/versions/{version['id']}",
            method="DELETE",
        )
        if status != 204:
            raise ScanError(f"deleting a staging version returned HTTP {status}")
        deleted += 1
    sys.stdout.write(f"staging versions for run {args.run_id}: deleted {deleted}\n")
    return 0


def visibility(args: argparse.Namespace) -> int:
    """Fail closed unless a GHCR package exists with exactly the expected visibility.

    A package first created by GITHUB_TOKEN from a public repository is created PUBLIC, so the
    workflow never creates one implicitly: a missing package (404) is an error, not a pass.
    """
    _host, repo, _ = parse_tag_ref(f"{args.package}:x")
    owner, _, package = repo.partition("/")
    token = os.environ.get("GITHUB_TOKEN", "")
    if not (owner and package and token) or args.expect not in ("private", "public"):
        raise ScanError(
            "visibility needs ghcr.io/<owner>/<package>, GITHUB_TOKEN and an expectation"
        )
    try:
        _, body = _api(
            token,
            f"https://api.github.com/users/{owner}/packages/container/{package}",
        )
    except urllib.error.HTTPError as exc:
        raise ScanError(
            f"package {package} could not be read (HTTP {exc.code}); it must already exist"
        ) from exc
    seen = body.get("visibility") if isinstance(body, dict) else None
    sys.stdout.write(f"package {package}: visibility {seen}, expected {args.expect}\n")
    if seen != args.expect:
        raise ScanError(f"package {package} is {seen}, expected {args.expect}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("scan", help="leak-scan one staged manifest digest")
    one.add_argument("--ref", required=True, help="host/repository@sha256:<digest>")
    one.add_argument("--workdir", required=True)
    one.add_argument("--betterleaks", required=True)
    one.add_argument("--config", required=True)
    one.add_argument("--summary", default="")
    one.add_argument("--policy", default="", help="blocking-rule policy JSON")
    one.add_argument(
        "--layer-cache",
        default="",
        help="JSON file of layer digests that scanned clean (read, then rewritten)",
    )
    one.add_argument("--output-name", default="", help="output written only on PASS")
    res = sub.add_parser(
        "resolve", help="confirm a staging export and print its digest"
    )
    res.add_argument("--ref", required=True, help="host/repository:stage-<run>-...")
    res.add_argument("--output-name", required=True)
    pro = sub.add_parser("promote", help="copy a scanned digest to the cache tag")
    pro.add_argument("--ref", required=True, help="host/staging-repo@sha256:<scanned>")
    pro.add_argument("--dest", required=True, help="host/cache-repo")
    pro.add_argument(
        "--expect-digest", required=True, help="digest the export job staged"
    )
    pro.add_argument("--tag", required=True)
    cle = sub.add_parser("cleanup", help="delete staging versions of a run")
    cle.add_argument("--repo", required=True, help="host/owner/staging-package")
    cle.add_argument("--run-id", required=True)
    cle.add_argument("--max-age-hours", type=int, default=24)
    vis = sub.add_parser(
        "visibility", help="fail unless a package has the expected visibility"
    )
    vis.add_argument("--package", required=True, help="ghcr.io/owner/package")
    vis.add_argument("--expect", required=True, choices=("private", "public"))
    args = parser.parse_args(argv)
    handlers = {
        "visibility": visibility,
        "scan": scan,
        "resolve": resolve,
        "promote": promote,
        "cleanup": cleanup,
    }
    try:
        return handlers[args.command](args)
    except (ScanError, urllib.error.URLError, tarfile.TarError, OSError) as exc:
        sys.stderr.write(f"cache-leak-scan: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
