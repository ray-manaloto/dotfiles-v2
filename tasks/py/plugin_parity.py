#!/usr/bin/env python3
"""Post-sync plugin parity: every target runs the plugins the Mac host runs, at the same version.

Sync installs the latest of every declared plugin (agy archives are the manifest's pinned bytes), so
after a lock-step run every other reachable target must match the host. This compares, per harness
(claude, codex, agy), the plugins declared in assets/reviewer-plugins.json that apply to a target:
missing or disabled there, or a version different from the host's, is drift. Plugins outside the
manifest are not compared. Exit 0 = parity, 1 = drift or unreadable inventory (fail closed).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

HARNESSES = ("claude", "codex", "agy")
# One env:inventory run at the default remote Codex catalog timeout (180 s) took this budget;
# a longer DOTFILES_CODEX_REMOTE_LIST_TIMEOUT_S widens it by the difference.
INVENTORY_TIMEOUT_S = 600.0
INVENTORY_OTHER_PROBES_S = INVENTORY_TIMEOUT_S - 180
# The platform each inventory target reports, in reviewer-plugins.json `platforms` terms.
TARGET_HOSTS = {
    "host": {"os": "macos", "arch": "arm64", "env": "host"},
    "vm": {"os": "macos", "arch": "arm64", "env": "vm"},
    "mac": {"os": "linux", "arch": "arm64", "env": "container"},
    "pc": {"os": "linux", "arch": "amd64", "env": "container"},
    "pc-host": {"os": "linux", "arch": "amd64", "env": "host"},
}
LABELS = {
    "host": "mac-host",
    "vm": "vm",
    "mac": "ctr-mac",
    "pc": "ctr-pc",
    "pc-host": "pc-host",
}


def load_lib(root: Path):
    path = root / "unix/home/.config/mise/lib/reviewer_plugins.py"
    spec = importlib.util.spec_from_file_location("reviewer_plugins_parity", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def plugin_versions(harness: dict) -> dict[str, str | None]:
    """id -> version of the enabled plugins one harness reports (name only for agy)."""
    out: dict[str, str | None] = {}
    for p in harness.get("plugins") or []:
        if (
            p.get("enabled") is False
            or p.get("installed") is False
            or p.get("scope") not in (None, "user")
        ):
            continue  # project/local-scope entries must not mask the user-scope install
        out.setdefault(str(p["id"]), p.get("version"))
    return out


def drift(manifest: dict, lib, inventories: list[dict]) -> list[str]:
    """Drift lines; `inventories` are the env:inventory entries (only reachable ones are compared)."""
    seen = {
        i["target"]: i["harnesses"]
        for i in inventories
        if i.get("reachable") and i.get("target") in TARGET_HOSTS
    }
    if "host" not in seen:
        return [
            "plugin parity: the Mac host inventory is unavailable (reference missing)"
        ]
    # Fail closed: a target that was not inventoried was never compared.
    lines: list[str] = [
        f"plugin parity: target {LABELS[t]} is unreachable or missing from the inventory"
        for t in TARGET_HOSTS
        if t not in seen
    ]
    for hname in HARNESSES:
        spec = manifest.get(hname, {})
        declared = list(spec.get("plugins", []))
        for target, harnesses in seen.items():
            have = plugin_versions(harnesses.get(hname, {}))
            host_have = plugin_versions(seen["host"].get(hname, {}))
            # Only an explicit `installed: false` means absent; a harness entry without the key still lists plugins.
            installed = harnesses.get(hname, {}).get("installed") is not False
            for pid in declared:
                if not lib._applies(spec, pid, TARGET_HOSTS[target]):
                    continue
                if not installed:
                    lines.append(
                        f"{hname} plugin {pid} on {LABELS[target]}: {hname} not installed"
                    )
                    continue
                label = f"{hname} plugin {pid} on {LABELS[target]}"
                if pid not in have:
                    lines.append(f"{label}: missing or disabled")
                elif target != "host" and pid in host_have:
                    want, got = host_have[pid], have[pid]
                    if got != want:  # None only matches None
                        lines.append(
                            f"{label}: {got or 'unversioned'} != host {want or 'unversioned'}"
                        )
    return lines


def checked_inventories(doc: dict) -> list[dict]:
    """The inventories of one env:inventory response; probe errors make the data untrustworthy."""
    bad = [str(e.get("message") or e)[:120] for e in doc.get("errors") or []]
    for inv in doc["inventories"]:
        bad += [
            f"{inv.get('target')}: {str(e.get('message') or e)[:120]}"
            for e in inv.get("errors") or []
        ]
    if bad:
        raise ValueError("env:inventory reported errors: " + "; ".join(bad[:5]))
    return doc["inventories"]


def inventory_timeout(lib) -> float:
    """One env:inventory run: the remote Codex catalog read (targets run in parallel) plus the rest."""
    return max(
        INVENTORY_TIMEOUT_S, lib.remote_list_timeout() + INVENTORY_OTHER_PROBES_S
    )


def _inventory(root: Path, target: str, timeout: float) -> list[dict]:
    proc = subprocess.run(
        ["mise", "-C", str(root), "run", "env:inventory", "--target", target, "--json"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise ValueError(f"env:inventory --target {target} exited {proc.returncode}")
    return checked_inventories(json.loads(proc.stdout))


def collect(root: Path, timeout: float = INVENTORY_TIMEOUT_S) -> list[dict]:
    """The four standard inventory targets plus the pc machine itself (`pc-host`, over ssh)."""
    by_target = {i["target"]: i for i in _inventory(root, "all", timeout)}
    by_target.update({i["target"]: i for i in _inventory(root, "pc-host", timeout)})
    return list(by_target.values())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="plugin_parity")
    ap.add_argument("--root", type=Path, required=True)
    ap.add_argument(
        "--inventory-file", type=Path, help="read an env:inventory JSON instead"
    )
    args = ap.parse_args(argv)
    try:
        lib = load_lib(args.root)
        manifest = lib.load_manifest(
            args.root / "unix/home/.config/mise/assets/reviewer-plugins.json"
        )
        inventories = (
            checked_inventories(
                json.loads(args.inventory_file.read_text(encoding="utf-8"))
            )
            if args.inventory_file
            else collect(args.root, inventory_timeout(lib))
        )
        lines = drift(manifest, lib, inventories)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        ImportError,
        subprocess.SubprocessError,
    ) as exc:
        sys.stdout.write(f"plugin parity: cannot read inputs: {exc}\n")
        return 1
    sys.stdout.write("\n".join(lines) + "\n" if lines else "plugin parity: ok\n")
    return 1 if lines else 0


if __name__ == "__main__":
    sys.exit(main())
