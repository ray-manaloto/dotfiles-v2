"""Follow Herdr facts and read-only paints, coalescing repaints by terminal."""

from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import sys
import time
from contextlib import ExitStack

from dotfiles_py.generated.fleet_watch_event_schema import WatchEventKind as Kind
from fleet.watch import Sources, collect, tab_status
from herdr_roll.herdr import hc_get

# Dirty screens can repaint many times a second. Read their rendered text once per batch.
BATCH_SECONDS = 5
RECONCILE_SECONDS = 120


def changed_fact(message: dict) -> tuple[bool, str | None]:
    """Return inventory invalidation or a terminal whose reported status changed."""
    if "terminals" in message or message.get("method") == "missed":
        return True, None
    if message.get("method") != "event":
        return False, None
    params = message.get("params", {})
    kind = params.get("type")
    if kind in {"created", "restarted", "finished", "removed", "lost", "labels"}:
        return True, None
    return False, params.get("terminal") if kind in {"status", "turn"} else None


def stop_child(proc):
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    if proc.stdin:
        proc.stdin.close()
    if proc.stdout:
        proc.stdout.close()


def follow() -> int:
    history: dict = {}
    previous: set[tuple] = set()
    observers: dict[str, subprocess.Popen] = {}
    retry_at: dict[str, float] = {}
    retry_delay: dict[str, float] = {}
    wanted: set[str] = set()
    dirty: set[str] = set()
    statuses: set[str] = set()
    pending = bytearray()
    sources = None
    reconcile_at = time.monotonic() + RECONCILE_SECONDS
    batch_at = 0.0
    inventory_changed = False

    def terminate(_signum, _frame):
        raise SystemExit(0)

    with ExitStack() as cleanup:
        old = signal.signal(signal.SIGTERM, terminate)
        cleanup.callback(signal.signal, signal.SIGTERM, old)
        selector = cleanup.enter_context(selectors.DefaultSelector())

        def start(argv, tag):
            # Keep stdin open without writing. EOF makes some hc clients spin.
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            if proc.stdout is None:
                raise RuntimeError("missing Herdr output stream")
            selector.register(proc.stdout, selectors.EVENT_READ, tag)
            return proc

        def remove(address):
            proc = observers.pop(address)
            assert proc.stdout is not None
            selector.unregister(proc.stdout)
            stop_child(proc)

        def close_observers():
            for address in list(observers):
                remove(address)

        cleanup.callback(close_observers)
        facts = start(["hc", "events", "--json"], None)
        cleanup.callback(stop_child, facts)
        while True:
            now = time.monotonic()
            full = now >= reconcile_at or inventory_changed
            if full or ((dirty or statuses) and now >= batch_at):
                if full:
                    # Cwd, foreground processes, tab names, Git and GitHub have no
                    # corresponding hc fact. Reconcile them on the slower clock.
                    old_screens = sources.screens if sources is not None else {}
                    sources = Sources()
                    if not inventory_changed:
                        sources.screens.update(
                            (a, old_screens[a])
                            for a in observers.keys() & old_screens.keys()
                        )
                    reconcile_at = now + RECONCILE_SECONDS
                    inventory_changed = False
                assert sources is not None
                for address in statuses:
                    info = hc_get(address)
                    row = sources.live.terminals.get(address)
                    if not row or not info:
                        inventory_changed = True
                        continue
                    agent, status = tab_status(row, info)
                    if row.get("agent") != agent:
                        inventory_changed = True
                    row.update(agent=agent, status=status)
                    sources.live.info[address] = info
                dirty.update(statuses)
                for address in dirty:
                    sources.screens.pop(address, None)
                snapshot = collect(history, sources, None if full else dirty)
                if full:
                    wanted = {
                        t.address for t in snapshot.tabs if t.address != sources.live.me
                    }
                    for address in observers.keys() - wanted:
                        remove(address)
                    for address in (retry_delay.keys() | retry_at.keys()) - wanted:
                        retry_delay.pop(address, None)
                        retry_at.pop(address, None)
                current = {(e.kind, e.subject, e.message) for e in snapshot.events}
                for event in snapshot.events:
                    if (event.kind, event.subject, event.message) not in previous:
                        sys.stdout.write(event.model_dump_json() + "\n")
                sys.stdout.flush()
                for error in snapshot.errors:
                    sys.stderr.write(error.model_dump_json() + "\n")
                if full:
                    previous = current
                else:
                    previous = {
                        key
                        for key in previous
                        if key[1] not in dirty or key[0] == Kind.DELIVERY_DEFERRED
                    } | current
                dirty.clear()
                statuses.clear()
                batch_at = time.monotonic() + BATCH_SECONDS

            deadline = (
                min(reconcile_at, batch_at) if dirty or statuses else reconcile_at
            )
            for address in wanted - observers.keys():
                due = retry_at.get(address, 0)
                if due > time.monotonic():
                    deadline = min(deadline, due)
                    continue
                observers[address] = start(
                    ["hc", "attach", "--observe", address], address
                )
                if address in retry_at:
                    del retry_at[address]
                    dirty.add(address)
                    deadline = min(deadline, batch_at)
            for key, _mask in selector.select(
                max(0, deadline - time.monotonic()) if not inventory_changed else 0
            ):
                chunk = os.read(key.fd, 65536)
                address = key.data
                if address is not None:
                    if chunk:
                        dirty.add(address)
                        retry_delay.pop(address, None)
                    else:
                        remove(address)
                        delay = min(
                            2 * retry_delay.get(address, 2.5), RECONCILE_SECONDS
                        )
                        retry_delay[address] = delay
                        retry_at[address] = time.monotonic() + delay
                        for entry in list(history):
                            if entry[0] == address:
                                del history[entry]
                        sys.stderr.write(
                            f"Frame stream ended for {address}, retrying in {delay:g}s\n"
                        )
                    continue
                if not chunk:
                    sys.stderr.write(
                        "hc events stream ended, restart fleet:watch to resubscribe\n"
                    )
                    return 1
                pending.extend(chunk)
                lines = pending.split(b"\n")
                pending = lines.pop()
                for line in lines:
                    message = json.loads(line)
                    refresh, changed = changed_fact(message)
                    if message.get("method") == "missed":
                        history.clear()
                    # A repeated status is not progress. The history key already
                    # distinguishes a real status change, tab and conversation.
                    elif refresh or (changed and message["params"]["type"] == "turn"):
                        affected = message.get("params", {}).get("terminal")
                        for entry in list(history):
                            if entry[0] == affected:
                                del history[entry]
                    inventory_changed |= refresh
                    if changed:
                        statuses.add(changed)
