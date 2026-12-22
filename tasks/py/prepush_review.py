#!/usr/bin/env python3
"""Independent pre-push review: one reviewer pass against one resolved base, run by `pr:ship` before the push.

Two reviewers, each with its own receipt: `codex` (one `codex exec review --json --base <sha>` pass) and `claude` (Claude Code's built-in
`/code-review` through its `/review` alias, which a same-named user skill cannot shadow, on the merge base..HEAD range; it follows the
REVIEW.md on origin's default branch). Claude severities are shown as priorities: important -> P1, pre_existing -> P2, nit -> P3.
The Claude pass is advisory (D160): its findings are recorded and printed, and it always exits 0 on a review.

Keeps a receipt keyed to the exact tree (a message-only commit does not void it). P0/P1 findings block
(exit 3). P2/P3 are recorded and printed for the independent reader. After MAX_ROUNDS,
a P0/P1 on the last review permits one confirmation on a changed tree. Otherwise later
trees get `cap-reached` with the last findings for the push guard. An unavailable reviewer
is advisory except when a fix needs confirmation. A Codex run whose session log does not prove a
complete review is `not_reviewed` with `partial: true`: exit 2, and the push guard refuses it.
Runs in the caller's own worktree and needs nothing from it beyond git (an optional `.shipkit.toml` names the base).
Stdlib only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import runpy
import signal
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
# Codex's own texts (protocol/src/error.rs and login/src/auth/manager.rs in codex-rs, 0.179.0). A bare 429 is not confirmed depletion.
UNAVAILABLE = re.compile(
    r"^(?:(?:Error: )?Not logged in|unexpected status 401|Your access token could not be refreshed"
    r"|You['\u2019]ve (?:hit your usage|reached your spend) limit|To use Codex with your ChatGPT plan"
    r"|Your workspace is out of credits|You hit your spend cap|Quota exceeded\.|Your API \w+ has reached its spend limit)",
    re.M,  # a warning may be printed before the error
)
# Claude /code-review: the reviewer pass pr:ship runs. Keep CLAUDE_LEVEL equal to `review.level` in
# .claude/code-review/eval/config.yaml (doctor check review-md-eval), so the eval measures this exact reviewer.
CLAUDE_MODEL = "claude-opus-5-5"
CLAUDE_LEVEL = "high"
# Advisory: do not hold a ship for the full reviewer timeout (a high review of a small diff took 20 to 50 s).
CLAUDE_TIMEOUT_S = 300
CLAUDE_PRIORITY = {"important": "P1", "pre_existing": "P2", "nit": "P3"}
JSON_FENCE = re.compile(r"```json[ \t]*\n(.*?)\n[ \t]*```", re.S)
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
        errors="replace",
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


def need(ok: object, why: str) -> None:
    if not ok:
        raise ValueError(why)


def strict_rows(raw: bytes) -> list[dict]:
    """Every JSONL line; one unreadable line or repeated field makes the whole log unusable."""

    def unique(pairs: list) -> dict:
        need(len(dict(pairs)) == len(pairs), "repeated field in the Codex log")
        return dict(pairs)

    return [json.loads(x, object_pairs_hook=unique) for x in raw.splitlines()]


def codex_finding(item: dict, root: Path) -> dict:
    level, where = item["priority"], item["code_location"]
    line = where["line_range"]["start"]
    title = item["title"].removeprefix(f"[P{level}] ").strip()[:300]
    valid = type(level) is int and level in range(4) and type(line) is int and line >= 0
    need(valid and title, "malformed finding in the Codex verdict")
    # an absolute path is dropped so a home directory never reaches a report
    file = re.sub(r"^/.*", "", where["absolute_file_path"].removeprefix(f"{root}/"))
    return {"priority": f"P{level}", "file": file, "line": line, "title": title}


def proven_findings(root: Path, merge_base: str, thread: str, log: Path) -> list[dict]:
    """The findings of this session's one verdict, only when its log shows that the reviewer read the diff."""
    rows = strict_rows(log.read_bytes())
    metas = [r["payload"] for r in rows if r["type"] == "session_meta"]
    ids = [(m["id"], m["source"], Path(m["cwd"]).resolve()) for m in metas]
    need(ids == [(thread, "exec", root)], "Codex session identity mismatch")
    events = [r["payload"] for r in rows if r["type"] == "event_msg"]
    done = [e for e in events if e["type"] == "item_completed"]
    exits = [e for e in done if e["item"]["type"] == "ExitedReviewMode"]
    need([e["thread_id"] for e in exits] == [thread], "not exactly one Codex verdict")
    out = exits[0]["item"]["review_output"]
    found = [codex_finding(item, root) for item in out["findings"]]
    allowed = ["patch is correct", "patch is incorrect"][: 1 + bool(found)]
    need(out["overall_correctness"] in allowed, "no usable Codex verdict")
    # Judge the returned patch, not the exit code: a compound command returns the code of its last part.
    patch = git(root, "diff", merge_base).splitlines()
    wanted = {x for x in patch if x.startswith("diff --git ")}
    cmds = [e["item"] for e in done if e["item"]["type"] == "CommandExecution"]
    ran = [c for c in cmds if c["status"] in ("completed", "failed")]  # not "declined"
    seen = {x for c in ran for x in c["aggregated_output"].splitlines()}
    need(wanted & seen, "the Codex log does not show that the reviewer read the diff")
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


