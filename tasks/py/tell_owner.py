"""Tell the owner about a failure on their phone (#1420), with a macOS notification as the fallback.

The phone route is pc's private `hw-notify`: run on pc directly, over ssh from the Mac. It exits 0 when the phone
message failed or no topic exists, so "sent" also needs a non-empty topic file (never read here) and no complaint in
its output. `--hourly` runs from maintenance:daily's timers: pc reports its own checkout and the scheduled workflows,
the Mac reports a silent pc. `--doctor` is the `sync-notice-route` row.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import lockstep_sync
import sync_watch

ROOT = Path(__file__).resolve().parents[2]
HW_NOTIFY = "/usr/local/sbin/hw-notify"
ROUTE = f"test -x {HW_NOTIFY} && sudo -n test -s /etc/hw-watch/ntfy-topic"
QUIET_SECONDS = 6 * 3600
GAP_SECONDS = 3 * 3600
# A night with the Mac asleep is shorter; after a longer one the row is red until the next full hour.
HOURLY_LATE_SECONDS = 12 * 3600
SENDING = "being sent\n"
ACTIONS_AUDIT_KEY = "pitchfork-actions-audit"
ACTIONS_AUDIT_BAD = "failed"
ACTIONS_AUDIT_TEXT = "Mac weekly Actions audit failed."
_EXIT_CODE_RE = re.compile(r"-?[0-9]+")
# snapshot-canary.yml is left out: it fails now and then and keeps its own tracking issue. An hour that mise-upgrade.yml
# skips (MISE_UPGRADE_EVERY_HOURS above 1, unset today) would count as a good run here.
WORKFLOWS = ("mise-upgrade.yml", "health.yml")
RUNS = (
    "https://api.github.com/repos/ray-manaloto/dotfiles-v2/actions/workflows/{}/runs"
    "?branch=main&status=completed&per_page=1"
)


def run(argv: list[str]) -> tuple[int, str]:
    """The only way a message leaves this module, closed under pytest."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return 1, "pytest"
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, timeout=40, stdin=subprocess.DEVNULL, check=False,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, type(exc).__name__
    return done.returncode, done.stdout


def on_pc(command: str) -> tuple[int, str]:
    if lockstep_sync.on_pc_host():
        return run(["bash", "-c", command])
    return run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "pc", command])


def notices() -> Path:
    path = lockstep_sync.state_dir(False).parent / "notices"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def phone(text: str) -> str:
    """Returns "sent" or "not sent: <why>".

    The text passes through a public service: callers pass only our own words and names, never log text."""
    rc, out = on_pc(f"{ROUTE} && sudo -n {HW_NOTIFY} high {shlex.quote(text)}")
    failed = rc or "hw-notify:" in out
    return f"not sent: phone route failed (rc {rc})" if failed else "sent"


def tell(text: str) -> str:
    """`phone`, with a Mac notification as the fallback: then "shown on the Mac"."""
    outcome = phone(text)
    if outcome != "sent":
        script = 'display notification (item 1 of argv) with title "dotfiles-v2"'
        argv = ["-e", "on run argv", "-e", script, "-e", "end run", text]
        if sys.platform == "darwin" and run(["/usr/bin/osascript", *argv])[0] == 0:
            outcome = "shown on the Mac"
    return outcome


