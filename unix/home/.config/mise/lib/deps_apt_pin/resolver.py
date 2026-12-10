"""Throwaway dual-arch `ubuntu:26.10` container resolver for `apt-cache policy` pins."""

from __future__ import annotations

import base64
import hashlib
import http.client
import io
import os
import re
import shlex
import shutil
import ssl
import subprocess
import sys
import tarfile
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from deps_apt_pin.rewriter import AptPinConfigError, is_exact_deb_version
from dotfiles_py.generated.deps_apt_pin_schema import AptPinSpan
from dotfiles_py.logging import get_logger

logger = get_logger("deps_apt_pin")

_FROM_UBUNTU_RE = re.compile(
    r"^\s*FROM\s+(?:--[^\s=]+=\S+\s+)*(?P<image>(?:docker\.io/(?:library/)?)?ubuntu:[0-9]+\.[0-9]+@sha256:[0-9a-f]{64})(?:\s+AS\s+\S+)?\s*(?:#.*)?$",
    re.IGNORECASE,
)
_SOURCE_NAME_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$")
_POLICY_HEADER_RE = re.compile(r"^([a-z0-9][a-z0-9+.-]*)(?::(?:amd64|arm64))?:\s*$")
_POLICY_CANDIDATE_RE = re.compile(r"^\s+Candidate:\s+(\S+)\s*$")

_DOCKER_TIMEOUT_S = 180
_HTTP_TIMEOUT_S = 30
_HEALTHZ_TIMEOUT_S = 2.0
# The pc apt cache tailnet address (tasks/lib/apt-cache.sh owns the shell copy): the SSH alias
# can resolve to a MagicDNS name another host does not resolve, while this address answers.
_PC_APT_CACHE_FALLBACK = "http://100.123.126.7:3142"


class AptPinResolveError(RuntimeError):
    """Raised when base image discovery, Docker invocation, or `apt-cache policy` fails."""


class AptPinKeyError(AptPinResolveError):
    """Raised when an apt repository signing key fails HTTPS or fingerprint verification."""


class AptPinDockerError(AptPinResolveError):
    """Raised when the throwaway Docker container fails to run."""


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects when fetching repository signing keys."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if not newurl.startswith("https://"):
            msg_err = f"{req.full_url}: redirected to non-HTTPS URL {newurl!r}; refused"
            raise AptPinKeyError(msg_err)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_HTTPS_OPENER = urllib.request.build_opener(_HttpsOnlyRedirectHandler)


def parse_dockerfile_ubuntu_image(dockerfile: Path) -> str:
    """Return the digest-pinned `ubuntu:<NN.MM>@sha256:...` base image from *dockerfile*."""
    if not dockerfile.is_file():
        msg = f"missing Dockerfile at {dockerfile}"
        raise AptPinResolveError(msg)
    text = dockerfile.read_text(encoding="utf-8")
    found: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _FROM_UBUNTU_RE.match(stripped)
        if match is not None:
            found.append(match.group("image"))
    if not found:
        msg = f"{dockerfile}: no digest-pinned `FROM ubuntu:<NN.MM>@sha256:...` found"
        raise AptPinResolveError(msg)
    if len(set(found)) != 1:
        msg = f"{dockerfile}: inconsistent Ubuntu base digests across stages: {sorted(set(found))}"
        raise AptPinResolveError(msg)
    return found[0]


def probe_apt_cache_url(
    host_alias: str = "pc",
    *,
    timeout_s: float = _HEALTHZ_TIMEOUT_S,
) -> str | None:
    """The healthy `acu-trial` apt cache URL: the resolved host first, else the pc tailnet address.

    The SSH alias can resolve to a MagicDNS name another host does not resolve (the Mac
    today), while the tailnet address answers. Only a URL whose `/healthz` responds is
    returned, never an unreachable cache. tasks/lib/apt-cache.sh owns the shell copy.
    """
    candidates: list[str] = []
    if shutil.which("ssh"):
        try:
            out = subprocess.check_output(
                ["ssh", "-G", host_alias],
                text=True,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                timeout=3,
            )
        except OSError, subprocess.SubprocessError:
            out = ""
        for line in out.splitlines():
            if line.startswith("hostname "):
                candidates.append(f"http://{line.split(None, 1)[1].strip()}:3142")
                break
    candidates.append(_PC_APT_CACHE_FALLBACK)

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for url in candidates:
        req = urllib.request.Request(
            f"{url}/healthz",
            headers={"User-Agent": "dotfiles-v2-deps-apt-pin/1.0"},
        )
        try:
            with opener.open(req, timeout=timeout_s) as resp:
                if 200 <= getattr(resp, "status", 200) < 400:
                    return url
        except OSError, ValueError, urllib.error.URLError, http.client.HTTPException:
            continue
    return None


