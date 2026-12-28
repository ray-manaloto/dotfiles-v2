"""Notice that an AI's allowance ran out, came back or was refilled, and tell agents and the owner (#1394).

One zero-token `env:quota` reading per run (pitchfork, every 15 minutes), plus a second one 2 minutes later when
something changed: only a change that both show counts. Only the percentage left is compared: a reset time moves by itself
on an unused window. A failed reading or old numbers change nothing. Docs: docs/allowance-watch.md.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import agy_resume
import event_source
import lockstep_sync
import tell_owner

ROOT = Path(__file__).resolve().parents[2]
EVENT_TYPE = "dev.dotfiles-v2.allowance.changed"
QUOTA = ["mise", "-C", str(ROOT), "run", "-q", "env:quota", "--json", "--harness", "claude,codex,agy"]  # fmt: skip
RISE = 10  # points; one window's own numbers wobble by 2
CONFIRM_SECONDS = 120
FRESH_SECONDS = 300  # Claude repeats saved numbers when its server is away
EXPIRY_NOTICE_SECONDS = 48 * 3600
SILENT = "was refilled"  # an event for agents, no message to the owner
# A reading has two halves that change on their own: which changes each can show, and its fields.
HALVES = (
    ({"ran out", "is back", SILENT}, ("answer", "left", "weekly", "resets_at")),
    ({"got a saved reset", "has a saved reset that expires soon"}, ("saved", "expires")),
)  # fmt: skip
WHERE = "Its saved resets can't be read from here: look under Limit resets at claude.ai/settings/usage."


def read() -> dict[str, dict]:
    """Per AI (and model group): the answer, the percentages left and the saved resets."""
    done = subprocess.run(
        QUOTA, capture_output=True, text=True, timeout=120, check=True, stdin=subprocess.DEVNULL,
    )  # fmt: skip
    found = {}
    for row in json.loads(done.stdout)["readings"]:
        quota = row["quota"]
        age, left = quota["age_seconds"], quota["percent_left"]
        if not quota["probe_ok"] or age is None or age > FRESH_SECONDS:
            continue
        # A count of saved resets is news too; "unknown" is none.
        if (
            left is None
            and quota["can_review"] != "no"
            and not isinstance(quota["saved_resets"], int)
        ):
            continue
        found[" ".join(filter(None, (row["harness"], quota["group"])))] = {
            "answer": quota["can_review"],
            "left": left,
            "weekly": {
                w["label"]: w["remaining_percent"]
                for w in quota["windows"]
                if "Weekly" in w["label"]
            },
            "saved": quota["saved_resets"],
            "expires": quota["saved_reset_expires_at"],
            "resets_at": quota["resets_at"],
        }
    return found


def counted(new: dict) -> bool:
    """Whether this is a reading of the allowance, and not just a count of saved resets."""
    return new["left"] is not None or new["answer"] == "no"


def when(iso: str) -> str:
    return f"{datetime.fromisoformat(iso).astimezone():%a %d %b %H:%M}"


def changes(old: dict | None, new: dict) -> list[str]:
    """What happened to one AI since the stored reading; the first look at an AI only tells of an expiring reset."""
    found = []
    if old:
        if new["answer"] == "no" and old["out"] is False:
            found.append("ran out")
        if new["answer"] == "yes" and old["out"]:
            found.append("is back")
        elif any(
            left - old["low"].get(label, left) >= RISE
            for label, left in new["weekly"].items()
        ):
            found.append(SILENT)
        # "unknown" and null are no number, so they never look like a gift.
        if isinstance(new["saved"], int) and new["saved"] > (old["saved"] or 0):
            found.append("got a saved reset")
    if new["saved"] and new["expires"]:
        expires = datetime.fromisoformat(new["expires"]).timestamp()
        warned = (old or {}).get("warned") or 0
        # The stored time may move by seconds between readings; another reset is hours away.
        if (
            0 < expires - time.time() < EXPIRY_NOTICE_SECONDS
            and abs(expires - warned) > 3600
        ):
            found.append("has a saved reset that expires soon")
    return found


def agreed(old: dict | None, first: dict, second: dict) -> dict | None:
    """One reading with only the changes that both show; None when the two contradict each other.

    Each half comes from the later reading, or from the first when only the later one shows a change in it. Messages, events
    and the baseline are all made from the result, so a change that is not confirmed yet leaves no trace in them."""
    one, two = set(changes(old, first)), set(changes(old, second))
    both, result = one & two, {}
    for kinds, fields in HALVES:
        if two & kinds <= both:
            source = second
        elif one & kinds <= both:
            source = first
        else:
            return None
        result |= {field: source[field] for field in fields}
    return result


def describe(name: str, told: list[str], new: dict) -> str:
    """Our own words, the AI's name and its numbers only: the text passes through a public service."""
    text = f"{name} {' and '.join(told)}"
    text += "." if new["left"] is None else f": {new['left']:.0f}% left."
    if "ran out" in told:
        if new["resets_at"]:
            text += f" Next reset announced for {when(new['resets_at'])}."
        if new["saved"] == "unknown":
            text += f" {WHERE}"
    if new["saved"] and new["expires"]:
        text += f" Saved resets: {new['saved']}, use the first by {when(new['expires'])}."  # fmt: skip
    return text