def report(key: str, bad: str, text: str, send: Callable[[str], str] = tell) -> str:
    """One message per new `bad` value of `key`; an empty `bad` means good again. An undelivered one is retried.

    `<key>.unsent` marks a message that did not reach the phone, until one does or the trouble is over. It is written
    before the send, so a send that is cut off is repeated instead of lost."""
    unsent = notices() / f"{key}.unsent"
    with (notices() / f"{key}.told").open("a+", encoding="utf-8") as fh:

        def mark(value: str) -> None:
            fh.truncate(0)
            fh.write(value)
            fh.flush()

        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.seek(0)
        told = fh.read()
        if bad and unsent.is_file() and unsent.read_text(encoding="utf-8") == SENDING:
            told = ""  # the last send was cut off: nobody was told
        if told == bad:
            if not bad:
                unsent.unlink(missing_ok=True)
            return "nothing new"
        if bad:
            unsent.write_text(SENDING, encoding="utf-8")
            mark(bad)  # first: a full disk must not repeat a delivered message
        outcome = send(text) if text else "sent"
        if outcome.startswith("not sent"):
            mark(told)
        elif not bad:
            mark("")  # last: a "good again" that is cut off is repeated, at worst twice
        if outcome == "sent" or not bad:
            unsent.unlink(missing_ok=True)
        else:
            unsent.write_text(outcome + "\n", encoding="utf-8")
        return outcome


def report_lasting(key: str, bad: str, text: str) -> None:
    """Report `bad` once hourly checks saw it for longer than QUIET_SECONDS; a gap (sleep) starts the count again."""
    path = notices() / f"{key}.since.json"
    old, now = lockstep_sync.read_json(path) or {}, time.time()
    same = old.get("bad") == bad and now - old.get("last", 0) < GAP_SECONDS
    since = old["since"] if same else now
    lockstep_sync.write_json(path, {"bad": bad, "since": since, "last": now})
    if not bad or now - since > QUIET_SECONDS:
        report(key, bad, text if bad else "")


