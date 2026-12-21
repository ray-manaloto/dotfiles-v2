#!/usr/bin/env python3
"""Doctor row mac-docker-gc-policy (D171, #1212): Docker Desktop's BuildKit GC keeps the build cache mounts.

Repo part (every scope): `assets/docker/desktop-daemon-gc.json` declares an enabled `builder.gc.policy` whose
`type=exec.cachemount` rule has an `until=` keep duration, and `config.macos.toml` merges it into
`~/.docker/daemon.json`.

Live part (the Mac host with Docker Desktop installed, by the converge lib's `mac_host`; skipped in CI, repo scope,
containers, the VM and other hosts; a missing daemon.json is drift): the live file carries every declared key and the running engine's `buildx inspect`
GC rules equal the declared ones (Docker Desktop reads the file only at start). A difference fails; the
converge task `docker:desktop-converge` (lib/docker_desktop.py) fixes it in a guarded window.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# Doctor checks run from the repo root (the canary runner: from its fixture tree).
ROOT = Path.cwd()
ASSET = ROOT / "unix/home/.config/mise/assets/docker/desktop-daemon-gc.json"
MACOS_CONFIG = ROOT / "unix/home/.config/mise/config.macos.toml"
ENTRY = '"~/.docker/daemon.json/buildkit-gc"'
APPLY = "mise run docker:desktop-converge"


def say(line: str) -> None:
    sys.stdout.write(line + "\n")


def repo_errors() -> list[str]:
    try:
        gc = json.loads(ASSET.read_text(encoding="utf-8"))["builder"]["gc"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [f"cannot read builder.gc from {ASSET.relative_to(ROOT)}: {exc}"]
    if not isinstance(gc, dict):
        return ["builder.gc must be an object"]
    errors = []
    if gc.get("enabled") is not True:
        errors.append("builder.gc.enabled must be true")
    rules = gc.get("policy")
    if not isinstance(rules, list) or not rules:
        return [*errors, "builder.gc.policy must be a non-empty list"]
    cache_rules = [
        r
        for r in rules
        if isinstance(r, dict)
        and isinstance(r.get("filter", []), list)
        and "type=exec.cachemount" in r.get("filter", [])
    ]
    if len(cache_rules) != 1 or not any(
        str(f).startswith("until=") for f in cache_rules[0].get("filter", [])
    ):
        errors.append(
            "exactly one policy rule must filter type=exec.cachemount with an until= keep duration"
        )
    for rule in rules:
        if not isinstance(rule, dict) or not isinstance(rule.get("filter", []), list):
            errors.append(
                f"policy entry {rule!r} must be an object whose filter is a list"
            )
            continue
        # dockerd's daemon.json filters take `key=value` only: a `!=` key is dropped silently, widening the rule.
        if any("!" in str(f).partition("=")[0] for f in rule.get("filter", [])):
            errors.append(
                f"policy filter {rule.get('filter')} uses a negated key, which dockerd ignores"
            )
    try:
        macos = MACOS_CONFIG.read_text(encoding="utf-8")
    except OSError as exc:
        return [*errors, f"cannot read {MACOS_CONFIG.relative_to(ROOT)}: {exc}"]
    if ENTRY not in macos:
        errors.append(f"config.macos.toml must declare {ENTRY} merging the asset")
    return errors


def live_host(lib) -> bool:
    """The converge task's own host test (lib.mac_host), so the row and the task agree; a Mac host with Docker
    Desktop installed is checked even when ~/.docker/daemon.json is missing (that is drift, not a skip)."""
    if os.environ.get("DOTFILES_DOCTOR_SCOPE") == "repo":
        return False
    return lib.mac_host() and Path("/Applications/Docker.app").exists()


def main() -> int:
    errors = repo_errors()
    if errors:
        say("FAIL mac-docker-gc-policy: " + "; ".join(errors))
        return 1
    # The comparison lives in the converge task's lib, so the doctor row and the task agree on drift.
    sys.path.insert(0, str(ROOT / "unix/home/.config/mise/lib"))
    import docker_desktop

    if not live_host(docker_desktop):
        say(
            "OK mac-docker-gc-policy: declared policy keeps cache mounts; live check runs on the Mac host only"
        )
        return 0
    declared = json.loads(ASSET.read_text(encoding="utf-8"))
    status = docker_desktop.desktop_status()
    if status is None:
        say(
            "FAIL mac-docker-gc-policy: cannot read `docker desktop status`, so the running engine cannot be checked"
        )
        return 1
    running = status == "running"
    # The engine check waits for Docker Desktop; the declared file must be live either way.
    drift = (docker_desktop.live_drift if running else docker_desktop.file_only_drift)(
        declared
    )
    if not drift:
        where = (
            "and the running engine carry"
            if running
            else "carries (Docker Desktop is not running)"
        )
        say(
            f"OK mac-docker-gc-policy: ~/.docker/daemon.json {where} the declared BuildKit GC policy"
        )
        return 0
    why = "; ".join(drift)
    fix = f"run {APPLY} (it defers while a sync, a build or a live container session is running)"
    say(f"FAIL mac-docker-gc-policy: {why}; {fix}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
