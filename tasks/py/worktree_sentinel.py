#!/usr/bin/env python3
"""Watch every linked dotfiles-v2 worktree for PR-workflow violations (v1).

Rules, per linked worktree (the main checkout is lead-owned and skipped):

1. `dirty-no-plan` — tracked changes are dirty while no PLAN_ID is pinned or
   the pinned plan is missing/blank (no phase structure, no checklist).
2. `checklist-invalid` — PLAN_ID pinned but the plan file is missing or its
   PR checklist fails validation (non-strict: pending is fine, missing ids,
   bad evidence and reason-less n-a are not).
3. `receipts-stale` — the branch is ahead of origin/main, its open PR is
   MERGEABLE, and the local-gates receipt predates the current origin/main
   (main moved after the receipt was recorded).
4. `progress-failure-open` — progress.md records a gate failure in its Errors
   table with no resolution in the same row.

Default is dry-run: violations print and nothing is sent. With `--notify`,
each violation is sent once to the OpenCode session whose directory is the
worktree (`opencode api get /api/session`, matched on
`location.directory`), via `opencode api post /api/session/<id>/prompt`.
A fingerprint-keyed state file (XDG state, `--state` overrides) dedupes
across runs; within a run a violation is never sent twice. No matching
session records a `[U]` note and the scan continues. Messages carry only
the worktree basename, branch, rule id and a short detail — never secrets,
diffs or file contents. Exit 0 when the scan ran, 1 on scan errors.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
FAIL_RE = re.compile(r"\bfail\w*\b", re.I)
EMPTY_CELLS = ("", "-", "TODO")

NEXT_STEPS = {
    "dirty-no-plan": "pin a PLAN_ID (mise run worktree:new) and write the plan before editing",
    "checklist-invalid": "fix the plan checklist (mise run checklist:pr --plan .planning/<PLAN_ID>/task_plan.md)",
    "receipts-stale": "merge origin/main, then re-run gates and receipts on the new HEAD",
    "progress-failure-open": "finish the failed gate and record its resolution in progress.md",
}


def _git(root: Path, *args: str, timeout: float = 30) -> tuple[int, str]:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
    )
    return proc.returncode, proc.stdout


def worktree_entries(repo: Path) -> list[dict[str, str]]:
    """`git worktree list --porcelain` blocks; the first entry is the main checkout."""
    code, out = _git(repo, "worktree", "list", "--porcelain")
    if code != 0:
        raise RuntimeError(f"git worktree list failed in {repo}: {out.strip()}")
    entries: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in out.splitlines():
        if not line.strip():
            if current:
                entries.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        if key == "branch":
            current["branch"] = value.removeprefix("refs/heads/")
        elif key in ("worktree", "HEAD", "bare", "detached", "prunable"):
            current[key] = value
    if current:
        entries.append(current)
    return entries


def pinned_plan_id(worktree: Path) -> str:
    """`[env].PLAN_ID` of the worktree's git-ignored mise.local.toml ('' when unset)."""
    try:
        data = tomllib.loads((worktree / "mise.local.toml").read_text(encoding="utf-8"))
    except OSError, UnicodeDecodeError, tomllib.TOMLDecodeError:
        return ""
    env = data.get("env")
    pin = env.get("PLAN_ID") if isinstance(env, dict) else None
    return pin.strip() if isinstance(pin, str) and pin.strip() else ""


def plan_problem(worktree: Path, plan_id: str) -> str:
    """Why the pinned plan counts as blank, or '' when it has real structure."""
    if not plan_id:
        return "no PLAN_ID pinned"
    plan = worktree / ".planning" / plan_id / "task_plan.md"
    if not plan.is_file():
        return f"plan file missing (.planning/{plan_id}/task_plan.md)"
    try:
        text = plan.read_text(encoding="utf-8")
    except OSError as exc:
        return f"plan file unreadable ({exc.__class__.__name__})"
    if not text.strip():
        return "plan file is empty"
    if (
        "### Phase" not in text
        and "pr-checklist" not in text
        and "## PR checklist" not in text
    ):
        return "plan file has no phase structure or PR checklist"
    return ""