def find_ca_bundle() -> Path | None:
    """Locate a host CA certificate bundle readable for bind-mounting into `ubuntu:26.10`."""
    candidates: list[Path] = []
    env_cert = os.environ.get("SSL_CERT_FILE", "").strip()
    if env_cert:
        candidates.append(Path(env_cert))
    default_ca = ssl.get_default_verify_paths().cafile
    if default_ca:
        candidates.append(Path(default_ca))
    candidates.extend(
        [
            Path("/etc/ssl/cert.pem"),
            Path("/etc/ssl/certs/ca-certificates.crt"),
        ]
    )
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def _crc24(data: bytes) -> int:
    """Compute OpenPGP CRC-24 over *data* (RFC 4880 §6.1)."""
    crc = 0xB704CE
    for byte in data:
        crc ^= byte << 16
        for _ in range(8):
            crc <<= 1
            if crc & 0x1000000:
                crc ^= 0x1864CFB
    return crc & 0xFFFFFF


def _decode_openpgp_bytes(raw_key: bytes) -> tuple[bytes, str]:
    """Return `(packet_bytes, ascii_armored_text)` from raw ASCII-armored or binary OpenPGP key."""
    try:
        text = raw_key.decode("utf-8")
    except UnicodeDecodeError:
        text = ""

    marker = "-----BEGIN PGP PUBLIC KEY BLOCK-----"
    end_marker = "-----END PGP PUBLIC KEY BLOCK-----"
    if text and marker in text:
        start_idx = text.index(marker)
        end_pos = text.find(end_marker, start_idx)
        if end_pos < 0:
            msg = "malformed ASCII-armored PGP public key (missing END marker after BEGIN)"
            raise AptPinKeyError(msg)
        end_idx = end_pos + len(end_marker)
        block = text[start_idx:end_idx].strip() + "\n"
        # Strip armor headers up to the first blank line (LF or CRLF).
        normalized = block.replace("\r\n", "\n")
        if "\n\n" not in normalized:
            msg = "malformed ASCII-armored PGP public key (missing header separator)"
            raise AptPinKeyError(msg)
        after_hdr = normalized.split("\n\n", 1)[1].split(end_marker, 1)[0]
        b64_lines = [
            ln.strip()
            for ln in after_hdr.splitlines()
            if ln.strip() and not ln.strip().startswith("=")
        ]
        try:
            packet_bytes = base64.b64decode("".join(b64_lines), validate=True)
        except ValueError as exc:
            msg = f"invalid base64 in PGP public key: {exc}"
            raise AptPinKeyError(msg) from exc
        return packet_bytes, normalized

    b64 = base64.b64encode(raw_key).decode("ascii")
    wrapped = "\n".join(b64[i : i + 76] for i in range(0, len(b64), 76))
    crc = base64.b64encode(_crc24(raw_key).to_bytes(3, "big")).decode("ascii")
    armored = f"{marker}\n\n{wrapped}\n={crc}\n{end_marker}\n"
    return raw_key, armored


