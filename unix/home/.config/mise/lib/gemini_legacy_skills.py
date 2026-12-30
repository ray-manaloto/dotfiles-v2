"""Recognize legacy `~/.gemini/config/skills` mirrors of `~/.agents/skills`.

`host:sync-gemini` retires these mirrors and the `skills-6harness-parity` doctor check
reports them; both share this predicate so the check never fails on state the sync task
deliberately leaves alone (for example links a distro such as Omarchy ships there).
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import os
import re
import stat
import sys
from pathlib import Path


class InventoryRefusal(ValueError):
    """An unverified layout detected before any change to the skills tree."""


def _resolve(path: Path) -> Path:
    try:
        try:
            # A non-strict resolve suppresses symlink loops on Python 3.13+.
            return path.resolve(strict=True)
        except (FileNotFoundError, NotADirectoryError):
            return path.resolve(strict=False)
    except RuntimeError as exc:  # Python < 3.13 reports loops this way.
        raise InventoryRefusal("symlink loop while resolving Gemini skills") from exc
    except OSError as exc:
        if exc.errno != errno.ELOOP:
            raise
        raise InventoryRefusal("symlink loop while resolving Gemini skills") from exc


def is_legacy_skill_target(link: Path, agents_skills: Path) -> bool:
    """True for links into the shared skills tree or managed mise installs."""
    target = link.parent / os.readlink(link)
    resolved_target = _resolve(target)
    home = agents_skills.parent.parent
    # bootstrap:skills uses the default mise data dir or /opt/mise in guests.
    roots = [
        agents_skills,
        home / ".local/share/mise/installs",
        Path("/opt/mise/installs"),
    ]
    xdg_data = Path(os.environ.get("XDG_DATA_HOME", ""))
    if xdg_data.is_absolute():
        roots.append(xdg_data / "mise/installs")
    resolved_roots = {_resolve(root) for root in roots}
    if any(resolved_target.is_relative_to(root) for root in resolved_roots):
        return True
    # Older bootstrap:skills linked directly to each shared skill's checkout.
    # A similar directory in another project is not evidence of a mirror.
    shared = agents_skills / link.name
    if (
        resolved_target.name == link.name
        and resolved_target.parent.parts[-4:] == ("unix", "home", ".agents", "skills")
        and shared.is_symlink()
        and _resolve(shared) == resolved_target
    ):
        return True
    # A shared skill may itself be a symlink (e.g. to Omarchy's checkout).
    # Recognize that route without folding ".." across a symlink.
    return any(
        ".." not in target.relative_to(parent).parts
        and _resolve(parent) in resolved_roots
        for parent in target.parents
    )


def legacy_entries(gemini_skills: Path, agents_skills: Path) -> list[Path]:
    """Legacy mirror entries under gemini_skills; foreign entries are ignored."""
    if gemini_skills.is_symlink():
        legacy = is_legacy_skill_target(gemini_skills, agents_skills)
        return [gemini_skills] if legacy else []
    if not gemini_skills.is_dir():
        return []
    found: list[Path] = []
    for child in sorted(gemini_skills.iterdir()):
        if child.name == ".DS_Store":
            continue
        if child.is_symlink():
            if is_legacy_skill_target(child, agents_skills):
                found.append(child)
        elif child.is_dir():
            sub = [c.name for c in child.iterdir() if c.name != ".DS_Store"]
            skill_md = child / "SKILL.md"
            if (
                sub == ["SKILL.md"]
                and skill_md.is_symlink()
                and is_legacy_skill_target(skill_md, agents_skills)
            ):
                found.append(child)
    return found


# Temporary pins for the reviewed v1.1.0 pair at 947b9370, until the shared
# manifest and lock land. A self-reported hash in an untrusted lock is no proof.
_MANIFEST = "6b2aa0b314d0d312eeca58fb1b2b7b2074514684ff821a96ad4688d4d8e5c36d"
_LOCK = "83d33a2d065766e28fe02573e5b588afc2d94b47792dc7410619463f778f5d50"


def _read(path: Path) -> bytes | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise InventoryRefusal(f"expected a regular file {path}")
    return path.read_bytes()


def _is_distro(entry: Path, home: Path) -> bool:
    """Omarchy recreates links to its bundled skills in every harness directory.

    Judge the link's own target: a mirror that reaches Omarchy through
    ~/.agents/skills is still a mirror to retire.
    """
    if not entry.is_symlink():
        return False
    target = Path(os.readlink(entry))
    if ".." in target.parts or target.name != entry.name:
        return False
    if _resolve(entry.parent / target.parent) not in {
        _resolve(share / "omarchy/default/agents/skills")
        for share in (Path("/usr/share"), home / ".local/share")
    }:
        return False
    _resolve(entry)  # A distro link can have a looping target too.
    return True


def _verify_files(home: Path, root: Path, lock: bytes) -> None:
    # Only parse the byte-pinned renderer's hash lines. Bootstrap runs before
    # the repo's Python dependencies are installed.
    pattern = r"^    (\.gemini/config/skills/.+): sha256:([a-f0-9]{64})$"
    files = dict(re.findall(pattern, lock.decode(), re.M))
    if ".gemini/config/skills/apm-usage/SKILL.md" not in files:
        raise InventoryRefusal("incomplete APM skill inventory")
    dirs = {parent for name in files for parent in (home / name).parents}
    pending = [root]
    while pending:
        for item in pending.pop().iterdir():
            if item in dirs and stat.S_ISDIR(item.lstat().st_mode):
                pending.append(item)
                continue
            expected = files.pop(item.relative_to(home).as_posix(), None)
            if not expected:
                if item.parent == root and _is_distro(item, home):
                    continue
                if item.name == ".DS_Store" and _read(item) is not None:
                    continue
                raise InventoryRefusal(f"unexpected Gemini skill entry {item}")
            data = _read(item)
            if data is None or hashlib.sha256(data).hexdigest() != expected:
                raise InventoryRefusal(f"changed Gemini skill file {item}")
    if files:
        raise InventoryRefusal(f"missing skill file {next(iter(files))}")


def _retire(root: Path, shared: Path, home: Path, cleanup: bool) -> None:
    # Validate the whole legacy tree before unlinking any part of it. Never
    # move an unrecognized vendor or user file into the shared skills directory.
    legacy = legacy_entries(root, shared)
    if root.is_symlink():
        if cleanup and legacy == [root]:
            root.unlink()
            return
        raise InventoryRefusal(f"unexpected Gemini skills link {root}")
    if not root.is_dir():
        raise InventoryRefusal(f"unexpected Gemini skills file {root}")
    distro = False
    for entry in root.iterdir():
        if _is_distro(entry, home):
            distro = True
        elif entry.name == ".DS_Store":
            _read(entry)
        elif not cleanup or entry not in legacy:
            raise InventoryRefusal(f"unverified Gemini skill {entry}")
    if not cleanup:
        if not distro:
            raise InventoryRefusal(f"unexpected Gemini skills directory {root}")
        return
    for entry in legacy:
        if not entry.is_symlink():
            _read(entry / ".DS_Store")
    for entry in legacy:
        if entry.is_symlink():
            entry.unlink()
        else:
            (entry / "SKILL.md").unlink()
            (entry / ".DS_Store").unlink(missing_ok=True)
            entry.rmdir()
    (root / ".DS_Store").unlink(missing_ok=True)
    if not distro:
        root.rmdir()


def manage(home: Path, *, cleanup: bool = False) -> None:
    """Only retire legacy mirrors when neither shared inventory file exists."""
    base = home / ".apm"
    root = home / ".gemini/config/skills"
    for path in (base, root.parent.parent, root.parent):
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(mode):
            raise InventoryRefusal(f"unsafe APM or Gemini directory {path}")
    manifest = _read(base / "apm.yml")
    lock = _read(base / "apm.lock.yaml")
    try:
        root_mode = root.lstat().st_mode
    except FileNotFoundError:
        root_mode = None
    if manifest is None and lock is None:
        if root_mode is not None:
            _retire(root, home / ".agents/skills", home, cleanup)
        return
    spec_ok = manifest is not None and hashlib.sha256(manifest).hexdigest() == _MANIFEST
    lock_ok = lock is not None and hashlib.sha256(lock).hexdigest() == _LOCK
    if not (spec_ok or lock_ok):
        try:
            deployed = lock is not None and ".gemini/config/skills" in lock.decode()
        except UnicodeDecodeError as exc:
            raise InventoryRefusal("unreadable APM lock") from exc
        if not deployed and (
            root_mode is None
            or (
                stat.S_ISDIR(root_mode)
                and (items := list(root.iterdir()))
                and all(_is_distro(item, home) for item in items)
            )
        ):
            return  # Unrelated APM project with no Antigravity deployment.
    if not spec_ok or lock is None or not lock_ok:
        raise InventoryRefusal("unverified shared APM manifest or lock")
    if root_mode is None or not stat.S_ISDIR(root_mode):
        raise InventoryRefusal(f"expected a real Gemini skills directory {root}")
    _verify_files(home, root, lock)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cleanup", action="store_true")
    mode.add_argument("--check", action="store_true")
    parser.add_argument("--warn-on-refusal", action="store_true")
    args = parser.parse_args()
    try:
        manage(Path.home(), cleanup=args.cleanup)
    except InventoryRefusal as exc:
        if not args.warn_on_refusal:
            sys.exit(f"Gemini skills: {exc}")
        sys.stderr.write(f"WARN: Gemini skills left unchanged: {exc}\n")
    except OSError as exc:
        sys.exit(f"Gemini skills: {exc}")
    else:
        if args.check:
            sys.stdout.write("OK: gemini-legacy-skills\n")
