"""Bring each stuck case to the board and to the lead's alarm, until it is settled (#1825)."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from time import time_ns

from filelock import FileLock

from dotfiles_py.generated.fleet_stuck_schema import (
    StuckCard,
    StuckCase,
    StuckKind,
    StuckReport,
    StuckRun,
)
from fleet import core, stuck, watch_alarm, watch_still
from fleet.watch_run import awaiting_first_scan
from herdr_roll.models import write_atomic

STATE = stuck.RECORDS.parent / "run.json"
REMINDER_NS = 24 * 3600 * 10**9
MAX_AGE_NS = 12 * 3600 * 10**9
_VB = '. "$HOME/.config/board/env.sh" && exec vb "$@"'
# A person has already closed the card.
_CLOSED = "task_finished"
_OFFLINE = ("no answer", "network_error")


class BoardError(Exception):
    """The board refused a write or did not answer."""


def board(*args: str) -> str:
    """Return the task's ID. Only the profile that made a task can cancel it."""
    argv = ["bash", "-c", _VB, "vb", "tasks", *args, "--as", "fleet-stuck", "--json"]
    rc, out, err = core.default_runner(argv, 60)
    try:
        answer = json.loads(err.strip().splitlines()[-1] if rc else out)
        result = answer["reason"] if rc else answer["task"]["id"]
    except (ValueError, IndexError, KeyError, TypeError):
        raise BoardError("no answer") from None
    if rc:
        raise BoardError(result)
    return result


def title(case: StuckCase) -> str:
    pr = f" #{case.pr}" if case.pr else ""
    return f"{case.kind.value} {case.project} {case.branch or case.head[:9]}{pr}"


def create(card: StuckCard) -> str:
    """Create the card once: a repeated key with the same text returns the first one."""
    case = card.case
    lines = [title(case), case.detail, f"Commit {case.head}", *case.places, ""]
    lines.append("Finish it, or record a decision: docs/fleet-stuck.md in dotfiles-v2.")
    # Two branches can share a commit, and all cards of a run share their time.
    digest = hashlib.sha256(json.dumps(key(case)).encode()).hexdigest()[:32]
    return board(
        "create",
        f"work/{case.project}",
        "\n".join(lines)[:9000],
        "--label=board.author.kind=stuck-work",
        # For the lead, so that no worker takes it by itself.
        "--for=lead",
        "--no-sync",
        f"--idempotency-key=stuck-{digest}-{card.opened_unix_ns}",
    )


def close(task: str, reason: str) -> None:
    try:
        # Without the first word a reason like "-dropped" would be read as an option.
        board("cancel", task, f"Settled: {reason[:900]}")
    except BoardError as error:
        if str(error) != _CLOSED:
            raise


def key(case: StuckCase) -> tuple:
    return case.kind, case.project, case.branch, case.head


def silent(place: str, unknown: list[str]) -> bool:
    """Did the machine, checkout or a folder above it not answer?"""
    return any(
        place == source
        or place.startswith(f"{source}/" if ":" in source else f"{source}:")
        or (
            source.endswith(" guests")
            and place.startswith(source.removesuffix(" guests") + "/")
        )
        for source in unknown
    )


def unread(case: StuckCase, unknown: list[str]) -> bool:
    """Could the case be missing only because its source did not answer?"""
    if f"GitHub {case.project}" in unknown:
        return True
    # GitHub alone knows whether a pull request still waits for its merge.
    return case.kind is not StuckKind.PR_IDLE and any(
        silent(place, unknown) for place in case.places
    )


def merge(old: list[StuckCard], report: StuckReport) -> list[StuckCard]:
    """Open a card for each new case, and mark those that are settled."""
    cases = {key(case): case for case in report.cases}
    cards = []
    for card in old:
        if card.settled:
            # The board may have closed it already. If the case is back, it gets a new card.
            cards.append(card)
            continue
        case = cases.pop(key(card.case), None)
        changes = {}
        if case:
            changes["settled"] = case.waiting
            # The text of a card that may not exist yet must stay the same.
            if card.task and case.waiting is None:
                kept = [
                    place
                    for place in card.case.places
                    if place not in case.places and silent(place, report.unknown)
                ]
                changes["case"] = case.model_copy(update={"places": case.places + kept})
        elif not unread(card.case, report.unknown):
            changes["settled"] = "no longer found: merged, uploaded or removed"
        cards.append(card.model_copy(update=changes))
    cards += [
        StuckCard(case=case, opened_unix_ns=report.timestamp_unix_ns)
        for case in cases.values()
        if case.waiting is None
    ]
    return cards