def hourly() -> None:
    if not lockstep_sync.on_pc_host():
        down = "down" if on_pc("true")[0] else ""
        report_lasting(
            "pc-down", down, "The Mac has not reached pc for more than 6 hours."
        )
        # An update that was put back or never arrived (#1821). It also counts while Docker is off.
        status = ["bootstrap", "compose", "status", "--missing"]
        wrong = run(["mise", "-C", str(Path.home()), *status])[0]
        report_lasting(
            "mac-compose",
            "wrong" if wrong else "",
            "A Docker service on the Mac has not run its merged version for more than 6 hours, or is not healthy.",
        )
        return
    head = lockstep_sync.git(ROOT, "rev-parse", "HEAD") or "unknown"
    behind = "" if head == sync_watch.remote_sha(ROOT, "main") else head
    report_lasting(
        "pc-behind",
        behind,
        f"pc has been behind main for more than 6 hours (at {head[:12]}). Is the Mac off?",
    )
    # One workflow an hour, in turn: at most one GitHub call. A failed call raises and changes nothing.
    name = WORKFLOWS[int(time.time() // 3600) % len(WORKFLOWS)]
    with urllib.request.urlopen(RUNS.format(name), timeout=20) as reply:
        runs = json.load(reply)["workflow_runs"]
    conclusion = runs[0]["conclusion"] if runs else "none yet"
    sys.stdout.write(f"tell-owner: last run of {name}: {conclusion}\n")
    if conclusion in {"failure", "timed_out", "startup_failure"}:
        text = f"GitHub workflow {name}: its last run on main failed."
        report(f"workflow-{name}", "failed", text)
    elif conclusion == "success":
        report(f"workflow-{name}", "", "")


def doctor() -> int:
    # A canary run reads the undelivered marker from the fixture tree and asks no machine.
    canary = os.environ.get("DOTFILES_DOCTOR_CANARY") == "1"
    if not canary and (
        os.environ.get("DOTFILES_DOCTOR_SCOPE") == "repo"
        or os.environ.get("CI")
        or lockstep_sync.guest_signal()
        or not (
            lockstep_sync.on_pc_host()
            or (lockstep_sync.state_dir(False) / "last.json").exists()
        )
    ):
        sys.stdout.write("sync-notice-route: not applicable (sends no notices)\n")
        return 0
    unsent = sorted(p.stem for p in (Path() if canary else notices()).glob("*.unsent"))
    found = canary or on_pc(ROUTE)[0] == 0
    path = (Path() if canary else notices()) / "hourly.json"
    last = (lockstep_sync.read_json(path) or {}).get("last")
    if last is None:
        # No good end yet: count from the first look, so one that never works turns red too.
        last = time.time()
        lockstep_sync.write_json(path, {"last": last})
    age = time.time() - last
    late = age > HOURLY_LATE_SECONDS
    bad = not found or bool(unsent) or late
    sys.stderr.write(
        f"sync-notice-route: {'FAIL' if bad else 'ok'}: phone route {'ok' if found else 'missing, or pc is unreachable'}, "
        f"hourly check (last good end {age / 3600:.1f} h ago) {'overdue' if late else 'ok'}, "
        f"messages that did not reach the phone: {', '.join(unsent) or 'none'}\n"
    )
    return int(bad)


def _on_mac_host() -> bool:
    """True when targeting the Mac owner-notice route (never pc, guests, VM, or CI)."""
    return (
        sys.platform == "darwin"
        and not os.environ.get("CI")
        and not lockstep_sync.on_pc_host()
        and not lockstep_sync.guest_signal()
        and "vm" not in os.environ.get("MISE_ENV", "").split(",")
    )


def _parse_exit_code(raw: str | None) -> int | None:
    if raw is None or not _EXIT_CODE_RE.fullmatch(raw):
        return None
    return int(raw)


def actions_audit_exit(
    env: Mapping[str, str] | None = None,
    send: Callable[[str], str] | None = None,
) -> int:
    """Handle pitchfork's `on_exit` hook for `[daemons.actions-audit]` (#1443).

    Sends one fixed notice per failure episode on a confirmed terminal failure (`fail` with
    exit code 1..255), clears state silently on clean `exit` (code 0), ignores intentional
    `stop`/`restart`, and keeps prior state intact on unknown/adopted `-1` or invalid fields.
    """
    if not _on_mac_host():
        return 0
    sender = tell if send is None else send
    source = os.environ if env is None else env
    reason = source.get("PITCHFORK_EXIT_REASON")
    code = _parse_exit_code(source.get("PITCHFORK_EXIT_CODE"))
    if reason in {"stop", "restart"}:
        if code is not None and -1 <= code <= 255:
            return 0
        sys.stderr.write(
            "tell-owner: invalid actions-audit exit code for stop/restart; prior notice state kept\n"
        )
        return 1
    if reason == "exit" and code == 0:
        try:
            report(ACTIONS_AUDIT_KEY, "", "", send=sender)
        except OSError as exc:
            sys.stderr.write(
                f"tell-owner: cannot clear actions-audit notice state ({type(exc).__name__})\n"
            )
            return 1
        return 0
    if reason == "fail" and code is not None and 1 <= code <= 255:
        try:
            outcome = report(
                ACTIONS_AUDIT_KEY, ACTIONS_AUDIT_BAD, ACTIONS_AUDIT_TEXT, send=sender
            )
        except OSError as exc:
            sys.stderr.write(
                f"tell-owner: cannot record actions-audit notice state ({type(exc).__name__})\n"
            )
            return 1
        if outcome.startswith("not sent"):
            sys.stderr.write("tell-owner: actions-audit failure notice not sent\n")
            return 1
        return 0
    if reason == "fail" and code == -1:
        sys.stderr.write(
            "tell-owner: actions-audit exit status unknown (fail with exit code -1); prior notice state kept\n"
        )
        return 1
    sys.stderr.write(
        "tell-owner: invalid or unknown actions-audit exit status; prior notice state kept\n"
    )
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if any(
        arg == "--actions-audit-exit" or arg.startswith("--actions-audit-exit=")
        for arg in args
    ):
        if args != ["--actions-audit-exit"]:
            sys.stderr.write(
                "usage: tell_owner.py --actions-audit-exit (no extra arguments)\n"
            )
            return 2
        return actions_audit_exit()
    if "--doctor" in args:
        return doctor()
    hourly()
    lockstep_sync.write_json(notices() / "hourly.json", {"last": time.time()})
    return 0


if __name__ == "__main__":
    sys.exit(main())
