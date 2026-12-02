"""Event-driven trigger for the D20 lock-step sync: notice a new `main`, emit an event, start `sync:all --trigger`.

One short check per invocation (a pitchfork cron job or `sync:now` runs it); it holds no loop and sleeps never.
`git ls-remote` reads the public remote (no token). Producer side only: it emits `dev.dotfiles-v2.main.changed`
through `event_source.emit` (log plus hooks) and leaves every consumer to subscribe there.

Modes: default (event) acts only when `main` moved since the last check; `--fallback` also retriggers when the last
all-target sync still differs from `main` (retries a failed run, covers a missed check); `--force` triggers regardless
of state (what `sync:now` runs). Nothing is dirty when `main` equals the last successful sync: nothing is triggered.
`sync:all --trigger` already coalesces and CI-gates, so a repeated trigger costs one marker write.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import event_source

EVENT_TYPE = "dev.dotfiles-v2.main.changed"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def remote_sha(root: Path, ref: str) -> str:
    done = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "ls-remote",
            "--exit-code",
            "origin",
            f"refs/heads/{ref}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={
            **os.environ,
            "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=10",
            "GIT_TERMINAL_PROMPT": "0",
        },
    )
    sha = done.stdout.split("\t", 1)[0].strip()
    if done.returncode != 0 or not SHA_RE.match(sha):
        raise RuntimeError(
            f"git ls-remote origin {ref} failed (rc={done.returncode}): {done.stderr.strip()[:200]}"
        )
    return sha


def lockstep_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "dotfiles-v2" / "lockstep"


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def decide(sha: str, seen: str, good: str, mode: str) -> tuple[bool, bool]:
    """(emit the event, trigger a sync) for one check."""
    changed = sha != seen
    if mode == "force":
        return changed, True
    if sha == good:
        return (
            changed,
            False,
        )  # main is already verified on every target: nothing is dirty
    if mode == "fallback":
        return changed, True
    return changed, changed


def check(root: Path, ref: str, mode: str, dry_run: bool) -> int:
    edir = event_source.events_dir()
    lock = os.open(edir / "sync-watch.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.stdout.write("sync:watch: another check is running; nothing to do\n")
        return 0
    try:
        sha = remote_sha(root, ref)
        state_path = edir / "sync-watch.json"
        seen = str(read_json(state_path).get("seen_sha", ""))
        good = str(read_json(lockstep_dir() / "last-success.json").get("sha", ""))
        emit_event, trigger = decide(sha, seen, good, mode)
        sys.stdout.write(
            f"sync:watch: {ref}={sha[:12]} seen={seen[:12] or 'none'} synced={good[:12] or 'none'} "
            f"mode={mode} -> event={emit_event} trigger={trigger}\n"
        )
        if dry_run:
            return 0
        if emit_event:
            event_source.emit(
                EVENT_TYPE,
                f"refs/heads/{ref}",
                {"ref": ref, "sha": sha, "previous_sha": seen or None},
            )
        state_path.write_text(
            json.dumps({"seen_sha": sha}, sort_keys=True) + "\n", encoding="utf-8"
        )  # recorded before the trigger so a failed trigger never re-emits the event
        if trigger:
            lockstep = str(root / "tasks/py/lockstep_sync.py")
            done = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    lockstep,
                    "trigger",
                    "--root",
                    str(root),
                    "--ref",
                    ref,
                    "--sha",
                    sha,
                ],
                check=False,
            )
            if done.returncode != 0:
                return (
                    done.returncode
                )  # the --fallback check retries: main still differs from the last sync
        return 0
    finally:
        os.close(lock)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--ref", default="main")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fallback", action="store_true")
    mode.add_argument("--force", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    chosen = "force" if args.force else "fallback" if args.fallback else "event"
    try:
        return check(Path(args.root), args.ref, chosen, args.dry_run)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        sys.stderr.write(f"sync:watch: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
