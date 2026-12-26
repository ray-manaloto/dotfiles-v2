"""Fail when a live harness config holds a key the dotfiles-v2 repo does not render.

Owner directive (2026-12-04): every harness setting, env var and feature flag is mise managed;
live edits are drift. A `merge = true` dotfile entry owns only the keys in its source and never
removes the others, and `mise dot status` reports drift only in those keys
(https://github.com/jdx/mise/blob/main/docs/dotfiles/edits.md#merge). This check covers the rest:
it walks each governed live file in assets/harness-config.json and fails on

  not-applied  a merge fragment for the file that `mise dot status` does not report `applied`
               (value drift in an owned key, or a sync that has not run): `mise dot apply`
  unowned      a live key path that no applicable merge fragment and no reviewer-plugins.json
               entry renders, and that the allowlist does not name as harness-written state
  value        a marketplace whose live source differs from reviewer-plugins.json
  source       a fragment `mise dot status` resolved outside this checkout's config dir, so the
               verdict would describe another checkout

`deferred` entries (a stacked G32 layer brings them under management) print as WARN lines naming their layer and pass.
Only key paths are printed, never values. Stdlib only; HOME and MISE_CONFIG_DIR select the
home and config dir, so a scratch HOME exercises the check without touching the live one.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

PREFIX = "harness-config-drift"
LIB_DIR = Path(__file__).resolve().parent
CONFIG_DIR = LIB_DIR.parent
ASSETS = CONFIG_DIR / "assets"
MANIFEST = ASSETS / "harness-config.json"
REVIEWER_PLUGINS = ASSETS / "reviewer-plugins.json"
FIX = (
    "fix: declare a merge fragment from unix/home/.config/mise/assets in conf.d/dotfiles.toml "
    "under [dotfiles] and run `mise dot apply`, or list harness-written state in "
    "assets/harness-config.json with a reason. A key deleted from a fragment stays live: remove "
    "it through a managed step, never a hand edit (docs/harness-config.md)."
)
_TERA = re.compile(r"\{%.*?%\}|\{\{.*?\}\}|\{#.*?#\}", re.S)

Owned = dict  # nested dict; a value of True owns the whole subtree


class DriftError(Exception):
    """The check cannot reach a verdict (fail closed)."""


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DriftError(f"cannot read {path}: {exc}") from exc


def fragment_keys(path: Path) -> dict:
    """The key tree of a merge source; Tera tags are dropped (they only ever form values)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise DriftError(f"cannot read fragment {path}: {exc}") from exc
    if path.suffix == ".tera":
        text = _TERA.sub("", text)
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise DriftError(
            f"fragment {path} is not JSON after template tags are removed: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise DriftError(f"fragment {path} is not a JSON object")
    return data


def add_owned(owned: Owned, tree: dict, prefix: tuple[str, ...] = ()) -> None:
    """Merge a source tree into `owned`.

    A non-object value owns its whole subtree (mise replaces it); an object, even `{}`, owns only
    the keys it lists, because mise merges objects key by key.
    """
    node = owned
    for seg in prefix:
        cur = node.get(seg)
        if cur is True:
            return
        node = node.setdefault(seg, {})
    for key, value in tree.items():
        if isinstance(value, dict):
            if node.get(key) is True:
                continue
            add_owned(node.setdefault(key, {}), value)
        else:
            node[key] = True


def matches(patterns: list[dict], file: str, path: tuple[str, ...]) -> dict | None:
    """The first entry whose glob path equals `path` or is a prefix of it."""
    for entry in patterns:
        if entry["file"] != file:
            continue
        pat = entry["path"]
        if len(pat) <= len(path) and all(
            fnmatch.fnmatchcase(seg, glob)
            for seg, glob in zip(path, pat)  # noqa: B905 (len(pat) <= len(path) is checked; stdlib 3.9)
        ):
            return entry
    return None


def walk(
    live: Any,
    owned: Owned,
    *,
    file: str,
    govern: Any,
    allowlist: list[dict],
    deferred: list[dict],
    used: set[int],
) -> tuple[list[str], list[str]]:
    """Return (unowned key paths, deferred notes) for one live document."""
    unowned: list[str] = []
    notes: list[str] = []

    def visit(value: Any, node: Owned, path: tuple[str, ...]) -> None:
        if not isinstance(value, dict):
            return
        for key, child in value.items():
            here = (*path, key)
            if not path and govern != "all" and key not in govern:
                continue
            sub = node.get(key)
            if sub is True:
                continue
            if isinstance(sub, dict) and isinstance(child, dict):
                visit(child, sub, here)
                continue
            if isinstance(sub, dict):
                # Keys owned through reviewer-plugins.json have no `mise dot status` entry to report this.
                unowned.append(f"{file}: {'.'.join(here)} (not an object)")
                continue
            hit = matches(allowlist, file, here)
            if hit is not None:
                used.add(id(hit))
                continue
            hit = matches(deferred, file, here)
            if hit is not None:
                used.add(id(hit))
                notes.append(f"{file}: {'.'.join(here)} (deferred to {hit['layer']})")
                continue
            unowned.append(f"{file}: {'.'.join(here)}")

    visit(live, owned, ())
    return unowned, notes


def _marketplace_repo(entry: Any) -> str | None:
    """`owner/repo` or `owner/repo@ref` of a live github marketplace source."""
    src = entry.get("source") if isinstance(entry, dict) else None
    if isinstance(src, dict) and src.get("source") == "github":
        repo, ref = src.get("repo"), src.get("ref")
        return f"{repo}@{ref}" if repo and ref else repo
    return None


def reviewer_owned(manifest: dict) -> tuple[dict, dict[str, str]]:
    """Owned settings.json paths from reviewer-plugins.json, plus marketplace name -> repo[@ref]."""
    spec = manifest.get("claude") or {}
    markets = {name: str(src) for name, src in (spec.get("marketplaces") or {}).items()}
    tree = {
        "extraKnownMarketplaces": dict.fromkeys(markets, True),
        "enabledPlugins": dict.fromkeys(spec.get("plugins") or [], True),
    }
    return tree, markets


def _registry_source_differs(entry: Any, want: str) -> bool:
    """True when a registry entry is malformed or is a github source other than `want`.

    A non-github source (a local directory marketplace) is the deferred G32-3 case, as in settings.json.
    """
    src = entry.get("source") if isinstance(entry, dict) else None
    if not isinstance(src, dict):
        return True
    return src.get("source") == "github" and _marketplace_repo(entry) != want


def _registry_failures(
    home: Path, env: Mapping[str, str], markets: dict[str, str]
) -> list[str]:
    """Declared marketplaces must be registered with Claude (`<config dir>/plugins/known_marketplaces.json`).

    settings.json `extraKnownMarketplaces` is not the registry: a registered marketplace need not appear there.
    """
    if not markets:
        return []
    moved = env.get("CLAUDE_CONFIG_DIR")
    path = (
        Path(moved) if moved else home / ".claude"
    ) / "plugins/known_marketplaces.json"
    try:
        shown = f"~/{path.relative_to(home)}"
    except ValueError:
        shown = str(path)
    fix = "run `mise run bootstrap:reviewer-plugins` (or drop it from the manifest)"
    if not path.exists():
        return [
            f"value {shown}: the marketplace registry is absent, but reviewer-plugins.json declares "
            f"{len(markets)} marketplaces; {fix}"
        ]
    try:
        registry = _load_json(path)
    except DriftError:
        return [
            f"value {shown}: the marketplace registry is unreadable or not valid JSON; {fix}"
        ]
    if not isinstance(registry, dict):
        return [f"value {shown}: the marketplace registry is not a JSON object; {fix}"]
    out = []
    for name, want in markets.items():
        if name not in registry:
            out.append(
                f"value {shown}: marketplace {name} is not registered, but reviewer-plugins.json declares it; {fix}"
            )
        elif _registry_source_differs(registry[name], want):
            out.append(
                f"value {shown}: marketplace {name} is not the github source {want} that "
                f"reviewer-plugins.json declares; {fix}"
            )
    return out


def dot_status(home: Path) -> dict:
    try:
        proc = subprocess.run(
            ["mise", "dot", "status", "--json"],
            cwd=home,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DriftError(f"`mise dot status --json` did not run: {exc}") from exc
    if proc.returncode != 0:
        # Never relay the child's stderr: it can carry resolved config values, and this check logs key paths only.
        raise DriftError(
            f"`mise dot status --json` exited {proc.returncode}; run `mise dot status` locally for its diagnostics"
        )
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise DriftError(f"`mise dot status --json` printed no JSON: {exc}") from exc


def physical_file(target: dict, home: Path, env: Mapping[str, str]) -> str:
    """The `~/`-relative path the harness really reads for `target` (its config_dir_env may relocate it)."""
    file = target["file"]
    var = target.get("config_dir_env")
    moved = env.get(var) if var else None
    if not moved:
        return file
    try:
        rel = Path(moved).resolve().relative_to(home.resolve())
    except ValueError as exc:
        raise DriftError(
            f"{var}={moved} is outside HOME; the check cannot map {file} onto it"
        ) from exc
    return "~/" + (rel / Path(file).name).as_posix()


def check(
    home: Path,
    status: dict,
    manifest: dict,
    reviewer: dict,
    *,
    verbose: bool = False,
    env: Mapping[str, str] | None = None,
) -> tuple[list[str], list[str]]:
    """Return (failures, notes)."""
    env = os.environ if env is None else env
    failures: list[str] = []
    notes: list[str] = []
    allowlist = manifest.get("allowlist", [])
    deferred = manifest.get("deferred", [])
    used: set[int] = set()
    config_dir = CONFIG_DIR.resolve()
    edits = status.get("edits") if isinstance(status, dict) else None
    if not isinstance(edits, list):
        raise DriftError("`mise dot status --json` has no `edits` list")
    if not all(isinstance(e, dict) for e in edits):
        raise DriftError("`mise dot status --json` has a non-object `edits` entry")
    rev_tree, markets = reviewer_owned(reviewer)
    owned_by_file: dict[str, Owned] = {}
    for target in manifest["targets"]:
        file = target["file"]
        real = physical_file(target, home, env)
        owned: Owned = owned_by_file.setdefault(file, {})
        for edit in edits:
            if edit.get("path") != real:
                continue
            name = edit.get("edit", "?")
            if not str(name).startswith("merge"):
                continue
            src = Path(str((edit.get("origin") or {}).get("source", "")))
            try:
                src_real = src.resolve()
            except OSError:
                src_real = src
            if config_dir not in src_real.parents:
                failures.append(
                    f"source {file} {name}: {src} is outside {config_dir}; run the check from the checkout that renders this host"
                )
                continue
            if edit.get("state") != "applied":
                failures.append(
                    f"not-applied {file} {name}: state {edit.get('state')!r}; run `mise dot apply`"
                )
            add_owned(owned, fragment_keys(src_real))
        if file == "~/.claude/settings.json":
            add_owned(owned, rev_tree)
        shadow = target.get("shadowed_by")
        if shadow:
            other = owned_by_file.get(shadow["file"], {})
            for key in shadow["keys"]:
                if other.get(key) is not None:
                    add_owned(owned, {key: True})
        live_path = home / real[2:]
        if not live_path.exists():
            if file == "~/.claude/settings.json" and rev_tree["enabledPlugins"]:
                failures.append(
                    f"value {file}: the file is absent, but reviewer-plugins.json declares "
                    f"{len(rev_tree['enabledPlugins'])} enabled plugins; run `mise dot apply` "
                    "then `mise run bootstrap:reviewer-plugins`"
                )
            continue
        live = _load_json(live_path)
        if not isinstance(live, dict):
            failures.append(f"unowned {file}: the document is not a JSON object")
            continue
        unowned, deferred_notes = walk(
            live,
            owned,
            file=file,
            govern=target["govern"],
            allowlist=allowlist,
            deferred=deferred,
            used=used,
        )
        failures += [f"unowned {p}" for p in unowned]
        notes += deferred_notes
        if file == "~/.claude/settings.json":
            live_markets = live.get("extraKnownMarketplaces") or {}
            if not isinstance(live_markets, dict):
                live_markets = {}  # reported as `(not an object)` by walk()
            failures += _registry_failures(home, env, markets)
            for name, entry in live_markets.items():
                want = markets.get(name)
                if want is None or _marketplace_repo(entry) == want:
                    continue
                # Only an entry that names this marketplace defers a source mismatch: the
                # `extraKnownMarketplaces` prefix entry covers undeclared names in walk(), never a
                # declared marketplace pointed at another repo or ref.
                named = [
                    d for d in deferred if len(d["path"]) == 2 and d["path"][1] == name
                ]
                hit = matches(named, file, ("extraKnownMarketplaces", name))
                if hit is not None:
                    used.add(id(hit))
                    notes.append(
                        f"{file}: extraKnownMarketplaces.{name} source differs from reviewer-plugins.json (deferred to {hit['layer']})"
                    )
                else:
                    failures.append(
                        f"value {file}: extraKnownMarketplaces.{name} is not the github source {want} "
                        f"that reviewer-plugins.json declares; run `claude plugin marketplace remove {name}` "
                        "then `mise run bootstrap:reviewer-plugins`"
                    )
        if file == "~/.claude/settings.json":
            live_plugins = live.get("enabledPlugins") or {}
            if isinstance(live_plugins, dict):
                for pid in rev_tree["enabledPlugins"]:
                    if live_plugins.get(pid) is not True:
                        # An absent plugin may not be installed, so it needs the installer.
                        state, fix = (
                            ("is absent", "run `mise run bootstrap:reviewer-plugins`")
                            if pid not in live_plugins
                            else ("is not true", "run `claude plugin enable` for it")
                        )
                        failures.append(
                            f"value {file}: enabledPlugins.{pid} {state}, but reviewer-plugins.json "
                            f"declares it; {fix} (or drop it from the manifest)"
                        )
    for entry in allowlist + deferred if verbose else ():
        if id(entry) not in used:
            notes.append(
                f"unused {entry['file']}: {'.'.join(entry['path'])} matches no live key"
            )
    return failures, notes


def _out(line: str) -> None:
    sys.stdout.write(line + "\n")


def _err(line: str) -> None:
    sys.stderr.write(line + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--reviewer-plugins", type=Path, default=REVIEWER_PLUGINS)
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="also list allowlist entries no live key uses",
    )
    args = parser.parse_args(argv)
    if os.environ.get("CI") or os.environ.get("DOTFILES_DOCTOR_SCOPE") == "repo":
        scope = "CI" if os.environ.get("CI") else "DOTFILES_DOCTOR_SCOPE=repo"
        _out(
            f"{PREFIX}: skipped ({scope}): the check reads this host's live harness files"
        )
        return 0
    home = Path(os.environ.get("HOME") or Path.home())
    try:
        manifest = _load_json(args.manifest)
        reviewer = _load_json(args.reviewer_plugins)
        failures, notes = check(
            home, dot_status(home), manifest, reviewer, verbose=args.verbose
        )
    except DriftError as exc:
        _err(f"{PREFIX}: FAIL {exc}")
        return 1
    except Exception as exc:  # any other input shape must still fail closed
        _err(f"{PREFIX}: FAIL internal error ({type(exc).__name__}: {exc}); no verdict")
        return 1
    for note in notes:
        level = "WARN" if "(deferred to " in note else "note"
        _out(f"{PREFIX}: {level} {note}")
    if failures:
        for line in failures:
            _err(f"{PREFIX}: FAIL {line}")
        _err(f"{PREFIX}: {FIX}")
        return 1
    files = ", ".join(t["file"] for t in manifest["targets"])
    _out(
        f"{PREFIX}: ok, every governed key in {files} is rendered from the repo or allowlisted"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
