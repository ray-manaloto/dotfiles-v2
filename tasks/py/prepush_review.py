#!/usr/bin/env python3
"""Independent pre-push review: one `codex review` pass against one resolved base, run by `pr:ship` before the push.

Keeps a receipt keyed to the exact tree (a message-only commit does not void it). Only P0/P1 findings block
(exit 3); P2/P3 are recorded and printed for the independent reader. At most MAX_ROUNDS
reviewed rounds per branch; a later tree gets no review and does not block: it is recorded as `cap-reached`
(unverified, escalate to the lead; the READY report says so). A reviewer that is
unavailable (missing, not signed in, quota, timeout) is recorded as "not reviewed: <reason>" and exits 0.
Runs in the caller's own worktree and needs nothing from it beyond git (an optional `.shipkit.toml` names the base).
Stdlib only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

MAX_ROUNDS = 3
CAP_TEXT = "unverified after the round cap: escalate to the lead"
TIMEOUT_S = 600
BLOCKING = ("P0", "P1")
FINDING = re.compile(r"^[-*]?\s*\[(P[0-3])\]\s*(.+)$")
WHERE = re.compile(r"^(.*?)\s+[—-]+\s+(\S+?):(\d+)(?:-\d+)?\s*$")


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
    """The one place the target branch is decided: --base, else `.shipkit.toml` base_branch (what shipkit uses), else main."""
    if explicit:
        return explicit
    try:
        configured = tomllib.loads(
            (root / ".shipkit.toml").read_text(encoding="utf-8")
        ).get("base_branch")
    except (OSError, tomllib.TOMLDecodeError):
        configured = None
    return configured if isinstance(configured, str) and configured.strip() else "main"


def parse_findings(text: str, root: Path) -> list[dict]:
    """`- [P1] title - path:line` lines of Codex's review text; paths are made repo-relative."""
    found = []
    for line in text.splitlines():
        m = FINDING.match(line)
        if not m:
            continue
        title, path, num = m.group(2).strip(), "", 0
        w = WHERE.match(title)
        if w:
            title, path, num = w.group(1).strip(), w.group(2), int(w.group(3))
        path = path.removeprefix(str(root) + "/")
        found.append(
            {
                "priority": m.group(1),
                "file": "" if path.startswith("/") else path,
                "line": num,
                "title": title[:300],
            }
        )
    return found


def run_codex(root: Path, base_sha: str, codex: str) -> tuple[str, str]:
    """(output, "") or ("", reason) when the reviewer is unavailable."""
    try:
        proc = subprocess.run(
            [codex, "review", "--base", base_sha],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_S,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return "", "codex is not installed"
    except subprocess.TimeoutExpired:
        return "", f"timeout after {TIMEOUT_S}s"
    if proc.returncode:
        low = proc.stderr.lower()
        if re.search(r"not logged in|log ?in|sign.?in|unauthori[sz]ed|\b401\b", low):
            return "", "Codex is not signed in"
        if re.search(r"usage limit|quota|rate.?limit|429|credits", low):
            return "", "Codex quota exhausted or rate limited"
        return "", f"codex exited {proc.returncode}"
    if not proc.stdout.strip():
        return "", "codex returned no review text"
    return proc.stdout, ""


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
    if not base_sha or not tree:
        say(
            f"pr:review-prepush: not reviewed: cannot resolve base {base!r} (not blocking)"
        )
        return 0
    merge_base = git(root, "merge-base", base_sha, "HEAD")
    if not merge_base or not git(root, "diff", "--name-only", merge_base, "HEAD"):
        say("pr:review-prepush: nothing to review (no change against the base)")
        return 0
    if git(root, "status", "--porcelain", "--untracked-files=no"):
        say(
            "pr:review-prepush: tracked files have uncommitted changes; commit them first (Codex reads the worktree)",
            err=True,
        )
        return 2
    branch = git(root, "branch", "--show-current") or "detached"
    common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    path = (
        Path(common)
        / "prepush-review"
        / f"{hashlib.sha256(branch.encode()).hexdigest()[:12]}.json"
    )
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        receipt = {}
    rounds = (
        receipt.get("rounds", []) if isinstance(receipt.get("rounds"), list) else []
    )
    key = f"{tree}:{merge_base}"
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
            rounds = [r for r in rounds if r.get("key") != key] + [rnd]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"branch": branch, "rounds": rounds}, indent=2) + "\n",
                encoding="utf-8",
            )
            say(f"pr:review-prepush: ROUND CAP REACHED on {branch}: {CAP_TEXT}")
            say(
                f"pr:review-prepush: receipt {path} (the READY report must say 'round cap reached')"
            )
            return 0
        t0 = time.monotonic()
        text, why = run_codex(root, base_sha, args.codex_bin)
        rnd = {
            "key": key,
            "tree": tree,
            "base": base_sha,
            "wall_seconds": round(time.monotonic() - t0, 1),
        }
        if why:
            rnd.update(status="not_reviewed", reason=why, findings=[])
        else:
            rnd.update(
                status="reviewed",
                round=len(reviewed) + 1,
                findings=parse_findings(text, root),
            )
        rounds = [r for r in rounds if r.get("key") != key] + [rnd]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"branch": branch, "rounds": rounds}, indent=2) + "\n",
            encoding="utf-8",
        )
    if rnd["status"] == "not_reviewed":
        say(
            f"pr:review-prepush: not reviewed: {rnd['reason']} (not blocking; recorded in the receipt)"
        )
        return 0
    findings = rnd["findings"]
    say(
        f"pr:review-prepush: reviewed (round {rnd['round']}, {rnd['wall_seconds']}s): "
        + ", ".join(
            f"{sum(f['priority'] == p for f in findings)} {p}"
            for p in ("P0", "P1", "P2", "P3")
        )
    )
    for f in findings:
        say(f"  [{f['priority']}] {f['file']}:{f['line']} {f['title']}")
    say(f"pr:review-prepush: receipt {path} (list every finding in the READY report)")
    if any(f["priority"] in BLOCKING for f in findings):
        say(
            "pr:review-prepush: BLOCKED by P0/P1 findings: fix, commit and run pr:ship again (a new round)",
            err=True,
        )
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
