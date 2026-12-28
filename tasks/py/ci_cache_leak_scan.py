#!/usr/bin/env python3
"""Scan every layer of an exported BuildKit registry cache for secrets and private paths.

The Image Build layer cache is published to GHCR. Before that package is made public, a
dispatch with ``cache_export`` runs this scan once per architecture and fails closed:

* betterleaks (``dir`` mode, redacted) over each extracted layer, one layer at a time so the
  largest layer fits on a hosted runner;
* the private patterns from ``IMAGE_CACHE_PRIVATE_PATTERNS`` (one literal per line, held as an
  Actions secret so the values never enter the repository) over every regular file;
* a generic report of macOS home paths (``/Users/<name>/``), which third-party binaries carry
  from their own build hosts: listed for triage, not failed on, unless a private pattern hits.

Only file paths, rule ids and counts are printed. Secret values and matched lines never are.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath
from typing import IO, Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import betterleaks_cli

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


def parse_ref(ref: str) -> tuple[str, str, str]:
    """Split ``host/repo:tag`` into its parts."""
    host, _, rest = ref.partition("/")
    repo, sep, tag = rest.rpartition(":")
    if not host or not sep or not repo or not tag or "/" in tag:
        raise ScanError(f"cache ref must be host/repository:tag, got {ref!r}")
    return host, repo, tag


def private_patterns(raw: str) -> list[bytes]:
    """Literal patterns, one per line; short values would match ordinary text."""
    patterns = [line.strip() for line in raw.splitlines() if line.strip()]
    return [p.encode() for p in patterns if len(p) >= SHORTEST_PATTERN]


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


def _open(url: str, headers: dict[str, str]) -> Any:
    request = urllib.request.Request(url, headers=headers)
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


def registry_token(host: str, repo: str, secret: str, user: str = "token") -> str:
    query = urllib.parse.urlencode(
        {"scope": f"repository:{repo}:pull", "service": host}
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


def layer_descriptors(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Layer blobs of an image-manifest cache (``layers``) or a cache index (``manifests``)."""
    if "layers" in manifest:
        items = manifest["layers"]
    else:
        items = [
            m
            for m in manifest.get("manifests", [])
            if "layer" in str(m.get("mediaType", ""))
        ]
    layers = [m for m in items if str(m.get("digest", "")).startswith("sha256:")]
    if not layers:
        raise ScanError("the cache manifest lists no layer blobs")
    return layers


def member_path(root: Path, index: int, name: str) -> Path | None:
    """Unique destination for tar member ``index``, or None for whiteouts and escaping paths.

    Each member gets its own directory, so a later entry at the same path cannot
    overwrite an earlier one before betterleaks reads it.
    """
    parts = [p for p in PurePosixPath(name).parts if p not in ("/", ".")]
    if not parts or ".." in parts or parts[-1].startswith(".wh."):
        return None
    return root.joinpath(f"{index:07d}", *parts)


def safe_label(index: int, name: str, patterns: list[bytes]) -> str:
    """A member name fit for logs: redacted when it holds a private pattern."""
    # Tar names carry no leading slash; absolute patterns must still match them.
    encoded = ("/" + name.lstrip("/")).encode(errors="surrogateescape")
    if any(p in encoded for p in patterns):
        return f"member #{index} (name redacted: holds a private pattern)"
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
            named = label != member.name or any(
                p in member.linkname.encode(errors="surrogateescape") for p in patterns
            )
            if named:
                hits["private"].append(label)
            if not member.isfile():
                continue
            dest = member_path(root, index, member.name)
            source = tar.extractfile(member)
            if dest is None or source is None:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            private = mac = False
            carry = b""
            with dest.open("wb") as out:
                while chunk := source.read(CHUNK):
                    out.write(chunk)
                    window = carry + chunk
                    private = private or any(p in window for p in patterns)
                    mac = mac or MAC_HOME.search(window) is not None
                    carry = window[-tail:]
            files += 1
            if private and not named:
                hits["private"].append(label)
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


def betterleaks_findings(
    binary: str, config: str, root: Path, report: Path
) -> list[dict[str, Any]]:
    v2 = betterleaks_cli.major(binary) >= 2
    if v2:
        command = [
            binary, "fs", "--config", config, "--redact", "--no-banner", "--silent",
            "--log-level", "error", "--output", str(report), "--exit-code", "0", "--", str(root),
        ]  # fmt: skip
    else:
        command = [
            binary, "dir", str(root), "--config", config, "--redact", "--no-banner",
            "--log-level", "error", "--report-format", "json", "--report-path", str(report),
            "--exit-code", "0",
        ]  # fmt: skip
    result = subprocess.run(command, check=False)
    if result.returncode != 0:
        raise ScanError(f"betterleaks exited {result.returncode}")
    data = json.loads(report.read_text(encoding="utf-8") or "null")
    # betterleaks 2 always writes {"schema_version", "findings": [...], "scan"}; 1.x wrote a bare array.
    # Any other shape is a scan that did not report, never "no findings".
    findings = data.get("findings") if v2 and isinstance(data, dict) else data
    if not isinstance(findings, list) or (v2 and not isinstance(data, dict)):
        raise ScanError("betterleaks wrote a report without a findings list")
    return findings


def finding_rule(item: dict[str, Any]) -> str:
    return str(item.get("rule_id") or item.get("RuleID") or "?")


