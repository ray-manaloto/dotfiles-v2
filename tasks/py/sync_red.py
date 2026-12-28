"""Require one full green lock-step sync at the current remote main tip (#963).

A successful targeted retry cannot prove project discovery or clear a failure.
The merge gate and sync:red share the verdict. Only the doctor can warn while
the runner is active, so a recovery sync can finish its own checks.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import lockstep_sync
import sync_watch
import tell_owner

MIN_REASON = 20
FAIL_ROW = re.compile(r"^FAIL +([a-z][a-z0-9_-]{1,59})(?::|\s|$)", re.MULTILINE)
FULL_SYNC = "run `mise run sync:all` from the up-to-date main checkout"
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


def _running(state: Path, detail: str = "") -> dict:
    meta = lockstep_sync.read_json(state / "runner.json") or {}
    sha = str(meta.get("sha") or "unknown")
    summary = f"lock-step sync running at {sha[:12]} ({_current_holds()})"
    if not detail:
        detail = "Wait for a full rollout verdict (`mise run sync:all --status`), then re-run pr:finish"
    return {
        "kind": "running",
        "sha": sha,
        "summary": summary,
        "detail": f"{summary}. {detail}",
    }


def _candidate(
    state: Path, running: bool | None, doctor: bool
) -> tuple[dict | None, bool]:
    """An active runner can only prove its own rollout, never a previous success."""
    active = lockstep_sync.runner_active() if running is None else running
    if active and (doctor or not lockstep_sync.runner_rollout(state)):
        return None, True
    # Preserve the damaged-history refusal. The runner can change while reading the archive.
    finished = _latest(state)
    if running is None:
        was_active, active = active, lockstep_sync.runner_active()
        if was_active and not active:
            finished = _latest(state)  # it ended after the read above
    if not active:
        return finished, False
    live = lockstep_sync.runner_rollout(state)
    if (
        doctor
        or not live
        or live.get("ref") != "main"
        or live.get("explicit_targets", False) is not False
    ):
        return None, True
    if live["status"] == "ok":
        # Historical receipts can predate the split. Every live success has both rollout verdicts.
        for target in live["targets"].values():
            if target.get("status") == "held":
                if "held" not in live or "rollout" in target:
                    return None, True
                continue
            rollout = target.get("rollout")
            if (
                not isinstance(rollout, dict)
                or rollout.get("rc") != 0
                or rollout.get("failed_steps") != []
                or target.get("rc") != 0
                or target.get("error")
            ):
                return None, True
    return live, True


def _push_run_open(row: dict) -> bool:
    """A push job can still fail during health, or nobody looked (a run by hand, a bypassed gate).

    Only the image cache export warnings are advisory."""
    if not sync_watch.covered_sha(row, require_ci=True):
        return True
    warnings = str(row.get("ci_gate") or "").split("WARNING: ")[1:]
    return any(not w.rstrip().endswith("advisory)") for w in warnings)


def verdict(
    state: Path | None = None, running: bool | None = None, *, doctor: bool = False
) -> dict:
    """Read the caller's origin. The sanctioned task itself runs from a git-free export."""
    state = state or lockstep_sync.state_dir(False)
    try:
        row, active = _candidate(state, running, doctor)
        head = None
        if row and row["status"] == "ok":
            try:
                head = sync_watch.remote_sha(Path.cwd(), "main")
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                head = None
            # A run can end, die or be replaced while ls-remote is in flight.
            row, active = _candidate(state, running, doctor)
    except lockstep_sync.RunnerStateUnknown as exc:
        return {
            "kind": "unreadable",
            "detail": f"{lockstep_sync.runner_unknown_line(exc)} ({_current_holds()})",
        }
    except (ValueError, OSError) as exc:
        return {
            "kind": "unreadable",
            "detail": f"cannot read lock-step receipts ({exc}, {_current_holds()})",
        }
    if row is None:
        if active:
            return _running(state)
        return {
            "kind": "not-proven",
            "detail": f"NOT PROVEN: no full sync of main recorded here ({_current_holds()}), {FULL_SYNC}",
        }
    result = _result(row, head)
    if active and result["kind"] != "pass":
        # Show the failure, but only a finished receipt can name the red run for a D155 override.
        return _running(state, result["detail"])
    if active and _push_run_open(row):
        return _running(
            state,
            "Main's push CI was not proven at the rollout verdict. Wait for the health checks to end, then re-run pr:finish",
        )
    return result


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

    A full green rollout at the current tip passes even during health. Otherwise an active
    sync can only be overridden by naming the last finished red run."""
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
        note = f" ({v['summary']})"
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


# --- the owner notice ---------------------------------------------------------------------------------------


def first_errors(receipt: dict) -> list[str]:
    """One line per failed target: the rollout step that failed, then the name of the first FAIL row in its log.

    The row comes second and is labelled: the log also holds health rows, which can be unrelated. Only a plain check
    name is taken, because the message passes through a public service and the rest of the row is free text."""
    rows: list[str] = []
    for name in failed_targets(receipt):
        res = receipt["targets"][name]
        rollout = res.get("rollout")
        steps = rollout.get("failed_steps") if isinstance(rollout, dict) else None
        row = f"{name}: step {', '.join(map(str, steps or ['unknown']))} rc={res.get('rc')}"
        try:
            text = Path(res["log"]).read_text(encoding="utf-8", errors="replace")
        except (KeyError, OSError, TypeError):
            text = ""
        if check := FAIL_ROW.search(text):
            row += f", first FAIL in the log: {check[1]}"
        rows.append(row)
    return rows


def notify_red(
    receipt: dict, state: Path, send: Callable[[str], str] = tell_owner.tell
) -> str:
    """Tell the owner when one commit of main failed twice, and once when main is good again after that."""
    if receipt.get("ref") != "main":
        return "not red"
    sha, status = str(receipt.get("sha", "")), receipt.get("status")
    if status == "ok" and not receipt.get("explicit_targets"):
        good = f"The sync of main is good again (at {sha[:12]})."
        return tell_owner.report("sync-main", "", good, send)
    if status != "failed":
        return "not red"
    rows = [lockstep_sync.read_json(p) or {} for p in (state / "receipts").glob("*")]
    # Only since the last good sync: a crash before the commit is known always records "unknown".
    good_ns = max(
        (
            r.get("finished_unix_ns", 0)
            for r in rows
            if (r.get("ref"), r.get("status")) == ("main", "ok")
            and not r.get("explicit_targets")
        ),
        default=0,
    )
    tries = sum(
        (r.get("ref"), r.get("sha"), r.get("status")) == ("main", sha, "failed")
        for r in rows
        if r.get("finished_unix_ns", 0) > good_ns
    )
    if tries < 2:
        return "first failure"
    why = first_errors(receipt) or ["the sync itself stopped, see `mise run sync:red`"]
    text = f"The sync of main failed twice (commit {sha[:12]}). {'; '.join(why)}"
    return tell_owner.report("sync-main", sha, text, send)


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
    v = verdict(doctor=doctor)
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
        try:  # retries a notice that did not get through
            outcome = notify_red(v["receipt"], lockstep_sync.state_dir(False))
        except OSError as exc:
            outcome = f"not sent: {type(exc).__name__}"
        if outcome.startswith("not sent"):
            sys.stderr.write(f"sync-red: owner notice {outcome}\n")
    if v["kind"] == "running" and doctor:
        sys.stdout.write(f"sync-red: WARN {refusal(v)}\n")
        return 0
    if v["kind"] != "pass":
        sys.stderr.write(f"sync-red: FAIL {refusal(v)}\n")
        return 1
    if "--quiet" not in argv:
        sys.stdout.write(f"sync-red: {v['kind']}: {v['detail']}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
