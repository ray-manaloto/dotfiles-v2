#!/usr/bin/env python3
"""Independent pre-push review: one reviewer pass against one resolved base, run by `pr:ship` before the push.

Two reviewers, each with its own receipt: `codex` (one `codex review --base <sha>` pass) and `claude` (Claude Code's built-in
`/code-review` through its `/review` alias, which a same-named user skill cannot shadow, on the merge base..HEAD range; it follows the
REVIEW.md on origin's default branch). Claude severities map to priorities: important -> P1, pre-existing -> P2, nit -> P3.
The Claude pass is advisory (REVIEWER_BLOCKS, D160): its findings are recorded and printed, and never block.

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
import os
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
# The one switch: whether a reviewer's P0/P1 blocks the push (exit 3). Claude is advisory per D160: in the 2026-12-20 eval a
# healthy PR drew about 2 Important comments per review, so blocking would stop most clean pushes. A round that does not
# block is written with "advisory": true, which is what lets the push gate accept its P0/P1.
REVIEWER_BLOCKS = {"codex": True, "claude": False}
FINDING = re.compile(r"^[-*]?\s*\[(P[0-3])\]\s*(.+)$")
# A finding header: optional bullet, number or bold marker, then the tag. Tags inside prose do not count.
HEADER_TAG = re.compile(r"^\s*(?:[-*]|\d+[.)])?\s*(?:\*\*|__)?\[P[0-3]\]", re.M)
NO_RESPONSE = "reviewer failed to output a response"
WHERE = re.compile(r"^(.*?)\s+[—-]+\s+(\S+?):(\d+)(?:-\d+)?\s*$")
# Claude /code-review: the reviewer pass pr:ship runs. Keep CLAUDE_LEVEL equal to `review.level` in
# .claude/code-review/eval/config.yaml (doctor check review-md-eval), so the eval measures this exact reviewer.
CLAUDE_MODEL = "claude-opus-5-5"
CLAUDE_LEVEL = "high"
CLAUDE_PRIORITY = {"important": "P1", "pre_existing": "P2", "nit": "P3"}
# Labels outside the documented three: a blocker-like one still blocks rather than voiding the whole list.
CLAUDE_PRIORITY |= {
    "critical": "P0",
    "blocker": "P0",
    "high": "P1",
    "medium": "P2",
    "low": "P3",
}
JSON_FENCE = re.compile(r"```json[ \t]*\n(.*?)\n[ \t]*```", re.S)
# The text form a low-effort review prints: `path:line — severity — summary`.
CLAUDE_LINE = re.compile(
    r"^\s*(?:[-*]\s*)?`?([^\s`]+?)`?:(\d+)\s+[—-]+\s+(important|pre[-_ ]existing|nit)\s+[—-]+\s+(.+)$",
    re.I | re.M,
)
PREFIX = {"codex": "pr:review-prepush", "claude": "pr:review-prepush (claude)"}


def receipt_name(branch: str, reviewer: str) -> str:
    """One place for the receipt file name; agy-code-review-guard.py --check-push reads the same names."""
    digest = hashlib.sha256(branch.encode()).hexdigest()[:12]
    return f"{digest}.json" if reviewer == "codex" else f"{reviewer}-{digest}.json"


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
    if NO_RESPONSE in proc.stdout.lower() and not HEADER_TAG.search(proc.stdout):
        return "", "reviewer returned no response"
    return proc.stdout, ""


def claude_severity(value: Any) -> str:
    return re.sub(r"[-\s]", "_", str(value).strip().lower())


def parse_claude_result(text: str) -> tuple[list[dict] | None, int]:
    """(findings, unparsed item count) from the review text, or (None, 0) when it holds no recognisable findings list.

    The review prints a ```json list of {file, line, summary, severity} at medium and above, `path:line — severity — text`
    lines at low, and `(none)` when it found nothing. Anything else is not a clean review.
    """
    stripped = text.strip()
    if stripped == "(none)":
        return [], 0
    items = None
    for block in reversed(JSON_FENCE.findall(text)):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if isinstance(data, list):
            items = data
            break
    if items is not None:
        found, bad = [], 0
        for item in items:
            sev = (
                claude_severity(item.get("severity")) if isinstance(item, dict) else ""
            )
            if sev not in CLAUDE_PRIORITY:
                bad += 1
                continue
            try:
                num = int(item.get("line") or 0)
            except (TypeError, ValueError):
                num = 0
            path = str(item.get("file") or "")
            found.append(
                {
                    "priority": CLAUDE_PRIORITY[sev],
                    "file": "" if path.startswith("/") else path,
                    "line": num,
                    "title": str(item.get("summary") or "")[:300],
                }
            )
        return found, bad
    lines = CLAUDE_LINE.findall(text)
    if lines:
        return [
            {
                "priority": CLAUDE_PRIORITY[claude_severity(sev)],
                "file": "" if path.startswith("/") else path,
                "line": int(num),
                "title": title.strip()[:300],
            }
            for path, num, sev, title in lines
        ], 0
    return None, 0


def run_claude(
    root: Path, merge_base: str, head: str, claude: str
) -> tuple[list[dict], int, str, str]:
    """(findings, unparsed count, "", raw text) or ([], 0, reason, raw text) when the reviewer is unavailable or unreadable."""
    settings = json.dumps({"env": {"CLAUDE_CODE_SUBAGENT_MODEL": CLAUDE_MODEL}})
    try:
        proc = subprocess.run(
            [
                claude,
                "-p",
                f"/review {CLAUDE_LEVEL} {merge_base}..{head}",
                "--model",
                CLAUDE_MODEL,
                # The review runs as a subagent: pin its model too, over any user-level CLAUDE_CODE_SUBAGENT_MODEL.
                "--settings",
                settings,
                "--output-format",
                "json",
                "--no-session-persistence",
            ],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_S,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return [], 0, "claude is not installed", ""
    except subprocess.TimeoutExpired:
        return [], 0, f"timeout after {TIMEOUT_S}s", ""
    try:
        out = json.loads(proc.stdout)
    except ValueError:
        out = None
    if proc.returncode or not isinstance(out, dict) or out.get("is_error"):
        low = (
            proc.stderr + " " + str(out.get("result") if isinstance(out, dict) else "")
        ).lower()
        if re.search(r"not logged in|log ?in|sign.?in|unauthori[sz]ed|\b401\b", low):
            return [], 0, "Claude is not signed in", ""
        if re.search(r"usage limit|quota|rate.?limit|429|credits", low):
            return [], 0, "Claude quota exhausted or rate limited", ""
        if proc.returncode:
            return [], 0, f"claude exited {proc.returncode}", ""
        return [], 0, "claude returned no usable result", ""
    text = str(out.get("result") or "")
    if out.get("local_command") != "review":
        # Only the built-in /code-review reports `local_command: review`; a skill or prompt run is not this review.
        return [], 0, "the built-in /code-review did not run", text
    found, bad = parse_claude_result(text)
    if found is None:
        return [], 0, "review text has no findings list", text
    return found, bad, "", text


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", default=".")
    ap.add_argument(
        "--base",
        default="",
        help="branch the PR targets (default: .shipkit.toml base_branch, else main)",
    )
    ap.add_argument(
        "--reviewer",
        choices=("codex", "claude"),
        default="codex",
        help="which reviewer runs; each keeps its own receipt",
    )
    ap.add_argument("--codex-bin", default="codex", help="codex executable (tests)")
    ap.add_argument("--claude-bin", default="claude", help="claude executable (tests)")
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
    path = Path(common) / "prepush-review" / receipt_name(branch, args.reviewer)
    who = PREFIX[args.reviewer]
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
        say(f"{who}: not reviewed: {reason} (not blocking; recorded in the receipt)")
        return 0

    if not base_sha or not tree or not common:
        return not_reviewed(f"cannot resolve base {base!r}")
    if not merge_base or not git(root, "diff", "--name-only", merge_base, "HEAD"):
        return not_reviewed("nothing to review (no change against the base)")
    if git(root, "status", "--porcelain", "--untracked-files=no"):
        say(
            f"{who}: tracked files have uncommitted changes; commit them first (the review must see the tree being pushed)",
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
            say(f"{who}: ROUND CAP REACHED on {branch}: {CAP_TEXT}")
            say(
                f"{who}: receipt {path} (the READY report must say 'round cap reached')"
            )
            return 0
        t0 = time.monotonic()
        if args.reviewer == "claude":
            head = git(root, "rev-parse", "HEAD")
            found, unparsed, why, text = run_claude(
                root, merge_base, head, args.claude_bin
            )
            partial = not why and unparsed > 0
            if why and text:
                raw = path.with_suffix(".raw.txt")
                raw.parent.mkdir(parents=True, exist_ok=True)
                raw.write_text(text, encoding="utf-8")
                why = f"{why} (raw output: {raw})"
        else:
            text, why = run_codex(root, base_sha, args.codex_bin)
            found = parse_findings(text, root) if not why else []
            partial = not why and len(HEADER_TAG.findall(text)) > len(found)
        rnd = {
            "key": key,
            "tree": tree,
            "base": base_sha,
            "wall_seconds": round(time.monotonic() - t0, 1),
        }
        # Partial parsing still blocks on a P0/P1 that was parsed; only "partial and nothing blocking" is not reviewed.
        if partial and not any(f["priority"] in BLOCKING for f in found):
            raw = path.with_suffix(".raw.txt")
            raw.parent.mkdir(parents=True, exist_ok=True)
            raw.write_text(text, encoding="utf-8")
            why = f"output not fully parsed (raw output: {raw})"
        if why:
            rnd.update(status="not_reviewed", reason=why, findings=[])
        else:
            rnd.update(
                status="reviewed",
                round=len(reviewed) + 1,
                findings=found,
                partial=partial,
            )
            if not REVIEWER_BLOCKS[args.reviewer]:
                rnd["advisory"] = True
        write_receipt(
            path, branch, [r for r in rounds if r.get("key") != key] + [rnd], unknown
        )
    if rnd["status"] == "not_reviewed":
        say(
            f"{who}: not reviewed: {rnd['reason']} (not blocking; recorded in the receipt)"
        )
        return 0
    findings = rnd["findings"]
    say(
        f"{who}: reviewed (round {rnd['round']}, {rnd['wall_seconds']}s): "
        + ", ".join(
            f"{sum(f['priority'] == p for f in findings)} {p}"
            for p in ("P0", "P1", "P2", "P3")
        )
    )
    for f in findings:
        say(f"  [{f['priority']}] {f['file']}:{f['line']} {f['title']}")
    say(f"{who}: receipt {path} (list every finding in the READY report)")
    open_blockers = sum(f["priority"] in BLOCKING for f in findings)
    if (
        open_blockers
        and rnd.get("advisory") is True
        and not REVIEWER_BLOCKS[args.reviewer]
    ):
        say(
            f"{who}: ADVISORY: {open_blockers} P0/P1 finding(s) do not block the push; list them in the READY report"
        )
        return 0
    if open_blockers:
        say(
            f"{who}: BLOCKED by P0/P1 findings: fix, commit and run pr:ship again (a new round)",
            err=True,
        )
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
