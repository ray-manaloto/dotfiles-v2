#!/usr/bin/env python3
"""Independent pre-push review: one `codex exec review --json` pass against one resolved base.

Keep tree-keyed receipts and count only complete reviews. P0/P1 findings block
(exit 3) even on a failed attempt. Other incomplete attempts exit 2 except
confirmed service depletion (D3/D24). P2/P3 stay visible to the reader.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import uuid
from pathlib import Path
from typing import Any

MAX_ROUNDS = 3
CAP_TEXT = "unverified after the round cap: escalate to the lead"
TIMEOUT_S = 600
BLOCKING = ("P0", "P1")
QUOTA_REASON = "Codex quota exhausted or rate limited"
DEPLETED = re.compile(
    r"(?:usage limit (?:reached|exceeded)|you(?:['\u2019]ve| have)? (?:hit|reached|exceeded) (?:your |the )?usage limit|"
    r"you hit your spend cap set (?:in your workspace|by the owner of your workspace)|"
    r"your api (?:key|project|organization) has reached its spend limit|"
    r"quota (?:exceeded|exhausted)|insufficient_quota|rate[ _-]?limit(?:ed|[ _](?:exceeded|reached))|"
    r"(?:unexpected status )?429 too many requests|(?:http(?: status)? |exceeded retry limit, last status: )429|"
    r"(?:(?:your workspace is|you['\u2019]re) )?out of credits|credits exhausted)\b"
)


def say(text: str, err: bool = False) -> None:
    (sys.stderr if err else sys.stdout).write(text + "\n")


def git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def resolve_base(root: Path, explicit: str) -> str:
    """The one place the target branch is decided: --base, else `.shipkit.toml` [ship] base_branch (what shipkit uses), else main."""
    if explicit:
        return explicit
    try:
        ship = tomllib.loads((root / ".shipkit.toml").read_text(encoding="utf-8")).get(
            "ship"
        )
        configured = ship.get("base_branch") if isinstance(ship, dict) else None
    except (OSError, tomllib.TOMLDecodeError):
        configured = None
    return configured if isinstance(configured, str) and configured.strip() else "main"


def records(lines):
    """An invalid line fails the attempt but cannot erase independent evidence."""

    def unique(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                invalid.append(key)
                value = None
            obj[key] = value
        return obj

    for line in lines:
        invalid = []
        try:
            row = json.loads(
                line.decode(), object_pairs_hook=unique, parse_constant=invalid.append
            )
        except (ValueError, RecursionError):
            row = None
        if invalid:  # Also process the unambiguous fields, including sibling findings.
            yield {}
        yield row if isinstance(row, dict) else {}


def valid_score(value: Any) -> bool:
    return type(value) in (float, int) and 0 <= value <= 1


def review_finding(item: dict, root: Path) -> dict:
    priority = item["priority"]
    title = item["title"]
    location = item["code_location"]
    lines = location["line_range"]
    start, end = lines["start"], lines["end"]
    path = Path(location["absolute_file_path"])
    if (
        type(priority) is not int
        or priority not in range(4)
        or not isinstance(title, str)
        or not title.strip()
        or not isinstance(item["body"], str)
        or not valid_score(item["confidence_score"])
        or type(start) is not int
        or type(end) is not int
        or not 1 <= start <= end
        or not path.is_absolute()
        or ".." in path.parts
    ):
        raise ValueError
    # Resolve checkout aliases but never publish an outside path.
    if not path.is_relative_to(root):
        path = Path(os.path.realpath(path.parent)) / path.name
    label = f"P{priority}"
    return {
        "priority": label,
        "file": str(path.relative_to(root)) if path.is_relative_to(root) else "",
        "line": start,
        "title": (title.removeprefix(f"[{label}] ").strip() or title.strip())[:300],
    }


def collect_review(output: dict, root: Path, found: list[dict]) -> bool:
    """Keep each valid finding even when another finding or the verdict is bad."""
    if not isinstance(output, dict) or not isinstance(output.get("findings"), list):
        return False
    items = output["findings"]
    verdict = output.get("overall_correctness")
    valid = verdict == "patch is correct" or (
        verdict == "patch is incorrect" and bool(items)
    )
    if not isinstance(output.get("overall_explanation"), str) or not valid_score(
        output.get("overall_confidence_score")
    ):
        valid = False
    for item in items:
        try:
            found.append(review_finding(item, root))
        except (KeyError, OSError, TypeError, ValueError):
            valid = False
    return valid


def session_review(root: Path, thread: str, found: list[dict], depleted: bool) -> str:
    """Read only the parent exec rollout. No verdict is expected on terminal depletion."""
    home = root / (os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    matches = list((home / "sessions").glob(f"*/*/*/rollout-*-{thread}.jsonl"))
    if not matches and depleted:
        return QUOTA_REASON
    if len(matches) != 1:
        return "missing or ambiguous Codex review session JSONL"
    exits = 0
    null_exit = False
    problem = ""
    with matches[0].open("rb") as stream:
        rows = records(stream)
        meta = next(rows, {})
        info = meta["payload"]
        if (
            meta.get("type") != "session_meta"
            or info["id"] != thread
            or info["source"] != "exec"
            or not Path(info["cwd"]).is_absolute()
            or Path(info["cwd"]).resolve() != root
        ):
            return "Codex review session identity mismatch"
        for row in rows:
            try:
                if row["type"] == "session_meta":
                    return "ambiguous Codex review session identity"
                if row["type"] != "event_msg":
                    continue
                payload = row["payload"]
                if (
                    payload["type"] != "item_completed"
                    or payload["item"]["type"] != "ExitedReviewMode"
                ):
                    continue
                exits += 1
                if payload["thread_id"] != thread:
                    problem = "mismatched Codex review event"
                elif depleted and payload["item"]["review_output"] is None:
                    null_exit = True
                elif not collect_review(payload["item"]["review_output"], root, found):
                    problem = "invalid structured Codex review verdict or finding"
            except (KeyError, TypeError):
                problem = "invalid Codex session JSONL"
    if depleted and not problem and (not exits or (exits == 1 and null_exit)):
        return QUOTA_REASON
    if exits != 1 or depleted:
        return "missing, duplicate or conflicting Codex review event"
    return problem


def load_rounds(path: Path) -> tuple[list[dict], bool]:
    """(rounds, unreadable). A missing receipt is a fresh branch; any malformed one is unreadable, never an empty history."""
    if not path.exists():
        return [], False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], True
    rounds = data.get("rounds") if isinstance(data, dict) else None
    if (
        not isinstance(rounds, list)
        or not all(isinstance(r, dict) for r in rounds)
        or data.get("rounds_unknown")
    ):
        return [], True
    return rounds, False


def write_receipt(path: Path, branch: str, rounds: list[dict], unknown: bool) -> None:
    """Atomic: a temp file in the same directory, then rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(
        json.dumps(
            {"branch": branch, "rounds_unknown": unknown, "rounds": rounds}, indent=2
        )
        + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


def turn_problem(events: list[dict], code: int | None) -> str:
    """Only an otherwise unambiguous, terminal turn.failed can establish depletion."""
    if code is None:
        return f"timeout after {TIMEOUT_S}s"
    if code < 0:
        return "Codex review terminated by signal"
    sequence, errors = [], []
    for event in events:
        kind = event.get("type")
        if kind in ("item.started", "item.updated", "item.completed"):
            item = event.get("item")
            if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                return "invalid Codex item"
            message = str(item.get("message", ""))
            if item["type"] == "error" and message.startswith("model rerouted:"):
                return "Codex rerouted the review to a different model"
        elif kind == "error":
            errors.append(event.get("message"))
        else:
            sequence.append(kind)

    start = ["thread.started", "turn.started"]
    if code == 0:
        complete = not errors and sequence == [*start, "turn.completed"]
        return "" if complete else "invalid or incomplete Codex review turn"
    if code != 1 or sequence != [*start, "turn.failed"]:
        return f"codex exited {code}"
    error = events[-1].get("error")
    message = error.get("message") if isinstance(error, dict) else None
    if not isinstance(message, str) or any(e != message for e in errors):
        return "ambiguous Codex failure"
    message = re.sub(r"^(?:error|fatal):\s*", "", message.strip().lower())
    message = message.removeprefix("stream disconnected before completion: ")
    if re.search(
        r"\b(?:not logged in|log ?in|sign[ -]?in|unauthori[sz]ed|401)\b", message
    ):
        return "Codex is not signed in"
    terminal = events[-1].get("type") == "turn.failed" and "\n" not in message
    return QUOTA_REASON if terminal and DEPLETED.match(message) else "codex exited 1"


def run_codex(root: Path, base_sha: str, codex: str) -> tuple[list[dict], str]:
    """Findings outlive any transport error. Never copy a raw transcript to disk."""
    found: list[dict] = []
    try:
        proc = subprocess.run(
            [codex, "exec", "review", "--json", "--base", base_sha],
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=TIMEOUT_S,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        stdout, code = proc.stdout, proc.returncode
    except FileNotFoundError:
        return found, "codex is not installed"
    except subprocess.TimeoutExpired as exc:
        stdout, code = exc.stdout or b"", None
    except OSError:
        return found, "could not run Codex"
    if not stdout:
        return found, turn_problem([], code) if code != 0 else "codex returned no JSONL"
    try:
        events = list(records(stdout.splitlines()))
        (thread,) = (
            e["thread_id"] for e in events if e.get("type") == "thread.started"
        )
        if not isinstance(thread, str) or str(uuid.UUID(thread)) != thread:
            return found, "invalid Codex thread ID"
        problem = turn_problem(events, code)
        # Read even on failure: the bound rollout may already contain blockers.
        depleted = problem == QUOTA_REASON
        reason = session_review(root, thread, found, depleted)
        return found, reason if depleted else problem or reason
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return found, "invalid or unreadable Codex review JSONL"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", default=".")
    ap.add_argument(
        "--base",
        default="",
        help="branch the PR targets (default: .shipkit.toml base_branch, else main)",
    )
    ap.add_argument("--codex-bin", default="codex", help="codex executable (tests)")
    args = ap.parse_args(argv)
    root = Path(
        git(Path(args.repo), "rev-parse", "--show-toplevel") or args.repo
    ).resolve()
    base = resolve_base(root, args.base)
    base_sha = git(
        root,
        "rev-parse",
        "--verify",
        "--quiet",
        f"refs/remotes/origin/{base}^{{commit}}",
    ) or git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{base}^{{commit}}")
    tree = git(root, "rev-parse", "HEAD^{tree}")
    branch = git(root, "branch", "--show-current") or "detached"
    common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    path = (
        Path(common)
        / "prepush-review"
        / f"{hashlib.sha256(branch.encode()).hexdigest()[:12]}.json"
    )
    rounds, unknown = load_rounds(path)
    merge_base = git(root, "merge-base", base_sha, "HEAD") if base_sha else ""
    key = f"{tree}:{merge_base or 'none'}"

    def not_reviewed(reason: str) -> int:
        """Record `not reviewed: <reason>` for this tree (the push gate needs a receipt); never blocks."""
        rec = {
            "key": key,
            "tree": tree,
            "base": base_sha,
            "status": "not_reviewed",
            "reason": reason,
            "findings": [],
        }
        write_receipt(
            path, branch, [r for r in rounds if r.get("key") != key] + [rec], unknown
        )
        say(
            f"pr:review-prepush: not reviewed: {reason} (not blocking; recorded in the receipt)"
        )
        return 0

    if not base_sha or not tree or not common:
        return not_reviewed(f"cannot resolve base {base!r}")
    if not merge_base or not git(root, "diff", "--name-only", merge_base, "HEAD"):
        return not_reviewed("nothing to review (no change against the base)")
    if git(root, "status", "--porcelain", "--untracked-files=no"):
        say(
            "pr:review-prepush: tracked files have uncommitted changes; commit them first (Codex reads the worktree)",
            err=True,
        )
        return 2
    if unknown:
        return not_reviewed(
            f"receipt unreadable: round count unknown, no further review on this branch; a human may delete {path} to resume reviews"
        )
    rnd: dict[str, Any] | None = next(
        (r for r in rounds if r.get("key") == key and r.get("status") == "reviewed"),
        None,
    )
    if rnd is None:
        reviewed = [r for r in rounds if r.get("status") == "reviewed"]
        if len(reviewed) >= MAX_ROUNDS:
            rnd = {
                "key": key,
                "tree": tree,
                "base": base_sha,
                "status": "cap-reached",
                "reason": CAP_TEXT,
                "findings": reviewed[-1].get("findings", []),
            }
            write_receipt(
                path,
                branch,
                [r for r in rounds if r.get("key") != key] + [rnd],
                unknown,
            )
            say(f"pr:review-prepush: ROUND CAP REACHED on {branch}: {CAP_TEXT}")
            say(
                f"pr:review-prepush: receipt {path} (the READY report must say 'round cap reached')"
            )
            return 0
        t0 = time.monotonic()
        found, why = run_codex(root, base_sha, args.codex_bin)
        rnd = {
            "key": key,
            "tree": tree,
            "base": base_sha,
            "wall_seconds": round(time.monotonic() - t0, 1),
            "findings": found,
        }
        if why:
            # Only a complete retry can clear findings from an incomplete verdict.
            for prior in rounds:
                if prior.get("key") == key and prior.get("status") == "not_reviewed":
                    found.extend(f for f in prior.get("findings", []) if f not in found)
            rnd.update(status="not_reviewed", reason=why)
        else:
            rnd.update(status="reviewed", round=len(reviewed) + 1, partial=False)
        write_receipt(
            path, branch, [r for r in rounds if r.get("key") != key] + [rnd], unknown
        )
    findings = rnd["findings"]
    if rnd["status"] == "not_reviewed":
        reason = rnd["reason"]
        if reason == QUOTA_REASON and not findings:
            say(f"pr:review-prepush: not reviewed: {reason} (advisory under D3/D24)")
            return 0
        say(f"pr:review-prepush: not reviewed: {reason}", err=True)
        if not findings:
            return 2
        summary = "incomplete review"
    else:
        summary = f"reviewed (round {rnd['round']}, {rnd['wall_seconds']}s)"
    say(
        f"pr:review-prepush: {summary}: "
        + ", ".join(
            f"{sum(f['priority'] == p for f in findings)} {p}"
            for p in ("P0", "P1", "P2", "P3")
        )
    )
    for f in findings:
        say(f"  [{f['priority']}] {f['file']}:{f['line']} {f['title']}")
    say(
        f"pr:review-prepush: receipt prepush-review/{path.name} (list every finding in the READY report)"
    )
    if any(f["priority"] in BLOCKING for f in findings):
        say(
            "pr:review-prepush: BLOCKED by P0/P1 findings: fix, commit and run pr:ship again (a new round)",
            err=True,
        )
        return 3
    return 0 if rnd["status"] == "reviewed" else 2


if __name__ == "__main__":
    sys.exit(main())