def extract_openpgp_primary_fingerprints(raw_key: bytes) -> set[str]:
    """Parse RFC 4880 / 9580 tag-6 Public-Key packets and return uppercase hex fingerprints."""
    data, _ = _decode_openpgp_bytes(raw_key)
    if not data:
        msg = "empty PGP key payload"
        raise AptPinKeyError(msg)

    fingerprints: set[str] = set()
    pos = 0
    total = len(data)
    while pos < total:
        ptag = data[pos]
        if not (ptag & 0x80):
            msg = f"invalid OpenPGP packet header byte 0x{ptag:02x} at offset {pos}"
            raise AptPinKeyError(msg)

        if ptag & 0x40:
            tag = ptag & 0x3F
            if pos + 1 >= total:
                msg = "truncated OpenPGP new-format packet length"
                raise AptPinKeyError(msg)
            l0 = data[pos + 1]
            if l0 < 192:
                body_len = l0
                hdr_len = 2
            elif l0 <= 223:
                if pos + 2 >= total:
                    msg = "truncated OpenPGP 2-byte packet length"
                    raise AptPinKeyError(msg)
                body_len = ((l0 - 192) << 8) + data[pos + 2] + 192
                hdr_len = 3
            elif l0 == 255:
                if pos + 5 >= total:
                    msg = "truncated OpenPGP 5-byte packet length"
                    raise AptPinKeyError(msg)
                body_len = int.from_bytes(data[pos + 2 : pos + 6], "big")
                hdr_len = 6
            else:
                msg = f"unsupported OpenPGP partial body length at offset {pos}"
                raise AptPinKeyError(msg)
        else:
            tag = (ptag >> 2) & 0x0F
            len_type = ptag & 0x03
            if len_type == 0:
                if pos + 1 >= total:
                    msg = "truncated OpenPGP 1-byte packet length"
                    raise AptPinKeyError(msg)
                body_len = data[pos + 1]
                hdr_len = 2
            elif len_type == 1:
                if pos + 2 >= total:
                    msg = "truncated OpenPGP 2-byte packet length"
                    raise AptPinKeyError(msg)
                body_len = int.from_bytes(data[pos + 1 : pos + 3], "big")
                hdr_len = 3
            elif len_type == 2:
                if pos + 4 >= total:
                    msg = "truncated OpenPGP 4-byte packet length"
                    raise AptPinKeyError(msg)
                body_len = int.from_bytes(data[pos + 1 : pos + 5], "big")
                hdr_len = 5
            else:
                hdr_len = 1
                body_len = total - (pos + 1)

        body_start = pos + hdr_len
        body_end = body_start + body_len
        if body_end > total:
            msg = f"truncated OpenPGP packet body (needed {body_len} bytes at {body_start})"
            raise AptPinKeyError(msg)

        if tag == 6:
            body = data[body_start:body_end]
            if not body:
                msg = "empty OpenPGP tag-6 public key packet"
                raise AptPinKeyError(msg)
            version = body[0]
            if version == 4:
                digest = hashlib.sha1(
                    b"\x99" + len(body).to_bytes(2, "big") + body
                ).hexdigest()
                fingerprints.add(digest.upper())
            elif version == 6:
                digest = hashlib.sha256(
                    b"\x9b" + len(body).to_bytes(4, "big") + body
                ).hexdigest()
                fingerprints.add(digest.upper())
            else:
                msg = f"unsupported OpenPGP public key packet version {version}"
                raise AptPinKeyError(msg)

        pos = body_end

    if not fingerprints:
        msg = "PGP key contains no primary tag-6 public-key packet"
        raise AptPinKeyError(msg)
    return fingerprints


def _fetch_https_bytes(url: str) -> bytes:
    if not url.startswith("https://"):
        msg = f"apt key URL must use https:// (got {url!r})"
        raise AptPinKeyError(msg)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "dotfiles-v2-deps-apt-pin/1.0"},
    )
    try:
        with _HTTPS_OPENER.open(req, timeout=_HTTP_TIMEOUT_S) as resp:
            return resp.read()
    except (
        OSError,
        ValueError,
        urllib.error.URLError,
        http.client.HTTPException,
    ) as exc:
        msg = f"failed to fetch apt signing key {url}: {exc}"
        raise AptPinKeyError(msg) from exc


def fetch_and_verify_apt_key(
    url: str,
    fingerprints: Sequence[str],
    *,
    fetcher: Callable[[str], bytes] | None = None,
) -> str:
    """Download *url* over HTTPS, verify OpenPGP primary fingerprints, and return ASCII armor."""
    expected = {re.sub(r"\s+", "", fp).upper() for fp in fingerprints if fp.strip()}
    if not expected:
        msg = f"missing required fingerprint(s) for apt key {url}"
        raise AptPinKeyError(msg)
    raw = (fetcher or _fetch_https_bytes)(url)
    actual = extract_openpgp_primary_fingerprints(raw)
    missing = expected - actual
    unexpected = actual - expected
    if missing or unexpected:
        msg = (
            f"apt key {url} primary fingerprint mismatch: expected {sorted(expected)}, "
            f"got {sorted(actual)} (missing={sorted(missing)}, unexpected={sorted(unexpected)})"
        )
        raise AptPinKeyError(msg)
    _, armored = _decode_openpgp_bytes(raw)
    return armored


