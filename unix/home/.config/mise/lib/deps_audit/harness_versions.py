"""Upstream latest-version lookup for the natively installed AI harnesses (stdlib only, no secrets).

Used by `deps:audit` (real `latest_version`) and by `harness_watch.py` (the daily upgrade and the
`dev.dotfiles-v2.release.detected` event). Each source is a public, unauthenticated endpoint:

* claude   `https://downloads.claude.ai/claude-code-releases/latest` (plain version text)
* codex    GitHub `openai/codex` latest release (`rust-v<version>` tag)
* opencode `https://opencode.ai/update/api/latest/cli/npm` (JSON `version`)
* agy      the Antigravity CLI auto-updater manifest for this platform (JSON `version`)

zcode has no native installer (mise manages it and the mise upgrade tools group covers it), so it is not listed here.
"""

from __future__ import annotations

import http.client
import json
import os
import platform
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

HARNESSES = ("claude", "codex", "opencode", "agy")
HTTP_TIMEOUT_S = 10
_VERSION_RE = re.compile(r"([0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?)")
_AGY_MANIFEST = "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/{platform}.json"

HttpGet = Callable[[str], str | None]


Latest = tuple[str, str]  # (version, release-notes URL)


def http_get(url: str) -> str | None:
    """Return the response body, or None on any transport or HTTP error."""
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json, text/plain",
            "User-Agent": "dotfiles-v2-harness-versions/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            return resp.read().decode("utf-8", "replace")
    except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
        return None


def parse_version(text: str | None) -> str | None:
    """First `x.y.z[-pre]` in `text`, or None."""
    m = _VERSION_RE.search(text or "")
    return m.group(1) if m else None


def version_key(
    ver: str,
) -> tuple[tuple[int, ...], int, tuple[tuple[int, int, str], ...]]:
    """Sort key: numeric core, then release (1) above any pre-release (0)."""
    core, _, pre = ver.partition("-")
    nums = tuple(int(p) for p in core.split(".") if p.isdigit())
    pre_key = tuple(
        (0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre.split(".") if p
    )
    return (nums, 0 if pre else 1, pre_key)


def is_newer(latest: str | None, installed: str | None) -> bool:
    if not latest or not installed:
        return False
    return version_key(latest) > version_key(installed)


_AGY_PLATFORMS = {
    ("Darwin", "arm64"): "darwin_arm64",
    ("Linux", "x86_64"): "linux_amd64",
    ("Linux", "amd64"): "linux_amd64",
    ("Linux", "aarch64"): "linux_arm64",
    ("Linux", "arm64"): "linux_arm64",
}


def agy_platform() -> str | None:
    """The updater-manifest platform, or None on an OS and architecture the CLI does not ship for."""
    return _AGY_PLATFORMS.get((platform.system(), platform.machine().lower()))


def _json_field(body: str | None, key: str) -> str | None:
    try:
        value = json.loads(body or "")
    except ValueError:
        return None
    ver = value.get(key) if isinstance(value, dict) else None
    return parse_version(ver) if isinstance(ver, str) else None


def _codex_latest(get: HttpGet) -> Latest | None:
    body = get("https://api.github.com/repos/openai/codex/releases/latest")
    try:
        rel = json.loads(body or "")
    except ValueError:
        return None
    if not isinstance(rel, dict):
        return None
    ver = parse_version(str(rel.get("tag_name") or ""))
    if not ver:
        return None
    url = rel.get("html_url") or "https://github.com/openai/codex/releases"
    return (ver, str(url))


def fetch_latest(tool: str, get: HttpGet = http_get) -> Latest | None:
    """Upstream latest version and release-notes URL for `tool`, or None when the lookup fails."""
    if tool == "claude":
        ver = parse_version(
            get("https://downloads.claude.ai/claude-code-releases/latest")
        )
        return (
            (ver, "https://github.com/anthropics/claude-code/blob/main/CHANGELOG.md")
            if ver
            else None
        )
    if tool == "codex":
        return _codex_latest(get)
    if tool == "opencode":
        ver = _json_field(
            get("https://opencode.ai/update/api/latest/cli/npm"), "version"
        )
        return (ver, "https://opencode.ai/changelog") if ver else None
    if tool == "agy":
        plat = agy_platform()
        if plat is None:
            return None
        url = _AGY_MANIFEST.format(platform=plat)
        ver = _json_field(get(url), "version")
        return (ver, url) if ver else None
    return None


def _binary(tool: str) -> str | None:
    """The binary `bootstrap:<tool>` installs (fixed path first), else the first on PATH."""
    home = Path.home()
    fixed = (
        home / ".opencode" / "bin" / tool
        if tool == "opencode"
        else home / ".local" / "bin" / tool
    )
    if fixed.is_file() and os.access(fixed, os.X_OK):
        return str(fixed)
    return shutil.which(tool)


def installed_version(tool: str, *, timeout: float = 5) -> str | None:
    """Version reported by `<tool> --version`, or None when the binary is absent or fails."""
    exe = _binary(tool)
    if not exe:
        return None
    try:
        out = subprocess.check_output(
            [exe, "--version"],
            text=True,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_version(out)
