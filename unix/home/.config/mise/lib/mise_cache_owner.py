"""Find mise cache entries this user cannot prune because another user (root) owns them (#1118).

macOS sudo keeps the caller's HOME, so mise run through sudo (directly or via a shimmed tool) writes root-owned entries into
the user's mise cache, and `mise cache prune` then stops on the first one with EACCES. Cleanup jobs call
`foreign_note` after such a failure: when a foreign entry explains the entry mise failed to remove, it names the
entries and the one-line fix instead of failing the whole run.
The doctor row mise-cache-writable reports the same state on every doctor run.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path

PERMISSION_DENIED = re.compile(r"Permission denied|os error 13")
# mise's error chain names the entry it could not remove, colored on a terminal and with HOME shown as "~". The
# wording depends on what was removed (mise-util file.rs): a whole stale directory "failed to remove: <path>", a
# single stale file "failed rm: <path>", an empty directory "failed to remove_dir: <path>", a symlink
# "failed to remove symlink: <path>".
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_FAILED_REMOVE = re.compile(
    r"failed (?:to remove(?:_dir| symlink)?|rm):\s*(\S.*?)\s*$", re.M
)
SHOWN = 3


def foreign_entries(root: Path, uid: int) -> tuple[list[Path], bool]:
    """Every entry under *root* (itself included) not owned by *uid*, and whether the whole tree was read."""
    found: list[Path] = []
    complete = True

    def unreadable(_exc: OSError) -> None:
        nonlocal complete
        complete = False

    try:
        if root.lstat().st_uid != uid:
            found.append(root)
    except OSError:
        return found, False
    for parent, dirs, files in os.walk(root, onerror=unreadable):
        for name in (*dirs, *files):
            path = Path(parent, name)
            try:
                if path.lstat().st_uid != uid:
                    found.append(path)
            except OSError:
                complete = False
    return found, complete


def cache_dir(mise: list[str], env: dict[str, str] | None = None) -> Path | None:
    """The cache directory this mise resolves (`mise cache path`), or None when it cannot say."""
    try:
        probe = subprocess.run(
            [*mise, "cache", "path"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_cache_path(probe.returncode, probe.stdout)


def parse_cache_path(rc: int, stdout: str) -> Path | None:
    """The absolute path `mise cache path` printed last, or None on a failure or anything else."""
    lines = stdout.strip().splitlines()
    if rc != 0 or not lines or not os.path.isabs(lines[-1]):
        return None
    return Path(lines[-1])


def blocked_paths(output: str, home: Path | None = None) -> list[Path]:
    """The entries mise's error output says it failed to remove, with a leading "~" expanded to *home*."""
    base = Path.home() if home is None else home
    paths = []
    for raw in _FAILED_REMOVE.findall(_ANSI.sub("", output)):
        text = raw.strip()
        if text == "~" or text.startswith("~/"):
            text = str(base) + text[1:]
        if os.path.isabs(text):
            paths.append(Path(os.path.normpath(text)))
    return paths


def _explains(foreign: Path, blocked: Path) -> bool:
    """Whether a foreign-owned *foreign* entry stops this user removing *blocked*: it is that entry, inside it,
    or the directory that holds it."""
    return foreign == blocked or blocked in foreign.parents or foreign == blocked.parent


def foreign_note(
    root: Path,
    uid: int | None = None,
    output: str | None = None,
    home: Path | None = None,
) -> str | None:
    """A one-line report of the entries under *root* another user owns, with the fix; None when there are none.

    With prune *output*, the note is given only when a foreign entry explains an entry mise says it failed to
    remove; output naming no such entry gives None, so an unrelated Permission denied still fails.
    """
    found, complete = foreign_entries(root, os.getuid() if uid is None else uid)
    if not found:
        return None
    if output is not None:
        blocked = blocked_paths(output, home)
        if not any(
            _explains(Path(os.path.normpath(f)), b) for b in blocked for f in found
        ):
            return None
    shown = ", ".join(str(path) for path in found[:SHOWN])
    more = f" and {len(found) - SHOWN} more" if len(found) > SHOWN else ""
    partial = "" if complete else "at least "
    return (
        f"{partial}{len(found)} entries in {root} are owned by another user ({shown}{more}), so mise cache prune stops "
        f'on them; fix once (needs your password): sudo chown -R "$(id -un)" {shlex.quote(str(root))}'
    )


def settle_prune_failure(
    failures: list[str],
    step: str,
    output: str,
    cache: Path | None,
    uid: int | None = None,
    home: Path | None = None,
) -> str | None:
    """After *step* failed with a Permission denied in *output*: when a foreign-owned entry in *cache* explains an
    entry mise failed to remove, drop that step's failure and return the WARN note.

    Returns None (and leaves *failures* alone) for any other failure, an unknown cache, no foreign entry, a failed
    removal no foreign entry explains, or when the last recorded failure is not *step*'s, so every other cause
    still fails the run.
    """
    if not PERMISSION_DENIED.search(output) or cache is None:
        return None
    if not failures or not failures[-1].startswith(f"{step}:"):
        return None
    note = foreign_note(cache, uid, output, home)
    if note:
        failures.pop()
    return note
