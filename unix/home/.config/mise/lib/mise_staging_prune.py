"""Shared stdlib-only detection of inactive orphaned `<tool>-<8-char>` mise staging dirs."""

from __future__ import annotations

import errno
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Collection, Iterator
from functools import cache
from pathlib import Path
from xml.parsers.expat import ExpatError

_STAGING_DIR_RE = re.compile(r".+-[a-z2-7]{8}")


def _path_tracer(
    candidates: Collection[Path],
) -> Callable[[Path], tuple[Path, frozenset[Path]]]:
    resolving: set[Path] = set()

    @cache
    def trace(path: Path) -> tuple[Path, frozenset[Path]]:
        """Keep every installation needed to traverse a link, including intermediate hops."""
        if path == path.parent:
            return path, frozenset()
        if path in resolving:
            raise OSError(errno.ELOOP, "symlink loop", path)
        resolving.add(path)
        try:
            parent, touched = trace(path.parent)
            if path.name == "..":
                return parent.parent, touched
            entry = parent / path.name
            if entry in candidates:
                touched = touched.union((entry,))
            try:
                destination = entry.readlink()
            except OSError as exc:
                if exc.errno not in (errno.EINVAL, errno.ENOENT):
                    raise
                return entry, touched
            final, more = trace(parent / destination)
            return final, touched | more
        finally:
            resolving.remove(path)

    return trace


def _resolved(path: Path) -> Path:
    # Preserve dangling references, but propagate permission and symlink-loop errors.
    allow_missing = getattr(os.path, "ALLOW_MISSING", None)
    if allow_missing is not None:
        return Path(os.path.realpath(path, strict=allow_missing))
    trace = _path_tracer(())
    resolved, _ = trace(path.absolute())
    return resolved


def _link_refs(root: Path) -> Iterator[tuple[Path, Path]]:
    """Walk real directories; record links without descending into their targets."""
    try:
        root.lstat()
    except FileNotFoundError:
        return
    if root.is_symlink():
        yield root, root
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.is_symlink():
                    link = Path(entry.path)
                    yield link, link
                elif entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))


def _worktree_refs() -> Iterator[tuple[Path, Path]]:
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        env.pop(key, None)
    result = subprocess.run(
        [
            "git",
            "-C",
            str(Path(__file__).resolve().parent),
            "worktree",
            "list",
            "--porcelain",
            "-z",
        ],
        capture_output=True,
        check=True,
        env=env,
        timeout=15,
    )
    records = os.fsdecode(result.stdout).split("\0\0")
    if records.pop() or not records:
        raise ValueError("incomplete git worktree list")
    for record in records:
        first = record.split("\0", 1)[0]
        if not first.startswith("worktree /"):
            raise ValueError("invalid git worktree record")
        venv = Path(first.removeprefix("worktree ")) / ".venv"
        if venv.is_symlink():
            yield venv, venv
        yield from _link_refs(venv / "bin")
        cfg = venv / "pyvenv.cfg"
        if cfg.is_symlink():
            yield cfg, cfg
        try:
            content = cfg.read_text(encoding="utf-8")
        except FileNotFoundError:
            if cfg.is_symlink():
                raise
            continue
        for line in content.splitlines():
            key, sep, value = line.partition("=")
            if key.strip().lower() == "home":
                if not sep or not value.strip():
                    raise ValueError(f"missing home value in {cfg}")
                target = Path(value.strip())
                if not target.is_absolute():
                    raise ValueError(f"ambiguous relative home value in {cfg}")
                yield cfg, target


def _uninspectable_names(pid: Path, comm: str) -> tuple[str, ...]:
    """Names an uninspectable process may run under: its comm and its argv[0] (path or basename)."""
    try:
        argv0 = pid.joinpath("cmdline").read_bytes().split(b"\0", 1)[0]
    except (FileNotFoundError, PermissionError):
        argv0 = b""
    names = [comm]
    text = os.fsdecode(argv0).strip()
    if text.startswith("/"):
        names.append(os.path.normpath(text))
    # A rewritten process title ("sshd-session: dev@pts/1") is not a program name.
    if text and not any(char.isspace() for char in text):
        names.append(text.rsplit("/", 1)[-1])
    return tuple(dict.fromkeys(name for name in names if name))


