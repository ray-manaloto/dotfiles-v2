#!/usr/bin/env python3
"""Doctor row mac-docker-gc-policy (D171, #1212): Docker Desktop's BuildKit GC keeps the build cache mounts.

Repo part (every scope): `assets/docker/desktop-daemon-gc.json` declares an enabled `builder.gc.policy` whose
`type=exec.cachemount` rule has an `until=` keep duration, and `config.macos.toml` merges it into
`~/.docker/daemon.json`.

Live part (the Mac host only; skipped in CI, repo scope, containers, the VM, other hosts and where Docker Desktop's
daemon.json is absent): the live file carries every declared key (the merge replaces the policy array
and sets the declared keys). A difference fails: Docker Desktop reads the file only at start, and the restart
stops running containers, so apply it in an owner-approved window.
"""

from __future__ import annotations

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
    declared = json.loads(ASSET.read_text(encoding="utf-8"))
    live_path = Path.home() / ".docker/daemon.json"
    try:
        live = json.loads(live_path.read_text(encoding="utf-8"))
        if not isinstance(live, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as exc:
        say(f"FAIL mac-docker-gc-policy: cannot read {live_path}: {exc}")
        return 1
    # The merge sets every declared key and replaces arrays (builder.gc.policy) whole.
    gc = declared["builder"]["gc"]
    live_builder = live.get("builder")
    live_gc = live_builder.get("gc") if isinstance(live_builder, dict) else None
    live_gc = live_gc if isinstance(live_gc, dict) else {}
    drift = sorted(f"builder.gc.{k}" for k in gc if live_gc.get(k) != gc[k])
    drift += sorted(
        k for k in declared if k != "builder" and live.get(k) != declared[k]
    )
    if not drift:
        say(
            "OK mac-docker-gc-policy: ~/.docker/daemon.json carries the declared BuildKit GC policy"
        )
        return 0
    why = f"~/.docker/daemon.json differs from the declared file in: {', '.join(drift)}"
    fix = f"apply it in an owner-approved window (the restart stops running containers): {APPLY}"
    say(f"FAIL mac-docker-gc-policy: {why}; {fix}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
