"""Event-driven trigger for the D20 lock-step sync: notice a new `main`, emit an event, start `sync:all --trigger`.

One check per invocation (a pitchfork cron job or `sync:now` runs it). The scheduled Mac check
can also land one merged worktree on an idle tick if explicitly enabled (off by default).
`git ls-remote` reads the public remote anonymously over https (no token, no ssh agent). Producer side only: it emits `dev.dotfiles-v2.main.changed`
through `event_source.emit` (log plus hooks) and leaves every consumer to subscribe there.

Modes: default (event) acts only when `main` moved since the last check; `--fallback` also retriggers when the last
all-target sync still differs from `main` (retries a failed run, covers a missed check); `--force` triggers regardless
of state (what `sync:now` runs). A full success needs matching CI proof to cover a CI-gated trigger.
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
SSH_RE = re.compile(r"^(?:ssh://)?git@(?P<host>[^:/]+)[:/](?P<path>.+)$")


def public_url(root: Path) -> str:
    """origin as an anonymous https URL: a cron has no ssh agent, and the repo is public."""
    done = subprocess.run(
        ["git", "-C", str(root), "config", "--get", "remote.origin.url"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    url = done.stdout.strip()
    match = SSH_RE.match(url)
    if match:
        return f"https://{match.group('host')}/{match.group('path')}"
    if url.startswith("https://") and "@" in url.split("/")[2]:
        return (
            "https://" + url.split("@", 1)[1]
        )  # never send embedded credentials from a cron
    return url


def remote_sha(root: Path, ref: str) -> str:
    done = subprocess.run(
        ["git", "ls-remote", "--exit-code", public_url(root), f"refs/heads/{ref}"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_GLOBAL": os.devnull,  # no url.insteadOf rewrites or credential helpers
            "GIT_CONFIG_SYSTEM": os.devnull,
        },
    )
    sha = done.stdout.split("\t", 1)[0].strip()
    if done.returncode != 0 or not SHA_RE.match(sha):
        raise RuntimeError(f"git ls-remote origin {ref} failed (rc={done.returncode})")
    return sha


def lockstep_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "dotfiles-v2" / "lockstep"


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def covered_sha(receipt: dict, *, require_ci: bool) -> str:
    """Which SHA can this success cover? Older last-success files can include explicit runs."""
    sha = receipt.get("sha")
    if (
        receipt.get("explicit_targets", False) is not False
        or not isinstance(sha, str)
        or not SHA_RE.fullmatch(sha)
    ):
        return ""
    if require_ci:
        # The v1 schema stores the verdict in ci_gate. D155 can append push warnings.
        gate = receipt.get("ci_gate")
        if not isinstance(gate, str) or not re.fullmatch(
            rf"verified: (?:merge_group )?ci run [1-9][0-9]* concluded success at {sha[:12]}",
            gate.partition(" WARNING: ")[0],
        ):
            return ""
    return sha


def decide(
    sha: str, seen: str, triggered: str, good: str, mode: str
) -> tuple[bool, bool]:
    """(emit the event, trigger a sync) for one check."""
    emit_event = sha != seen
    if mode == "force":
        return emit_event, True
    if sha == good:
        return (
            emit_event,
            False,
        )  # main is already verified on every target: nothing is dirty
    if mode == "fallback":
        return emit_event, True
    return (
        emit_event,
        sha != triggered or emit_event,
    )  # a newly observed sha (even a rollback to an old one) or a failed trigger is retried by the next 5-minute check


def write_state(path: Path, state: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def check(
    root: Path, ref: str, mode: str, dry_run: bool, *, land_merged: bool = False
) -> int:
    edir = event_source.events_dir()
    lock = os.open(edir / "sync-watch.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.stdout.write("sync:watch: another check is running; nothing to do\n")
        return (
            1 if mode == "force" else 0
        )  # an on-demand request must not report success unserved
    event = None
    rc = 0
    try:
        sha = remote_sha(root, ref)
        state_path = edir / "sync-watch.json"
        state = read_json(state_path)
        seen = str(state.get("seen_sha", ""))
        triggered = str(state.get("triggered_sha", ""))
        saved = read_json(lockstep_dir() / "last-success.json")
        # A seen legacy success keeps the event tick idle for landing. The fallback
        # still requests CI proof, as does a newly observed SHA.
        legacy_idle = mode == "event" and sha == seen and "ci_gate" not in saved
        require_ci = os.environ.get("DOTFILES_LOCKSTEP_REQUIRE_CI") != "0"
        good = covered_sha(saved, require_ci=require_ci and not legacy_idle)
        emit_event, trigger = decide(sha, seen, triggered, good, mode)
        sys.stdout.write(
            f"sync:watch: {ref}={sha[:12]} seen={seen[:12] or 'none'} synced={good[:12] or 'none'} "
            f"mode={mode} -> event={emit_event} trigger={trigger}\n"
        )
        if dry_run:
            return 0
        if (
            emit_event
        ):  # the event is a side channel: a log failure must never stop the sync
            try:
                event = event_source.emit(
                    EVENT_TYPE,
                    f"refs/heads/{ref}",
                    {"ref": ref, "sha": sha, "previous_sha": seen or None},
                    hooks=False,
                )
                state["seen_sha"] = sha
                write_state(state_path, state)
            except OSError as exc:
                sys.stderr.write(f"sync:watch: could not record the event: {exc}\n")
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
                    # sync:now must run even at a covered tip.
                    "" if mode == "force" else sha,
                ],
                check=False,
                timeout=120,
            )
            rc = done.returncode
            if rc == 0:
                state["triggered_sha"] = sha
                write_state(state_path, state)
    finally:
        os.close(
            lock
        )  # release before hooks so slow subscribers never block the next check
    if (
        event is not None
    ):  # subscribers run after the sync is started, bounded and detached from our pipes
        event_source.run_hooks(event)
    if land_merged and mode == "event" and ref == "main" and not trigger:
        import sync_land

        return sync_land.sweep(root)
    return rc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--ref", default="main")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fallback", action="store_true")
    mode.add_argument("--force", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--land-merged", action="store_true")
    args = parser.parse_args(argv)
    chosen = "force" if args.force else "fallback" if args.fallback else "event"
    try:
        return check(
            Path(args.root),
            args.ref,
            chosen,
            args.dry_run,
            land_merged=args.land_merged,
        )
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        sys.stderr.write(f"sync:watch: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
