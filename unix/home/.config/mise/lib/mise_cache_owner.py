"""Find mise cache entries this user cannot prune because another user (root) owns them (#1118).

macOS sudo keeps the caller's HOME, so mise run through sudo (directly or via a shimmed tool) writes root-owned entries into
the user's mise cache, and `mise cache prune` then stops on the first one with EACCES. Cleanup jobs call
`foreign_note` after such a failure: when a foreign entry explains the entry mise failed to remove, it names the
entries and the one-line fix instead of failing the whole run.
The doctor row mise-cache-writable reports the same state on every doctor run (`--check`): it looks at every folder, but
at files only in folders that changed since the last complete pass, because asking for the owner of every file took minutes
in a rollout (#1861). `host:harden-bins --full` makes that pass daily, container:sync before a guest's doctor.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mise_binaries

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


class OutOfTimeError(Exception):
    """The scan did not finish before its deadline."""


def foreign_entries(
    root: Path, uid: int, since: int = 0, deadline: float = float("inf")
) -> tuple[list[Path], list[OSError]]:
    """Every entry under *root* (itself included) not owned by *uid*, and every error that hid a part of the tree.

    A folder is always looked at. Its files are only when it changed at or after *since*: a new file changes it, a chown
    of an old file does not. An entry that vanishes meanwhile (a concurrent prune or install) is no error.
    """
    found: list[Path] = []
    errors: list[OSError] = []
    folders = [str(root)]
    while folders:
        folder = folders.pop()
        try:
            info = os.lstat(folder)
            if info.st_uid != uid:
                found.append(Path(folder))
            with os.scandir(folder) as entries:
                for entry in entries:
                    if time.monotonic() > deadline:
                        raise OutOfTimeError
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            folders.append(entry.path)
                        elif (
                            info.st_ctime_ns >= since
                            and entry.stat(follow_symlinks=False).st_uid != uid
                        ):
                            found.append(Path(entry.path))
                    except FileNotFoundError:
                        continue
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(exc)
    return found, errors


def owner_fault(
    root: Path, full: bool, record: bool, limit: float, deadline: float
) -> str:
    """What is wrong with the owners under *root*, or "". With *record*, a complete pass without a fault is recorded, and a
    fault removes the record, so that the doctor looks at every file until it is gone."""
    stamp = mise_binaries.record_path(root, "cache-owners")
    # A pass renews a record of half a day, so that it does not run out just before the doctor of the same rollout.
    age = mise_binaries.DAY_NS // (2 if record else 1)
    since = 0 if full else mise_binaries.cutoff(stamp, age)
    publish = record and not since
    try:
        with mise_binaries.recorded(stamp) if publish else contextlib.nullcontext():
            found, errors = foreign_entries(root, os.getuid(), since, deadline)
            fault = ""
            if found:
                first = str(found[0]).replace("\n", "?")
                fault = (
                    f"{len(found)} entries in {root} are owned by another user (first: {first}); fix (needs your "
                    f'password): sudo chown -R "$(id -un)" "{root}"'
                )
            if errors:
                fault += f"{'; ' if fault else ''}could not read all of {root} ({errors[0]}), so ownership is unproven"
            if fault:
                raise ValueError(fault)
    except OutOfTimeError:
        last = "none on record"
        if stamp.exists():
            last = time.strftime(
                "%Y-%m-%d %H:%M", time.localtime(stamp.stat().st_mtime)
            )
        return (
            f"the pass over {root} did not finish within {limit:.0f} s, last full pass: {last}; run `mise run "
            "maintenance:daily --apply` on the host, or `mise -C ~ run host:harden-bins --full` here"
        )
    except ValueError as exc:
        if record:
            stamp.unlink(missing_ok=True)
        return str(exc)
    return ""


def cache_dir(
    mise: list[str], env: dict[str, str] | None = None, timeout: float = 60
) -> Path | None:
    """The cache directory this mise resolves (`mise cache path`), or None when it cannot say."""
    try:
        probe = subprocess.run(
            [*mise, "cache", "path"],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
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
    found, errors = foreign_entries(root, os.getuid() if uid is None else uid)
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
    partial = "at least " if errors else ""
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


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--check", action="store_true", help="the doctor row: no record"
    )
    parser.add_argument("--full", action="store_true", help="look at every file")
    parser.add_argument("--limit", type=float, default=float("inf"), help="seconds")
    args = parser.parse_args()
    deadline = time.monotonic() + args.limit
    # On the Mac, mise uses ~/.cache in a shell, but ~/Library/Caches under launchd and pitchfork, which make the daily
    # pass. So every caller looks at both.
    bases = (os.environ.get("XDG_CACHE_HOME"), "~/.cache", "~/Library/Caches")
    env = {**os.environ, "MISE_AUTO_INSTALL": "0"}
    resolved = cache_dir(["mise"], env, min(args.limit, 60))
    default = [Path(base, "mise").expanduser() for base in bases if base]
    named = (os.environ.get("MISE_CACHE_DIR"), resolved, *default)
    rc = 0
    for root in dict.fromkeys(
        Path(d).resolve() for d in named if d and Path(d).is_dir()
    ):
        began = time.monotonic()
        try:
            fault = owner_fault(root, args.full, not args.check, args.limit, deadline)
            failed = args.check and fault != ""
        except OSError as exc:  # the record cannot be read, written or removed
            fault, failed = f"no usable record for {root}: {exc}", True
        if fault:
            rc = 1 if failed else rc
            # maintenance_daily takes a line for harmless only when it starts with WARN.
            sys.stderr.write(
                f"{'' if failed else 'WARN  '}mise-cache-writable: {fault}\n"
            )
        if not args.check:
            took = time.monotonic() - began
            sys.stdout.write(f"mise-cache-writable: {root} looked at in {took:.1f} s\n")
    return rc


if __name__ == "__main__":
    sys.exit(main())
