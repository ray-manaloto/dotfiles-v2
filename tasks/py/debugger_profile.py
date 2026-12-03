#!/usr/bin/env python3
"""Validate the canonical seccomp policy used by the debugger container."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

PINNED_DEBUGGER_PROFILE_SHA256 = (
    "d8e5288a1e13f74520782ecb32d9cbb6735e99392f2cf3fa55e045224f5b1db6"
)


def validate_profile(path: Path) -> str | None:
    """Return an error unless path contains the exact pinned Moby policy."""
    try:
        profile = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return f"cannot read debugger seccomp profile: {exc}"

    if (
        not isinstance(profile, dict)
        or profile.get("defaultAction") != "SCMP_ACT_ERRNO"
        or not isinstance(profile.get("syscalls"), list)
        or not profile["syscalls"]
    ):
        return "debugger seccomp profile is not a usable Moby policy"

    canonical = json.dumps(profile, sort_keys=True, separators=(",", ":")).encode()
    if hashlib.sha256(canonical).hexdigest() != PINNED_DEBUGGER_PROFILE_SHA256:
        return "review changes to the pinned debugger seccomp profile"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--validate", type=Path, required=True, metavar="PROFILE")
    args = parser.parse_args(argv)
    error = validate_profile(args.validate)
    if error:
        sys.stderr.write(error + "\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
