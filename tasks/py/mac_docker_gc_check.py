#!/usr/bin/env python3
"""Doctor row mac-docker-gc-policy (D171, #1212): Docker Desktop's BuildKit GC keeps the build cache mounts.

Repo part (every scope): `assets/docker/desktop-daemon-gc.json` declares an enabled `builder.gc.policy` whose
`type=exec.cachemount` rule has an `until=` keep duration, and `config.macos.toml` merges it into
`~/.docker/daemon.json`.

Live part (the Mac host only; skipped in CI, repo scope, containers, the VM, other hosts and where Docker Desktop's
daemon.json is absent): the live file's `builder.gc` equals the declared one (the merge replaces the policy array
and sets the declared keys). Not yet applied warns until APPLY_BY, then fails: Docker Desktop reads the file only at
start, and the restart stops running containers, so the owner picks the window.
"""

from __future__ import annotations

import datetime
import json
import os
import platform
import sys
from pathlib import Path

# Doctor checks run from the repo root (the canary runner: from its fixture tree).
ROOT = Path.cwd()
ASSET = ROOT / "unix/home/.config/mise/assets/docker/desktop-daemon-gc.json"
MACOS_CONFIG = ROOT / "unix/home/.config/mise/config.macos.toml"
ENTRY = '"~/.docker/daemon.json/buildkit-gc"'
APPLY_BY = datetime.date(2027, 1, 15)
APPLY = "mise -C ~ dot apply --yes ~/.docker/daemon.json && docker desktop restart"


def say(line: str) -> None:
    sys.stdout.write(line + "\n")


def repo_errors() -> list[str]:
    try:
        gc = json.loads(ASSET.read_text(encoding="utf-8"))["builder"]["gc"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [f"cannot read builder.gc from {ASSET.relative_to(ROOT)}: {exc}"]
    errors = []
    if gc.get("enabled") is not True:
        errors.append("builder.gc.enabled must be true")
    rules = gc.get("policy")
    if not isinstance(rules, list) or not rules:
        return [*errors, "builder.gc.policy must be a non-empty list"]
    cache_rules = [
        r
        for r in rules
        if isinstance(r, dict) and "type=exec.cachemount" in r.get("filter", [])
    ]
    if len(cache_rules) != 1 or not any(
        str(f).startswith("until=") for f in cache_rules[0].get("filter", [])
    ):
        errors.append(
            "exactly one policy rule must filter type=exec.cachemount with an until= keep duration"
        )
    for rule in rules:
        # dockerd's daemon.json filters take `key=value` only: a `!=` key is dropped silently, widening the rule.
        if any("!" in str(f).partition("=")[0] for f in rule.get("filter", [])):
            errors.append(
                f"policy filter {rule.get('filter')} uses a negated key, which dockerd ignores"
            )
    if ENTRY not in MACOS_CONFIG.read_text(encoding="utf-8"):
        errors.append(f"config.macos.toml must declare {ENTRY} merging the asset")
    return errors


def live_host() -> bool:
    if os.environ.get("CI") or os.environ.get("DOTFILES_DOCTOR_SCOPE") == "repo":
        return False
    if platform.system() != "Darwin" or Path("/.dockerenv").exists():
        return False
    home = Path.home()
    if (home / ".config/dotfiles-v2/vm-env.sh").exists() or "vm" in os.environ.get(
        "MISE_ENV", ""
    ):
        return False
    return (home / ".docker/daemon.json").exists()


def main() -> int:
    errors = repo_errors()
    if errors:
        say("FAIL mac-docker-gc-policy: " + "; ".join(errors))
        return 1
    if not live_host():
        say(
            "OK mac-docker-gc-policy: declared policy keeps cache mounts; live check runs on the Mac host only"
        )
        return 0
    declared = json.loads(ASSET.read_text(encoding="utf-8"))["builder"]["gc"]
    live_path = Path.home() / ".docker/daemon.json"
    try:
        live = (
            json.loads(live_path.read_text(encoding="utf-8"))
            .get("builder", {})
            .get("gc", {})
        )
    except (OSError, ValueError, AttributeError) as exc:
        say(f"FAIL mac-docker-gc-policy: cannot read {live_path}: {exc}")
        return 1
    drift = sorted(k for k in declared if live.get(k) != declared[k])
    if not drift:
        say(
            "OK mac-docker-gc-policy: ~/.docker/daemon.json carries the declared BuildKit GC policy"
        )
        return 0
    why = f"~/.docker/daemon.json builder.gc differs from the declared policy in: {', '.join(drift)}"
    fix = f"apply it in an owner-approved window (stops running containers): {APPLY}"
    if datetime.date.today() < APPLY_BY:
        say(
            f"WARN mac-docker-gc-policy: {why}; {fix} (warns until {APPLY_BY}, then fails)"
        )
        return 0
    say(f"FAIL mac-docker-gc-policy: {why}; {fix}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