def finding_path(item: dict[str, Any]) -> str:
    location = item.get("location")
    if isinstance(location, dict):
        return str(location.get("path", ""))
    return str(item.get("File") or "")


def report(args: argparse.Namespace, lines: list[str], failures: list[str]) -> int:
    lines += ["", "FAIL" if failures else "PASS"]
    lines += [f"- {failure}" for failure in failures[:500]]
    text = "\n".join(lines) + "\n"
    sys.stdout.write(text)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as summary:
            summary.write(text)
    return 1 if failures else 0


def scan(args: argparse.Namespace) -> int:
    host, repo, tag = parse_ref(args.ref)
    patterns = private_patterns(os.environ.get("IMAGE_CACHE_PRIVATE_PATTERNS", ""))
    lines = [f"### Cache leak scan: `{args.ref}`"]
    if not patterns:
        # Without the patterns we cannot safely redact paths in a layer report.
        reason = "IMAGE_CACHE_PRIVATE_PATTERNS is unset or has no usable patterns"
        sys.stderr.write(f"cache-leak-scan: {reason}\n")
        return report(args, lines, [reason])
    token = registry_token(
        host,
        repo,
        os.environ.get("GHCR_TOKEN", ""),
        os.environ.get("GHCR_USER", ""),
    )
    auth = {"Authorization": f"Bearer {token}"}
    try:
        with _open(
            f"https://{host}/v2/{repo}/manifests/{tag}", {**auth, "Accept": ACCEPT}
        ) as response:
            raw_manifest = response.read()
    except urllib.error.HTTPError as exc:
        raise ScanError(f"no cache manifest at {args.ref} (HTTP {exc.code})") from exc
    manifest = json.loads(raw_manifest)
    manifest_digest = f"sha256:{hashlib.sha256(raw_manifest).hexdigest()}"
    layers = layer_descriptors(manifest)
    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    lines += [
        "",
        # Before making the package public, confirm the tag still resolves to this digest.
        f"- manifest digest scanned: `{manifest_digest}`",
        f"- layers: {len(layers)}; private patterns loaded: {len(patterns)}",
    ]
    failures: list[str] = []
    mac_home: list[str] = []
    config = manifest.get("config") or {}
    if str(config.get("digest", "")).startswith("sha256:"):
        # The cache config names every cached step; scan it like a file.
        with _open(
            f"https://{host}/v2/{repo}/blobs/{config['digest']}", auth
        ) as response:
            blob = _Digesting(response)
            data = blob.read()
            blob.verify(config["digest"], int(config.get("size", 0)))
        if any(p in data for p in patterns):
            failures.append(f"private pattern in cache config {config['digest'][:19]}")
        config_root = workdir / "cache-config"
        shutil.rmtree(config_root, ignore_errors=True)
        config_root.mkdir()
        (config_root / "cacheconfig.json").write_bytes(data)
        config_found = betterleaks_findings(
            args.betterleaks, args.config, config_root, workdir / "report-config.json"
        )
        shutil.rmtree(config_root, ignore_errors=True)
        failures.extend(
            f"betterleaks {finding_rule(item)} in cache config {config['digest'][:19]}"
            for item in config_found
        )
        lines.append(
            f"- cache config `{config['digest'][:19]}` {len(data)} bytes: "
            f"betterleaks {len(config_found)}"
        )
    for index, layer in enumerate(layers):
        digest = layer["digest"]
        root = workdir / f"layer-{index}"
        shutil.rmtree(root, ignore_errors=True)
        root.mkdir()
        with _open(f"https://{host}/v2/{repo}/blobs/{digest}", auth) as response:
            blob = _Digesting(response)
            stream, helper = _decompressed(blob, str(layer.get("mediaType", "")))
            files, hits = extract_layer(stream, root, patterns)
            # Drain what follows the tar end marker so zstd and the hash see the whole blob.
            while stream.read(CHUNK):
                pass
            if helper is not None:
                proc, thread = helper
                thread.join()
                if proc.wait() != 0:
                    raise ScanError(f"zstd failed on {digest}")
            blob.verify(digest, int(layer.get("size", 0)))
        found = betterleaks_findings(
            args.betterleaks, args.config, root, workdir / f"report-{index}.json"
        )
        shutil.rmtree(root, ignore_errors=True)
        size = int(layer.get("size", 0))
        lines.append(
            f"- `{digest[:19]}` {size / 1e9:.2f} GB, {files} files: "
            f"betterleaks {len(found)}, private {len(hits['private'])}, mac-home {len(hits['mac-home'])}"
        )
        for item in found:
            where = finding_label(root, finding_path(item), patterns)
            failures.append(
                f"betterleaks {finding_rule(item)} in {digest[:19]}:{where}"
            )
        failures.extend(
            f"private pattern in {digest[:19]}:{name}" for name in hits["private"]
        )
        mac_home.extend(f"{digest[:19]}:{name}" for name in hits["mac-home"])
    if mac_home:
        lines += [
            "",
            "macOS home paths (triage; third-party build paths are expected):",
        ]
        lines += [f"- {name}" for name in mac_home[:200]]
    return report(args, lines, failures)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--betterleaks", required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--summary", default="")
    args = parser.parse_args(argv)
    try:
        return scan(args)
    except (ScanError, urllib.error.URLError, tarfile.TarError, OSError) as exc:
        sys.stderr.write(f"cache-leak-scan: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