def auth_or_quota(name: str, text: str) -> str:
    """The reason when a reviewer's error text says it is signed out or out of quota, else ""."""
    low = text.lower()
    if re.search(r"not logged in|log ?in|sign.?in|unauthori[sz]ed|\b401\b", low):
        return f"{name} is not signed in"
    if re.search(r"usage limit|quota|rate.?limit|429|credits", low):
        return f"{name} quota exhausted or rate limited"
    return ""


def run_codex(
    root: Path, base_sha: str, merge_base: str, codex: str
) -> tuple[list[dict], str, bool]:
    """(findings, "", False) or ([], reason, ran); `ran` is False only when Codex could not review at all."""
    try:
        proc = subprocess.run(
            [codex, "exec", "review", "--json", "--base", base_sha],
            cwd=root,
            capture_output=True,
            timeout=TIMEOUT_S,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        out, err, code = proc.stdout, proc.stderr, proc.returncode
    except FileNotFoundError:
        return [], "codex is not installed", False
    except subprocess.TimeoutExpired as exc:
        out, err, code = exc.stdout or b"", b"", None
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    ids = set(re.findall(rb'"thread_id": ?"([0-9a-f-]{36})"', out))
    logs = [p for i in ids for p in home.glob(f"sessions/*/*/*/*-{i.decode()}.jsonl")]
    try:
        need(code is not None, f"timeout after {TIMEOUT_S}s")
        events = strict_rows(out)
        items = [e["item"] for e in events if e["type"].startswith("item.")]
        # Every failed review ends with Codex's own message, so a command is the sign that the reviewer ran.
        if code and not any(i["type"] == "command_execution" for i in items):
            failed = events and events[-1]["type"] == "turn.failed"
            text = (
                events[-1]["error"]["message"]
                if failed
                else err.decode(errors="replace").strip()
            )
            if stop := UNAVAILABLE.search(text):
                return [], f"Codex could not run: {stop[0]}", False
        need(not code, f"codex exited {code}")
        notes = [str(i.get("message"))[:15] for i in items]
        need("model rerouted:" not in notes, "Codex switched to another model")
        threads = [e["thread_id"] for e in events if e["type"] == "thread.started"]
        ended = events and events[-1]["type"] == "turn.completed"
        need(ended and len(threads) == 1, "no single completed Codex turn")
        need(len(logs) == 1, f"{len(logs)} Codex session logs for this review")
        return proven_findings(root, merge_base, threads[0], logs[0]), "", False
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        RecursionError,
    ) as exc:
        # Terminal only: the path names a home directory, so it never enters the receipt.
        say(f"pr:review-prepush: raw Codex log: {[str(p) for p in logs]}", err=True)
        plain = type(exc) is ValueError  # raised by need(), not by a parser
        return [], str(exc) if plain else "unreadable or incomplete Codex log", True


def parse_claude_result(text: str) -> list[dict] | None:
    """Findings from the review text, or None when it holds no findings list (prose alone is not a clean review).

    At level high the review ends with a ```json list of {file, line, summary, severity}, or prints `(none)`.
    """
    if text.strip() == "(none)":
        return []
    for block in reversed(JSON_FENCE.findall(text)):
        try:
            items = json.loads(block)
        except ValueError:
            continue
        if isinstance(items, list) and all(isinstance(item, dict) for item in items):
            return [
                {
                    # An unlisted severity is shown as P2; nothing here blocks (D160).
                    "priority": CLAUDE_PRIORITY.get(str(item.get("severity")), "P2"),
                    # an absolute path is dropped so a home directory never reaches a report
                    "file": re.sub(r"^/.*", "", str(item.get("file") or "")),
                    "line": item.get("line")
                    if isinstance(item.get("line"), int)
                    else 0,
                    "title": str(item.get("summary") or "")[:300],
                }
                for item in items
            ]
    return None