def _validate_deb822_value(
    name: str, field: str, raw_value: Any, *, default: str = ""
) -> str:
    if raw_value is None:
        return default
    raw_str = str(raw_value)
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_str):
        msg = f"[bootstrap.apt.sources.{name}] {field} contains invalid control characters or newlines"
        raise AptPinConfigError(msg)
    stripped = raw_str.strip(" ")
    return stripped if stripped else default


def render_deb822_source(
    name: str,
    src_cfg: Mapping[str, Any],
    armored_key: str,
) -> str:
    """Render a deb822 `.sources` file matching `mise bootstrap` `[bootstrap.apt.sources.*]`."""
    if _SOURCE_NAME_RE.fullmatch(name) is None:
        msg = f"invalid apt source name {name!r}"
        raise AptPinConfigError(msg)
    raw_uris = _validate_deb822_value(name, "uris", src_cfg.get("uris"))
    if not raw_uris:
        msg = f"[bootstrap.apt.sources.{name}] missing `uris`"
        raise AptPinConfigError(msg)
    uri_tokens = raw_uris.split(" ")
    uri_tokens = [tok for tok in uri_tokens if tok]
    suites = _validate_deb822_value(
        name, "suites", src_cfg.get("suites"), default="stonking"
    )
    raw_components = src_cfg.get("components")
    if raw_components is None:
        components = "" if suites.endswith("/") else "main"
    else:
        components = _validate_deb822_value(name, "components", raw_components)
    architectures = _validate_deb822_value(
        name, "architectures", src_cfg.get("architectures")
    )

    lines = [
        "Types: deb",
        f"URIs: {' '.join(uri_tokens)}",
        f"Suites: {suites}",
    ]
    if components:
        lines.append(f"Components: {components}")
    if architectures:
        lines.append(f"Architectures: {architectures}")
    lines.append("Signed-By:")
    for key_line in armored_key.strip().splitlines():
        lines.append(" " + key_line if key_line.strip() else " .")
    return "\n".join(lines) + "\n"


def prepare_extra_sources(
    config_text: str,
    rel_path: str,
    *,
    key_cache: dict[tuple[str, tuple[str, ...]], str] | None = None,
    fetcher: Callable[[str], bytes] | None = None,
) -> list[tuple[str, dict[str, Any], str]]:
    """Load and verify `[bootstrap.apt.sources.*]` from *config_text*."""
    parsed = tomllib.loads(config_text)
    bootstrap = parsed.get("bootstrap")
    if not isinstance(bootstrap, dict):
        return []
    apt_tbl = bootstrap.get("apt")
    if not isinstance(apt_tbl, dict):
        return []
    sources_tbl = apt_tbl.get("sources")
    if not isinstance(sources_tbl, dict):
        return []

    cache = key_cache if key_cache is not None else {}
    out: list[tuple[str, dict[str, Any], str]] = []
    for name, cfg in sources_tbl.items():
        if not isinstance(cfg, dict):
            msg = f"{rel_path}: [bootstrap.apt.sources.{name}] must be a table"
            raise AptPinConfigError(msg)
        if "ppa" in cfg and "uris" not in cfg:
            msg = f"{rel_path}: [bootstrap.apt.sources.{name}] `ppa` requires explicit `uris`/`key`/`fingerprint` for container resolution"
            raise AptPinConfigError(msg)
        key_url = str(cfg.get("key") or "").strip()
        raw_fp = cfg.get("fingerprint")
        fps: list[str]
        if isinstance(raw_fp, str):
            fps = [raw_fp]
        elif isinstance(raw_fp, list):
            fps = [str(x) for x in raw_fp]
        else:
            fps = []
        if not key_url or not fps:
            msg = f"{rel_path}: [bootstrap.apt.sources.{name}] must declare `key` and `fingerprint`"
            raise AptPinConfigError(msg)
        cache_key = (
            key_url,
            tuple(sorted(re.sub(r"\s+", "", fp).upper() for fp in fps)),
        )
        armored = cache.get(cache_key)
        if armored is None:
            armored = fetch_and_verify_apt_key(key_url, fps, fetcher=fetcher)
            cache[cache_key] = armored
        out.append((str(name), dict(cfg), armored))
    return out