def _linux_process_refs(
    proc: Path, uninspectable: list[tuple[str, tuple[str, ...]]] | None = None
) -> Iterator[tuple[str, Path]]:
    for number in _live_pids():
        pid = proc / number
        for field in ("cwd", "exe"):
            link = pid / field
            try:
                target = link.readlink()
            except FileNotFoundError:
                if number in _live_pids():
                    raise
                break
            except PermissionError:
                # A non-dumpable own-UID process (sshd-session, systemd --user, a setcap btop) hides cwd
                # and exe from its own user; failing the whole scan on it skipped every pc prune (2026-12).
                # Its comm and cmdline stay readable: the caller keeps any candidate holding a file of
                # that name at any depth, or containing its absolute argv[0], so an uninspectable
                # process never frees an install it may run from.
                if uninspectable is None:
                    raise
                try:
                    comm = os.fsdecode((pid / "comm").read_bytes()).strip()
                except FileNotFoundError:
                    if number in _live_pids():
                        raise
                    break
                if not comm:
                    raise ValueError(
                        f"PID {number}: unreadable cwd/exe and an empty comm"
                    ) from None
                uninspectable.append((f"PID {number}", _uninspectable_names(pid, comm)))
                break
            yield f"PID {pid.name} {field}", target


def _executable_names(install: Path) -> set[str] | None:
    """Names of executable files at any depth in install, or None when part of the tree is unreadable."""
    failed: list[OSError] = []
    names: set[str] = set()
    for dirpath, _dirnames, filenames in os.walk(install, onerror=failed.append):
        for entry in filenames:
            if os.access(os.path.join(dirpath, entry), os.X_OK):
                names.add(entry)
    return None if failed else names


def _may_run_from(
    install: Path, names: tuple[str, ...], executables: set[str] | None
) -> bool:
    """Whether an uninspectable process may run from install: its absolute argv[0] lies inside it,
    an executable at any depth is named like its comm (15 kernel chars) or argv[0] basename, or
    the tree could not be read in full (fail closed)."""
    roots = {str(install), os.path.realpath(install)}
    for name in names:
        if name.startswith("/") and any(
            name == root or name.startswith(root + "/") for root in roots
        ):
            return True
    if executables is None:
        return True
    plain = {name for name in names if "/" not in name}
    return any(entry in plain or entry[:15] in plain for entry in executables)