def store(old: dict | None, new: dict, told: list[str]) -> dict:
    """The next baseline: the lowest percentage since the last refill, so a slow rise cannot hide."""
    # `out` is None until there were numbers: the first of them is a first look, not a change.
    old = old or {"out": None, "low": {}, "saved": 0, "warned": None, "seen": 0}
    low = dict(old["low"])
    for label, left in new["weekly"].items():
        # Only the window that was refilled starts again.
        if label not in low or left < low[label] or left - low[label] >= RISE:
            low[label] = left
    warned = old["warned"]
    if "has a saved reset that expires soon" in told:
        warned = datetime.fromisoformat(new["expires"]).timestamp()
    out = new["answer"] == "no" or (old["out"] and new["answer"] != "yes")
    return {
        "out": bool(out) if counted(new) else old["out"],
        "low": low,
        "saved": new["saved"] if isinstance(new["saved"], int) else old["saved"],
        "warned": warned,
        "seen": time.time() if counted(new) else old["seen"],
    }


def deliver(path: Path, state: dict, send, phone) -> None:
    """Send everything not yet delivered as one message. It stays in the state file until the phone got it.

    Once the Mac showed it, later runs try the phone alone, so an unreachable pc causes no row of pop-ups."""
    if not state["outbox"]:
        return
    shown = all(message["shown"] for message in state["outbox"])
    text = " ".join(message["text"] for message in state["outbox"])
    outcome = (phone if shown else send)(text)
    sys.stdout.write(f"allowance-watch: message to the owner: {outcome}\n")
    if outcome == "sent":
        state["outbox"] = []
    elif not outcome.startswith("not sent"):
        for message in state["outbox"]:
            message["shown"] = True
    lockstep_sync.write_json(path, state)


def load(path: Path) -> dict[str, Any]:
    """The stored state. Only a missing file is a first run: any other failure raises, so nothing replaces the file."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    state = {"ais": {}, "outbox": [], "last": time.time()} | data
    if not isinstance(state["ais"], dict) or not isinstance(state["outbox"], list):
        raise TypeError("not an allowance state")
    return state


def check(
    read=read, sleep=time.sleep, send=tell_owner.tell, phone=tell_owner.phone, dry_run=False,
) -> int:  # fmt: skip
    """One run. A dry run only prints: no event, no message, and the stored state stays as it is."""
    path = tell_owner.notices() / "allowance.json"
    with path.with_suffix(".lock").open("w", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.stdout.write("allowance-watch: another run is active\n")
            return 0
        try:
            state = load(path)
        except (OSError, ValueError, TypeError) as exc:
            sys.stderr.write(f"allowance-watch: {path.name} is damaged or unreadable and was kept: {type(exc).__name__}\n")  # fmt: skip
            return 1
        try:
            now = read()
        except (OSError, ValueError, LookupError, subprocess.SubprocessError) as exc:
            sys.stderr.write(f"allowance-watch: no reading: {type(exc).__name__}\n")
            now = {}
        ais, found = state["ais"], any(map(counted, now.values()))
        again = now  # agreed() can keep the earlier reading for notifications
        if any(changes(ais.get(name), new) for name, new in now.items()):
            sleep(CONFIRM_SECONDS)
            try:
                again = read()
            except (OSError, ValueError, LookupError, subprocess.SubprocessError):
                again = {}
            # Without a second reading that fits, an AI keeps its old baseline and is looked at again next time.
            pairs = {
                name: agreed(ais.get(name), new, again[name])
                for name, new in now.items()
                if name in again
            }
            now = {name: new for name, new in pairs.items() if new}
        if found:
            state["last"] = time.time()
        ready = set()
        for name, new in now.items():
            told = changes(ais.get(name), new)
            sys.stdout.write(f"allowance-watch: {name}: {', '.join(told) or 'no change'}\n")  # fmt: skip
            pending = name in agy_resume.RESUMABLE and (
                "is back" in told or ais.get(name, {}).get("resume") is True
            )
            if pending and new["answer"] == again[name]["answer"] == "yes":
                left = min(new["left"] or 0, again[name]["left"] or 0)
                if agy_resume.MIN_LEFT <= left <= 100:
                    ready.add(name)
                else:
                    sys.stdout.write(f"allowance-watch: holding {name} for allowance\n")
            if dry_run:
                continue
            if told:
                event_source.emit(
                    EVENT_TYPE, name, {"changes": told, "text": describe(name, told, new), **new},
                )  # fmt: skip
                if loud := [change for change in told if change != SILENT]:
                    state["outbox"].append(
                        {"text": describe(name, loud, new), "shown": False}
                    )
            ais[name] = store(ais.get(name), new, told)
            if pending and new["answer"] != "no":
                ais[name]["resume"] = True
            # After each AI and before the send: a run that is cut off repeats one event at worst and loses no message.
            lockstep_sync.write_json(path, state)
        if not dry_run:
            lockstep_sync.write_json(path, state)
            deliver(path, state, send, phone)
        if ready and agy_resume.wake(ready, dry_run, sleep) and not dry_run:
            for name in ready:
                del ais[name]["resume"]
            lockstep_sync.write_json(path, state)
        return 0 if found else 1


def wait(after: str | None, poll: float = 5) -> None:
    """Block until the next allowance event, print it and return. `after` also counts events since that event id."""
    log = event_source.events_dir() / "events.jsonl"
    log.touch(mode=0o600)
    with log.open(encoding="utf-8") as fh:
        if after and not any(json.loads(line)["id"] == after for line in fh):
            sys.exit(f"allowance:wait: no event {after} in the log")
        if not after:
            fh.seek(0, 2)
        while True:
            line = fh.readline()
            if not line:
                time.sleep(poll)
            elif json.loads(line)["type"] == EVENT_TYPE:
                sys.stdout.write(line)
                return


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--wait", action="store_true")
    parser.add_argument("--after")
    args = parser.parse_args()
    if args.wait:
        wait(args.after)
    else:
        sys.exit(check(dry_run=args.dry_run))
