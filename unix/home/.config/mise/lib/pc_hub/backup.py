"""Stdlib-only backup and restore of the pc-hub LGTM state (dotfiles-v2 #285 wave 1b blocker 7).

What is state: `<state_dir>/lgtm_data` (Loki, Tempo, Prometheus, Pyroscope and Grafana under `/data`).
What is not: the front collector keeps its sending queue in memory (no storage extension), and the three
credentials come from Doppler on every `hub:telemetry --mode b2`, so neither belongs in an archive.

The consistent copy is a cold copy: the LGTM container is stopped (graceful drain), archived and started
again, and a restore does the same around swapping the directory. LGTM writes as root inside its container,
so the tar itself runs in a throwaway helper container (the image of an already-pinned Caddy container, which
ships busybox tar) with no network, a read-only root, dropped capabilities and `no-new-privileges`; the
archive stream lands in a file owned by the hub user, which checks its digest and members in Python before
anything is extracted. Everything that touches Docker sits behind an `Engine`, so the order and the failure
handling are unit-tested without Docker, and `tests/fixtures/otel/lgtm_boot.py` rehearses the real engine
against a scratch compose project.

This file is shipped to pc on its own (like `lifecycle.py`), so it imports nothing from the package.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import posixpath
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import zlib
from collections.abc import Callable, Generator
from pathlib import Path
from typing import IO, Protocol

DATA_DIRNAME = "lgtm_data"
BACKUP_DIRNAME = "backups"
LGTM_CONTAINER = "pc-hub-lgtm"
HELPER_CONTAINER = (
    "pc-hub-caddy"  # only its image is used: pinned, and busybox tar is in it
)
ARCHIVE_RE = re.compile(r"^lgtm_data-\d{8}T\d{6}Z\.tar\.gz$")
STOP_TIMEOUT_S = 120
DEFAULT_KEEP = 3
HELPER_TIMEOUT_S = 3600


class BackupError(Exception):
    """A backup or restore step failed; the message is safe to print."""


class Engine(Protocol):
    def lgtm_running(self) -> bool: ...
    def stop_lgtm(self) -> None: ...
    def start_lgtm(self) -> None: ...
    def pack(self, state_dir: Path, dest: Path) -> None:
        """Write a gzip tar of `<state_dir>/lgtm_data` (member prefix `lgtm_data/`) to `dest`."""

    def unpack(self, state_dir: Path, archive: Path, stage: str) -> None:
        """Extract `archive` into `<state_dir>/<stage>/`, keeping the archived owners."""

    def remove_stage(self, state_dir: Path, stage: str) -> None: ...


class DockerEngine:
    """The real engine: docker CLI, one cold stop of the LGTM container, a helper container for the tar."""

    def __init__(
        self, lgtm: str = LGTM_CONTAINER, helper: str = HELPER_CONTAINER
    ) -> None:
        self.lgtm = lgtm
        self.helper = helper

    def _docker(self, *args: str) -> subprocess.CompletedProcess[bytes]:
        try:
            return subprocess.run(
                ["docker", *args],
                capture_output=True,
                check=False,
                timeout=HELPER_TIMEOUT_S,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise BackupError(f"docker call failed: {type(exc).__name__}") from exc

    def _inspect(self, name: str, fmt: str) -> str | None:
        res = self._docker("inspect", "-f", fmt, name)
        return res.stdout.decode().strip() if res.returncode == 0 else None

    def lgtm_running(self) -> bool:
        state = self._inspect(self.lgtm, "{{.State.Running}}")
        if state is None:
            raise BackupError(
                f"container {self.lgtm} does not exist; run `mise run hub:telemetry --mode b2` first"
            )
        return state == "true"

    def stop_lgtm(self) -> None:
        if self._docker("stop", "-t", str(STOP_TIMEOUT_S), self.lgtm).returncode != 0:
            raise BackupError("could not stop the LGTM container; nothing was copied")

    def start_lgtm(self) -> None:
        if self._docker("start", self.lgtm).returncode != 0:
            raise BackupError(
                "the LGTM container did not restart; run `mise run hub:telemetry --mode b2`"
            )

    def _helper(
        self, mount: str, stdin: IO[bytes] | int, stdout: IO[bytes] | int, *tar: str
    ) -> int:
        image = self._inspect(self.helper, "{{.Image}}")
        if image is None:
            raise BackupError(f"helper container {self.helper} does not exist")
        name = f"pc-hub-backup-helper-{os.getpid()}"
        try:
            return self._run_helper(name, image, mount, stdin, stdout, *tar)
        except BaseException as exc:
            # The docker client is gone but the container may still be reading or writing the data.
            subprocess.run(
                ["docker", "rm", "-f", name],
                capture_output=True,
                check=False,
                timeout=120,
            )
            if isinstance(exc, (subprocess.SubprocessError, OSError)):
                raise BackupError(
                    f"archive helper failed: {type(exc).__name__}"
                ) from exc
            raise

    def _run_helper(
        self,
        name: str,
        image: str,
        mount: str,
        stdin: IO[bytes] | int,
        stdout: IO[bytes] | int,
        *tar: str,
    ) -> int:
        res = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--name",
                name,
                "-i",
                "-e",
                "container=docker",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--cap-add",
                "CHOWN",
                "--cap-add",
                "DAC_OVERRIDE",
                "--cap-add",
                "DAC_READ_SEARCH",
                "--cap-add",
                "FOWNER",
                "--security-opt",
                "no-new-privileges:true",
                "-v",
                mount,
                "--entrypoint",
                "tar",
                image,
                *tar,
            ],
            stdin=stdin,
            stdout=stdout,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=HELPER_TIMEOUT_S,
        )
        return res.returncode

    def pack(self, state_dir: Path, dest: Path) -> None:
        with dest.open("wb") as out:
            rc = self._helper(
                f"{state_dir}:/state:ro",
                subprocess.DEVNULL,
                out,
                "-C",
                "/state",
                "-czf",
                "-",
                "--numeric-owner",
                DATA_DIRNAME,
            )
        if rc != 0:
            raise BackupError("the archive helper failed")

    def unpack(self, state_dir: Path, archive: Path, stage: str) -> None:
        stage_dir = state_dir / stage
        stage_dir.mkdir(mode=0o700)
        with archive.open("rb") as src:
            rc = self._helper(
                f"{stage_dir}:/stage",
                src,
                subprocess.DEVNULL,
                "-C",
                "/stage",
                "-xzf",
                "-",
            )
        if rc != 0:
            raise BackupError("the restore helper failed")

    def remove_stage(self, state_dir: Path, stage: str) -> None:
        stage_dir = state_dir / stage
        if not stage_dir.exists():
            return
        # The stage holds root-owned files; clear them from inside a helper, then drop the empty directory.
        image = self._inspect(self.helper, "{{.Image}}")
        if image is not None:
            cleaned: subprocess.CompletedProcess[bytes] | None = None
            with contextlib.suppress(subprocess.SubprocessError, OSError):
                cleaned = subprocess.run(
                    [
                        "docker",
                        "run",
                        "--rm",
                        "-e",
                        "container=docker",
                        "--network",
                        "none",
                        "--cap-drop",
                        "ALL",
                        "--cap-add",
                        "DAC_OVERRIDE",
                        "--cap-add",
                        "FOWNER",
                        "--security-opt",
                        "no-new-privileges:true",
                        "-v",
                        f"{stage_dir}:/stage",
                        "--entrypoint",
                        "/bin/sh",
                        image,
                        "-c",
                        "rm -rf /stage/* /stage/.[!.]* 2>/dev/null; true",
                    ],
                    capture_output=True,
                    check=False,
                    timeout=HELPER_TIMEOUT_S,
                )
            if cleaned is None or cleaned.returncode != 0:
                sys.stderr.write(
                    f"restore stage {stage} could not be cleared by the helper\n"
                )
        shutil.rmtree(stage_dir, ignore_errors=True)
        if stage_dir.exists():
            sys.stderr.write(
                f"restore stage {stage_dir} was left behind; remove it as root\n"
            )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def archive_name(now: float | None = None) -> str:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    return f"lgtm_data-{stamp}.tar.gz"


def _inside(base: str, path: str) -> bool:
    norm = posixpath.normpath(path)
    return norm == base or norm.startswith(base + "/")


def verify_archive(archive: Path) -> str:
    """Check the sidecar digest and every member; returns the digest.

    Members must be directories, regular files, or links that stay under `lgtm_data/` (a relative symlink or
    a hard link inside the tree); absolute paths, `..` escapes and device or fifo nodes are refused.
    """
    sidecar = archive.with_name(archive.name + ".sha256")
    if not archive.is_file() or not sidecar.is_file():
        raise BackupError("archive or its .sha256 sidecar is missing")
    words = sidecar.read_text(encoding="utf-8").split()
    if not words:
        raise BackupError("the .sha256 sidecar is empty")
    got = _sha256(archive)
    if got != words[0]:
        raise BackupError("archive digest does not match its .sha256 sidecar")
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        symlinks = {posixpath.normpath(m.name) for m in members if m.issym()}
        for member in members:
            name = member.name
            if not _inside(DATA_DIRNAME, name) or name.startswith("/"):
                raise BackupError("archive holds a member outside lgtm_data/")
            if ".." in name.split("/"):
                raise BackupError("archive holds a member with a .. component")
            if member.issym():
                target = posixpath.join(posixpath.dirname(name), member.linkname)
                # `..` is refused outright: a lexical check cannot see a chain of links that resolves outside.
                if (
                    member.linkname.startswith("/")
                    or ".." in member.linkname.split("/")
                    or not _inside(DATA_DIRNAME, target)
                ):
                    raise BackupError("archive holds a link that leaves lgtm_data/")
            elif member.islnk():
                if (
                    member.linkname.startswith("/")
                    or ".." in member.linkname.split("/")
                    or not _inside(DATA_DIRNAME, member.linkname)
                    or posixpath.normpath(member.linkname) in symlinks
                ):
                    raise BackupError("archive holds a link that leaves lgtm_data/")
            elif not (member.isdir() or member.isfile()):
                raise BackupError("archive holds a special file")
    return got


def create_archive(engine: Engine, state_dir: Path, archive: Path) -> str:
    """Write `archive` (+ `<archive>.sha256`) from `<state_dir>/lgtm_data`; returns the digest."""
    if not (state_dir / DATA_DIRNAME).is_dir():
        raise BackupError("the LGTM data directory does not exist")
    sidecar = archive.with_name(archive.name + ".sha256")
    # mkstemp creates the file exclusively with mode 0600, so a planted path or symlink cannot be followed.
    fd, tmp_name = tempfile.mkstemp(
        prefix=archive.name + ".", suffix=".part", dir=archive.parent
    )
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        engine.pack(state_dir, tmp)
        digest = _sha256(tmp)
        os.replace(tmp, archive)
        sidecar.write_text(f"{digest}  {archive.name}\n", encoding="utf-8")
        verify_archive(archive)  # a copy that cannot be restored is not a backup
    except BaseException:
        archive.unlink(missing_ok=True)
        sidecar.unlink(missing_ok=True)
        raise
    finally:
        tmp.unlink(missing_ok=True)
    return digest


def restore_archive(
    engine: Engine, state_dir: Path, archive: Path, *, now: float | None = None
) -> Path | None:
    """Replace `<state_dir>/lgtm_data` with the archive; the old directory is kept as `.pre-restore-<ts>`.

    Extracts next to the target and renames, so a failed extraction leaves the live directory untouched.
    Returns the aside path (None when there was nothing to move aside).
    """
    verify_archive(archive)
    stage = f".{DATA_DIRNAME}.restore-{os.getpid()}"
    data_dir = state_dir / DATA_DIRNAME
    try:
        engine.unpack(state_dir, archive, stage)
        extracted = state_dir / stage / DATA_DIRNAME
        if not extracted.is_dir():
            raise BackupError("archive did not contain lgtm_data/")
        aside: Path | None = None
        if data_dir.exists():
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
            aside = state_dir / f"{DATA_DIRNAME}.pre-restore-{stamp}"
            serial = 1
            while (
                aside.exists()
            ):  # a second restore in the same second keeps both previous copies
                serial += 1
                aside = state_dir / f"{DATA_DIRNAME}.pre-restore-{stamp}-{serial}"
        try:
            if aside is not None:
                os.rename(data_dir, aside)
            os.rename(extracted, data_dir)
        except BaseException:  # includes KeyboardInterrupt and SystemExit from a signal
            if aside is not None and aside.exists() and not data_dir.exists():
                os.rename(aside, data_dir)
            raise
        return aside
    finally:
        engine.remove_stage(state_dir, stage)


@contextlib.contextmanager
def _private_copy(state_dir: Path, archive: Path) -> Generator[Path]:
    """Copy the archive and its sidecar into a private 0700 directory and verify the copy."""
    sidecar = archive.with_name(archive.name + ".sha256")
    work = Path(tempfile.mkdtemp(prefix=".restore-", dir=state_dir / BACKUP_DIRNAME))
    try:
        for src in (archive, sidecar):
            if src.is_symlink() or not src.is_file():
                raise BackupError("archive or its .sha256 sidecar is missing")
            shutil.copyfile(src, work / src.name)
        verify_archive(work / archive.name)
        yield work / archive.name
    finally:
        shutil.rmtree(work, ignore_errors=True)


def prune(backup_dir: Path, keep: int, protect: str | None = None) -> list[str]:
    """Keep the newest `keep` archives (and their sidecars); returns the removed archive names.

    Only archives that have a sidecar count, and `protect` (the archive just written) is never removed,
    even when a clock step makes its name sort as the oldest.
    """
    archives = sorted(
        p.name
        for p in backup_dir.iterdir()
        if ARCHIVE_RE.match(p.name) and (backup_dir / (p.name + ".sha256")).is_file()
    )
    removable = [n for n in archives if n != protect]
    keep_others = max(max(keep, 1) - (1 if protect in archives else 0), 0)
    removed = removable[: max(0, len(removable) - keep_others)]
    for name in removed:
        (backup_dir / name).unlink(missing_ok=True)
        (backup_dir / (name + ".sha256")).unlink(missing_ok=True)
    for stale in backup_dir.glob("*.part"):  # left by a SIGKILLed backup
        stale.unlink(missing_ok=True)
    for stale_copy in backup_dir.glob(
        ".restore-*"
    ):  # private copies left by a SIGKILLed restore
        shutil.rmtree(stale_copy, ignore_errors=True)
    return removed


@contextlib.contextmanager
def _exclusive(state_dir: Path) -> Generator[None]:
    """One backup or restore at a time: a second run would copy a half-started or half-stopped LGTM."""
    if ":" in str(state_dir) or "," in str(state_dir):
        raise BackupError("the state directory path must not contain ':' or ','")
    lock_dir = state_dir / BACKUP_DIRNAME
    lock_dir.mkdir(mode=0o700, exist_ok=True)
    with (lock_dir / ".lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise BackupError("another backup or restore is already running") from exc
        yield


def _terminate_on_signal() -> None:
    """Turn SIGTERM and SIGHUP into SystemExit so the `finally` that restarts LGTM still runs."""

    def handler(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, handler)


def _restart(engine: Engine, was_running: bool) -> str | None:
    """Start LGTM again; returns an error text instead of raising so it never hides the primary error."""
    if not was_running:
        return None
    try:
        engine.start_lgtm()
    except BackupError as exc:
        return str(exc)
    return None


def _while_stopped[T](
    engine: Engine, was_running: bool, action: Callable[[], T]
) -> tuple[T, str | None]:
    """Run `action` with LGTM stopped, always try to restart it, and never lose a restart failure."""
    try:
        # The stop is inside the try: `docker stop` can stop the container and still report failure.
        if was_running:
            engine.stop_lgtm()
        result = action()
    except BaseException as exc:
        restart_error = _restart(engine, was_running)
        if restart_error and isinstance(exc, BackupError):
            raise BackupError(
                f"{exc}; LGTM also failed to restart: {restart_error}"
            ) from exc
        if restart_error:
            # An OSError or a signal cannot carry the message, so say it where an operator will see it.
            sys.stderr.write(f"LGTM also failed to restart: {restart_error}\n")
        raise
    return result, _restart(engine, was_running)


def backup(
    state_dir: Path,
    engine: Engine | None = None,
    *,
    keep: int = DEFAULT_KEEP,
    now: float | None = None,
) -> dict[str, object]:
    engine = engine or DockerEngine()
    with _exclusive(state_dir):
        backup_dir = state_dir / BACKUP_DIRNAME
        archive = backup_dir / archive_name(now)
        if archive.exists():
            raise BackupError(f"{archive.name} already exists; wait one second")
        was_running = engine.lgtm_running()
        digest, restart_error = _while_stopped(
            engine, was_running, lambda: create_archive(engine, state_dir, archive)
        )
        size = archive.stat().st_size
        removed = prune(backup_dir, keep, protect=archive.name)
    result: dict[str, object] = {
        "archive": archive.name,
        "sha256": digest,
        "bytes": size,
        "stopped_lgtm": was_running,
        "pruned": removed,
    }
    if restart_error:
        result["restart_error"] = restart_error
    return result


def restore(
    state_dir: Path,
    archive: Path,
    engine: Engine | None = None,
    *,
    now: float | None = None,
) -> dict[str, object]:
    engine = engine or DockerEngine()
    with _exclusive(state_dir), _private_copy(state_dir, archive) as snapshot:
        # `snapshot` is verified and then extracted: the same private bytes, so the archive cannot be swapped
        # between the check and the use, and a bad one fails before the container is touched.
        was_running = engine.lgtm_running()
        aside, restart_error = _while_stopped(
            engine,
            was_running,
            lambda: restore_archive(engine, state_dir, snapshot, now=now),
        )
    result: dict[str, object] = {
        "restored": archive.name,
        "previous_kept_as": aside.name if aside else None,
        "stopped_lgtm": was_running,
    }
    if restart_error:
        result["restart_error"] = restart_error
    return result


def main(argv: list[str]) -> int:
    """CLI: `backup.py backup STATE_DIR [KEEP]`, `restore STATE_DIR ARCHIVE`, `verify ARCHIVE`."""
    usage = "usage: backup.py {backup STATE_DIR [KEEP] | restore STATE_DIR ARCHIVE | verify ARCHIVE}\n"
    if not argv:
        sys.stderr.write(usage)
        return 2
    _terminate_on_signal()
    try:
        if argv[0] == "backup" and len(argv) in (2, 3):
            keep = int(argv[2]) if len(argv) == 3 else DEFAULT_KEEP
            result = backup(Path(argv[1]), keep=keep)
        elif argv[0] == "restore" and len(argv) == 3:
            result = restore(Path(argv[1]), Path(argv[2]))
        elif argv[0] == "verify" and len(argv) == 2:
            result = {"sha256": verify_archive(Path(argv[1]))}
        else:
            sys.stderr.write(usage)
            return 2
    except (
        BackupError,
        OSError,
        ValueError,
        EOFError,
        zlib.error,
        subprocess.SubprocessError,
        tarfile.TarError,
    ) as exc:
        detail = str(exc) if isinstance(exc, BackupError) else type(exc).__name__
        sys.stdout.write(json.dumps({"ok": False, "error": detail}) + "\n")
        return 1
    ok = (
        "restart_error" not in result
    )  # a stopped LGTM is a failure even when the archive is good
    sys.stdout.write(json.dumps({"ok": ok, **result}) + "\n")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
