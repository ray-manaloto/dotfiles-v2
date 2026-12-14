"""A red lock-step sync stops the line (#939): the decision `pr:finish` and the doctor share, and the one lead notice.

Lock-step receipts (`tasks/py/lockstep_sync.py`, `$XDG_STATE_HOME/dotfiles-v2/lockstep/`) are the post-merge proof
for the Mac, the pc host and the VM. `verdict()` reads them and answers one question: may another PR merge into main?

    pass          no failed target is outstanding: the newest completed main syncs are ok, partial or synced-unverified
    red           a target failed and no newer run has it ok or held: refuse (a lead flag naming the run overrides)
    running       a sync of main is running now, whatever the last receipt says: refuse until it finishes (no flag overrides it)
    not-proven    no receipt for main exists on this host: printed, never silent (sync:all never ran where this runs)
    unreadable    a receipt exists but cannot be read: refuse (a check that cannot run must not read as green)

Choices that are not obvious:
- `skipped` receipts (CI was red or timed out, nothing synced) are looked through: they prove nothing, so an
  earlier failed run stays the newest verdict instead of being hidden by a skip.
- The newest receipt wins, so a re-run of only the failed targets (`sync:all --targets <list>`) that passes clears the block.
  Nothing classifies a failure as transient or a regression; the lead decides and re-runs.
- The state directory comes from `$XDG_STATE_HOME`, which `dotfiles-sanctioned` drops from the task environment,
  so an agent cannot point `pr:finish` at a different directory through the sanctioned launcher.

`notify_red()` tells the lead once per red run (a marker file per run id) with the existing lead path, `hc ls` plus
`agent-send` (the same one `pr_land_handoff.py` uses).

Stdlib only. CLI: `python3 -I -B tasks/py/sync_red.py [--quiet]` (exit 1 when red or unreadable).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

LEAD_TAB = "dotfiles-v2-lead-claude"
MIN_REASON = 20
PASSING = frozenset({"ok", "partial", "synced-unverified"})
ROW_LIMIT = 5
DISPATCHER = "<dispatcher>"

REVERT_HINT = (
    "To revert the merge instead: `mise run worktree:new revert-<slug>`, in that worktree "
    "`git revert -m 1 <merge sha>`, ship it with `~/.local/bin/dotfiles-sanctioned --slot pr:ship`, "
    "and merge it with the same --red-sync-run/--red-sync-reason flags"
)


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "dotfiles-v2" / "lockstep"


def _read(path: Path) -> dict | None:
    """The parsed receipt, or None when the file is not a JSON object."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def failed_targets(receipt: dict) -> list[str]:
    targets = receipt.get("targets")
    if not isinstance(targets, dict):
        return []
    return sorted(
        n
        for n, r in targets.items()
        if isinstance(r, dict) and r.get("status") == "failed"
    )


def retry_command(names: list[str]) -> str:
    return f"mise run sync:all --targets {','.join(names)}"


def _finished(receipt: dict) -> int:
    return int(receipt["finished_unix_ns"])


def _main_receipts(state: Path) -> tuple[list[dict], str]:
    """(receipts for main newest first, problem). Any receipt file that cannot be read is a problem, not a skip."""
    files = [state / "last.json", *sorted((state / "receipts").glob("*.json"))]
    seen: dict[str, dict] = {}
    for path in files:
        if not path.exists():
            continue
        data = _read(path)
        if data is None:
            return [], f"{path.name} is not a readable receipt"
        if not isinstance(data.get("ref"), str) or not isinstance(
            data.get("status"), str
        ):
            return [], f"receipt {path.name} has no ref or status"
        if data["ref"] != "main":
            continue
        if data["status"] not in PASSING | {"failed", "skipped"}:
            return (
                [],
                f"receipt {path.name} has the unrecognised status {data['status']!r}",
            )
        seen[str(data.get("run_id") or path.stem)] = data
    try:
        ordered = sorted(seen.values(), key=_finished, reverse=True)
    except (KeyError, TypeError, ValueError):
        return (
            [],
            "a receipt has no readable finished_unix_ns, so the runs cannot be ordered",
        )
    return ordered, ""


def _outstanding(
    receipts: list[dict], base: tuple[str, ...]
) -> tuple[dict | None, list[str], bool]:
    """The newest failed receipt and the targets of it no newer run has put right.

    A failed target stays red until a newer receipt has it `ok` (or `held`): a re-run of other targets, or an
    older run, never clears it. A project guest (`proj-*`) is cleared
    only by its own ok run: an explicit target list never checked it. `skipped` runs synced nothing and are ignored.
    A dispatcher or discovery failure (a receipt with `error`) is cleared only by a newer default-target run covering every base target.
    """
    cleared: set[str] = set()
    anchored = (
        False  # a default-target run covering every base target is inside the archive
    )
    for receipt in receipts:
        status = receipt["status"]
        if status == "skipped":
            continue  # synced nothing
        raw = receipt.get("targets")
        targets: dict = raw if isinstance(raw, dict) else {}
        good = {
            n
            for n, r in targets.items()
            if isinstance(r, dict) and r.get("status") in {"ok", "held"}
        }
        if status == "failed":
            names = failed_targets(receipt) + (
                [DISPATCHER]
                if receipt.get("error") or not failed_targets(receipt)
                else []
            )
            bad = [
                n
                for n in names
                if n not in cleared and n not in (receipt.get("held") or [])
            ]
            if bad:
                return receipt, bad, anchored
            cleared |= good
            continue
        cleared |= good
        if set(base) <= good and not receipt.get("explicit_targets"):
            cleared.add(
                DISPATCHER
            )  # only a full run proves the dispatcher itself works again
            anchored = True
    return None, [], anchored