def parse_apt_cache_policy(
    stdout: str,
    requested: Sequence[str],
    arch: str,
) -> dict[str, str]:
    """Parse `apt-cache policy` output into `{package: candidate_version}` (fail-closed)."""
    parsed: dict[str, str] = {}
    current_pkg: str | None = None
    for raw_line in stdout.splitlines():
        hdr = _POLICY_HEADER_RE.match(raw_line)
        if hdr is not None:
            current_pkg = hdr.group(1)
            continue
        if current_pkg is not None:
            cand = _POLICY_CANDIDATE_RE.match(raw_line)
            if cand is not None:
                parsed[current_pkg] = cand.group(1).strip()
                current_pkg = None

    resolved: dict[str, str] = {}
    for pkg in requested:
        cand = parsed.get(pkg)
        if cand is None:
            msg = f"apt-cache policy ({arch}) returned no entry for {pkg!r}"
            raise AptPinResolveError(msg)
        if cand == "(none)" or not is_exact_deb_version(cand):
            msg = f"apt-cache policy ({arch}) returned invalid candidate {cand!r} for {pkg!r}"
            raise AptPinResolveError(msg)
        resolved[pkg] = cand
    return resolved


def build_docker_base_cmd(
    docker_context: str | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Return `(docker_cmd_prefix, subprocess_env)` honoring optional `--context`."""
    env = dict(os.environ)
    ctx = (docker_context or "").strip()
    if not ctx and sys.platform == "darwin" and not env.get("DOCKER_HOST"):
        ctx = "desktop-linux"
    if ctx:
        env.pop("DOCKER_HOST", None)
        return ["docker", "--context", ctx], env
    return ["docker"], env


def _add_tar_bytes(
    tf: tarfile.TarFile,
    name: str,
    payload: bytes,
    *,
    mode: int = 0o644,
) -> None:
    info = tarfile.TarInfo(name=name)
    info.size = len(payload)
    info.mode = mode
    info.uid = 0
    info.gid = 0
    info.uname = "root"
    info.gname = "root"
    tf.addfile(info, io.BytesIO(payload))


def _build_container_input_tar(
    *,
    packages: Sequence[str],
    rendered_sources: Mapping[str, str],
    ca_bytes: bytes | None,
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        pkg_payload = ("\n".join(sorted(set(packages))) + "\n").encode("utf-8")
        _add_tar_bytes(tf, "packages.txt", pkg_payload)
        if rendered_sources:
            dir_info = tarfile.TarInfo(name="sources")
            dir_info.type = tarfile.DIRTYPE
            dir_info.mode = 0o755
            dir_info.uid = 0
            dir_info.gid = 0
            dir_info.uname = "root"
            dir_info.gname = "root"
            tf.addfile(dir_info)
            for sname, content in sorted(rendered_sources.items()):
                _add_tar_bytes(
                    tf,
                    f"sources/mise-{sname}.sources",
                    content.encode("utf-8"),
                )
        if ca_bytes is not None:
            _add_tar_bytes(tf, "ca-certificates.crt", ca_bytes)
    return buf.getvalue()


def _run_container_policy(
    *,
    image: str,
    arch: str,
    packages: Sequence[str],
    rendered_sources: Mapping[str, str],
    apt_cache_url: str | None,
    docker_context: str | None,
    ca_bundle: Path | None,
    runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> dict[str, str]:
    docker_prefix, env = build_docker_base_cmd(docker_context)
    run_fn = runner or subprocess.run

    ca_bytes = ca_bundle.read_bytes() if ca_bundle is not None else None
    tar_bytes = _build_container_input_tar(
        packages=packages,
        rendered_sources=rendered_sources,
        ca_bytes=ca_bytes,
    )

    apt_opts = [
        "-o",
        "Acquire::Retries=5",
        "-o",
        "Acquire::http::Timeout=30",
        "-o",
        "Acquire::https::Timeout=30",
    ]
    if ca_bytes is not None:
        apt_opts.extend(
            ["-o", "Acquire::https::CaInfo=/tmp/extra-sources/ca-certificates.crt"]
        )
    if apt_cache_url:
        apt_opts.extend(
            [
                "-o",
                f"Acquire::http::Proxy={apt_cache_url}",
                "-o",
                "Acquire::https::Proxy=DIRECT",
            ]
        )

    apt_opt_str = " ".join(shlex.quote(opt) for opt in apt_opts)
    container_script = (
        "mkdir -p /tmp/extra-sources\n"
        "tar -xzf - -C /tmp/extra-sources\n"
        "if [ -d /tmp/extra-sources/sources ]; then "
        "cp -f /tmp/extra-sources/sources/*.sources /etc/apt/sources.list.d/; "
        "fi\n"
        f"apt-get update -qq --error-on=any {apt_opt_str}\n"
        "xargs -r apt-cache policy -- < /tmp/extra-sources/packages.txt\n"
    )

    cmd: list[str] = [
        *docker_prefix,
        "run",
        "--rm",
        "-i",
        "--platform",
        f"linux/{arch}",
        "-e",
        "container=docker",
        "-e",
        "DEBIAN_FRONTEND=noninteractive",
        "-e",
        "LC_ALL=C",
        image,
        "bash",
        "-euo",
        "pipefail",
        "-c",
        container_script,
    ]

    try:
        proc = run_fn(
            cmd,
            env=env,
            input=tar_bytes,
            capture_output=True,
            text=False,
            timeout=_DOCKER_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        msg = f"docker run ({arch}) failed: {exc}"
        raise AptPinDockerError(msg) from exc

    stdout_text = (
        proc.stdout.decode("utf-8", errors="replace")
        if isinstance(proc.stdout, bytes)
        else (proc.stdout or "")
    )
    stderr_text = (
        proc.stderr.decode("utf-8", errors="replace")
        if isinstance(proc.stderr, bytes)
        else (proc.stderr or "")
    )

    if proc.returncode != 0:
        detail = (stderr_text or stdout_text).strip()
        msg = f"docker container ({arch}) exited {proc.returncode}: {detail[:500]}"
        raise AptPinDockerError(msg)

    return parse_apt_cache_policy(stdout_text, packages, arch)


def resolve_packages_in_container(
    *,
    image: str,
    arch: str,
    packages: Sequence[str],
    extra_sources: Sequence[tuple[str, dict[str, Any], str]] = (),
    apt_cache_url: str | None = None,
    docker_context: str | None = None,
    ca_bundle: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> tuple[dict[str, str], bool]:
    """Resolve *packages* for *arch* inside throwaway *image*, falling back off `acu-trial` once on error."""
    if not packages:
        return {}, False

    rendered_sources = {
        name: render_deb822_source(name, cfg, key_txt)
        for name, cfg, key_txt in extra_sources
    }
    if apt_cache_url:
        try:
            resolved = _run_container_policy(
                image=image,
                arch=arch,
                packages=packages,
                rendered_sources=rendered_sources,
                apt_cache_url=apt_cache_url,
                docker_context=docker_context,
                ca_bundle=ca_bundle,
                runner=runner,
            )
            return resolved, True
        except AptPinDockerError as exc:
            logger.warning(
                "apt_cache_proxy_fallback",
                arch=arch,
                error=str(exc),
            )

    resolved = _run_container_policy(
        image=image,
        arch=arch,
        packages=packages,
        rendered_sources=rendered_sources,
        apt_cache_url=None,
        docker_context=docker_context,
        ca_bundle=ca_bundle,
        runner=runner,
    )
    return resolved, False


def resolve_for_spans(
    *,
    image: str,
    spans: Sequence[AptPinSpan],
    extra_sources: Sequence[tuple[str, dict[str, Any], str]] = (),
    apt_cache_url: str | None = None,
    docker_context: str | None = None,
    ca_bundle: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> tuple[dict[str, dict[str, str]], bool]:
    """Concurrently resolve candidate versions for every `(arch, pkg)` referenced by *spans*."""
    by_arch: dict[str, list[str]] = {"amd64": [], "arm64": []}
    for span in spans:
        if span.arch is None:
            by_arch["amd64"].append(span.package)
            by_arch["arm64"].append(span.package)
        else:
            by_arch[span.arch.value].append(span.package)

    needed = {arch: sorted(set(pkgs)) for arch, pkgs in by_arch.items() if pkgs}
    if not needed:
        return {"amd64": {}, "arm64": {}}, False

    results: dict[str, dict[str, str]] = {"amd64": {}, "arm64": {}}
    cache_used_any = False

    with ThreadPoolExecutor(max_workers=len(needed)) as pool:
        futs = {
            arch: pool.submit(
                resolve_packages_in_container,
                image=image,
                arch=arch,
                packages=pkgs,
                extra_sources=extra_sources,
                apt_cache_url=apt_cache_url,
                docker_context=docker_context,
                ca_bundle=ca_bundle,
                runner=runner,
            )
            for arch, pkgs in needed.items()
        }
        for arch, fut in futs.items():
            resolved_map, used_cache = fut.result()
            results[arch] = resolved_map
            cache_used_any = cache_used_any or used_cache

    return results, cache_used_any