def run_claude(
    root: Path, merge_base: str, head: str, claude: str
) -> tuple[list[dict], str, str]:
    """(findings, "", raw text) or ([], reason, raw text) when the reviewer is unavailable or unreadable."""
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
            timeout=CLAUDE_TIMEOUT_S,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return [], "claude is not installed", ""
    except subprocess.TimeoutExpired:
        return [], f"timeout after {CLAUDE_TIMEOUT_S}s", ""
    try:
        out = json.loads(proc.stdout)
    except ValueError:
        out = None
    if proc.returncode or not isinstance(out, dict) or out.get("is_error"):
        said = (
            proc.stderr + " " + str(out.get("result") if isinstance(out, dict) else "")
        )
        return (
            [],
            auth_or_quota("Claude", said) or f"claude failed (exit {proc.returncode})",
            "",
        )
    text = str(out.get("result") or "")
    if out.get("local_command") != "review":
        # Only the built-in /code-review reports `local_command: review`; a skill or prompt run is not this review.
        return [], "the built-in /code-review did not run", text
    found = parse_claude_result(text)
    if found is None:
        return [], "review text has no findings list", text
    return found, "", text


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
    # The Claude pass follows REVIEW.md on the base branch, which is not part of the key: a round counts for one rules file.
    rules = (
        git(root, "rev-parse", "--verify", "--quiet", f"{base_sha}:REVIEW.md")
        if args.reviewer == "claude" and base_sha
        else ""
    )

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
    if rnd is None and rounds and base == "main":
        proof = runpy.run_path(
            str(Path(__file__).resolve().with_name("pr_ship_receipts.py"))
        )
        rnd = proof["prior_review"](root, git(root, "rev-parse", "HEAD"), rounds, base)
        if rnd:
            say(
                f"pr:review-prepush: unchanged PR diff, using original review {rnd['key']}"
            )
    if rnd is not None and args.reviewer == "claude" and rnd.get("rules") != rules:
        rnd = None  # reviewed under another REVIEW.md: review again
    if rnd is None:
        reviewed = [r for r in rounds if r.get("status") == "reviewed"]
        confirmation = (
            len(reviewed) == MAX_ROUNDS
            and reviewed[-1]["tree"] != tree
            and any(f["priority"] in BLOCKING for f in reviewed[-1]["findings"])
        )
        if len(reviewed) >= MAX_ROUNDS and not confirmation:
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
            found, why, text = run_claude(root, merge_base, head, args.claude_bin)
            partial = False
            if why and text:
                raw = path.with_suffix(".raw.txt")
                raw.parent.mkdir(parents=True, exist_ok=True)
                raw.write_text(text, encoding="utf-8")
                why = f"{why} (raw output: {raw})"
        else:
            found, why, partial = run_codex(root, base_sha, merge_base, args.codex_bin)
        rnd = {
            "key": key,
            "tree": tree,
            "base": base_sha,
            "wall_seconds": round(time.monotonic() - t0, 1),
        }
        if args.reviewer == "claude":
            rnd["rules"] = rules
        if why:
            if confirmation:
                # An empty not_reviewed receipt would let an unconfirmed fix through.
                say(f"pr:review-prepush: cannot confirm the fix: {why}", err=True)
                return 2
            # The push guard, in every deployed version, refuses a record with partial=true.
            rnd.update(status="not_reviewed", reason=why, findings=[], partial=partial)
        else:
            rnd.update(
                status="reviewed",
                round=len(reviewed) + 1,
                findings=found,
                partial=partial,
            )
        # A rerun replaces every failed attempt on this tree: the guard reads them all, whatever their base.
        failed = ("not_reviewed", tree, [])
        kept = [
            r
            for r in rounds
            if r.get("key") != key
            and (r.get("status"), r.get("tree"), r.get("findings")) != failed
        ]
        write_receipt(path, branch, [*kept, rnd], unknown)
    if rnd["status"] == "not_reviewed" and rnd["partial"]:
        say(f"{who}: not reviewed: {rnd['reason']}; run pr:ship again", err=True)
        return 2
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
    if open_blockers and args.reviewer == "claude":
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
    # pr:ship stops this script with SIGTERM when it ends early. Exit through Python so subprocess.run kills the reviewer
    # it is waiting on; the default handler would leave that billed process running.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    sys.exit(main())
