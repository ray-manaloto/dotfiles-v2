"""Require one full green lock-step sync at the current remote main tip (#963).

A successful targeted retry cannot prove project discovery or clear a failure.
The merge gate and sync:red share the verdict. Only the doctor can warn while
the runner is active, so a recovery sync can finish its own checks.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import lockstep_sync
import sync_watch

LEAD_TAB = "dotfiles-v2-lead-claude"
MIN_REASON = 20
FULL_SYNC = "run `mise run sync:all` from the up-to-date main checkout"
ROW_LIMIT = 5
DISPATCHER = "<dispatcher>"

REVERT_HINT = (
    "To revert the merge instead: `mise run worktree:new revert-<slug>`, in that worktree "
    "`git revert -m 1 <merge sha>`, ship it with `~/.local/bin/dotfiles-sanctioned --slot pr:ship`, "
    "and merge it with the same --red-sync-run/--red-sync-reason flags"
)


def rollout_status(res: dict) -> object:
    """A target's rollout verdict, the only one that blocks a merge; its health verdict is never read here.

    Receipts from before the rollout/health split carry only `status`, which then was the whole verdict.
    """
    if res.get("status") == "held" or "rollout" not in res:
        return res.get("status")
    rollout = res["rollout"]
    if not isinstance(rollout, dict):  # present but malformed: never proof
        return "failed"
    # The two are written together; a disagreement (a hand-edited or partial result) is never proof.
    if rollout.get("status") != res.get("status"):
        return "failed"
    return rollout.get("status")


def failed_targets(receipt: dict) -> list[str]:
    targets = receipt.get("targets")
    if not isinstance(targets, dict):
        return []
    return sorted(
        n
        for n, r in targets.items()
        if isinstance(r, dict) and rollout_status(r) == "failed"
    )


def _latest(state: Path) -> dict | None:
    """Select one main result. A skip synced nothing and a targeted success proves only its subset."""
    latest = None
    for path in [state / "last.json", *(state / "receipts").glob("*.json")]:
        if path.name == "last.json" and not path.exists():
            continue
        row = lockstep_sync.read_json(path)
        if (
            not row
            or not isinstance(row.get("ref"), str)
            or not isinstance(row.get("status"), str)
        ):
            raise ValueError(f"{path.name} is not a readable receipt")
        if row["ref"] != "main":
            continue
        status = row["status"]
        if status not in {"ok", "partial", "synced-unverified", "failed", "skipped"}:
            raise ValueError(f"unrecognised status in {path.name}")
        if (
            type(row.get("finished_unix_ns")) is not int
            or not isinstance(row.get("run_id"), str)
            or not row["run_id"]
            or not isinstance(row.get("explicit_targets", False), bool)
        ):
            raise ValueError(f"cannot order or identify {path.name}")
        if status == "skipped" or (status == "ok" and row.get("explicit_targets")):
            continue
        if latest is None or (row["finished_unix_ns"], row["run_id"]) > (
            latest["finished_unix_ns"],
            latest["run_id"],
        ):
            latest = row
    return latest


def _current_holds() -> str:
    held, _ = lockstep_sync.held_targets()
    return f"held: {', '.join(sorted(held)) or 'none'}"


def _running(state: Path) -> dict:
    meta = lockstep_sync.read_json(state / "runner.json") or {}
    sha = str(meta.get("sha") or "unknown")
    return {
        "kind": "running",
        "sha": sha,
        "detail": f"lock-step sync running at {sha[:12]} ({_current_holds()}). Wait for it to finish (`mise run sync:all --status`), then re-run pr:finish",
    }


def verdict(state: Path | None = None, running: bool | None = None) -> dict:
    """Read the caller's origin. The sanctioned task itself runs from a git-free export."""
    state = state or lockstep_sync.state_dir(False)
    try:
        if running or (running is None and lockstep_sync.runner_active()):
            return _running(state)
    except lockstep_sync.RunnerStateUnknown as exc:
        return {
            "kind": "unreadable",
            "detail": f"{lockstep_sync.runner_unknown_line(exc)} ({_current_holds()})",
        }
    try:
        row = _latest(state)
        head = None
        if row and row["status"] == "ok":
            try:
                head = sync_watch.remote_sha(Path.cwd(), "main")
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                head = None
            # A sync can start and finish while ls-remote is in flight.
            row = _latest(state)
        if running is None and lockstep_sync.runner_active():
            return _running(state)
    except (ValueError, OSError) as exc:
        return {
            "kind": "unreadable",
            "detail": f"cannot read lock-step receipts ({exc}, {_current_holds()})",
        }
    if row is None:
        return {
            "kind": "not-proven",
            "detail": f"NOT PROVEN: no full sync of main recorded here ({_current_holds()}), {FULL_SYNC}",
        }
    return _result(row, head)


