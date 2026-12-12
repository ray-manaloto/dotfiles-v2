"""Audit `.planning/<PLAN_ID>` in the main checkout against merged PRs (`pwf:landed-audit`).

Before #338, `pr:land` never closed a plan's phases, so landed plans kept `in_progress` or
`pending` phases. This classifies every plan (ignoring `.archive/` and dot directories) into
exactly one bucket:

- `closed`: no open phase.
- `closed-unarchived`: no open phase, a `- Landed: PR #N merged <sha>` line in `progress.md`
  (written by `plan_close.py`), and that PR is a verified merged same-repo PR on main. A close whose
  archive step failed lands here, so the next `--apply` retries the archive.
- `carried-forward`: has open phases and a `Carried forward:` line (report-only).
- `merged-open`: open phases and a MERGED PR whose head branch is `wt/<slug>` or `agent/<slug>`
  (the slug is the PLAN_ID minus its `YYYY-MM-DD-` prefix), the PR merged on or after the plan's
  date, it is the newest PR for that branch, and its merge commit is on main.
- `unmerged`: an open PR, a newest PR that closed unmerged, or a branch with unmerged commits.
- `unknown`: anything else (no PR or branch, ambiguous slug, unverifiable merge, no phases).

A name alone is never merge evidence. `--apply` closes and archives `merged-open` plans and archives `closed-unarchived` plans only,
through `plan_close.py` and the planning-with-files `set-active-plan.sh --archive`; it skips a
plan whose worktree still exists and never touches another bucket. Without `--apply` nothing is
written. `--warn` is the doctor mode: it prints WARN lines and exits 0, skipping silently when
`gh` is missing or offline.

Stdlib only; runs under the mise-managed `python3 -I -B`.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

BUCKETS = (
    "closed",
    "closed-unarchived",
    "merged-open",
    "unmerged",
    "unknown",
    "carried-forward",
)
LANDED = re.compile(r"^- Landed: PR #(\d+) merged ([0-9a-f]{7,40})\b", re.M)
DATE_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})-(.+)$")
PR_FIELDS = "number,state,headRefName,mergeCommit,mergedAt,isCrossRepository"


def _load_plan_close():
    path = Path(__file__).resolve().with_name("plan_close.py")
    spec = importlib.util.spec_from_file_location("plan_close", path)
    if spec is None or spec.loader is None:
        raise SystemExit("plan_audit: cannot load plan_close.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


plan_close = _load_plan_close()


def say(message: str, *, err: bool = False) -> None:
    (sys.stderr if err else sys.stdout).write(message + "\n")


def run(cmd: list, cwd=None, timeout: int = 60, env=None):
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
        timeout=timeout,
    )


def split_plan_id(plan_id: str) -> tuple:
    """(date or None, slug)."""
    match = DATE_PREFIX.match(plan_id)
    return (match.group(1), match.group(2)) if match else (None, plan_id)


def fetch_prs(main_root: Path) -> list:
    """One `gh pr list` for the whole repo; raises RuntimeError when gh cannot answer."""
    if not shutil.which("gh"):
        raise RuntimeError("gh is not installed")
    try:
        proc = run(
            [
                "gh",
                "pr",
                "list",
                "--state",
                "all",
                "--limit",
                "1000",
                "--json",
                PR_FIELDS,
            ],
            cwd=str(main_root),
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"gh failed: {exc}") from exc
    if proc.returncode:
        raise RuntimeError(f"gh pr list failed: {proc.stderr.strip()[:200]}")
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        raise RuntimeError("gh pr list returned invalid JSON") from exc
    if not isinstance(data, list):
        raise RuntimeError("gh pr list returned an unexpected shape")
    return data


def fetch_pr(main_root: Path, number: int):
    """One PR by number (`gh pr view`); None when gh cannot answer, so the plan stays closed."""
    try:
        proc = run(
            ["gh", "pr", "view", str(number), "--json", PR_FIELDS],
            cwd=str(main_root),
            timeout=30,
        )
        data = json.loads(proc.stdout) if proc.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return data if isinstance(data, dict) else None


def git_ok(root: Path, *args: str) -> bool:
    try:
        return run(["git", "-C", str(root), *args], timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def on_main(root: Path, sha: str) -> bool:
    """True when `sha` is an ancestor of origin/main or main."""
    return any(
        git_ok(root, "merge-base", "--is-ancestor", sha, ref)
        for ref in ("refs/remotes/origin/main", "refs/heads/main")
    )


def branch_state(root: Path, branches: list) -> str:
    """'unmerged' when a named branch has commits outside main, 'merged' when all are in main,
    '' when no such branch exists."""
    found = ""
    for name in branches:
        for ref in (f"refs/heads/{name}", f"refs/remotes/origin/{name}"):
            if not git_ok(root, "rev-parse", "-q", "--verify", ref):
                continue
            if on_main(root, ref):
                found = found or "merged"
            else:
                return "unmerged"
    return found


def open_phases(text: str) -> tuple:
    """(has_phases, [open phase numbers], has_carried_forward_on_an_open_phase)."""
    phases = plan_close.parse_phases(text)
    if not phases or any(status is None for _, status, _, _ in phases):
        return False, [], False
    todo = [
        (n, carried, status) for n, status, carried, _ in phases if status != "complete"
    ]
    # A phase that is blocked or deferred (neither pending nor in_progress) was left open on
    # purpose, so it counts as carried forward like an explicit `Carried forward:` line.
    left_on_purpose = any(st not in ("pending", "in_progress") for _, _, st in todo)
    return (
        True,
        [(n, st) for n, _, st in todo],
        any(c for _, c, _ in todo) or left_on_purpose,
    )


def classify(
    plan_id: str,
    text: str,
    prs: list,
    slug_counts: dict,
    *,
    on_main_fn,
    branch_state_fn,
    progress: str = "",
    lookup_pr_fn=None,
) -> dict:
    """One plan -> {plan_id, bucket, evidence, pr, merge_sha}."""
    result = {"plan_id": plan_id, "bucket": "unknown", "evidence": "", "pr": None}
    result["merge_sha"] = None
    has_phases, todo, carried = open_phases(text)
    if not has_phases:
        result["evidence"] = "no parsable phases"
        return result
    if not todo:
        result.update(bucket="closed", evidence="no open phases")
        landed = LANDED.search(progress)
        if landed:
            number, sha = int(landed.group(1)), landed.group(2)
            date, slug = split_plan_id(plan_id)
            candidates = [p for p in prs if p.get("number") == number]
            if not candidates and lookup_pr_fn:
                # Past the bulk list window: verify the named PR directly.
                found = lookup_pr_fn(number)
                candidates = [found] if found else []
            pr = next(
                (
                    p
                    for p in candidates
                    if date
                    and p.get("state") == "MERGED"
                    and not p.get("isCrossRepository")
                    and p.get("headRefName") in (f"wt/{slug}", f"agent/{slug}")
                    and ((p.get("mergeCommit") or {}).get("oid") or "").startswith(sha)
                    and (p.get("mergedAt") or "")[:10] >= date
                ),
                None,
            )
            if (
                pr
                and slug_counts.get(slug, 0) <= 1
                and on_main_fn(pr["mergeCommit"]["oid"])
            ):
                result.update(
                    bucket="closed-unarchived",
                    evidence=f"PR #{number} merged {sha[:9]}; closed but not archived",
                    pr=number,
                    merge_sha=pr["mergeCommit"]["oid"],
                )
        return result
    if carried:
        result.update(
            bucket="carried-forward",
            evidence="open phase "
            + ", ".join(f"{n} ({st})" for n, st in todo)
            + " carried forward or left open on purpose",
        )
        return result
    date, slug = split_plan_id(plan_id)
    branches = [f"wt/{slug}", f"agent/{slug}"]
    matches = sorted(
        (
            p
            for p in prs
            if p.get("headRefName") in branches and not p.get("isCrossRepository")
        ),
        key=lambda p: p.get("number", 0),
    )
    if not matches:
        state = branch_state_fn(branches)
        if state == "unmerged":
            result.update(bucket="unmerged", evidence="branch has unmerged commits")
        else:
            result["evidence"] = (
                "branch merged but no PR found"
                if state == "merged"
                else "no PR or branch"
            )
        return result
    newest = matches[-1]
    if newest.get("state") == "OPEN":
        result.update(
            bucket="unmerged",
            evidence=f"open PR #{newest['number']}",
            pr=newest["number"],
        )
        return result
    if newest.get("state") != "MERGED":
        result.update(
            bucket="unmerged",
            evidence=f"PR #{newest['number']} closed unmerged",
            pr=newest["number"],
        )
        return result
    sha = (newest.get("mergeCommit") or {}).get("oid") or ""
    merged_at = (newest.get("mergedAt") or "")[:10]
    if slug_counts.get(slug, 0) > 1:
        result["evidence"] = (
            f"slug {slug} is shared by several plans; PR #{newest['number']} ambiguous"
        )
    elif not sha:
        result["evidence"] = f"PR #{newest['number']} merged but has no merge commit"
    elif not date or not merged_at:
        result["evidence"] = (
            f"PR #{newest['number']} cannot be tied to the plan: "
            "no plan date or no merge date"
        )
    elif merged_at < date:
        result["evidence"] = (
            f"PR #{newest['number']} merged {merged_at}, before the plan date {date}"
        )
    elif not on_main_fn(sha):
        result["evidence"] = (
            f"PR #{newest['number']} merge commit {sha[:9]} not on main"
        )
    elif branch_state_fn(branches) == "unmerged":
        result.update(
            bucket="unmerged",
            evidence=f"PR #{newest['number']} merged, but branch has newer unmerged commits",
            pr=newest["number"],
        )
    else:
        phases_open = ", ".join(f"{n} ({st})" for n, st in todo)
        result.update(
            bucket="merged-open",
            evidence=f"PR #{newest['number']} merged {sha[:9]}; open phase {phases_open}",
            pr=newest["number"],
            merge_sha=sha,
        )
    return result


def plan_ids(main_root: Path) -> list:
    base = main_root / ".planning"
    if not base.is_dir():
        return []
    return sorted(
        p.name
        for p in base.iterdir()
        if not p.name.startswith(".")
        and p.is_dir()
        and not p.is_symlink()
        and (p / "task_plan.md").is_file()
        and not (p / "task_plan.md").is_symlink()
    )


def live_worktree_plans(main_root: Path) -> set:
    """Plan ids that also live under a worktree other than the main checkout."""
    live = set()
    for root in plan_close.plan_roots(main_root)[1:]:
        base = root / ".planning"
        if base.is_dir():
            live.update(p.name for p in base.iterdir() if p.is_dir())
    return live


def live_worktree_slugs(main_root: Path):
    """Slugs of `wt/<slug>` / `agent/<slug>` branches checked out in any worktree.

    Returns None when the listing fails, so callers treat every plan as live."""
    slugs = set()
    try:
        proc = run(
            ["git", "-C", str(main_root), "worktree", "list", "--porcelain"], timeout=30
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode:
        return None
    for line in proc.stdout.splitlines():
        if line.startswith("branch refs/heads/"):
            name = line[len("branch refs/heads/") :]
            for prefix in ("wt/", "agent/"):
                if name.startswith(prefix):
                    slugs.add(name[len(prefix) :])
    return slugs


def audit(main_root: Path, prs: list, lookup_pr_fn=None) -> list:
    ids = plan_ids(main_root)
    counts: dict = {}
    archive = main_root / ".planning" / ".archive"
    archived = [p.name for p in archive.iterdir()] if archive.is_dir() else []
    for pid in [*ids, *archived]:
        slug = split_plan_id(pid)[1]
        counts[slug] = counts.get(slug, 0) + 1
    live = live_worktree_plans(main_root)
    live_slugs = live_worktree_slugs(main_root)
    rows = []
    for pid in ids:
        text = (main_root / ".planning" / pid / "task_plan.md").read_text(
            encoding="utf-8", errors="replace"
        )
        progress_file = main_root / ".planning" / pid / "progress.md"
        row = classify(
            pid,
            text,
            prs,
            counts,
            progress=(
                progress_file.read_text(encoding="utf-8", errors="replace")
                if progress_file.is_file() and not progress_file.is_symlink()
                else ""
            ),
            lookup_pr_fn=lookup_pr_fn,
            on_main_fn=lambda sha: on_main(main_root, sha),
            branch_state_fn=lambda names: branch_state(main_root, names),
        )
        row["live_worktree"] = (
            live_slugs is None or pid in live or split_plan_id(pid)[1] in live_slugs
        )
        rows.append(row)
    return rows


def archive_plan(main_root: Path, scripts: Path, pid: str, done: str) -> str:
    archived = run(
        ["sh", str(scripts / "set-active-plan.sh"), "--archive", pid, "--yes"],
        cwd=str(main_root),
        timeout=60,
        env={
            k: v for k, v in os.environ.items() if k not in ("PLAN_ID", "PWF_PLAN_ROOT")
        },
    )
    if archived.returncode:
        return "archive failed: " + (archived.stderr or archived.stdout).strip()
    return done


def apply_rows(main_root: Path, rows: list) -> list:
    """Close and archive merged-open plans only. Returns [(plan_id, outcome)]."""
    scripts = None
    results = []
    for row in rows:
        if row["bucket"] not in ("merged-open", "closed-unarchived"):
            continue
        pid = row["plan_id"]
        if row["live_worktree"]:
            results.append((pid, "skipped: its worktree still exists"))
            continue
        if scripts is None:
            scripts = plan_close.find_scripts(Path.home())
        if row["bucket"] == "closed-unarchived":
            results.append((pid, archive_plan(main_root, scripts, pid, "archived")))
            continue
        closer = run(
            [
                sys.executable,
                "-I",
                "-B",
                str(Path(__file__).resolve().with_name("plan_close.py")),
                "--plan-id",
                pid,
                "--pr",
                str(row["pr"]),
                "--merge-sha",
                row["merge_sha"],
                "--main-root",
                str(main_root),
            ],
            timeout=120,
        )
        if closer.returncode:
            results.append(
                (pid, "close failed: " + (closer.stderr or closer.stdout).strip())
            )
            continue
        text = (main_root / ".planning" / pid / "task_plan.md").read_text(
            encoding="utf-8"
        )
        parsed, still_open, _ = open_phases(text)
        if not parsed or still_open:
            results.append((pid, "closed but phases unverified or open; not archived"))
            continue
        results.append(
            (pid, archive_plan(main_root, scripts, pid, "closed and archived"))
        )
    return results


def render_table(rows: list) -> str:
    lines = [f"{'BUCKET':<16} {'PLAN_ID':<58} EVIDENCE"]
    for bucket in BUCKETS:
        for row in rows:
            if row["bucket"] == bucket:
                note = " [worktree exists]" if row["live_worktree"] else ""
                lines.append(
                    f"{bucket:<16} {row['plan_id']:<58} {row['evidence']}{note}"
                )
    counts = {b: sum(1 for r in rows if r["bucket"] == b) for b in BUCKETS}
    lines.append("")
    lines.append("counts: " + ", ".join(f"{b}={n}" for b, n in counts.items()))
    return "\n".join(lines)


def main_checkout(start: Path) -> Path:
    proc = run(["git", "-C", str(start), "rev-parse", "--git-common-dir"], timeout=10)
    if proc.returncode or not proc.stdout.strip():
        raise SystemExit("plan_audit: not inside a git repository")
    common = Path(proc.stdout.strip())
    if not common.is_absolute():
        common = start / common
    return common.resolve().parent


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--main-root", default="", help="main checkout (default: from cwd)"
    )
    parser.add_argument(
        "--json", action="store_true", help="print JSON instead of a table"
    )
    parser.add_argument(
        "--apply", action="store_true", help="close and archive merged-open plans"
    )
    parser.add_argument(
        "--warn",
        action="store_true",
        help="doctor mode: WARN lines, exit 0, skip when gh is unavailable",
    )
    parser.add_argument(
        "--prs-json",
        default="",
        help="read the PR list from this file instead of gh (tests)",
    )
    args = parser.parse_args(argv)
    if (
        args.prs_json
        and args.apply
        and os.environ.get("PLAN_AUDIT_ALLOW_PRS_JSON") != "1"
    ):
        say(
            "plan_audit: --apply needs live gh evidence; --prs-json is for tests",
            err=True,
        )
        return 2
    if args.warn and args.apply:
        say("plan_audit: --warn and --apply cannot be combined", err=True)
        return 2
    main_root = (
        Path(args.main_root).resolve() if args.main_root else main_checkout(Path.cwd())
    )
    try:
        if args.prs_json:
            prs = json.loads(Path(args.prs_json).read_text(encoding="utf-8"))
        else:
            prs = fetch_prs(main_root)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        if args.warn:
            say(f"landed-plan-open-phases: skipped ({exc})")
            return 0
        say(f"plan_audit: {exc}", err=True)
        return 1
    rows = audit(
        main_root,
        prs,
        None if args.prs_json else lambda n: fetch_pr(main_root, n),
    )
    if args.warn:
        stale = [r for r in rows if r["bucket"] in ("merged-open", "closed-unarchived")]
        for row in stale:
            what = (
                "is closed but still unarchived;"
                if row["bucket"] == "closed-unarchived"
                else "has open phases but"
            )
            say(
                f"WARN  landed-plan-open-phases: {row['plan_id']} {what} {row['evidence']}"
            )
        if stale:
            say(
                "WARN  landed-plan-open-phases: run `mise run pwf:landed-audit --apply` from the main checkout"
            )
        else:
            say("landed-plan-open-phases: no merged plan has open phases")
        return 0
    results = []
    if args.apply:
        branch = run(
            ["git", "-C", str(main_root), "symbolic-ref", "--short", "HEAD"], timeout=10
        )
        if branch.stdout.strip() != "main":
            say(
                "plan_audit: --apply runs from the main checkout on branch main",
                err=True,
            )
            return 1
        results = apply_rows(main_root, rows)
    if args.json:
        say(
            json.dumps(
                {
                    "plans": rows,
                    "counts": {
                        b: sum(1 for r in rows if r["bucket"] == b) for b in BUCKETS
                    },
                    "applied": [{"plan_id": p, "outcome": o} for p, o in results],
                },
                indent=2,
            )
        )
    else:
        say(render_table(rows))
        if args.apply:
            for pid, outcome in results:
                say(f"apply: {pid}: {outcome}")
        else:
            todo = sum(
                1
                for r in rows
                if r["bucket"] in ("merged-open", "closed-unarchived")
                and not r["live_worktree"]
            )
            say(f"preview only: --apply would act on {todo} plan(s)")
    failed = [
        o
        for _, o in results
        if o.startswith(("close failed", "archive failed", "closed but"))
    ]
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except SystemExit as exc:
        if isinstance(exc.code, str):
            say(exc.code, err=True)
            sys.exit(1)
        raise