def dirty_tracked(worktree: Path) -> list[str]:
    """Tracked-dirty paths (untracked files never count)."""
    code, out = _git(worktree, "status", "--porcelain=v1")
    if code != 0:
        return []
    paths = []
    for line in out.splitlines():
        if len(line) > 3 and not line.startswith("??"):
            paths.append(line[3:].strip())
    return paths


def _checklist_module() -> dict[str, Any]:
    source = Path(__file__).resolve().with_name("pr_checklist.py")
    return runpy.run_path(str(source))


def checklist_errors(worktree: Path, plan_id: str, template: Path) -> list[str]:
    """Non-strict checklist errors for the pinned plan (pending is allowed)."""
    plan = worktree / ".planning" / plan_id / "task_plan.md"
    module = _checklist_module()
    report = module["validate_report"](plan, template, strict=False)
    return list(report["errors"])


def open_progress_failures(worktree: Path, plan_id: str) -> list[str]:
    """Errors-table rows recording a failure with an empty resolution cell."""
    if not plan_id:
        return []
    progress = worktree / ".planning" / plan_id / "progress.md"
    if not progress.is_file():
        return []
    failures: list[str] = []
    in_errors = False
    for line in progress.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            in_errors = line.strip().lower() == "## errors"
            continue
        if not in_errors or not line.lstrip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 2 or cells[0].lower() == "error" or set(cells[0]) <= {"-", ":"}:
            continue
        if (
            any(FAIL_RE.search(cell) for cell in cells[:-1])
            and cells[-1] in EMPTY_CELLS
        ):
            failures.append(cells[0][:80])
    return failures