def _result(row: dict, head: str | None) -> dict:
    run_id, status = row["run_id"], row["status"]
    sha = str(row.get("sha") or "unknown")
    targets = row.get("targets")
    if not isinstance(targets, dict) or not all(
        isinstance(r, dict) for r in targets.values()
    ):
        return {
            "kind": "unreadable",
            "detail": f"cannot read targets for main sync {run_id} ({_current_holds()})",
        }
    held = sorted(n for n, r in targets.items() if r.get("status") == "held")
    summary = (
        f"main sync run {run_id} at {sha[:12]} (held: {', '.join(held) or 'none'})"
    )
    if status == "failed":
        bad = failed_targets(row)
        if row.get("error") or not bad:
            bad.append(DISPATCHER)
        return {
            "kind": "red",
            "run_id": run_id,
            "sha": sha,
            "receipt": row,
            "targets": bad,
            "detail": f"{summary} FAILED: {', '.join(bad)}",
        }
    if status != "ok":
        return {"kind": "not-proven", "detail": f"{summary} is {status}, {FULL_SYNC}"}

    missing = set(lockstep_sync.TARGETS) - targets.keys()
    invalid = {n for n, r in targets.items() if rollout_status(r) not in ("ok", "held")}
    if missing or invalid:
        names = ", ".join(sorted(missing | invalid))
        return {
            "kind": "not-proven",
            "detail": f"{summary} lacks proof for {names}, {FULL_SYNC}",
        }
    if (
        len(held) == len(targets)
        or row.get("held", held) != held
        or row.get("error")
        or row.get("synced_sha")
    ):
        return {
            "kind": "unreadable",
            "detail": f"{summary} conflicts with its ok status, {FULL_SYNC}",
        }
    if not head:
        return {
            "kind": "unreadable",
            "detail": f"{summary}: cannot read the current head of origin/main",
        }
    if sha != head:
        return {
            "kind": "not-proven",
            "detail": f"{summary} does not match origin/main at {head[:12]}, {FULL_SYNC}",
        }
    return {
        "kind": "pass",
        "run_id": run_id,
        "detail": f"{summary} is ok for origin/main at {head[:12]}",
    }


def refusal(v: dict) -> str:
    if v["kind"] != "red":
        return v["detail"]
    return (
        f"{v['detail']}. For a full retry, {FULL_SYNC}. "
        f"{REVERT_HINT}. Only the lead can merge the fix or revert with "
        f'`--red-sync-run {v["run_id"]} --red-sync-reason "<why, at least {MIN_REASON} characters>"`'
    )


def gate(
    run: str,
    reason: str,
    state: Path | None = None,
    running: bool | None = None,
) -> tuple[bool, str]:
    """(allowed, line to print). The lead flag passes only for exactly the current red run and a real reason.

    A running sync blocks a merge unless the lead passes the override AND the last finished verdict
    is the red run it names: then the merge may land while the recovery sync runs, because lands
    coalesce into one more sync at the latest main (docs/shipping/lockstep-sync.md)."""
    v = verdict(state, running)
    if v["kind"] == "pass":
        return True, f"lock-step sync: {v['detail']}"
    note = ""
    if v["kind"] == "running":
        if not run:
            return False, refusal(v)
        finished = verdict(
            state, False
        )  # the last finished verdict, ignoring the running sync
        if finished["kind"] != "red":
            return False, refusal(v)
        note = f" ({v['detail'].split('. Wait for it')[0]})"
        v = finished
    if v["kind"] == "red" and run:
        if run != v["run_id"]:
            return False, f"--red-sync-run {run} is not the red run: {refusal(v)}"
        if len(reason.strip()) < MIN_REASON:
            return (
                False,
                f"--red-sync-reason needs at least {MIN_REASON} characters: {refusal(v)}",
            )
        return True, f"RED-SYNC OVERRIDE: {v['detail']}{note}. Reason: {reason.strip()}"
    return False, refusal(v)


# --- the lead notice ----------------------------------------------------------------------------------------


def failing_rows(receipt: dict) -> list[str]:
    rows: list[str] = []
    for name in failed_targets(receipt):
        res = receipt["targets"][name]
        found: list[str] = []
        try:
            text = Path(res["log"]).read_text(encoding="utf-8", errors="replace")
            found = [ln.strip() for ln in text.splitlines() if ln.startswith("FAIL ")]
        except (KeyError, OSError, TypeError):
            pass
        if not found:  # a build or sync step failed before doctor ran: name the failed steps instead
            steps = res.get("steps") if isinstance(res.get("steps"), list) else []
            found = [
                f"step {st.get('name')} rc={st.get('rc')}"
                for st in steps
                if isinstance(st, dict) and st.get("rc") not in (0, None)
            ]
            found = [f"FAIL {ln}" for ln in found]
        rows.append(f"{name} (rc={res.get('rc')})")
        rows.extend(f"  {ln[:200]}" for ln in found[:ROW_LIMIT])
    return rows