def _live_pids() -> set[str]:
    result = subprocess.run(
        ["ps", "-axo", "pid=,uid=,stat="],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    pids = set()
    for row in result.stdout.splitlines():
        pid, uid, state = row.split()
        if not pid.isdecimal():
            raise ValueError("invalid PID from ps")
        if int(uid) == os.getuid() and not state.startswith("Z"):
            pids.add(pid)
    if not pids:
        raise ValueError("ps returned no live processes")
    return pids


def _mac_process_refs() -> Iterator[tuple[str, Path]]:
    expected = _live_pids()
    result = subprocess.run(
        ["lsof", "-nP", "-a", "-u", str(os.getuid()), "-d", "cwd,txt", "-F0pfn"],
        capture_output=True,
        check=True,
        timeout=30,
    )
    if result.stderr:
        raise ValueError("lsof reported incomplete process information")
    pid = descriptor = ""
    observed: dict[str, set[str]] = {}
    for field in os.fsdecode(result.stdout).split("\0"):
        field = field.lstrip("\n")
        if field.startswith("p"):
            pid = field[1:]
            descriptor = ""
        elif field.startswith("f"):
            descriptor = field[1:]
        elif field.startswith("n"):
            if (
                not pid.isdecimal()
                or descriptor not in {"cwd", "txt"}
                or not field.startswith("n/")
            ):
                raise ValueError("invalid lsof process path")
            observed.setdefault(pid, set()).add(descriptor)
            yield f"PID {pid} {descriptor}", Path(field[1:])
    if not observed:
        raise ValueError("lsof returned no process paths")
    missing = expected - {
        p for p, fields in observed.items() if fields == {"cwd", "txt"}
    }
    if missing and (still_missing := missing & _live_pids()):
        raise ValueError(
            f"lsof could not inspect cwd and executable for PID {min(still_missing, key=int)}"
        )


def _is_version_alias(installs: Path, link: Path) -> bool:
    """mise's own runtime link: installs/<tool>/<prefix> -> ./<prefix>.<rest> or installs/<tool>/latest.

    mise writes `installs/tombi/1.11 -> ./1.11.4`, `1 -> ./1.11.4` and `latest` for every install and
    rewrites or drops them itself, so they never keep a version. Any other link, even a sibling one a
    person made (`installs/tombi/pinned -> ./1.11.4`), still counts as a reference.
    """
    if link.parent.parent != installs:
        return False
    try:
        destination = link.readlink()
    except OSError:
        return False
    target = Path(os.path.normpath(link.parent / destination))
    if target.parent != link.parent:
        return False
    return link.name == "latest" or target.name.startswith(f"{link.name}.")


def install_reference_reasons(
    installs: Path, home: Path, candidates: list[Path]
) -> dict[Path, str]:
    """Find external references to removal candidates supplied by the caller."""
    by_path = {_resolved(candidate): candidate for candidate in candidates}
    reasons: dict[Path, str] = {}

    def record(source: str | Path, target: Path, hint: str = "") -> None:
        for path in (target, *target.parents):
            if path in by_path:
                if isinstance(source, Path) and source.is_relative_to(by_path[path]):
                    break
                reasons.setdefault(by_path[path], f"{source}{hint}")

    trace = _path_tracer(by_path.keys())

    def record_link(source: Path, target: Path, hint: str = "") -> None:
        _, touched = trace(target)
        for candidate in touched:
            record(source, candidate, hint)

    for source, target in _worktree_refs():
        venv = next(p for p in (source, *source.parents) if p.name == ".venv")
        hint = f"; repoint with mise -C {shlex.quote(str(venv.parent))} deps uv --force"
        record_link(source, target, hint)
    for root in (home / ".local/bin", installs.parent / "shims", installs):
        for source, target in _link_refs(root):
            if root == installs and _is_version_alias(installs, source):
                continue
            record_link(source, target)
    uninspectable: list[tuple[str, tuple[str, ...]]] = []
    if sys.platform == "darwin":
        processes = _mac_process_refs()
    elif sys.platform.startswith("linux"):
        processes = _linux_process_refs(Path("/proc"), uninspectable)
    else:
        raise ValueError(f"unsupported process scan on {sys.platform}")
    for process, target in processes:
        record(process, target)
    executables: dict[Path, set[str] | None] = {}
    for process, names in uninspectable:
        for candidate in by_path.values():
            if candidate not in executables:
                executables[candidate] = _executable_names(candidate)
            if _may_run_from(candidate, names, executables[candidate]):
                reasons.setdefault(
                    candidate,
                    f"{process} (cwd/exe unreadable; may run {names[0]} from here)",
                )
    ps_lines, ps_err = _collect_ps_cmdlines()
    if ps_lines is None:
        raise ValueError(ps_err)
    launch_refs, la_err = _collect_launchagent_refs(home)
    if launch_refs is None:
        raise ValueError(la_err)
    for real, candidate in by_path.items():
        variants = (str(candidate), str(real))
        if any(path in line for line in ps_lines for path in variants):
            reasons.setdefault(candidate, "running process command line")
        if any(path in ref for ref in launch_refs for path in variants):
            reasons.setdefault(candidate, "LaunchAgent configuration")
    return reasons


def _collect_mise_ls_install_refs(home: Path) -> tuple[set[str] | None, str | None]:
    """Query `mise -C <home> ls --installed --json` and collect raw/norm/real path references."""
    try:
        proc = subprocess.run(
            ["mise", "-C", str(home), "ls", "--installed", "--json"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"`mise -C {home} ls --installed --json` failed: {exc}"
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"rc={proc.returncode}"
        return (
            None,
            f"`mise -C {home} ls --installed --json` exited {proc.returncode}: {detail}",
        )
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return (
            None,
            f"`mise -C {home} ls --installed --json` returned invalid JSON: {exc}",
        )
    if not isinstance(data, dict):
        return (
            None,
            f"`mise -C {home} ls --installed --json` returned {type(data).__name__}, expected object",
        )
    refs: set[str] = set()
    for rows in data.values():
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            for key in ("install_path", "symlinked_to"):
                val = row.get(key)
                if isinstance(val, str) and val:
                    refs.add(val)
                    refs.add(os.path.normpath(val))
                    refs.add(os.path.realpath(val))
    return refs, None


def _collect_ps_cmdlines() -> tuple[list[str] | None, str | None]:
    """Return running process command lines from `same-uid ps command-line scan` or an error string."""
    try:
        proc = subprocess.run(
            ["ps", "-U", str(os.getuid()), "-o", "args="],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"`same-uid ps command-line scan` failed: {exc}"
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"rc={proc.returncode}"
        return (
            None,
            f"`same-uid ps command-line scan` exited {proc.returncode}: {detail}",
        )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        return None, "`same-uid ps command-line scan` returned empty process list"
    return lines, None


def _add_path_variants(raw: str, home: Path, out: set[str]) -> None:
    """Record raw, tilde-expanded, normalized, and realpath variants of a string."""
    if not raw:
        return
    out.add(raw)
    expanded = os.path.join(str(home), raw[2:]) if raw.startswith("~/") else raw
    out.add(expanded)
    if expanded.startswith("/"):
        out.add(os.path.normpath(expanded))
        out.add(os.path.realpath(expanded))


def _extract_plist_strings(obj: object, home: Path, out: set[str]) -> None:
    """Recursively collect string and path tokens from a parsed LaunchAgent plist."""
    if isinstance(obj, str):
        _add_path_variants(obj, home, out)
        if "/" in obj and ":" in obj:
            for part in obj.split(":"):
                if "/" in part:
                    _add_path_variants(part, home, out)
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            _extract_plist_strings(k, home, out)
            _extract_plist_strings(v, home, out)
        return
    if isinstance(obj, (list, tuple)):
        for item in obj:
            _extract_plist_strings(item, home, out)


def _collect_launchagent_refs(home: Path) -> tuple[set[str] | None, str | None]:
    """Collect string/path references from `~/Library/LaunchAgents/*.plist` (fail closed on error)."""
    agents_dir = home / "Library" / "LaunchAgents"
    if not os.path.lexists(agents_dir):
        return set(), None
    if agents_dir.is_symlink() and not agents_dir.exists():
        return set(), None
    if not agents_dir.is_dir():
        return None, f"LaunchAgents path is not a directory: {agents_dir}"
    try:
        with os.scandir(agents_dir) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError as exc:
        return None, f"failed to scan {agents_dir}: {exc}"

    refs: set[str] = set()
    for entry in entries:
        if not entry.name.endswith(".plist"):
            continue
        try:
            if entry.is_symlink() and not os.path.exists(entry.path):
                continue
            with open(entry.path, "rb") as fh:
                payload = plistlib.load(fh)
        except (OSError, plistlib.InvalidFileException, ExpatError, ValueError) as exc:
            return None, f"failed to parse LaunchAgent plist {entry.path}: {exc}"
        _extract_plist_strings(payload, home, refs)
    return refs, None


STAGING_MIN_AGE_S = 15 * 60


def _newest_mtime(path: Path, depth: int = 2) -> float:
    """Newest mtime of *path* and its entries down to *depth* levels (an install writes below the top level)."""
    newest = os.lstat(path).st_mtime  # only the candidate itself may raise
    if depth <= 0:
        return newest
    try:
        it = os.scandir(path)
    except OSError:  # unreadable: its own mtime decides
        return newest
    with it:
        for child in it:
            try:
                if child.is_dir(follow_symlinks=False):
                    newest = max(newest, _newest_mtime(Path(child.path), depth - 1))
                else:
                    newest = max(newest, child.stat(follow_symlinks=False).st_mtime)
            except OSError:  # removed or renamed mid-install, or unreadable: skip it
                continue
    return newest


def staging_min_age_s() -> float:
    """Minimum staging-dir age before it can be an orphan: 15 min, or DOTFILES_STAGING_MIN_AGE_S (>= 0)."""
    raw = os.environ.get("DOTFILES_STAGING_MIN_AGE_S", "")
    try:
        value = float(raw) if raw else float(STAGING_MIN_AGE_S)
    except ValueError:
        return float(STAGING_MIN_AGE_S)
    return value if 0 <= value < float("inf") else float(STAGING_MIN_AGE_S)


def find_orphaned_mise_staging_dirs(
    installs_dir: Path, home: Path, *, kept: dict[Path, str] | None = None
) -> tuple[list[Path], list[str]]:
    """Return `(orphaned_dirs, probe_errors)` for inactive `<tool>-<8-char>` mise staging dirs.

    A candidate modified within the minimum age (`staging_min_age_s`) is kept, never orphaned.
    """
    now = time.time()
    min_age = staging_min_age_s()
    young: dict[Path, str] = {}
    try:
        with os.scandir(installs_dir) as it:
            entries = sorted(it, key=lambda e: e.name)
    except FileNotFoundError:
        return [], []
    except OSError as exc:
        return [], [f"staging-dir-check-failed: failed to scan {installs_dir}: {exc}"]

    candidates: list[Path] = []
    for entry in entries:
        try:
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
        except OSError as exc:
            return [], [
                f"staging-dir-check-failed: failed to inspect {entry.path}: {exc}"
            ]
        if not _STAGING_DIR_RE.fullmatch(entry.name):
            continue
        cand = Path(entry.path)
        backend_marker = cand / ".mise.backend.toml"
        try:
            os.lstat(backend_marker)
            continue
        except FileNotFoundError:
            pass
        except OSError as exc:
            return [], [
                f"staging-dir-check-failed: failed to inspect {backend_marker}: {exc}"
            ]
        try:
            age = now - _newest_mtime(cand)
        except OSError as exc:
            return [], [f"staging-dir-check-failed: failed to inspect {cand}: {exc}"]
        if age < min_age:
            # A `mise install` still running owns a staging dir with no backend marker yet: never call it orphaned.
            young[cand] = (
                f"the in-flight install guard: modified {int(age)}s ago, "
                f"under the {int(min_age)}s minimum age"
            )
            continue
        candidates.append(cand)
    if kept is not None:
        kept.update(young)
    if not candidates:
        return [], []

    ls_refs, ls_err = _collect_mise_ls_install_refs(home)
    if ls_refs is None:
        return [], [f"staging-dir-check-failed: {ls_err}"]
    try:
        reasons = install_reference_reasons(installs_dir, home, candidates)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as exc:
        return [], [f"staging-dir-check-failed: {exc}"]

    orphans: list[Path] = []
    for cand in candidates:
        cand_str = str(cand)
        cand_norm = os.path.normpath(cand_str)
        cand_real = os.path.realpath(cand)
        real_prefix = f"{cand_real}{os.sep}"
        norm_prefix = f"{cand_norm}{os.sep}"
        str_prefix = f"{cand_str}{os.sep}"

        if cand in reasons:
            continue
        if (
            cand_str in ls_refs
            or cand_norm in ls_refs
            or cand_real in ls_refs
            or any(
                ref.startswith((real_prefix, norm_prefix, str_prefix))
                for ref in ls_refs
            )
        ):
            reasons[cand] = "mise ls --installed"
            continue
        orphans.append(cand)
    if kept is not None:
        kept.update(reasons)
    return orphans, []


def prune_staging(installs_dir: Path, home: Path, apply: bool) -> int:
    kept_staging = {}
    orphaned_staging_dirs, staging_errs = find_orphaned_mise_staging_dirs(
        installs_dir, home, kept=kept_staging
    )
    for staging, reference in kept_staging.items():
        sys.stdout.write(f"KEEP  staging dir: {staging} (referenced by {reference})\n")
    if staging_errs:
        for staging_err in staging_errs:
            sys.stdout.write(f"SKIP  staging-dir prune: {staging_err}\n")
    else:
        for staging_dir in orphaned_staging_dirs:
            if apply:
                try:
                    shutil.rmtree(staging_dir)
                except FileNotFoundError:
                    if staging_dir.exists():
                        raise
                    continue
                sys.stdout.write(f"REMOVED orphaned staging dir: {staging_dir}\n")
            else:
                sys.stdout.write(f"WOULD REMOVE orphaned staging dir: {staging_dir}\n")

    return int(bool(staging_errs))
