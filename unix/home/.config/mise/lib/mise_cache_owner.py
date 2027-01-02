"""Find mise cache entries this user cannot prune because another user (root) owns them (#1118).

macOS sudo keeps the caller's HOME, so mise run through sudo (directly or via a shimmed tool) writes root-owned entries into
the user's mise cache, and `mise cache prune` then stops on the first one with EACCES. Cleanup jobs call
`foreign_note` after such a failure: when a foreign entry explains the entry mise failed to remove, it names the
entries and the one-line fix instead of failing the whole run.
The doctor row mise-cache-writable (`--check`) only reads what the last pass recorded, because opening every cache folder
took up to two minutes under load (#1861). `host:harden-bins --full` makes a pass daily, container:up and container:sync
before a guest's doctor when the last one is over 12 hours old.
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.parse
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
HOUR = 3600
PASS = "mise -C ~ run host:harden-bins --full"


def foreign_entries(root: Path, uid: int) -> tuple[list[Path], list[OSError]]:
    """Every entry under *root* (itself included) not owned by *uid*, and the errors that hid a part of the tree.

    An entry that vanishes meanwhile (a concurrent prune or install) is no error."""
    found: list[Path] = []
    errors: list[OSError] = []

    def unreadable(exc: OSError) -> None:
        if not isinstance(exc, FileNotFoundError):
            errors.append(exc)

    try:
        if root.lstat().st_uid != uid:
            found.append(root)
    except OSError as exc:
        unreadable(exc)
    for parent, dirs, files in os.walk(root, onerror=unreadable):
        for name in (*dirs, *files):
            path = Path(parent, name)
            try:
                if path.lstat().st_uid != uid:
                    found.append(path)
            except OSError as exc:
                unreadable(exc)
    return found, errors


def last_pass(root: Path) -> tuple[Path, float, str]:
    """The record of the last pass over *root*: its file, when the pass began (0 without a record), and what it found."""
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    name = "cache-owners-" + urllib.parse.quote(str(root), safe="")
    record = state / "dotfiles-v2" / name
    try:
        return record, record.stat().st_mtime, record.read_text(encoding="utf-8")
    except FileNotFoundError:
        return record, 0, ""


def make_pass(root: Path) -> str:
    """Look at every entry under *root*, record what is wrong with the owners, and return it ("" when nothing is)."""
    record, began = last_pass(root)[0], time.time()
    found, errors = foreign_entries(root, os.getuid())
    faults = []
    if found:
        # A name need not be UTF-8, and then neither the record nor a terminal takes it as it is.
        first = os.fsencode(found[0]).decode("utf-8", "backslashreplace")
        first = first.replace("\n", "?")
        faults.append(
            f"{len(found)} entries in {root} are owned by another user (first: {first})"
        )
    if errors:
        faults.append(
            f"could not read all of {root} ({errors[0]}), so ownership is unproven"
        )
    # The command ends the line, so that it can be copied to the end.
    if found:
        faults.append(
            f'fix (needs your password): sudo chown -R "$(id -un)" {shlex.quote(str(root))} && {PASS}'
        )
    elif errors:
        faults.append(f"after the fix run {PASS}")
    record.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=record.parent) as scratch:
        pending = Path(scratch) / "record"
        pending.write_text("; ".join(faults), encoding="utf-8")
        os.utime(pending, (began, began))
        pending.replace(record)
    return "; ".join(faults)


def doctor_row(root: Path) -> tuple[str, str]:
    """The level (OK, WARN or FAIL) and the line of the doctor row for *root*, from the record alone."""
    _, began, fault = last_pass(root)
    if not began:
        # container:up and container:sync make a pass before a guest's doctor. A host waits for maintenance:daily, and
        # the row maintenance-last-run fails when that does not run.
        level = "FAIL" if os.path.exists("/.dockerenv") else "WARN"
        return level, f"no pass over {root} is recorded; run {PASS}"
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(began))
    if fault:
        return "FAIL", f"as of {when}, {fault}"
    # A failed maintenance:daily runs again 6 to 7 hours later.
    if not 0 <= time.time() - began < 36 * HOUR:
        return (
            "FAIL",
            f"no pass over {root} in the last 36 h, the last at {when}; run {PASS}",
        )
    return "OK", f"{root} was clean as of {when}"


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
    parser.add_argument("--check", action="store_true", help="only read the record")
    parser.add_argument("--full", action="store_true", help="also when one is recent")
    args = parser.parse_args()
    # Where mise can keep its cache. On the Mac that is ~/.cache/mise in a shell, but ~/Library/Caches/mise under launchd
    # and pitchfork, which make the daily pass. So every caller looks at both.
    bases = (os.environ.get("XDG_CACHE_HOME"), "~/.cache", "~/Library/Caches")
    named = [
        os.environ.get("MISE_CACHE_DIR"),
        *(f"{base}/mise" for base in bases if base),
    ]
    roots = dict.fromkeys(Path(d).expanduser().resolve() for d in named if d)
    failed = False
    for root in roots:
        try:
            # A pass records a missing folder as clean: in a new container mise creates ~/.cache/mise only after it.
            if args.check:
                try:
                    root.lstat()
                except FileNotFoundError:
                    continue
            _, last, fault = last_pass(root)
            began = time.time()
            if args.check:
                level, line = doctor_row(root)
            elif args.full or fault or not 0 <= began - last < 12 * HOUR:
                fault = make_pass(root)
                level = "WARN" if fault else "OK"
                line = f"{root} looked at in {time.time() - began:.1f} s; {fault}"
            else:
                continue
        except OSError as exc:
            # The folder cannot be reached, or the record cannot be read or written.
            level, line = "FAIL", f"cannot check {root}: {exc}"
        failed = failed or level == "FAIL"
        # maintenance_daily takes a line for harmless only when it starts with WARN or OK.
        (sys.stderr if level == "FAIL" else sys.stdout).write(
            f"{level}  mise-cache-writable: {line.removesuffix('; ')}\n"
        )
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