def verdict(state: Path | None = None, running: bool | None = None) -> dict:
    """The merge verdict for main. `running` defaults to whether a lock-step runner is live now."""
    import lockstep_sync

    state = state or state_dir()
    if not state.is_dir():
        return {
            "kind": "not-proven",
            "detail": f"no lock-step state at {state} (sync:all never ran there): main's post-merge sync is not proven",
        }
    running = lockstep_sync.runner_active() if running is None else running
    if running:  # `runner_active` is the lock the sync holds, the same liveness `sync:all --status` shows
        meta = _read(state / "runner.json") or {}
        sha = str(meta.get("sha") or "unknown")
        return {
            "kind": "running",
            "sha": sha,
            "detail": f"a lock-step sync of main is running (sha {sha[:12]}): refusing to merge until it finishes; re-run pr:finish then (`mise run sync:all --status`)",
        }
    receipts, problem = _main_receipts(state)
    if problem:
        return {
            "kind": "unreadable",
            "detail": f"cannot read the lock-step receipts in {state} ({problem}); refusing rather than guessing",
        }
    live = [r for r in receipts if r["status"] != "skipped"]
    if not live:
        return {
            "kind": "not-proven",
            "detail": f"no completed lock-step sync of main is recorded in {state}: main's post-merge sync is not proven",
        }
    newest = live[0]
    unknown = newest["status"] not in PASSING | {"failed"}
    if unknown:
        return {
            "kind": "unreadable",
            "detail": f"newest main sync {newest.get('run_id')} has the unknown status {newest['status']!r}; refusing rather than guessing",
        }
    red, bad, anchored = _outstanding(receipts, lockstep_sync.TARGETS)
    if (
        red is None
        and not anchored
        and len(list((state / "receipts").glob("*.json")))
        >= lockstep_sync.KEEP_RECEIPTS
    ):
        # Fail closed: the archive is full and holds no default-target run, so rotation may have dropped an old failure.
        return {
            "kind": "unreadable",
            "detail": f"the {lockstep_sync.KEEP_RECEIPTS} kept receipts hold no default-target run covering every base target, so an older failure may have been pruned; run `mise run sync:all`",
        }
    if red is None:
        run_id = str(newest.get("run_id", "?"))
        return {
            "kind": "pass",
            "run_id": run_id,
            "detail": f"newest main sync {run_id} is {newest['status']}, no failed target outstanding",
        }
    run_id, sha = str(red.get("run_id", "?")), str(red.get("sha", ""))
    where = (
        f"targets {', '.join(bad)}"
        if bad != [DISPATCHER]
        else f"dispatcher error: {str(red.get('error', ''))[:200]}"
    )
    real = [n for n in bad if n != DISPATCHER]
    return {
        "kind": "red",
        "run_id": run_id,
        "sha": sha,
        "receipt": red,
        "targets": bad,
        "detail": f"main's last lock-step sync is FAILED: run {run_id}, sha {sha[:12]}, {where}",
        "retry": retry_command(real) if real else "mise run sync:all",
    }


def refusal(v: dict) -> str:
    """The text pr:finish refuses with: the run, the red targets, the re-run command, the revert path, the flag."""
    if v["kind"] != "red":
        return v["detail"]
    return (
        f"{v['detail']}. Merging more work on a red main is blocked until it is fixed or reverted. "
        f"Re-run only the failed targets: `{v['retry']}` (a pass at the same sha clears the block; "
        f"decide yourself whether the failure was infrastructure or a regression). "
        f"{REVERT_HINT}. The lead merges the fix with "
        f'`--red-sync-run {v["run_id"]} --red-sync-reason "<why, at least {MIN_REASON} characters>"`'
    )


def gate(
    run: str,
    reason: str,
    state: Path | None = None,
    running: bool | None = None,
) -> tuple[bool, str]:
    """(allowed, line to print). The lead flag passes only for exactly the current red run and a real reason."""
    v = verdict(state, running)
    if v["kind"] == "pass":
        return True, f"lock-step sync: {v['detail']}"
    if v["kind"] == "not-proven":
        return True, f"lock-step sync: NOT PROVEN: {v['detail']}"
    if v["kind"] == "red" and run:  # a running sync has no override
        if run != v["run_id"]:
            return False, f"--red-sync-run {run} is not the red run: {refusal(v)}"
        if len(reason.strip()) < MIN_REASON:
            return (
                False,
                f"--red-sync-reason needs at least {MIN_REASON} characters: {refusal(v)}",
            )
        return True, (
            f"RED-SYNC OVERRIDE: merging past the failed lock-step run {run} "
            f"({', '.join(v['targets'])}): {reason.strip()}"
        )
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
            f"re-run only the failed targets: {retry_command(bad) if bad else 'mise run sync:all'}",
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
    if os.environ.get("DOTFILES_DOCTOR_SCOPE") == "repo" or os.environ.get("CI"):
        sys.stdout.write("sync-red: skipped (repo scope or CI)\n")
        return 0
    v = verdict()
    if v["kind"] == "red":
        outcome = notify_red(
            v["receipt"], state_dir()
        )  # retries a notice that did not get through
        if outcome not in {"not red", "already notified", "sent"}:
            sys.stderr.write(f"sync-red: lead notice not sent: {outcome}\n")
    if v["kind"] in {"red", "unreadable"}:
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
