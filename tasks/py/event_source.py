"""Reusable on-change event source: append a CloudEvents-style line, then run subscriber hooks (stdlib only).

Producers (`sync_watch.py`, later the harness release watcher) call `emit()`; consumers subscribe in either of two ways,
with no change to the producer:

* tail the log: `tail -F "${XDG_STATE_HOME:-$HOME/.local/state}/dotfiles-v2/events/events.jsonl"` (one JSON object per line);
* drop an executable into `${XDG_CONFIG_HOME:-$HOME/.config}/dotfiles-v2/hooks/<event-type>.d/` (or `all.d/`). It runs
  once per event with the event JSON on stdin and `DOTFILES_EVENT_TYPE`, `DOTFILES_EVENT_ID`, `DOTFILES_EVENT_SUBJECT`
  in its environment. A failing or slow hook (30 s limit; only its exit code is reported on stderr) never blocks the producer or other hooks.

This module carries no consumer logic. CLI: `python3 -I -B event_source.py emit --type T --subject S [--data JSON]`.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

SOURCE = "dotfiles-v2"
HOOK_TIMEOUT_S = 30
TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def events_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    path = Path(base) / "dotfiles-v2" / "events"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def hooks_root() -> Path:
    override = os.environ.get("DOTFILES_EVENT_HOOKS_DIR")
    if override:
        return Path(override)
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "dotfiles-v2" / "hooks"


def make_event(etype: str, subject: str, data: dict) -> dict:
    ns = time.time_ns()
    stamp = datetime.fromtimestamp(ns // 1_000_000_000, tz=UTC)
    return {
        "specversion": "1.0",
        "id": str(uuid.uuid4()),
        "source": SOURCE,
        "type": etype,
        "subject": subject,
        "time": f"{stamp:%Y-%m-%dT%H:%M:%S}.{ns % 1_000_000_000:09d}Z",
        "datacontenttype": "application/json",
        "data": data,
    }


def _run_hook(hook: Path, payload: str, env: dict[str, str]) -> int:
    """Own process group and no inherited pipes, so a timeout or a daemonising hook cannot hold us up."""
    try:
        proc = subprocess.Popen(
            [str(hook)],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            text=True,
            start_new_session=True,
        )
    except OSError:
        return 126
    try:
        proc.communicate(payload, timeout=HOOK_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        return 124
    except OSError:
        pass  # the hook closed stdin without reading it
    return proc.returncode


def run_hooks(event: dict) -> list[tuple[str, int]]:
    """Run every executable under `<type>.d/` and `all.d/`, sorted by name. Returns (hook, rc); rc 124 is a timeout."""
    results: list[tuple[str, int]] = []
    payload = json.dumps(event, sort_keys=True)
    env = {
        **os.environ,
        "DOTFILES_EVENT_TYPE": event["type"],
        "DOTFILES_EVENT_ID": event["id"],
        "DOTFILES_EVENT_SUBJECT": event["subject"],
    }
    for sub in dict.fromkeys(
        (f"{event['type']}.d", "all.d")
    ):  # an event named "all" must not run all.d twice
        folder = hooks_root() / sub
        if not folder.is_dir() or folder.is_symlink() or folder.stat().st_mode & 0o022:
            continue  # a group/world-writable hook directory lets anyone swap what we run
        for hook in sorted(folder.iterdir()):
            if hook.is_symlink() or not (hook.is_file() and os.access(hook, os.X_OK)):
                continue
            if (
                hook.stat().st_mode & 0o022
            ):  # group/world-writable: anyone could swap what we run
                sys.stderr.write(f"event_source: skipping writable hook {hook.name}\n")
                continue
            rc = _run_hook(hook, payload, env)
            if rc != 0:
                sys.stderr.write(
                    f"event_source: hook {hook.name} for {event['type']} exited {rc}\n"
                )
            results.append((f"{sub}/{hook.name}", rc))
    return results


def emit(
    etype: str, subject: str, data: dict | None = None, hooks: bool = True
) -> dict:
    """Append the event to `events.jsonl` (flock-serialised) then run its hooks. Returns the event."""
    if not TYPE_RE.match(etype):
        raise ValueError(f"invalid event type {etype!r}")
    event = make_event(etype, subject, data or {})
    line = json.dumps(event, sort_keys=True) + "\n"
    fd = os.open(
        events_dir() / "events.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600
    )
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)
    if hooks:
        run_hooks(event)
    return event


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("emit")
    p.add_argument("--type", required=True, dest="etype")
    p.add_argument("--subject", required=True)
    p.add_argument("--data", default="{}", help="JSON object")
    args = parser.parse_args(argv)
    if not TYPE_RE.match(args.etype):
        sys.stderr.write("event_source: --type must match [A-Za-z0-9._-]+\n")
        return 2
    try:
        data = json.loads(args.data)
    except json.JSONDecodeError as exc:
        sys.stderr.write(f"event_source: --data is not JSON: {exc}\n")
        return 2
    if not isinstance(data, dict):
        sys.stderr.write("event_source: --data must be a JSON object\n")
        return 2
    sys.stdout.write(
        json.dumps(emit(args.etype, args.subject, data), sort_keys=True) + "\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
