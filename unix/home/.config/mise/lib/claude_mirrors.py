"""Claude mirror policy shared by postinstall, host sync and skill diagnostics."""

import json
import os
import sys
import tempfile
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from plugin_manifest import read_object

_BUILTINS = Path(__file__).resolve().parents[1] / "assets/claude/builtin-commands.txt"


def _reserved(home: Path) -> set[str]:
    """Only built-ins occupy the short name. Plugin skills have their own namespace."""
    lock = home / ".agents/.skill-lock.json"
    for name, item in read_object(lock, "skills").items():
        if not name or not isinstance(item, dict):
            raise ValueError(f"invalid skill record in {lock}")
    names = set(_BUILTINS.read_text(encoding="utf-8").split())
    if not {"usage", "code-review", "ship-local"} <= names:
        raise ValueError("incomplete Claude command inventory")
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
    blocked = _reserved(home)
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
        if name in existing and raw is None and dst.is_dir():
            # Personal directories are unmanaged. Only a direct skill can shadow
            # a built-in, and diagnosing it must not prevent unrelated repairs.
            if mode == "shadow" and name in blocked and (dst / "SKILL.md").is_file():
                raise ValueError(f"skills/{name} shadows /{name}")
            continue
        if name in blocked or name not in skills:
            if raw == desired and (name in skills or name not in entries):
                remove[dst] = raw
            elif name in blocked and name in existing:
                raise ValueError(f"skills/{name} shadows /{name}")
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
        # Report the validated operations in name order, relative to the config
        # directory. A legacy root symlink is replaced as a single link.
        plan = {
            "add": [f"skills/{name}" for name in links],
            "remove": ["skills"]
            if original
            else [f"skills/{dst.name}" for dst in remove],
        }
        sys.stdout.write(json.dumps(plan) + "\n")
        return 0
    if mode != "apply":
        for dst in remove:
            if dst.name in blocked:
                raise ValueError(f"skills/{dst.name} shadows /{dst.name}")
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