def alarm_line(cards: list[StuckCard], unknown: int) -> str:
    """One line for the lead, new cases first. The alarm takes 512 ASCII characters."""
    new = [card for card in cards if not card.alarmed]
    rest = [card for card in cards if card.alarmed]
    line = f"STUCK-WORK {len(new)} new, {len(cards)} open, {unknown} source(s) unknown"
    tail = "; all on the board and in fleet:stuck"
    for card in new + rest:
        name = title(card.case).encode("ascii", "replace").decode()
        if len(line) + len(name) + len(tail) + 2 > 512:
            break
        line += f"; {name}"
    return line + tail


def deliver(old: StuckRun, report: StuckReport, path: Path) -> bool:
    """Save before and after each step, so that a stopped run repeats at most that step."""
    now = report.timestamp_unix_ns
    cards = dict(enumerate(merge(old.cards, report)))
    alarmed_at = old.alarm_unix_ns

    def save() -> None:
        run = StuckRun(
            timestamp_unix_ns=now,
            cards=list(cards.values()),
            unknown=report.unknown,
            alarm_unix_ns=alarmed_at,
        )
        write_atomic(path, run.model_dump_json())

    save()
    delivered = True
    for name, card in list(cards.items()):
        try:
            task = card.task
            if task is None:
                task = create(card)
                cards[name] = card.model_copy(update={"task": task})
                save()
            if card.settled:
                close(task, card.settled)
                del cards[name]
                save()
        except BoardError as error:
            # The next run tries again. The alarm does not depend on the board.
            sys.stdout.write(f"ERROR the board failed: {error}\n")
            delivered = False
            if str(error) in _OFFLINE:
                break
    due = alarmed_at is None or not 0 <= now - alarmed_at < REMINDER_NS
    flagged = {name: card for name, card in cards.items() if not card.settled}
    if flagged and (due or not all(card.alarmed for card in flagged.values())):
        line = alarm_line(list(flagged.values()), len(report.unknown))
        if watch_alarm.send(watch_still.directory(), line):
            alarmed_at = now
            for name, card in flagged.items():
                cards[name] = card.model_copy(update={"alarmed": True})
            save()
        else:
            sys.stdout.write("ERROR DELIVERY-MISS nobody acknowledged the alarm\n")
            delivered = False
    # Names can be private, so the log of the job gets numbers only.
    sys.stdout.write(f"fleet:stuck open={len(flagged)} unknown={len(report.unknown)}\n")
    return delivered


def load(path: Path) -> StuckRun:
    """A damaged file stops the job. Starting over would make every card twice."""
    try:
        return StuckRun.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return StuckRun(timestamp_unix_ns=0)


def scheduled() -> int:
    STATE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with FileLock(STATE.with_suffix(".lock"), timeout=0):
        try:
            run, report = load(STATE), stuck.report()
        except ValueError as error:
            # The error quotes the file, which can name private projects.
            kind = type(error).__name__
            sys.stdout.write(f"ERROR {STATE.name} or a record is invalid: {kind}\n")
            return 1
        return 0 if deliver(run, report, STATE) else 2


def check() -> int:
    """For the doctor: did the job run, and did its findings arrive?"""
    STATE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if awaiting_first_scan(STATE, MAX_AGE_NS):
        sys.stdout.write("WARN: no fleet:stuck run yet, fails after 12 hours\n")
        return 0
    try:
        run = load(STATE)
    except ValueError:
        sys.stdout.write("FAIL: the state of fleet:stuck is damaged\n")
        return 1
    if not 0 <= time_ns() - run.timestamp_unix_ns <= MAX_AGE_NS:
        sys.stdout.write("FAIL: no fleet:stuck run in the last 12 hours\n")
        return 1
    waiting = [c for c in run.cards if c.task is None or c.settled or not c.alarmed]
    if waiting or run.unknown:
        sys.stdout.write(
            f"WARN: {len(waiting)} case(s) not delivered, {len(run.unknown)} source(s) unknown\n"
        )
        return 0
    sys.stdout.write("PASS: fleet:stuck ran within 12 hours and delivered all cases\n")
    return 0
