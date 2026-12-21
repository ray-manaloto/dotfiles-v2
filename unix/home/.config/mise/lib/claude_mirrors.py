"""Claude mirror policy shared by postinstall, host sync and skill diagnostics."""

import hashlib
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from plugin_manifest import load, read_object

_BUILTINS = Path(__file__).resolve().parents[1] / "assets/claude/builtin-commands.txt"


def _plugin_names(root: Path) -> set[str]:
    root = root.resolve(strict=True)
    manifest = load(root)
    defaults = {p.name for p in root.iterdir()}
    names = set()
    for kind in ("skills", "commands"):
        paths = manifest.get(kind, [kind] if kind in defaults else [])
        if not isinstance(paths, list):
            paths = [paths]
        if not all(isinstance(p, str) and p for p in paths):
            raise ValueError(f"invalid {kind} paths in {root}")
        pending = [root / p for p in paths]
        seen = set()
        while pending:
            path = pending.pop()
            real = path.resolve(strict=True)
            if not real.is_relative_to(root) or real in seen:
                raise ValueError(f"unsafe plugin path {path}")
            if stat.S_ISDIR(real.stat().st_mode):
                seen.add(real)
                pending.extend(path.iterdir())
            elif kind == "commands" and path.suffix == ".md":
                names.add(path.stem)
            elif kind == "skills" and path.name == "SKILL.md":
                names.add(path.parent.name)
    return names


def _reserved(home: Path, config: Path) -> set[str]:
    lock = home / ".agents/.skill-lock.json"
    for name, item in read_object(lock, "skills").items():
        if not name or not isinstance(item, dict):
            raise ValueError(f"invalid skill record in {lock}")
    names = set(_BUILTINS.read_text(encoding="utf-8").split())
    if not {"usage", "code-review", "ship-local"} <= names:
        raise ValueError("incomplete Claude command inventory")
    settings = config / "settings.json"
    enabled = read_object(settings, "enabledPlugins", optional_key=True)
    native = read_object(config / "plugins/installed_plugins.json", "plugins")
    digest = hashlib.sha256(str((home / ".apm-claude").resolve()).encode()).hexdigest()
    for plugin, active in enabled.items():
        if not isinstance(active, bool):
            raise ValueError(f"invalid enabledPlugins value in {settings}")
        if not active:
            continue
        name, _, market = plugin.partition("@")
        if market == f"apm-u-{digest[:8]}" and re.fullmatch(r"[\w-][\w.-]*", name):
            names.update(_plugin_names(home / ".agents/plugins" / name))
            continue
        rows = native.get(plugin)
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ValueError(f"invalid installed_plugins.json entry for {plugin}")
        paths = [r.get("installPath") for r in rows if r.get("scope") == "user"]
        if not paths:
            raise ValueError(f"no user installation for enabled plugin {plugin}")
        for path in paths:
            if not isinstance(path, str) or not Path(path).is_absolute():
                raise ValueError(f"invalid installPath for {plugin}")
            names.update(_plugin_names(Path(path)))
    return names


def _entries(path: Path) -> dict[str, Path]:
    try:
        return {p.name: p for p in path.iterdir()}
    except FileNotFoundError:
        if path.is_symlink():
            raise
        return {}


def _replace_root(target: Path, links: dict[str, str], original: str) -> None:
    """Prepare the full replacement before retiring a legacy directory symlink."""
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        staged = Path(temp) / "skills"
        staged.mkdir()
        for name, link in links.items():
            (staged / name).symlink_to(link)
        if os.readlink(target) != original:
            raise ValueError(f"changed Claude root {target}")
        target.unlink()
        try:
            staged.rename(target)
        except OSError:
            target.symlink_to(original)
            raise


def reconcile(home: Path, mode: str = "check", required: tuple[str, ...] = ()) -> int:
    """Validate the whole plan before any mutation, then check the resulting tree."""
    agents = home / ".agents"
    source = agents / "skills"
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude").expanduser()
    target = config.resolve() / "skills"
    shared = source.resolve()
    if (
        not config.is_absolute()
        or target.parent == agents.resolve()
        or (config.exists() and agents.exists() and config.samefile(agents))
        or target == shared
        or shared in target.parents
        or target in shared.parents
    ):
        raise ValueError(f"unsafe Claude config directory {config}")
    blocked = _reserved(home, config)
    entries = _entries(source)
    skills = {n for n, p in entries.items() if (p / "SKILL.md").is_file()}
    for name in required:
        if name not in skills:
            raise ValueError(f"missing shared skill {name}")
    original = os.readlink(target) if target.is_symlink() else None
    if original is not None:
        # A shared link can itself pass through Claude. Samefile alone cannot
        # distinguish that case from the legacy Claude link to the shared root.
        if (
            mode in {"check", "shadow"}
            or Path(os.path.abspath(target.parent / original)) != source
            or not target.samefile(source)
        ):
            raise ValueError(f"unsafe Claude skills link {target}")
    elif target.exists() and source.exists() and target.samefile(source):
        raise ValueError(f"shared Claude skills root {target}")
    existing = {} if original else _entries(target)
    remove = {}
    links = {}
    for name in sorted(skills | existing.keys()):
        dst = target / name
        desired = os.path.relpath(source / name, target)
        raw = os.readlink(dst) if name in existing and dst.is_symlink() else None
        if name in blocked or name not in skills:
            if raw == desired and (name in skills or name not in entries):
                remove[dst] = raw
            elif name in blocked and name in existing:
                raise ValueError(f"{dst} shadows /{name}")
        elif mode != "shadow":
            if name not in existing:
                links[name] = desired
            elif raw is None or dst.resolve(strict=True) != entries[name].resolve(
                strict=True
            ):
                label = (
                    "~/.claude/skills" if config == home / ".claude" else str(target)
                )
                raise ValueError(f"{label}/{name} must symlink to {desired}")
    if mode == "preflight":
        return 0
    if mode != "apply":
        for dst in remove:
            if dst.name in blocked:
                raise ValueError(f"{dst} shadows /{dst.name}")
        if mode != "shadow" and (links or remove):
            raise ValueError(f"missing or stale Claude mirrors in {target}")
        return 0
    if original:
        _replace_root(target, links, original)
    else:
        target.mkdir(parents=True, exist_ok=True)
        for name, link in links.items():
            (target / name).symlink_to(link)
        for dst, raw in remove.items():
            if os.readlink(dst) != raw:
                raise ValueError(f"changed Claude mirror {dst}")
            dst.unlink()
    reconcile(home, "check", required)
    return len(links) + len(remove)


if __name__ == "__main__":
    try:
        reconcile(Path.home(), sys.argv[1], tuple(sys.argv[2:]))
    except (OSError, ValueError) as exc:
        sys.exit(f"Claude skills: {exc}")