def notify_lead(path: str) -> str:
    """Send the notice file to the lead tab exactly as pr_land_handoff does. Returns the outcome; never raises."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return "skipped under pytest"
    try:
        inv = json.loads(
            subprocess.run(
                ["hc", "ls", "--json"], capture_output=True, text=True, timeout=15,
                stdin=subprocess.DEVNULL, check=True,
            ).stdout
        )  # fmt: skip
        tabs = inv if isinstance(inv, list) else inv["terminals"]
        targets = [
            t["address"] for t in tabs
            if t.get("where", "").split(" / ")[-1] == LEAD_TAB and t.get("state") != "finished"
        ]  # fmt: skip
        if len(targets) != 1:
            return "not sent: could not identify the lead terminal"
        sent = subprocess.run(
            ["agent-send", targets[0], "--file", path], check=False, timeout=30,
            stdin=subprocess.DEVNULL,
        )  # fmt: skip
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        return f"not sent: {type(exc).__name__}"
    # Exit 66: the lead is a Claude tab, so agent-send defers the file to agent-inbox for the shepherd to relay.
    return (
        "sent"
        if sent.returncode in (0, 66)
        else f"not sent: agent-send exit {sent.returncode}"
    )


def notify_red(
    receipt: dict, state: Path, send: Callable[[str], str] = notify_lead
) -> str:
    """Notify the lead once for a red main run. Returns what happened; never raises."""
    if receipt.get("ref") != "main" or receipt.get("status") != "failed":
        return "not red"
    bad = failed_targets(receipt)
    if not bad and not receipt.get("error"):
        return "not red"
    run_id = str(receipt.get("run_id", "unknown"))
    marker = state / "notified" / f"{run_id}.json"
    try:
        marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with marker.open(
            "x", encoding="utf-8"
        ) as fh:  # exclusive: the second caller for this run loses
            fh.write("{}\n")
    except FileExistsError:
        return "already notified"
    except OSError as exc:
        marker.unlink(
            missing_ok=True
        )  # created but not written or closed: release it so the page can be retried
        return f"not sent: {type(exc).__name__}"
    text = "\n".join(
        [
            f"RED lock-step sync of main: run {run_id}, sha {str(receipt.get('sha', ''))[:12]}",
            f"failed targets: {', '.join(bad) or 'none (dispatcher error: ' + str(receipt.get('error', ''))[:200] + ')'}",
            *failing_rows(receipt),
            "pr:finish refuses to merge until this is fixed, re-run green or reverted.",
            f"For a full retry, {FULL_SYNC}.",
            f"check: mise run sync:red. {REVERT_HINT}.",
        ]
    )
    notice = marker.with_suffix(".md")
    try:
        notice.write_text(text + "\n", encoding="utf-8")
    except OSError as exc:
        marker.unlink(
            missing_ok=True
        )  # nothing was sent: the next sync:red retries the page
        return f"not sent: {type(exc).__name__}"
    outcome = send(str(notice))
    if outcome != "sent":
        marker.unlink(
            missing_ok=True
        )  # not delivered: the next `sync:red` (the doctor check) retries it
    else:
        marker.write_text(
            json.dumps({"run_id": run_id, "outcome": outcome}) + "\n", encoding="utf-8"
        )
    return outcome


def main(argv: list[str]) -> int:
    """Doctor/CLI form. A red run FAILS, a running sync only warns: the doctors inside a sync run this check,
    and failing them would make the very sync that clears the red fail itself (same rule as `lockstep-sync`)."""
    doctor = "--doctor" in argv
    if doctor and (
        os.environ.get("DOTFILES_DOCTOR_SCOPE") == "repo" or os.environ.get("CI")
    ):
        sys.stdout.write("sync-red: skipped (repo scope or CI)\n")
        return 0
    if doctor and lockstep_sync.pc_without_history():
        sys.stdout.write(
            "sync-red: not applicable (pc host has no lead sync history)\n"
        )
        return 0
    if doctor and lockstep_sync.guest_signal():
        sys.stdout.write(
            f"sync-red: not applicable (guest: {lockstep_sync.GUEST_OWNER_LINE})\n"
        )
        return 0
    v = verdict()
    if doctor and v["kind"] == "not-proven":
        # ready:table probes hosts that have never published a sync. Only the
        # doctor can skip them. sync:red and pr:finish still require proof.
        state = lockstep_sync.state_dir(False)
        if not (state / "last.json").exists() and not any(
            (state / "receipts").glob("*.json")
        ):
            sys.stdout.write("sync-red: not applicable (no local sync history)\n")
            return 0
    if v["kind"] == "red":
        outcome = notify_red(
            v["receipt"], lockstep_sync.state_dir(False)
        )  # retries a notice that did not get through
        if outcome not in {"not red", "already notified", "sent"}:
            sys.stderr.write(f"sync-red: lead notice not sent: {outcome}\n")
    if v["kind"] in {"red", "unreadable", "not-proven"}:
        sys.stderr.write(f"sync-red: FAIL {refusal(v)}\n")
        return 1
    if v["kind"] == "running":
        sys.stdout.write(f"sync-red: WARN {refusal(v)}\n")
        return 0
    if "--quiet" not in argv:
        sys.stdout.write(f"sync-red: {v['kind']}: {v['detail']}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
