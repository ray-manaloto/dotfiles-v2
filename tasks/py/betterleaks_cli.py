"""Which betterleaks command line to use: one place for the 1.x / 2.x differences. Stdlib only.

The hooks run the betterleaks a host has installed, and a host can still be on 1.x while the repo pins 2.x
(a lock-step sync in progress, a stale PATH). Each scan picks the flow by the binary's major version, so a
host mid-sync keeps working; once every host is on 2.x the 1.x branches here and in `push_leak_scan.py` go.

An unreadable version answers 2: the 2.x flags make a 1.x binary exit non-zero, so a mistake fails closed.
A missing binary raises `OSError`, which every caller already treats as a refusal.
"""

from __future__ import annotations

import functools
import re
import subprocess


@functools.cache
def major(binary: str = "betterleaks") -> int:
    try:
        out = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        ).stdout
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"{binary} --version timed out") from exc
    match = re.search(r"(\d+)\.\d+\.\d+", out)
    return int(match.group(1)) if match else 2


def directory_scan(binary: str) -> list[str]:
    """Scan-a-directory command with allow-comment markers ignored (the path argument is appended by the caller)."""
    if major(binary) < 2:
        return [binary, "dir", "--ignore-gitleaks-allow"]
    return [binary, "fs", "--no-allow-signatures"]


def stdin_scan(binary: str = "betterleaks") -> list[str]:
    """Scan-stdin command with allow-comment markers ignored."""
    flag = "--ignore-gitleaks-allow" if major(binary) < 2 else "--no-allow-signatures"
    return [binary, "stdin", "--no-banner", "--redact", flag]