def gh_pr_mergeable(branch: str, gh_bin: str | None) -> bool | None:
    """True/False from the open PR for *branch*; None when gh cannot answer."""
    if not gh_bin or not branch:
        return None
    try:
        proc = subprocess.run(
            [
                gh_bin,
                "pr",
                "list",
                "--head",
                branch,
                "--state",
                "open",
                "--json",
                "number,mergeable",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
            stdin=subprocess.DEVNULL,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    if proc.returncode != 0:
        return None
    try:
        rows = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(rows, list) or not rows:
        return None
    return any(isinstance(r, dict) and r.get("mergeable") == "MERGEABLE" for r in rows)


def _receipt_sha(worktree: Path) -> str:
    code, out = _git(worktree, "rev-parse", "--git-path", "dotfiles-local-gates-v2")
    if code != 0:
        return ""
    path = Path(out.strip())
    if not path.is_absolute():
        path = worktree / path
    try:
        text = path.read_text(encoding="ascii").strip()
    except OSError:
        return ""
    return text if re.fullmatch(r"[0-9a-f]{40}", text) else ""


def stale_receipt(
    worktree: Path, branch: str, gh_lookup: Callable[[str], bool | None]
) -> str:
    """Detail string when rule 3 fires, else '' (with [U] handled by the caller)."""
    code, origin = _git(worktree, "rev-parse", "--verify", "refs/remotes/origin/main")
    origin_sha = origin.strip()
    if code != 0 or not re.fullmatch(r"[0-9a-f]{40}", origin_sha):
        return ""
    code, _ = _git(worktree, "rev-parse", "--verify", "HEAD")
    if code != 0:
        return ""
    code, ahead = _git(worktree, "rev-list", "--count", f"{origin_sha}..HEAD")
    if code != 0 or not ahead.strip().isdigit() or int(ahead.strip()) == 0:
        return ""
    receipt = _receipt_sha(worktree)
    if not receipt:
        return ""
    code, _ = _git(worktree, "merge-base", "--is-ancestor", origin_sha, receipt)
    if code == 0:
        return ""
    mergeable = gh_lookup(branch)
    if mergeable is not True:
        return ""
    return (
        f"local-gates receipt at {receipt[:8]} predates origin/main {origin_sha[:8]} "
        f"while the PR for {branch} is MERGEABLE"
    )


def sessions_by_directory(opencode_bin: str | None) -> tuple[dict[str, str], str]:
    """(resolved worktree dir -> session id, note) from `opencode api get /api/session`."""
    if not opencode_bin:
        return {}, "[U] opencode binary not found; cannot map worktrees to sessions"
    try:
        proc = subprocess.run(
            [opencode_bin, "api", "get", "/api/session"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (
            {},
            f"[U] opencode api get /api/session failed ({exc.__class__.__name__})",
        )
    if proc.returncode != 0:
        return {}, "[U] opencode api get /api/session exited non-zero"
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {}, "[U] opencode api get /api/session returned non-JSON"
    rows: Any = payload
    if isinstance(payload, dict):
        for key in ("data", "sessions", "items"):
            if isinstance(payload.get(key), list):
                rows = payload[key]
                break
    mapping: dict[str, str] = {}
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            session_id = row.get("id")
            location = (
                row.get("location") if isinstance(row.get("location"), dict) else {}
            )
            directory = (
                location.get("directory") or row.get("directory") or row.get("cwd")
            )
            if isinstance(session_id, str) and isinstance(directory, str) and directory:
                mapping[str(Path(directory).resolve())] = session_id
    return mapping, ""


def notify_session(opencode_bin: str, session_id: str, message: str) -> bool:
    """One native prompt post; True when the API accepted it."""
    try:
        proc = subprocess.run(
            [
                opencode_bin,
                "api",
                "post",
                f"/api/session/{session_id}/prompt",
                "--data",
                json.dumps({"text": message}),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            stdin=subprocess.DEVNULL,
        )
    except OSError, subprocess.TimeoutExpired:
        return False
    return proc.returncode == 0


def default_state_path() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state")))
    return base / "dotfiles-v2" / "pr-checklist-sentinel-state.json"


def _fingerprint(worktree: str, rule: str, detail: str) -> str:
    raw = f"{worktree}|{rule}|{detail}".encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def scan(
    repo: Path,
    template: Path,
    *,
    gh_lookup: Callable[[str], bool | None] | None = None,
) -> tuple[list[dict[str, str]], list[str]]:
    """(violations, [U] notes) over every linked worktree of *repo*."""
    if gh_lookup is None:

        def gh_lookup(branch: str) -> bool | None:
            return gh_pr_mergeable(
                branch, os.environ.get("SENTINEL_GH_BIN") or shutil.which("gh")
            )

    violations: list[dict[str, str]] = []
    notes: list[str] = []
    entries = worktree_entries(repo)
    for entry in entries[1:]:  # entries[0] is the main checkout (lead-owned)
        if entry.get("bare") or entry.get("prunable"):
            continue
        worktree = Path(entry["worktree"])
        branch = entry.get("branch", "")
        plan_id = pinned_plan_id(worktree)

        def add(
            rule: str,
            detail: str,
            *,
            worktree: Path = worktree,
            branch: str = branch,
        ) -> None:
            violations.append(
                {
                    "worktree": str(worktree),
                    "branch": branch,
                    "rule": rule,
                    "detail": detail,
                    "next_step": NEXT_STEPS[rule],
                    "fingerprint": _fingerprint(str(worktree), rule, detail),
                }
            )

        dirty = dirty_tracked(worktree)
        problem = plan_problem(worktree, plan_id)
        if dirty and problem:
            add("dirty-no-plan", f"{problem}; tracked dirty: {', '.join(dirty[:3])}")
        if plan_id:
            plan = worktree / ".planning" / plan_id / "task_plan.md"
            if not plan.is_file():
                if problem:
                    add("checklist-invalid", problem)
            else:
                try:
                    errors = checklist_errors(worktree, plan_id, template)
                except (
                    Exception
                ) as exc:  # unreadable template/plan: surface, never crash
                    notes.append(
                        f"[U] {worktree.name}: checklist unreadable ({exc.__class__.__name__})"
                    )
                    errors = []
                if errors:
                    add(
                        "checklist-invalid",
                        f"{len(errors)} checklist error(s), first: {errors[0][:120]}",
                    )
            failures = open_progress_failures(worktree, plan_id)
            if failures:
                add(
                    "progress-failure-open",
                    f"{len(failures)} unresolved gate failure(s) in progress.md, first: {failures[0]}",
                )
        stale_detail = stale_receipt(worktree, branch, gh_lookup) if branch else ""
        if stale_detail:
            add("receipts-stale", stale_detail)
        elif branch:
            code, _ = _git(
                worktree, "rev-parse", "--verify", "refs/remotes/origin/main"
            )
            if code == 0 and _receipt_sha(worktree) and gh_lookup(branch) is None:
                notes.append(
                    f"[U] {worktree.name}: gh could not report PR mergeability; "
                    "receipts-stale rule skipped"
                )
    return violations, notes


def default_opencode_bin() -> str | None:
    return os.environ.get("SENTINEL_OPENCODE_BIN") or shutil.which("opencode")


def load_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return {"notified": {}}
    if not isinstance(data, dict) or not isinstance(data.get("notified"), dict):
        return {"notified": {}}
    return data


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    state["last_scan"] = datetime.now(UTC).isoformat()
    path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def message_for(violation: dict[str, str]) -> str:
    name = Path(violation["worktree"]).name
    branch = violation["branch"] or "detached"
    detail = re.sub(r"\s+", " ", violation["detail"]).strip()[:160]
    return (
        f"[worktree-sentinel] {name} ({branch}): {violation['rule']} — {detail}. "
        f"Next: {violation['next_step']}."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo", default=".", help="Repository whose worktrees to scan"
    )
    parser.add_argument(
        "--template",
        default="",
        help="Checklist template (default: <repo>/templates/pr-checklist.md)",
    )
    parser.add_argument(
        "--state",
        default="",
        help="Dedupe state file (default: XDG state, see module docstring)",
    )
    parser.add_argument(
        "--notify", action="store_true", help="Send one native prompt per new violation"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Report only (the default)"
    )
    parser.add_argument("--json", action="store_true", help="Print violations as JSON")
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()
    template = (
        Path(args.template) if args.template else repo / "templates" / "pr-checklist.md"
    )
    state_path = Path(args.state) if args.state else default_state_path()
    notify = (
        bool(args.notify and not args.dry_run) if args.dry_run else bool(args.notify)
    )
    try:
        violations, notes = scan(repo, template)
    except (RuntimeError, OSError) as exc:
        sys.stderr.write(f"sentinel: {exc}\n")
        return 1
    state = load_state(state_path)
    notified: dict[str, Any] = state["notified"]
    sessions: dict[str, str] = {}
    if notify:
        sessions, note = sessions_by_directory(default_opencode_bin())
        if note:
            notes.append(note)
    sent = 0
    seen_keys: set[str] = set()
    results: list[dict[str, Any]] = []
    for violation in violations:
        key = f"{violation['worktree']}|{violation['rule']}|{violation['fingerprint']}"
        action = "dry-run"
        if notify:
            if key in seen_keys or key in notified:
                action = "deduped"
            else:
                session_id = sessions.get(str(Path(violation["worktree"]).resolve()))
                if not session_id:
                    action = "no-session"
                    notes.append(
                        f"[U] {Path(violation['worktree']).name}: no OpenCode session "
                        f"for {violation['rule']}; recorded, not sent"
                    )
                elif notify_session(
                    default_opencode_bin() or "", session_id, message_for(violation)
                ):
                    notified[key] = datetime.now(UTC).isoformat()
                    action = "notified"
                    sent += 1
                else:
                    action = "notify-failed"
                    notes.append(
                        f"[U] {Path(violation['worktree']).name}: prompt post failed"
                    )
            seen_keys.add(key)
        results.append({**violation, "key": key, "action": action})
    try:
        save_state(state_path, state)
    except OSError as exc:
        notes.append(f"[U] state file not written ({exc.__class__.__name__})")
    if args.json:
        sys.stdout.write(
            json.dumps({"violations": results, "notes": notes, "sent": sent}, indent=2)
            + "\n"
        )
    else:
        for row in results:
            sys.stdout.write(
                f"[{row['rule']}] {Path(row['worktree']).name} ({row['branch'] or 'detached'}): "
                f"{row['detail']} | next: {row['next_step']} | {row['action']}\n"
            )
        for note in notes:
            sys.stdout.write(f"{note}\n")
        sys.stdout.write(
            f"sentinel: {len(results)} violation(s), {sent} notified"
            f"{'' if notify else ' (dry-run; pass --notify to message sessions)'}\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
