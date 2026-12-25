"""pr:finish: sanctioned merge, learn review and pr:land for one READY PR.

After `pr:ship` prints READY, the lead repeated the same script: merge with
`gh pr merge N --merge --match-head-commit <sha> [--author-email <owner noreply>]`, record each
learn proposal, record the review, run `pr:land`, then check the main checkout. This does it,
failing closed at each step and skipping the merge when the PR is already MERGED at the same sha.

Everything that can be checked is checked BEFORE the merge: local `HEAD == --sha` and a clean tree,
the learn inputs (pure-local, so they surface before any network gate), the PR head, the required
checks and mergeability (a short bounded re-read while GitHub says UNKNOWN), unaddressed bot
comments, and the OpenAI review disposition for the exact sha. In `--dry-run` a learn, bot-comment
or OpenAI refusal becomes a warning and the run carries on past it, so one dry run can surface all
three kinds of blocker together instead of one at a time. A retry after a partial run
is safe: the merge is skipped when already merged and the
review is not recorded twice for the same `(plan_key, plan_sha256)`.

On a base branch with a merge queue (`isMergeQueueEnabled`) the merge call only enqueues the PR and
omits `--author-email` (GitHub rejects a no-reply address there with a misleading "verified email"
error, issue #812); `pr:finish` then waits on the PR's state-change events for the real merge before
the learn review and `pr:land`.

The merge uses only the form the owner's auto-mode policy allows (never --admin, --auto,
--squash, --rebase or a force push). dcg screens the agent's own command line, so the
`~/.local/bin/dotfiles-sanctioned pr:finish` call is what it sees, not the `gh pr merge` this task runs.

`--proposals` is a JSON array of objects whose keys are the `learn:propose` flags in snake_case
(`dedup_key`, `title`, `summary`, `target_path`, `tier`, `retention_class`, `transcript_step`,
`plan_error_ref`, `transcript_path`, `plan_path`, `proposed_diff`, `proposal_id`, `notes`).

Runs under mise's `python3` (>= 3.11 for tomllib); stdlib only.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import main_checkout_ff

OWNER_EMAIL = "1428022+sortakool@users.noreply.github.com"
# The repository this script runs from: the verified export under `dotfiles-sanctioned`, else the checkout already
# running this code. Every nested task resolves from here (hk step sanctioned-pinned-mise).
TRUSTED_ROOT = Path(__file__).resolve().parents[2]
PROJECT_ROOT = Path("/project")
PROJECT_REGISTRATION = Path("/run/agent-secrets/repo")
FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
# Direct pr:land, the Herdr worker and guest recovery run the same live doctor.
LAND_ENV_KEYS = (
    "HOME",
    "USER",
    "LOGNAME",
    "PATH",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "XDG_CONFIG_HOME",
    "XDG_STATE_HOME",
    "XDG_RUNTIME_DIR",
    "XDG_DATA_HOME",
    "SSH_AUTH_SOCK",
    "MISE_ENV",
    "MISE_DATA_DIR",
    "MISE_CACHE_DIR",
    "CLAUDE_CONFIG_DIR",
    "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE",
    "container",
    "DOTFILES_LOCKSTEP_HOLD",
)
PROPOSAL_KEYS = (
    "dedup_key",
    "title",
    "summary",
    "target_path",
    "tier",
    "retention_class",
    "transcript_step",
    "plan_error_ref",
    "transcript_path",
    "plan_path",
    "proposed_diff",
    "proposal_id",
    "notes",
)
REQUIRED_PROPOSAL_KEYS = (
    "dedup_key",
    "title",
    "summary",
    "target_path",
    "tier",
    "retention_class",
)
PASSING_BUCKETS = ("pass", "skipping")
OPENAI_WORKFLOW = "openai-pr-review.yml"
ADVISORY_HEADING = "## Advisory OpenAI review"
ACTIONS_BOT = "github-actions[bot]"
# The agents GitHub App every guest agent replies as (unix/home/.config/fnox/agents.toml). Exactly this login, never any Bot.
AGENT_APP_LOGIN = "ray-manaloto-agents[bot]"
BLOCKING_SEVERITIES = ("critical", "high", "medium")
# Markdown files the OpenAI workflow still reviews (see `paths:` in openai-pr-review.yml).
REVIEWED_MARKDOWN = ("AGENTS.md", "SKILL.md", "CLAUDE.md", "REVIEW.md")
FINDING_LINE = re.compile(r"^F\d+ \[(critical|high|medium|low)\] (\S.*)$", re.M | re.I)
MIN_OVERRIDE_REASON = 20
MERGEABLE_RETRIES = 4
MERGEABLE_DELAY_S = 2.0


class Fail(Exception):
    """A fail-closed stop with a human message."""


def say(msg: str) -> None:
    sys.stdout.write("pr:finish: " + msg + "\n")
    sys.stdout.flush()


def run(
    argv: list,
    cwd: str | None = None,
    timeout: float | None = None,
    env: dict | None = None,
    echo_stderr: bool = False,
) -> str:
    """Run a read-only or mutating command, return stdout, raise Fail on a non-zero exit or a timeout."""
    env = dict(os.environ, MISE_YES="1") if env is None else env
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise Fail(f"`{' '.join(argv[:4])}` timed out after {timeout}s") from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:600]
        if argv[:5] == mise_run("pr:land") or (
            len(argv) > 1
            and argv[0] == "bash"
            and argv[1].endswith("/tasks/pr/land-after")
        ):
            detail = (proc.stdout + proc.stderr).strip()
        raise Fail(f"`{' '.join(argv[:4])}` exited {proc.returncode}: {detail}")
    if echo_stderr and proc.stderr.strip():
        sys.stderr.write(proc.stderr)
    return proc.stdout


def gh_json(argv: list, timeout: float | None = None):
    out = run(["gh", *argv], timeout=timeout)
    try:
        return json.loads(out)
    except ValueError as exc:
        raise Fail(f"gh {argv[0]} returned non-JSON: {exc}") from None


def json_stream(text: str) -> list:
    """Every top-level JSON value in `text` (gh --paginate prints one array per page)."""
    decoder = json.JSONDecoder()
    values, pos, text = [], 0, text.strip()
    while pos < len(text):
        try:
            value, end = decoder.raw_decode(text, pos)
        except ValueError as exc:
            raise Fail(f"gh api returned non-JSON: {exc}") from None
        values.append(value)
        pos = end
        while pos < len(text) and text[pos].isspace():
            pos += 1
    return values


def gh_pages(endpoint: str) -> list:
    """All items of a paginated list endpoint, flattened."""
    items: list = []
    for page in json_stream(run(["gh", "api", "--paginate", endpoint])):
        items.extend(page if isinstance(page, list) else [page])
    return items


SYNC_REPO = "ray-manaloto/dotfiles-v2"  # the repository whose merges the lock-step receipts prove


def red_sync_gate(args, repo: dict) -> str:
    """Refuse to merge while main's last lock-step sync is red (#939; decision logic in sync_red.py).

    Returns the override line (empty when no override was used) for the durable review notes."""
    if args.base != "main" or repo.get("name") != SYNC_REPO:
        return ""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import sync_red

    allowed, line = sync_red.gate(args.red_sync_run, args.red_sync_reason)
    if not allowed:
        raise Fail(line)
    say(line)
    return line if line.startswith("RED-SYNC OVERRIDE") else ""


def soft_fail(args, msg: str) -> None:
    """Refuse in a real run; in --dry-run print what a real run would refuse and carry on."""
    if not args.dry_run:
        raise Fail(msg)
    say("WARNING (a real run would refuse): " + msg)


def load_proposals(path: str) -> list:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Fail(f"cannot read proposals file {path}: {exc}") from None
    if not isinstance(data, list) or not data:
        raise Fail("proposals file must be a non-empty JSON array of objects")
    for i, item in enumerate(data):
        if not isinstance(item, dict):
            raise Fail(f"proposal {i} is not an object")
        unknown = sorted(set(item) - set(PROPOSAL_KEYS))
        if unknown:
            allowed = ", ".join(PROPOSAL_KEYS)
            raise Fail(f"proposal {i} has unknown keys {unknown} (allowed: {allowed})")
        missing = [
            k
            for k in REQUIRED_PROPOSAL_KEYS
            if not isinstance(item.get(k), str) or not item[k].strip()
        ]
        if missing:
            raise Fail(f"proposal {i} is missing {missing}")
        if not (item.get("transcript_step") or item.get("plan_error_ref")):
            raise Fail(
                f"proposal {i} needs transcript_step or plan_error_ref (learn provenance)"
            )
        for k, v in item.items():
            if not isinstance(v, str):
                raise Fail(f"proposal {i} key {k} must be a string")
            if v.startswith("-"):
                raise Fail(f"proposal {i} key {k} must not start with '-'")
    return data


def mise_run(*args: str) -> list:
    """`mise run` pinned to TRUSTED_ROOT. A task's working directory is the caller's worktree (`[task_config] dir`),
    so a bare nested `mise run` would resolve the task from code the caller can edit."""
    return ["mise", "-C", str(TRUSTED_ROOT), "run", *args]


def propose_argv(item: dict, plan_path: str) -> list:
    argv = mise_run("learn:propose")
    merged = dict(item)
    merged.setdefault("plan_path", plan_path)
    for key in PROPOSAL_KEYS:
        if key in merged:
            argv += ["--" + key.replace("_", "-"), merged[key]]
    return argv


def count_plan_errors(plan_text: str) -> int:
    """Data rows of the `## Errors Encountered` table that carry any text (header and rule rows excluded)."""
    m = re.search(
        r"^##\s+Errors Encountered\s*$(.*?)(?=^##\s|\Z)", plan_text, re.M | re.S
    )
    if not m:
        return 0
    rows = [ln.strip() for ln in m.group(1).splitlines() if ln.strip().startswith("|")]
    count = 0
    for ln in rows[1:]:
        cells = [c.strip() for c in ln.strip("|").split("|")]
        if all(set(c) <= set("-: ") for c in cells):
            continue
        if any(cells):
            count += 1
    return count


def merge_argv(pr: int, repo: str, sha: str, queue: bool = False) -> list:
    """The sanctioned merge. `--author-email` is dropped on a merge-queue branch: `gh` then sends
    `enablePullRequestAutoMerge`, which rejects a no-reply `authorEmail` (issue #812)."""
    argv = [
        "gh",
        "pr",
        "merge",
        str(pr),
        "-R",
        repo,
        "--merge",
        "--match-head-commit",
        sha,
    ]
    if not queue:
        argv += ["--author-email", OWNER_EMAIL]
    return argv


QUEUE_QUERY = (
    "query($o:String!,$n:String!,$p:Int!){repository(owner:$o,name:$n)"
    "{pullRequest(number:$p){isMergeQueueEnabled state merged headRefOid autoMergeRequest{enabledAt} mergeQueueEntry{state}}}}"
)


def queue_state(repo: str, pr: int) -> dict:
    """One read of the PR's queue facts (`gh pr view --json` has no such field): `enabled`, queue `entry` state,
    PR `state`, `merged` and `head`. One query keeps the state and the entry consistent with each other."""
    owner, _, name = repo.partition("/")
    data = gh_json(
        [
            "api",
            "graphql",
            "-f",
            f"query={QUEUE_QUERY}",
            "-f",
            f"o={owner}",
            "-f",
            f"n={name}",
            "-F",
            f"p={pr}",
        ],
        timeout=120,
    )
    node = ((data.get("data") or {}).get("repository") or {}).get("pullRequest")
    if not isinstance(node, dict) or "isMergeQueueEnabled" not in node:
        raise Fail(f"cannot read isMergeQueueEnabled for #{pr}: {str(data)[:200]}")
    return {
        "enabled": bool(node["isMergeQueueEnabled"]),
        "entry": (node.get("mergeQueueEntry") or {}).get("state"),
        # queued: in the queue, or enrolled (auto-merge requested) and waiting on checks to enter it
        "queued": bool(node.get("mergeQueueEntry") or node.get("autoMergeRequest")),
        "state": node.get("state"),
        "merged": bool(node.get("merged")),
        "head": node.get("headRefOid"),
    }


def merge_group_hint(repo: str, pr: int) -> str:
    """The merge_group run for this PR (queue branch `gh-readonly-queue/<base>/pr-<N>-<sha>`), else the list command."""
    generic = f"gh run list -R {repo} --event merge_group --limit 5"
    try:
        runs = gh_json(
            [
                "run",
                "list",
                "-R",
                repo,
                "--event",
                "merge_group",
                "--limit",
                "30",
                "--json",
                "headBranch,url",
            ],
            timeout=60,
        )
    except Fail:
        return f"read the merge_group run: {generic}"
    for r in runs if isinstance(runs, list) else []:
        if f"/pr-{pr}-" in str(r.get("headBranch")):
            return f"read the merge_group run: {r.get('url')}"
    return f"read the merge_group run: {generic}"


VERIFIED_EMAIL_TEXT = "does not have a verified email"
QUEUE_WAIT_TOTAL_S = (
    5400  # the ruleset's check_response_timeout_minutes (60) plus margin
)
QUEUE_ABSENT_REFUSE_S = (
    120  # an OPEN PR with no queue entry this long has left the queue
)
QUEUE_WAIT_SLICE_S = 600  # a dequeue emits no event, so re-read the entry this often


def explain_merge_failure(exc: Fail, queue: bool) -> Fail:
    """GitHub answers a rejected no-reply `authorEmail` with a misleading verified-email error."""
    if VERIFIED_EMAIL_TEXT not in str(exc):
        return exc
    cause = (
        "unexpected: the queue form (no --author-email) was also rejected; report it on issue #812"
        if queue
        else "the owner's no-reply --author-email is rejected on a merge-queue branch"
    )
    return Fail(
        f"{exc}\nreal cause: {cause} (enablePullRequestAutoMerge rejects a no-reply "
        "authorEmail; the account email is fine). Queue branches take "
        "`gh pr merge N --merge --match-head-commit <sha>` without --author-email (issue #812)."
    )


def wait_for_queue_merge(args, repo: str, url: str) -> None:
    """Wait on the PR's state-change events until the queue merges the PR, then confirm `merged`."""
    total = int(os.environ.get("PR_FINISH_QUEUE_WAIT_S", QUEUE_WAIT_TOTAL_S))
    slice_s = int(os.environ.get("PR_FINISH_QUEUE_SLICE_S", QUEUE_WAIT_SLICE_S))
    deadline = time.monotonic() + total
    say(
        f"#{args.pr} is queued; waiting for the merge queue to merge it (events, up to {total}s)"
    )
    seen_entry = False
    absent_since = None  # when an OPEN PR was first seen with no queue entry (the entry can lag the enqueue)
    listen_failures = 0
    first = True
    read_failures = 0
    while True:
        try:
            q = queue_state(repo, args.pr)
            read_failures = 0
        except Fail as exc:  # one slow or failed read must not abort a wait for a PR that stays queued
            read_failures += 1
            if read_failures >= 2:
                raise Fail(
                    f"{exc}. #{args.pr} stays queued; re-run pr:finish once it merges "
                    "(an already queued or merged PR skips the merge call)."
                ) from None
            continue
        if q["merged"] or q["state"] == "MERGED":
            if q["head"] != args.sha:
                raise Fail(
                    f"#{args.pr} merged at {q['head']}, not {args.sha}; learn and land are pending"
                )
            say(f"#{args.pr} merged by the queue")
            return
        if q["state"] != "OPEN":
            raise Fail(
                f"#{args.pr} is {q['state']} after queueing; {merge_group_hint(repo, args.pr)}"
            )
        if q["head"] != args.sha:
            raise Fail(
                f"#{args.pr} head moved to {q['head']} while queued (shipped {args.sha}); "
                "dequeue it with gh pr merge --disable-auto, then re-ship"
            )
        # An auto-merge request alone counts as queued only until the first queue entry is seen; afterwards a
        # missing entry means the PR left the queue (GitHub may keep the request after a failed merge_group run).
        seen_entry = seen_entry or q["entry"] is not None
        in_queue = q["entry"] is not None if seen_entry else q["queued"]
        if in_queue:
            absent_since = None
        elif absent_since is None:
            absent_since = time.monotonic()
        # Refuse only after the entry has been absent for a while (a fast listen exit must not shorten it).
        if (
            absent_since is not None
            and time.monotonic() - absent_since >= QUEUE_ABSENT_REFUSE_S
        ):
            raise Fail(
                f"#{args.pr} left the merge queue unmerged; {merge_group_hint(repo, args.pr)}"
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Fail(
                f"#{args.pr} is still queued after {total}s (it stays queued); learn and land are "
                "pending. Re-run pr:finish once it merges (an already queued or merged PR skips the merge call)."
            )
        # A short first slice and short re-reads while the entry is absent; exit 8 is the slice timeout.
        wait_s = min(
            slice_s, remaining, 60 if first or absent_since is not None else slice_s
        )
        first = False
        proc = subprocess.run(
            [
                "gh",
                "event",
                "listen",
                "--resource",
                url,
                "--event",
                "com.github.pull_request.state.changed.v1",
                "--timeout",
                f"{max(1, int(wait_s))}s",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        if proc.returncode in (0, 8):
            listen_failures = 0
            continue
        listen_failures += 1
        if listen_failures >= 2:
            raise Fail(
                f"`gh event listen` failed twice (exit {proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip()[:300]}. #{args.pr} stays queued; "
                "re-run pr:finish once it merges."
            )


def review_argv(
    plan_key: str,
    plan_sha: str,
    outcome: str,
    errors: int,
    ids: list,
    step: str,
    plan_id: str,
    slug: str,
    notes: str,
    error_refs: list,
    repo_root: str,
) -> list:
    """`plan_key` is the absolute task_plan.md path; it is also passed as --plan-path."""
    argv = [
        *mise_run("learn:record-review"),
        "--plan-key",
        plan_key,
        "--plan-path",
        plan_key,
        "--repo-root",
        repo_root,
        "--plan-sha256",
        plan_sha,
        "--outcome",
        outcome,
        "--error-count",
        str(errors),
        "--survivor-count",
        str(len(ids)),
        "--transcript-step",
        step,
        "--plan-id",
        plan_id,
        "--worktree-slug",
        slug,
    ]
    for pid in ids:
        argv += ["--proposal-id", pid]
    for ref in error_refs:
        argv += ["--plan-error-ref", ref]
    if notes:
        argv += ["--notes", notes]
    return argv


def mark_shipped_argv(proposal_id: str, merge_sha: str, pr: int) -> list:
    return [
        *mise_run("learn:mark"),
        "--proposal-id",
        proposal_id,
        "--status",
        "shipped",
        "--shipped-commit",
        merge_sha,
        "--notes",
        f"shipped by PR #{pr} (pr:finish)",
    ]


# ---------------------------------------------------------------- repo, PR and local preflight


def detect_repo(args) -> dict:
    """The repository from `gh repo view` (the checkout's, or --repo), with its privacy."""
    argv = ["repo", "view"]
    if args.repo:
        argv.append(args.repo)
    info = gh_json([*argv, "--json", "nameWithOwner,isPrivate"])
    name = info.get("nameWithOwner")
    if not isinstance(name, str) or "/" not in name:
        raise Fail(f"gh repo view returned no nameWithOwner: {info}")
    return {"name": name, "private": bool(info.get("isPrivate"))}


def resolve_plan_id(root: str) -> str:
    """Only the worktree pin identifies the plan to close."""
    local = Path(root) / "mise.local.toml"
    try:
        data = tomllib.loads(local.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Fail(f"cannot read PLAN_ID from {local.name}: {exc}") from None
    env = data.get("env")
    pinned = env.get("PLAN_ID") if isinstance(env, dict) else None
    if not isinstance(pinned, str) or not re.fullmatch(
        r"[A-Za-z0-9_][A-Za-z0-9._-]*", pinned
    ):
        raise Fail("mise.local.toml must pin a valid PLAN_ID")
    if os.environ.get("PLAN_ID") not in (None, "", pinned):
        sys.stderr.write(
            f"PLAN_ID {pinned} from the worktree's mise.local.toml (ignoring inherited value)\n"
        )
    return pinned


def local_preflight(args, root: str) -> None:
    """The worktree must be at the READY sha with nothing uncommitted."""
    head = run(["git", "-C", root, "rev-parse", "HEAD"]).strip()
    if head != args.sha:
        soft_fail(
            args,
            f"local HEAD {head} != --sha {args.sha}; commit/push state differs from READY",
        )
    dirty = run(["git", "-C", root, "status", "--porcelain"]).strip()
    if dirty:
        first = dirty.splitlines()[0]
        soft_fail(
            args,
            f"the worktree is not clean ({len(dirty.splitlines())} path(s), e.g. `{first}`)",
        )


def pr_view(args, repo: str) -> dict:
    return gh_json(
        [
            "pr",
            "view",
            str(args.pr),
            "-R",
            repo,
            "--json",
            "state,headRefOid,headRefName,baseRefName,mergeable,mergeStateStatus,mergeCommit,url,isCrossRepository,files,commits,author",
        ]
    )


def check_pr(args, view: dict, repo: str) -> tuple:
    """Verify the PR. Returns (already_merged, view); the view is re-read while mergeable is UNKNOWN."""
    head = view.get("headRefOid", "")
    if head != args.sha:
        raise Fail(
            f"PR head {head} != --sha {args.sha}; the head moved or the sha is wrong"
        )
    state = view.get("state")
    if state == "MERGED":
        verb = "would skip merge" if args.dry_run else "skipping merge"
        say(f"PR #{args.pr} already merged at {head}; {verb}")
        return True, view
    if state != "OPEN":
        raise Fail(f"PR #{args.pr} is {state}, not OPEN")
    upper = args.base != "main"
    checks_argv = [
        "pr",
        "checks",
        str(args.pr),
        "-R",
        repo,
        "--json",
        "name,bucket,state",
    ]
    declared = upper  # judge the checks the repository declares in .shipkit.toml, not GitHub's required set
    try:
        checks = gh_json([*checks_argv, *([] if upper else ["--required"])])
    except Fail as exc:
        # A project repository on the free plan cannot hold rulesets, so GitHub has no required checks for it: its guest
        # PRs are judged on the checks its own .shipkit.toml declares (the stack-parent rule), each must exist and pass.
        if upper or "no required checks reported" not in str(exc):
            raise
        if not (args.guest and guest_module().project_repo(args.guest)):
            raise
        say(
            f"{repo} reports no required checks; judging its .shipkit.toml required_checks"
        )
        checks = gh_json(checks_argv)
        declared = True
    if declared:
        # Stack parents normally have no ruleset. Require the same named CI jobs
        # as pr:ship; GitHub also enforces any protection on the target branch.
        config = run(
            [
                "gh",
                "api",
                "-H",
                "Accept: application/vnd.github.raw+json",
                f"repos/{repo}/contents/.shipkit.toml?ref=main",
            ]
        )
        try:
            required = tomllib.loads(config)["ship"]["required_checks"]
        except (KeyError, TypeError, tomllib.TOMLDecodeError) as exc:
            raise Fail(f"cannot read configured required checks: {exc}") from exc
        if (
            not isinstance(required, list)
            or not required
            or not all(isinstance(name, str) and name for name in required)
        ):
            raise Fail(
                "missing configured required checks (.shipkit.toml [ship] required_checks)"
            )
        checks = [c for c in checks if c.get("name") in required]
        missing = set(required) - {c["name"] for c in checks}
        if missing:
            raise Fail("missing required checks: " + ", ".join(sorted(missing)))
    if not checks:
        raise Fail("no required checks reported; refusing to merge")
    bad = [
        "{}={}".format(c.get("name"), c.get("bucket"))
        for c in checks
        if c.get("bucket") not in (("pass",) if upper else PASSING_BUCKETS)
    ]
    if bad:
        raise Fail("required checks not passing: " + ", ".join(bad))
    say("required checks pass: " + ", ".join(c["name"] for c in checks))
    delay = float(os.environ.get("PR_FINISH_RETRY_DELAY_S", MERGEABLE_DELAY_S))
    for attempt in range(1, MERGEABLE_RETRIES + 1):
        if view.get("mergeable") != "UNKNOWN":
            break
        say(
            f"mergeable is UNKNOWN; re-reading in {delay:g}s "
            f"({attempt}/{MERGEABLE_RETRIES})"
        )
        time.sleep(delay)
        view = pr_view(args, repo)
        if view.get("headRefOid") != args.sha:
            raise Fail(f"PR head moved to {view.get('headRefOid')} while waiting")
        if view.get("baseRefName") != args.base:
            raise Fail("PR base changed while waiting for mergeability")
    if view.get("mergeable") != "MERGEABLE":
        raise Fail(
            "PR is not MERGEABLE (mergeable={}, mergeStateStatus={})".format(
                view.get("mergeable"), view.get("mergeStateStatus")
            )
        )
    return False, view


# ---------------------------------------------------------------- bot comments


def is_bot(comment: dict) -> bool:
    user = comment.get("user") or {}
    return user.get("type") == "Bot"


def is_openai_advisory(comment: dict) -> bool:
    """The OpenAI workflow's own issue comments; the OpenAI gate reads those, not the ack list."""
    body = comment.get("body") or ""
    return (comment.get("user") or {}).get("login") == ACTIONS_BOT and (
        ADVISORY_HEADING in body
        or body.startswith("## Advisory PR review")
        or body.startswith("not reviewed:")
    )


def _posted_after(reply: dict, parent: dict) -> bool:
    """True unless both timestamps are known and the reply is not later (an ISO-8601 UTC string compares in order)."""
    posted, original = reply.get("created_at"), parent.get("created_at")
    return not (posted and original) or posted > original


def pending_bot_comments(issue_comments: list, review_comments: list) -> list:
    """Bot comments on the PR that no human, nor our own agent App, replied to later in the same thread (line comments)
    and that are not OpenAI's own."""
    by_id = {c.get("id"): c for c in review_comments}
    replied = {
        c.get("in_reply_to_id")
        for c in review_comments
        if c.get("in_reply_to_id")
        and (not is_bot(c) or (c.get("user") or {}).get("login") == AGENT_APP_LOGIN)
        and _posted_after(c, by_id.get(c.get("in_reply_to_id"), {}))
    }
    pending = []
    for kind, comments in (("line", review_comments), ("issue", issue_comments)):
        for c in comments:
            if (
                not is_bot(c)
                or is_openai_advisory(c)
                or c.get("id") in replied
                or (c.get("user") or {}).get("login")
                == AGENT_APP_LOGIN  # our own comments are not review findings
            ):
                continue
            pending.append(
                {
                    "id": c.get("id"),
                    "login": (c.get("user") or {}).get("login", "?"),
                    "kind": kind,
                }
            )
    return pending


def parse_ack_ids(values: list) -> set:
    ids = set()
    for value in values:
        for part in re.split(r"[,\s]+", value.strip()):
            if not part:
                continue
            if not part.isdigit():
                raise Fail(f"--ack-comments takes numeric comment ids, got {part!r}")
            ids.add(int(part))
    return ids


def bot_comment_gate(args, issue_comments: list, review_comments: list) -> None:
    pending = pending_bot_comments(issue_comments, review_comments)
    who = (
        " (" + ", ".join(sorted({p["login"] for p in pending})) + ")" if pending else ""
    )
    say(f"unaddressed bot comments on PR #{args.pr}: {len(pending)}{who}")
    acked = parse_ack_ids(args.ack_comments)
    open_ones = [p for p in pending if p["id"] not in acked]
    if acked - {p["id"] for p in pending}:
        say(
            "note: --ack-comments ids not among the unaddressed bot comments: "
            + ", ".join(str(i) for i in sorted(acked - {p["id"] for p in pending}))
        )
    if open_ones:
        listing = ", ".join(f"{p['id']} ({p['login']}, {p['kind']})" for p in open_ones)
        soft_fail(
            args,
            f"{len(open_ones)} bot comment(s) not addressed: {listing}. Fix or reply to "
            "them (reply with `~/.local/bin/dotfiles-sanctioned gh:reply --pr N --comment-id ID --body-file F` "
            "or `--issue N --body-file F`, adding `--repo ray-manaloto/<name>` outside that repository's checkout; "
            "see docs/shipping/pr-finish.md), then re-run with "
            "--ack-comments <id,...> for each one you triaged",
        )
    elif pending:
        say("all unaddressed bot comments acknowledged via --ack-comments")


# ---------------------------------------------------------------- OpenAI review disposition


def openai_ignores(path: str) -> bool:
    """Mirror the workflow's `paths:` filter: docs/** and *.md, except AGENTS.md, SKILL.md, CLAUDE.md and REVIEW.md."""
    if os.path.basename(path) in REVIEWED_MARKDOWN:
        return False
    return path.startswith("docs/") or path.endswith(".md")


def advisory_findings(body: str) -> list:
    return [(m.group(1).lower(), m.group(2)) for m in FINDING_LINE.finditer(body)]


def run_targets_pr(run: dict, pr: int) -> bool:
    """A run listing pull requests must list this one; an empty list (fork/target runs) is kept
    and the artifact name, which carries the PR number, binds it afterwards."""
    prs = run.get("pull_requests") or []
    return not prs or any(p.get("number") == pr for p in prs)


def partial_review(body: str) -> bool:
    if "**Not reviewed:" in body:
        return True
    if "Skipped files (" not in body:
        return False
    sections = re.findall(
        r"^### Skipped files \(([0-9]+)\)\n\n<pre>\n([^<]*)</pre>$", body, re.M
    )
    if len(sections) != 1 or body.count("Skipped files (") != 1:
        return True
    count, entries = sections[0]
    rows = entries.splitlines()
    return (
        str(len(rows)) != count
        or not rows
        or any(not row.endswith(" (generated-or-lockfile)") for row in rows)
    )


def openai_verdict(args, repo: dict, view: dict, issue_comments: list) -> dict:
    """Classify the OpenAI review of the exact --sha.

    kind is one of: skipped, clean, blocking, untriaged, running, failed, missing.
    """
    if view.get("baseRefName", "").startswith("wt/"):
        return {
            "kind": "skipped",
            "detail": "stack parent (trusted review workflow targets main)",
        }
    if repo["private"]:
        return {"kind": "skipped", "detail": "private repository (no patches are sent)"}
    if view.get("isCrossRepository"):
        return {"kind": "skipped", "detail": "fork PR (the workflow declines forks)"}
    # gh pr view spells the workflow's ray-manaloto-mise-upgrade[bot] as an App.
    # Do not dispatch a paid fallback for a deliberately skipped automatic review.
    author = view.get("author") or {}
    if (
        author.get("is_bot") is True
        and author.get("login") == "app/ray-manaloto-mise-upgrade"
    ):
        return {"kind": "skipped", "detail": "mise upgrade worker PR (D61)"}
    paths = [f.get("path", "") for f in view.get("files") or []]
    if paths and len(paths) < 100 and all(openai_ignores(p) for p in paths):
        return {"kind": "skipped", "detail": "docs-only change (workflow paths filter)"}
    if args.guest and guest_module().project_repo(args.guest):
        # The review workflow is dotfiles-v2's; a project repository may not have it (a failed lookup refuses).
        listed = gh_json(
            [
                "workflow",
                "list",
                "-R",
                repo["name"],
                "--all",
                "--limit",
                "1000",
                "--json",
                "path",
            ]
        )
        if f".github/workflows/{OPENAI_WORKFLOW}" not in {
            w.get("path") for w in listed
        }:
            return {
                "kind": "skipped",
                "detail": f"{repo['name']} has no {OPENAI_WORKFLOW} workflow",
            }
    out = gh_json(
        [
            "api",
            f"repos/{repo['name']}/actions/workflows/{OPENAI_WORKFLOW}/runs"
            f"?event=pull_request_target&head_sha={args.sha}&per_page=20",
        ]
    )
    runs = [
        r
        for r in out.get("workflow_runs") or []
        if r.get("head_sha") == args.sha
        and r.get("conclusion") != "skipped"
        and run_targets_pr(r, args.pr)
    ]
    if runs:
        latest = max(
            runs, key=lambda r: r.get("run_started_at") or r.get("created_at", "")
        )
        if latest["status"] != "completed" and not args.dry_run:
            return wait_for_review(args, repo, latest["id"])
        verdict = classify_review_run(args, repo, issue_comments, latest)
        # A run at this exact head that was cancelled was superseded by a newer run in the
        # same per-PR concurrency group (a dispatch); look for that run instead of failing.
        if verdict["kind"] != "missing" and latest.get("conclusion") != "cancelled":
            return verdict
    else:
        verdict = {
            "kind": "missing",
            "detail": f"no {OPENAI_WORKFLOW} run for {args.sha[:12]}",
        }

    # Dispatches execute trusted main, so GitHub's run head_sha is main's
    # commit. Identify the request by PR and requested head instead.
    workflow = f"repos/{repo['name']}/actions/workflows/{OPENAI_WORKFLOW}"
    title = f"OpenAI review PR {args.pr} head {args.sha}"
    endpoint = f"{workflow}/runs?event=workflow_dispatch&branch=main&per_page=100"
    page = 1
    while True:
        candidates = gh_json(["api", f"{endpoint}&page={page}"])["workflow_runs"]
        for candidate in candidates:
            if candidate.get("head_branch") != "main":
                continue
            name = candidate.get("display_title")
            if (
                name in {"Manual OpenAI review", "OpenAI PR review"}
                and candidate.get("conclusion") == "success"
            ):
                # Older and ad hoc dispatches omit expected_head from the title.
                # Only this run's exact PR/head artifact establishes its identity.
                marks = review_marks(args, repo, candidate)
                if marks:
                    return classify_review_run(
                        args, repo, issue_comments, candidate, marks
                    )
            if name == title:
                if candidate["status"] == "completed" or args.dry_run:
                    return classify_review_run(args, repo, issue_comments, candidate)
                return wait_for_review(args, repo, candidate["id"])
        if len(candidates) < 100:
            break
        page += 1

    if args.dry_run or args.skip_openai_review:
        return verdict
    # The run list can lag the dispatch response. Concurrent finishers and
    # retries in this checkout must watch the same run through that window.
    if args.guest and guest_module().project_repo(args.guest):
        # No dotfiles-v2 checkout is involved: the marker lives in the state directory, named by repository.
        git_dir = state_dir() / "review-dispatch"
        git_dir.mkdir(parents=True, exist_ok=True)
        marker = git_dir / f"{repo['name'].replace('/', '-')}-{args.pr}-{args.sha}.run"
    else:
        git_dir = Path(
            run(
                ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"]
            ).strip()
        )
        marker = git_dir / f"pr-review-{args.pr}-{args.sha}.run"
    with marker.open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        saved = handle.read().strip()
        if saved:
            if not saved.isdecimal():
                raise Fail("invalid saved OpenAI review run ID")
            run_id = int(saved)
        else:
            response = gh_json(
                [
                    "api",
                    "-X",
                    "POST",
                    "-H",
                    "X-GitHub-Api-Version: 2026-03-10",
                    f"{workflow}/dispatches",
                    "-f",
                    "ref=main",
                    "-f",
                    f"inputs[pr_number]={args.pr}",
                    "-f",
                    f"inputs[expected_head]={args.sha}",
                ]
            )
            run_id = response.get("workflow_run_id")
            if type(run_id) is not int or run_id <= 0:
                raise Fail("dispatch did not return a review run ID")
            handle.write(str(run_id))
            handle.flush()
    return wait_for_review(args, repo, run_id)


def wait_for_review(args, repo, run_id):
    if type(run_id) is not int or run_id <= 0:
        raise Fail("GitHub returned no valid review run ID")
    say(f"waiting for OpenAI review run {run_id} of {args.sha[:12]}")
    run(
        [
            *mise_run("gh:watch-run"),
            "--repo",
            repo["name"],
            "--run-id",
            str(run_id),
            "--no-exit-status",
        ]
    )
    latest = gh_json(["api", f"repos/{repo['name']}/actions/runs/{run_id}"])
    comments = gh_pages(f"repos/{repo['name']}/issues/{args.pr}/comments")
    return classify_review_run(args, repo, comments, latest)


def review_marks(args, repo, latest):
    artifacts = (
        gh_json(
            ["api", f"repos/{repo['name']}/actions/runs/{latest['id']}/artifacts"]
        ).get("artifacts")
        or []
    )
    suffix = re.compile(
        r"^openai-review-(?:auto|manual)-"
        + str(int(args.pr))
        + r"-.+-"
        + re.escape(args.sha)
        + r"-(ready|empty|untriaged)$"
    )
    return [m.group(1) for a in artifacts if (m := suffix.search(a.get("name", "")))]


def classify_review_run(args, repo, issue_comments, latest, marks=None):
    if latest.get("status") != "completed":
        return {
            "kind": "running",
            "detail": f"run {latest.get('id')} is {latest.get('status')}",
        }
    if latest.get("conclusion") != "success":
        return {
            "kind": "failed",
            "detail": f"run {latest.get('id')} concluded {latest.get('conclusion')}",
        }
    if marks is None:
        marks = review_marks(args, repo, latest)
    advisories = [
        c
        for c in issue_comments
        if (c.get("user") or {}).get("login") == ACTIONS_BOT
        and f"{ADVISORY_HEADING} for #{args.pr}\n" in (c.get("body") or "")
        and f"Head: `{args.sha}`" in (c.get("body") or "")
    ]
    if "untriaged" in marks:
        return {
            "kind": "untriaged",
            "detail": "the review artifact is marked untriaged",
        }
    if advisories:
        body = advisories[-1].get("body") or ""
        found = advisory_findings(body)
        if "See findings.json for the remaining findings" in body:
            return {
                "kind": "untriaged",
                "detail": "the advisory comment is truncated; findings.json holds more",
            }
        if partial_review(body):
            return {
                "kind": "untriaged",
                "detail": "the review skipped some changed files (partial review)",
            }
        if "ready" in marks and not found:
            return {
                "kind": "untriaged",
                "detail": "the artifact reports findings the advisory comment does not show",
            }
        blocking = [
            f"[{sev}] {rest}" for sev, rest in found if sev in BLOCKING_SEVERITIES
        ]
        if blocking:
            return {
                "kind": "blocking",
                "detail": f"{len(blocking)} open critical/high/medium finding(s)",
                "findings": blocking,
            }
        low = len(found)
        return {
            "kind": "clean",
            "detail": "no critical/high/medium findings"
            + (f" ({low} low)" if low else ""),
        }
    if "empty" in marks:
        return {"kind": "clean", "detail": "the review artifact is empty (no findings)"}
    return {
        "kind": "missing",
        "detail": "the run succeeded but no `Advisory OpenAI review` comment names this head",
    }


def openai_policy(args, verdict: dict) -> str:
    """Apply the disposition rules. Returns the note recorded in the learn review, or raises Fail."""
    kind, detail = verdict["kind"], verdict["detail"]
    reason = args.openai_review_reason.strip()
    shown = "; ".join(verdict.get("findings") or [])
    suffix = f": {shown}" if shown else ""
    if kind in ("skipped", "clean"):
        say(f"OpenAI review gate: {kind} ({detail})")
        return f"OpenAI review {kind}: {detail}."
    if kind == "running":
        raise Fail(
            f"OpenAI review is not finished ({detail}); wait for it and re-run, no override exists"
        )
    if kind in ("blocking", "untriaged"):
        if args.allow_openai_findings:
            say(
                f"OpenAI review gate: {kind} ({detail}) ALLOWED by --allow-openai-findings"
            )
            return (
                f"OpenAI review {kind} ({detail}{suffix}) allowed by --allow-openai-findings: "
                f"{reason}."
            )
        raise Fail(
            f"OpenAI review {kind}: {detail}{suffix}. Fix or reject each with evidence, or pass "
            f'--allow-openai-findings --openai-review-reason "<{MIN_OVERRIDE_REASON}+ chars>"'
        )
    # failed or missing
    if args.skip_openai_review:
        say(f"OpenAI review gate: {kind} ({detail}) SKIPPED by --skip-openai-review")
        return f"OpenAI review {kind} ({detail}) skipped by --skip-openai-review: {reason}."
    raise Fail(
        f"OpenAI review {kind}: {detail}. Dispatch it with `~/.local/bin/dotfiles-sanctioned gh:dispatch --workflow "
        f"{OPENAI_WORKFLOW} -f pr_number={args.pr} -f expected_head={args.sha}`, or pass --skip-openai-review "
        f'--openai-review-reason "<{MIN_OVERRIDE_REASON}+ chars>"'
    )


# ---------------------------------------------------------------- learn ledger (read-only checks)


def state_dir() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "agy-learn"


def parse_jsonl(text: str) -> list:
    rows = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def read_jsonl(path: Path) -> list:
    if not path.is_file():
        return []
    return parse_jsonl(path.read_text(encoding="utf-8", errors="replace"))


class GuestLedger:
    """The learn ledger of the guest, read through the transport: `pr:land` runs there and reads that one."""

    def __init__(self, guest, writable: bool) -> None:
        self.guest = guest
        self.writable = writable

    def rows(self, name: str) -> list:
        return parse_jsonl(guest_call(self.guest.ledger_text, name))


def ledger_rows(ledger, name: str) -> list:
    return ledger.rows(name) if ledger else read_jsonl(state_dir() / name)


# Outcomes that are a finished review. Mirrors shipkit's is_done_outcome (src/lib/learn.cpp:27),
# which pr:land uses. A hook-written owing_learn marker, or a row with no outcome, is not a review
# and must not suppress recording one (pr:land then refused: "no post-task-learn review recorded").
DONE_OUTCOMES = frozenset({"proposed", "no_new_proposals", "applied"})


def iso_to_ns(stamp: str) -> int | None:
    """An ISO-8601 instant (gh's `committedDate`) as unix nanoseconds, or None when unparsable."""
    try:
        moment = datetime.fromisoformat(stamp.strip().replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    if moment.tzinfo is None:
        return None
    return int(moment.timestamp()) * 1_000_000_000 + moment.microsecond * 1000


def first_commit_ns(view: dict) -> int | None:
    """The PR's earliest commit time, exactly as shipkit's pr land reads it (min committedDate)."""
    stamps = [
        ns
        for c in view.get("commits") or []
        if isinstance(c, dict)
        and isinstance(c.get("committedDate"), str)
        and (ns := iso_to_ns(c["committedDate"])) is not None
    ]
    return min(stamps) if stamps else None


def review_satisfies_land(
    plan_id: str, slug: str, since_ns: int | None, ledger=None
) -> bool:
    """The predicate of shipkit's has_review_for_land (src/lib/learn.cpp), which pr:land enforces.

    A row counts only with the same plan_id (the slug when plan_id is empty), a finished outcome
    and timestamp_unix_ns at or after the PR's first commit. plan_key and plan_sha256 do not count:
    a row written without --plan-id/--worktree-slug is invisible to pr:land.
    """
    if since_ns is None or not (plan_id or slug):
        return False
    field, want = ("plan_id", plan_id) if plan_id else ("worktree_slug", slug)
    return any(
        r.get(field) == want
        and isinstance(r.get("outcome"), str)
        and r.get("outcome") in DONE_OUTCOMES
        and isinstance(r.get("timestamp_unix_ns"), int)
        and not isinstance(r.get("timestamp_unix_ns"), bool)
        and r["timestamp_unix_ns"] >= since_ns
        for r in ledger_rows(ledger, "reviews.jsonl")
    )


def validate_learn_inputs(
    args, proposals: list, errors: int, plan_key: str, ledger=None
) -> None:
    """Refuse bad learn inputs before the irreversible merge (mirrors the record-review gates)."""
    if Path(plan_key).name != "task_plan.md":
        raise Fail(f"plan file {plan_key} must be a task_plan.md")
    for ref in args.plan_error_ref:
        if len(ref.strip()) < 3 or not re.search(r"[A-Za-z0-9]", ref):
            raise Fail(
                f"--plan-error-ref {ref!r} must be >= 3 chars with a letter or digit"
            )
    if errors and not proposals:
        words = re.findall(r"[A-Za-z]{2,}", args.reason)
        if len(words) < 5 or len({w.lower() for w in words}) < 4:
            raise Fail(
                "the plan logged errors, so --reason must be a substantive explanation "
                "(>= 5 words, >= 4 distinct)"
            )
    if args.closes_proposal:
        known = {r.get("proposal_id") for r in ledger_rows(ledger, "proposals.jsonl")}
        unknown = [p for p in args.closes_proposal if p not in known]
        if unknown:
            raise Fail(
                "--closes-proposal ids not in the learn ledger: " + ", ".join(unknown)
            )
    if ledger is not None:
        if not ledger.writable:
            raise Fail("the guest's learn state dir is not writable")
        return
    directory = state_dir()
    probe = directory if directory.exists() else directory.parent
    if not os.access(probe if probe.exists() else Path.home(), os.W_OK):
        raise Fail(f"the learn state dir {directory} is not writable")


# ---------------------------------------------------------------- guest and main checkout


_GUEST_MODULE = None


def guest_module():
    """pr_finish_guest.py, loaded by path: `python3 -I` keeps this script's directory off sys.path."""
    global _GUEST_MODULE
    if _GUEST_MODULE is None:
        spec = importlib.util.spec_from_file_location(
            "pr_finish_guest", Path(__file__).with_name("pr_finish_guest.py")
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _GUEST_MODULE = module
    return _GUEST_MODULE


def guest_call(fn, *a, **k):
    """A guest read or task; its failure is a refusal."""
    try:
        return fn(*a, **k)
    except guest_module().GuestError as exc:
        raise Fail(str(exc)) from None


def run_step(
    args, argv: list, cwd=None, label: str = "", env=None, echo_stderr: bool = False
) -> str:
    if args.dry_run:
        say(
            "would run: "
            + " ".join(_q(a) for a in argv)
            + (f" (in {cwd})" if cwd else "")
        )
        return ""
    say("running: " + label if label else "running: " + " ".join(argv[:5]))
    return run(argv, cwd=cwd, env=env, echo_stderr=echo_stderr)


def guest_step(args, guest, argv: list, label: str) -> str:
    """A pinned `mise run <task>` (built for the Mac) run in the verified guest worktree instead."""
    prefix = ["mise", "-C", str(TRUSTED_ROOT), "run"]
    if argv[:4] != prefix:
        raise Fail(f"only mise tasks run in a guest, not {argv[:2]}")
    task = argv[4:]
    if args.dry_run:
        say(
            f"would run in guest {guest.name}: mise run "
            + " ".join(_q(a) for a in task)
        )
        return ""
    say(f"running in guest {guest.name}: {label}")
    out = guest_call(guest.run_task, task, in_worktree=task[0] == "pr:land")
    lines = out.strip().splitlines()
    for line in lines if task[0] == "pr:land" else lines[-12:]:
        say(f"  [{guest.name}] {line}")
    return out


def main_root_of_cwd() -> str:
    common = run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"])
    return str(Path(common.strip()).parent)


def main_checkout_preflight(args, main_root: str) -> None:
    """The Mac main checkout must be able to fast-forward after the merge: on main and clean (main_checkout_ff)."""
    reason = main_checkout_ff.refusal(main_root, "main")
    if reason:
        soft_fail(args, reason)
    if args.dry_run:
        say(
            "dry run: not fetching origin/main; the Mac fast-forward is checked against it in a real run"
        )
        return
    failed = main_checkout_ff.fetch(main_root, "main")
    if failed:
        raise Fail(failed)
    reason = main_checkout_ff.refusal(main_root, "main", "refs/remotes/origin/main")
    if reason:
        soft_fail(args, reason)


def refresh_uv(args, main_root: str, env: dict) -> None:
    """Resync main's .venv when uv.lock, pyproject.toml or the Python version changed (bounded, warn-only, as the normal land does)."""
    if args.dry_run:
        say(
            f"would run: mise deps uv (in {main_root}) when `mise deps uv --explain` reports it stale"
        )
        return
    try:
        stale = subprocess.run(
            ["mise", "-C", main_root, "deps", "uv", "--explain"],
            cwd=main_root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
        ).returncode
        if stale != 0:
            run(
                ["mise", "-C", main_root, "deps", "uv"],
                cwd=main_root,
                timeout=300,
                env=env,
            )
            say("main's .venv was stale; synced it (mise deps uv)")
    except (OSError, subprocess.TimeoutExpired, Fail) as exc:
        say(
            f"WARNING: could not verify or sync main's .venv ({exc}); run `mise deps uv` in main"
        )


def finish_main_checkout(args, main_root: str, msha: str) -> int:
    """Fast-forward the Mac main checkout to the fetched origin/main tip, which must hold the merge commit, then run
    the post-land steps `pr:land` runs on the host: apply and check rendered dotfiles, trust, lock-step sync."""
    git = ["git", "-C", main_root, "-c", "core.hooksPath=/dev/null"]
    run_step(
        args,
        [
            *git,
            "fetch",
            "-q",
            "--no-tags",
            "origin",
            "+refs/heads/main:refs/remotes/origin/main",
        ],
        label="fetch origin main",
    )
    tip = "refs/remotes/origin/main"
    if not args.dry_run:
        tip = run([*git, "rev-parse", "refs/remotes/origin/main"]).strip()
        held = subprocess.run(
            [*git, "merge-base", "--is-ancestor", msha, tip],
            stdin=subprocess.DEVNULL,
            capture_output=True,
        )
        if held.returncode != 0:
            raise Fail(f"merge commit {msha} is not on the fetched origin/main {tip}")
    # The fast-forward makes the new min_version live (~/.config/mise resolves into this checkout): move this host's mise
    # binary to it first, or stop before anything changes (#1004 B3).
    run_step(
        args,
        [
            sys.executable,
            "-I",
            "-B",
            str(Path(__file__).resolve().parent / "mise_host_floor.py"),
            "ensure",
            "--repo",
            main_root,
            "--ref",
            tip,
        ],
        label="mise host floor (binary meets the incoming min_version)",
        echo_stderr=True,
    )
    if not args.dry_run:
        # The preflight ran before the gates and the floor step can take minutes: the checkout must still be main and clean
        # immediately before it moves.
        reason = main_checkout_ff.refusal(main_root, "main")
        if reason:
            raise Fail(
                f"the main checkout changed during the finish ({reason}); fast-forward it by hand"
            )
    run_step(
        args,
        [*git, "merge", "--ff-only", tip],
        label="fast-forward the main checkout",
    )
    if not args.dry_run:
        head = run([*git, "rev-parse", "HEAD"]).strip()
        if head != tip:
            raise Fail(
                f"the main checkout is at {head}, not the fetched origin/main {tip} "
                "(unpublished commits on main?); not running the post-land steps"
            )
    clean = {k: os.environ[k] for k in LAND_ENV_KEYS if os.environ.get(k)}
    clean["MISE_YES"] = "1"
    run_step(
        args,
        ["bash", f"{main_root}/tasks/pr/land-dotfiles", "--apply", main_root],
        label="land-dotfiles --apply (re-apply rendered dotfiles)",
        env=clean,
        echo_stderr=True,
    )
    refresh_uv(args, main_root, clean)
    if not args.dry_run:
        try:
            run(
                ["mise", "-C", main_root, "deps", "bun"],
                cwd=main_root,
                env=clean,
                timeout=300,
            )
        except (OSError, Fail) as exc:
            say(
                f"WARNING: could not refresh main's workflow doctor dependencies ({exc})"
            )
    land_output = run_step(
        args,
        ["bash", f"{main_root}/tasks/pr/land-after", main_root],
        label="land-after (host trust, lock-step sync, dotfiles check)",
        env=clean,
        echo_stderr=True,
    )
    sys.stdout.write(land_output)
    if args.dry_run:
        say(
            f"would print the merge sha and `git -C {main_root}` branch/head after land"
        )
        return 0
    cbranch = run(["git", "-C", main_root, "rev-parse", "--abbrev-ref", "HEAD"]).strip()
    say(f"merge sha {msha}; main checkout on {cbranch} at {tip}")
    if cbranch != "main":
        raise Fail(f"main checkout is on {cbranch}, not main")
    return 0


# ---------------------------------------------------------------- main


def main(argv: list) -> int:
    ap = argparse.ArgumentParser(prog="pr:finish")
    ap.add_argument("--pr", type=int, required=True)
    ap.add_argument(
        "--base",
        default="main",
        help="Expected target branch, main or the wt/* stack parent",
    )
    ap.add_argument("--sha", required=True)
    ap.add_argument("--repo", default="")
    ap.add_argument("--proposals")
    ap.add_argument("--no-new-proposals", action="store_true")
    ap.add_argument("--reason", default="")
    ap.add_argument("--plan-error-ref", action="append", default=[])
    ap.add_argument("--closes-proposal", action="append", default=[])
    ap.add_argument("--ack-comments", action="append", default=[])
    ap.add_argument("--allow-openai-findings", action="store_true")
    ap.add_argument("--skip-openai-review", action="store_true")
    ap.add_argument("--openai-review-reason", default="")
    ap.add_argument("--red-sync-run", default="")
    ap.add_argument("--red-sync-reason", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--guest",
        default="",
        help="Where the task worktree lives when the PR was shipped from a guest: vm, ctr-pc, ctr-mac or proj-<repo> (a project container on pc)",
    )
    args = ap.parse_args(argv)
    try:
        return finish(args)
    except Fail as exc:
        sys.stderr.write(f"pr:finish: REFUSED: {exc}\n")
        return 1


ONE_LEARN_INPUT = (
    "pass exactly one of --proposals <file.json> or --no-new-proposals --reason <text>"
)


def validate_args(args) -> list:
    if not FULL_SHA.match(args.sha):
        raise Fail("--sha must be the full 40-char lowercase sha")
    if args.proposals and args.no_new_proposals:
        raise Fail(ONE_LEARN_INPUT)
    if args.no_new_proposals and len(args.reason.strip()) < 40:
        raise Fail("--no-new-proposals needs --reason of at least 40 characters")
    proposals = load_proposals(args.proposals) if args.proposals else []
    for label, val in [("--reason", args.reason.strip())] + [
        ("--plan-error-ref", r.strip()) for r in args.plan_error_ref
    ]:
        if val.startswith("-") or (label == "--plan-error-ref" and not val):
            raise Fail(f"{label} must be non-empty and not start with '-'")
    for pid in args.closes_proposal:
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", pid):
            raise Fail(f"--closes-proposal {pid!r} is not a proposal id")
    parse_ack_ids(args.ack_comments)
    override = args.allow_openai_findings or args.skip_openai_review
    reason = args.openai_review_reason.strip()
    if override and len(reason) < MIN_OVERRIDE_REASON:
        raise Fail(
            f"--allow-openai-findings/--skip-openai-review need --openai-review-reason "
            f"of at least {MIN_OVERRIDE_REASON} characters"
        )
    if reason.startswith("-"):
        raise Fail("--openai-review-reason must not start with '-'")
    if bool(args.red_sync_run) != bool(args.red_sync_reason.strip()):
        raise Fail("--red-sync-run and --red-sync-reason go together")
    return proposals


def local_project() -> str:
    """Identify a project by its mounted registration and Git common directory."""
    if not (PROJECT_ROOT / ".git").is_dir() or Path(main_root_of_cwd()) != PROJECT_ROOT:
        return ""
    if not PROJECT_REGISTRATION.is_file() or PROJECT_REGISTRATION.is_symlink():
        raise Fail("missing or invalid project App lease registration")
    try:
        repo = PROJECT_REGISTRATION.read_text(encoding="utf-8").removesuffix("\n")
    except (OSError, UnicodeError):
        raise Fail("cannot read the project App lease registration") from None
    name = "proj-" + repo.partition("/")[2]
    if not repo or guest_module().project_repo(name) != repo:
        raise Fail("invalid project App lease registration")
    return name


def read_guest(args, proposals: list, local_root: Path | None = None):
    """The task worktree's facts, read through the guest transport and bound to the READY sha.

    Returns (ctx, None) with the verified facts, or (None, exit_code) when the guest already landed and only the Mac
    main checkout was left to finish.
    """
    mod = guest_module()
    project = mod.project_repo(args.guest)
    if project and args.repo and args.repo.lower() != project:
        raise Fail(
            f"guest {args.guest} is the project guest of {project}, not --repo {args.repo}"
        )
    if project:
        args.repo = project  # the guest name designates the repository; the cwd is not consulted
    repo = detect_repo(args)
    view = pr_view(args, repo["name"])
    branch = view.get("headRefName") or ""
    if not branch.startswith("wt/"):
        raise Fail(f"PR #{args.pr} head {branch!r} is not a wt/* task branch")
    main_root = ""
    if not project:
        main_root = main_root_of_cwd()
        origin = run(["git", "-C", main_root, "remote", "get-url", "origin"]).strip()
        if mod.repo_from_url(origin) != repo["name"].lower():
            raise Fail(
                f"the main checkout {main_root} is not a checkout of {repo['name']}; run pr:finish --guest from that repository"
            )
        if args.base == "main":
            main_checkout_preflight(args, main_root)
    guest = guest_call(
        mod.Guest, args.guest, TRUSTED_ROOT, repo["name"], local_root=local_root
    )
    entry = guest_call(guest.discover, branch)
    if local_root:
        caller = run(["git", "rev-parse", "--show-toplevel"]).strip()
        if not entry or entry["worktree"] != caller:
            raise Fail(f"run from the project worktree on {branch}")
    if entry is None:
        msha = (view.get("mergeCommit") or {}).get("oid", "")
        if (
            view.get("state") == "MERGED"
            and view.get("headRefOid") == args.sha
            and FULL_SHA.match(msha)
            and args.base == "main"
            and guest_call(guest.landed, branch, msha)
        ):
            if project:
                say(f"{branch} already landed in guest {args.guest}; nothing is left")
                return None, 0
            say(
                f"{branch} already landed in guest {args.guest}; only the main checkout is left"
            )
            return None, finish_main_checkout(args, main_root, msha)
        raise Fail(
            f"guest {args.guest} has no worktree on {branch}; wrong --guest or --pr, or it was removed before the merge"
        )
    root = entry["worktree"]
    state = guest_call(guest.state, root, branch, args.sha)
    if state["dirty"]:
        soft_fail(
            args,
            f"the guest worktree is not clean (e.g. `{state['dirty'].splitlines()[0]}`)",
        )
    facts = guest_call(
        guest.facts,
        args.sha,
        state["plan_id"],
        # The Stage 1/2 receipts are dotfiles-v2's shipping protocol; a project repository ships under its own gates.
        view.get("state") != "MERGED" and not project,
        args.base,
    )
    if facts["plan"] is None:
        raise Fail(
            f"plan file .planning/{state['plan_id']}/task_plan.md not found in guest {args.guest}"
        )
    needed = [*mod.REQUIRED_TASKS]
    if proposals:
        needed.append("learn:propose")
    if args.closes_proposal:
        needed.append("learn:mark")
    missing = [t for t in needed if t not in facts["tasks"]]
    if missing:
        soft_fail(
            args,
            f"guest {args.guest} has no mise task {', '.join(missing)}; the merge would strand the learn and land steps",
        )
    if project and not facts["wt_land"]:
        soft_fail(
            args,
            f"guest {args.guest}'s worktree has no mise task pr:land, which a project guest runs from the worktree after the merge",
        )
    if facts["main_ahead"]:
        soft_fail(
            args,
            f"guest {args.guest}'s main has commits its origin/main lacks; pr:land there could not fast-forward it",
        )
    if facts["main_branch"] != "main" or facts["main_dirty"]:
        soft_fail(
            args,
            f"guest {args.guest}'s main checkout is on {facts['main_branch']!r}"
            + (" with tracked changes" if facts["main_dirty"] else "")
            + "; pr:land there would refuse after the merge",
        )
    if not facts["gh_auth"]:
        soft_fail(
            args,
            f"guest {args.guest} cannot authenticate gh, so shipkit pr land cannot verify the merge there",
        )
    if not facts["shipkit"]:
        soft_fail(
            args, f"guest {args.guest} has no shipkit, so pr:land cannot run there"
        )
    ledger = GuestLedger(guest, facts["writable"])
    # A ledger that exists but cannot be read is found now, not after the merge.
    for name in ("reviews.jsonl", "proposals.jsonl"):
        ledger.rows(name)
    return {
        "guest": guest,
        "repo": repo,
        "view": view,
        "root": root,
        "branch": branch,
        "plan_id": state["plan_id"],
        "plan_bytes": facts["plan"],
        "receipt": facts["receipt"],
        "no_ai": facts["no_ai"],
        "ledger": ledger,
        "main_root": main_root,
    }, None


class LandClaimed(Fail):
    """Another local finisher already holds this PR's claim."""


def land_journal_path(pr: int) -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state / "dotfiles-v2/land" / f"{pr}.json"


@contextlib.contextmanager
def land_claim(root: Path, pr: int | None, *, watcher: bool = False):
    """Exclude duplicate lands and keep the watcher out while any local finish uses main.

    A Herdr worker holds its own per-PR journal lock and passes None to share the
    checkout lock with its caller. The worker can outlive that caller.
    """
    common = run(
        [
            "git",
            "-C",
            str(root),
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
        ]
    ).rstrip("\n")
    # Distinct lead finishes can queue together. Only the watcher requires exclusive
    # access to main. Keep the lock inodes, so a waiter cannot race an unlink.
    claims = [(str(pr), fcntl.LOCK_EX)] if pr is not None else []
    claims.append(("main", fcntl.LOCK_EX if watcher else fcntl.LOCK_SH))
    with contextlib.ExitStack() as stack:
        locks = []
        for key, mode in claims:
            path = Path(common) / f"dotfiles-land-{key}.lock"
            target = "main" if key == "main" else f"#{pr}"
            try:
                fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                handle = stack.enter_context(os.fdopen(fd, "r+b"))
                # A detached worker may be the only remaining owner of the
                # handoff. Wait for a watcher on another PR before resuming.
                fcntl.flock(handle, mode if pr is None else mode | fcntl.LOCK_NB)
            except BlockingIOError:
                raise LandClaimed(
                    f"another finisher or sync:watch already claimed {target}"
                ) from None
            except OSError as exc:
                raise Fail(f"cannot claim land for {target}: {exc.strerror}") from None
            locks.append(fd)
        yield tuple(locks)


def finish(args) -> int:
    proposals = validate_args(args)
    # Select the repository before consulting the dotfiles-only handoff journal.
    local = "" if args.guest else local_project()
    if local:
        args.guest = local
    # A dotfiles guest finish updates this checkout too, including on resume.
    if (
        args.dry_run
        or args.base != "main"
        or (args.guest and guest_module().project_repo(args.guest))
    ):
        return _finish(args, proposals, local)
    # Claim before the merge can become visible, including the queue wait and ledger writes.
    # The Herdr handoff worker uses its own journal lock and must never wait on its caller.
    with land_claim(Path.cwd(), args.pr):
        # A worker writes its journal before it can outlive the original
        # finisher's PR claim. A retry must not launch another land beside it.
        try:
            land_journal_path(args.pr).lstat()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise Fail(
                f"cannot check Herdr handoff for #{args.pr}: {exc.strerror}"
            ) from None
        else:
            raise LandClaimed(
                f"existing Herdr handoff for #{args.pr}. Check its status and use pr:land --resume {args.pr} from main."
            )
        return _finish(args, proposals)


def _finish(args, proposals: list, local: str = "") -> int:
    guest = ledger = receipt = None
    repo: dict = {}
    view: dict = {}
    if args.guest:
        ctx, done = read_guest(args, proposals, PROJECT_ROOT if local else None)
        if ctx is None:
            return done
        guest, ledger, repo, view = (
            ctx["guest"],
            ctx["ledger"],
            ctx["repo"],
            ctx["view"],
        )
        root, plan_id, branch = ctx["root"], ctx["plan_id"], ctx["branch"]
        plan_bytes, receipt, main_root = (
            ctx["plan_bytes"],
            ctx["receipt"],
            ctx["main_root"],
        )
        plan_key = f"{root}/.planning/{plan_id}/task_plan.md"
        no_ai = ctx["no_ai"]
    else:
        root = run(["git", "rev-parse", "--show-toplevel"]).strip()
        plan_id = resolve_plan_id(root)
        branch = run(["git", "-C", root, "rev-parse", "--abbrev-ref", "HEAD"]).strip()
        if not branch.startswith("wt/"):
            raise Fail(f"run from a wt/* task worktree (on {branch})")
    slug = branch[len("wt/") :]
    if args.base != "main" and (not args.base.startswith("wt/") or args.base == branch):
        raise Fail("--base must name main or a distinct wt/* stack parent")
    if not guest:
        local_preflight(args, root)
        plan_rel = f".planning/{plan_id}/task_plan.md"
        plan_file = Path(root) / plan_rel
        if not plan_file.is_file():
            raise Fail(f"plan file {plan_rel} not found")
        plan_key = str(plan_file.resolve())
        plan_bytes = plan_file.read_bytes()
        common = run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"])
        main_root = str(Path(common.strip()).parent)
        waived = Path(common.strip()) / f"prepush-review/no-ai-{args.sha}.json"
        no_ai = waived.read_text(encoding="utf-8") if waived.exists() else ""
    plan_sha = hashlib.sha256(plan_bytes).hexdigest()
    errors = count_plan_errors(plan_bytes.decode("utf-8", "replace"))
    # The owner's `pr:ship --no-ai` record of exactly this commit: no OpenAI gate, and no learn review unless one is passed.
    try:
        waiver = json.loads(no_ai) if no_ai else {"commit": "", "reason": ""}
        no_ai = waiver["reason"] if waiver["commit"] == args.sha else ""
    except (ValueError, LookupError, TypeError):
        raise Fail(
            f"unreadable --no-ai record prepush-review/no-ai-{args.sha}.json: run the same pr:ship again"
        ) from None
    skip_learn = bool(no_ai) and not (args.proposals or args.no_new_proposals)
    if skip_learn:
        errors = 0
        say(f"not reviewed (pr:ship --no-ai): {no_ai}")
    elif not (args.proposals or args.no_new_proposals):
        raise Fail(ONE_LEARN_INPUT)
    # Learn-input validation is pure-local (plan text, flags, ledger reads):
    # run it here, before any network gate, so a bad --reason/--plan-error-ref
    # surfaces immediately instead of after a bot/OpenAI cycle. In --dry-run
    # soft_fail turns each refusal into a warning and the run carries on, so
    # one dry run can surface a learn, bot-comment and OpenAI refusal together
    # instead of one bot/OpenAI cycle at a time.
    try:
        if errors and not proposals and len(args.plan_error_ref) == 0:
            raise Fail(
                f"the plan logged {errors} error(s); a no_new_proposals review needs --plan-error-ref"
            )
        validate_learn_inputs(args, proposals, errors, plan_key, ledger)
    except Fail as exc:
        soft_fail(args, str(exc))
    if not guest:
        repo = detect_repo(args)
        view = pr_view(args, repo["name"])
    if args.base != "main" and view.get("isCrossRepository") is not False:
        raise Fail("a stack layer must belong to the same repository as its parent")
    if view.get("headRefName") != branch or view.get("baseRefName") != args.base:
        msg = (
            f"PR #{args.pr} is {view.get('headRefName')} -> {view.get('baseRefName')}, "
            f"not {branch} -> {args.base}; wrong --pr for this worktree"
        )
        if not args.dry_run:
            raise Fail(msg)
        say("WARNING (a real run would refuse): " + msg)
    merged, view = check_pr(args, view, repo["name"])
    openai_note = ""
    override_note = ""
    if first_commit_ns(view) is None:
        msg = (
            f"PR #{args.pr} has no usable commit timestamp, so pr:land's review window "
            "cannot be computed; refusing before any merge or ledger write"
        )
        if not args.dry_run:
            raise Fail(msg)
        say("WARNING (a real run would refuse): " + msg)
    if not merged:
        try:
            override_note = red_sync_gate(args, repo)
        except Fail as exc:
            soft_fail(args, str(exc))
        try:
            if guest and guest_module().project_repo(args.guest):
                say(
                    f"{repo['name']} ships under its own gates: no dotfiles-v2 Stage 1/2 merge receipt is required"
                )
            elif guest:
                if receipt is None or receipt:
                    raise Fail(receipt or "the guest merge-receipt check did not run")
            else:
                run(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        str(Path(__file__).with_name("pr_ship_receipts.py")),
                        "--repo",
                        root,
                        "--merge-receipt",
                        args.sha,
                        "--base",
                        args.base,
                    ]
                )
        except Fail as exc:
            soft_fail(args, str(exc))
        issue_comments = gh_pages(f"repos/{repo['name']}/issues/{args.pr}/comments")
        review_comments = gh_pages(f"repos/{repo['name']}/pulls/{args.pr}/comments")
        bot_comment_gate(args, issue_comments, review_comments)
        # Who reviewed before the push, and what they left open. Only our own comments: the PR is public.
        said = [
            c["body"].partition("\n")[2]
            for c in issue_comments
            if (c["body"] or "").startswith(f"<!-- pr-review:{args.sha} -->")
            and (
                c["user"]["login"] == AGENT_APP_LOGIN
                or c.get("author_association") in ("OWNER", "MEMBER", "COLLABORATOR")
            )
        ]
        say(said[-1] if said else "WARN: the PR does not say who reviewed this commit")
        note = f"(`pr:ship --no-ai`, commit {args.sha})"
        if no_ai and not any(note in (c["body"] or "") for c in issue_comments):
            soft_fail(
                args,
                "the PR does not say that this commit was not reviewed; run the same pr:ship --no-ai again",
            )
        verdict = (
            {
                "kind": "skipped",
                "detail": f"pr:ship --no-ai: {no_ai}",
                # Never waited for and never blocking, but what the workflow already found is shown.
                "findings": [
                    f"[{severity}] {where}"
                    for c in issue_comments
                    if is_openai_advisory(c) and args.sha in c["body"]
                    for severity, where in advisory_findings(c["body"])
                ],
            }
            if no_ai
            else openai_verdict(args, repo, view, issue_comments)
        )
        say(
            f"OpenAI review verdict for {args.sha[:12]}: {verdict['kind']} - {verdict['detail']}"
        )
        for finding in verdict.get("findings") or []:
            say("  " + finding)
        try:
            openai_note = openai_policy(args, verdict)
        except Fail as exc:
            soft_fail(args, str(exc))
            openai_note = (
                f"OpenAI review {verdict['kind']} (dry-run): {verdict['detail']}."
            )

    def step(argv: list, cwd: str | None = None, label: str = "") -> str:
        if guest and argv[:2] == ["mise", "-C"]:
            return guest_step(args, guest, argv, label or " ".join(argv[4:7]))
        if label == "pr:land":
            env = dict(
                os.environ, MISE_YES="1", PLAN_ID=plan_id, SHIPKIT_PLAN_ID=plan_id
            )
            out = run_step(args, argv, cwd=cwd, label=label, env=env, echo_stderr=True)
            sys.stdout.write(out)
            return out
        return run_step(args, argv, cwd=cwd, label=label)

    if not merged:
        if args.base != "main":
            # REST exposes native stack membership and the current target in one read.
            current = gh_json(["api", f"repos/{repo['name']}/pulls/{args.pr}"])
            if current.get("stack") is not None:
                raise Fail(
                    "linked upper PR: a native stack merge includes lower PRs. "
                    "Coordinate gh stack unstack with the stack owner, confirm the "
                    "parent and re-ship each standalone PR before finishing."
                )
            if (
                current.get("state") != "open"
                or (current.get("base") or {}).get("ref") != args.base
                or (current.get("head") or {}).get("sha") != args.sha
            ):
                raise Fail("upper PR head, base or state changed before merge; re-ship")
        queue = queue_state(repo["name"], args.pr)
        if queue["enabled"] and queue["queued"] and queue["head"] != args.sha:
            raise Fail(
                f"#{args.pr} is queued at {queue['head']}, not the shipped {args.sha}; "
                "dequeue it (gh pr merge --disable-auto) and re-ship"
            )
        if queue["enabled"] and queue["queued"]:
            say(
                f"#{args.pr} is already in the merge queue; "
                + ("would skip" if args.dry_run else "skipping")
                + " the merge call"
            )
        else:
            if guest and not args.dry_run:
                # The gates took minutes: the guest worktree must still be exactly what was verified.
                recheck = guest_call(guest.state, root, branch, args.sha)
                if recheck["dirty"]:
                    raise Fail(
                        "the guest worktree changed while the gates ran; nothing was merged, re-run pr:finish"
                    )
            try:  # the bot and review gates took minutes: read the receipts again right before the merge request
                override_note = red_sync_gate(args, repo) or override_note
            except Fail as exc:
                soft_fail(args, str(exc))
            try:
                step(
                    merge_argv(args.pr, repo["name"], args.sha, queue["enabled"]),
                    label=f"sanctioned merge of #{args.pr}"
                    + (" (merge queue: no --author-email)" if queue["enabled"] else ""),
                )
            except Fail as exc:
                raise explain_merge_failure(exc, queue["enabled"]) from None
        if queue["enabled"] and args.dry_run:
            say("would wait for the merge queue to merge the PR (state-change events)")
        elif queue["enabled"]:
            wait_for_queue_merge(args, repo["name"], view["url"])
        if args.base != "main" and not args.dry_run:
            result = pr_view(args, repo["name"])
            if (
                result.get("state") != "MERGED"
                or result.get("headRefOid") != args.sha
                or result.get("baseRefName") != args.base
            ):
                raise Fail(
                    f"cannot confirm the merge of {args.sha} into {args.base}; learn and land are pending"
                )

    since_ns = first_commit_ns(view)
    recorded = review_satisfies_land(plan_id, slug, since_ns, ledger)
    ids = []
    for item in proposals:
        out = step(
            propose_argv(item, plan_key),
            cwd=root,
            label="learn:propose " + item["dedup_key"],
        )
        if args.dry_run:
            ids.append(item.get("proposal_id", "<proposal-id>"))
            continue
        pid = find_proposal_id(out)
        if not pid:
            raise Fail(f"learn:propose for {item['dedup_key']} printed no proposal_id")
        ids.append(pid)
    if skip_learn:
        say("no learn review is recorded for a commit shipped with --no-ai")
    elif recorded:
        say(
            "a pr:land-satisfying review (plan_id, done outcome, since the first commit) "
            "is already recorded; not recording twice"
        )
    else:
        outcome = "proposed" if proposals else "no_new_proposals"
        tail = ": " + args.reason.strip() if args.reason else ""
        step_text = f"pr:finish #{args.pr} ({args.sha[:7]}){tail}"
        notes = " ".join(
            p for p in (args.reason.strip(), openai_note, override_note) if p
        )
        step(
            review_argv(
                plan_key,
                plan_sha,
                outcome,
                errors,
                ids,
                step_text,
                plan_id,
                slug,
                notes,
                args.plan_error_ref,
                root,
            ),
            cwd=root,
            label=f"learn:record-review ({outcome})",
        )
        if (
            not args.dry_run
            and since_ns is not None
            and not review_satisfies_land(plan_id, slug, since_ns, ledger)
        ):
            raise Fail(
                f"learn:record-review ran, but no review for PLAN_ID {plan_id} would satisfy "
                f"pr:land (needs plan_id {plan_id}, a done outcome, timestamp since the "
                f"first commit of #{args.pr}); not calling pr:land. The PR is already merged."
            )
    if args.closes_proposal:
        msha = "<merge-sha>"
        if not args.dry_run:
            fresh = gh_json(
                [
                    "pr",
                    "view",
                    str(args.pr),
                    "-R",
                    repo["name"],
                    "--json",
                    "mergeCommit",
                ]
            )
            msha = (fresh.get("mergeCommit") or {}).get("oid", "")
            if not FULL_SHA.match(msha):
                raise Fail(
                    "the merge commit is not readable yet; the PR is merged, so re-run "
                    "pr:finish to finish the learn and land steps"
                )
        for pid in args.closes_proposal:
            step(
                mark_shipped_argv(pid, msha, args.pr),
                cwd=root,
                label=f"learn:mark {pid} shipped",
            )
    if args.base != "main":
        say(f"Stack parent {args.base}; pr:land deferred until the stack reaches main.")
        return 0
    land_error = None
    if local and not args.dry_run:
        # Project land removes the caller's worktree. Keep a valid cwd for the final gh read.
        os.chdir(PROJECT_ROOT)
    try:
        land = mise_run("pr:land", "--pr", str(args.pr))
        land += ["--skip-learn-check"] if skip_learn else []
        step(land, cwd=root, label="pr:land")
    except Fail as exc:
        if not guest:
            raise
        # Only proceed if the independent checks below confirm the guest already landed.
        sys.stderr.write(f"{exc}\n")
        land_error = exc

    if guest:
        msha = ""
        if not args.dry_run:
            final = gh_json(
                [
                    "pr",
                    "view",
                    str(args.pr),
                    "-R",
                    repo["name"],
                    "--json",
                    "state,mergeCommit",
                ]
            )
            msha = (final.get("mergeCommit") or {}).get("oid", "")
            if final.get("state") != "MERGED" or not FULL_SHA.match(msha):
                raise Fail(f"PR #{args.pr} is {final.get('state')} after merge")
            if not guest_call(guest.landed, branch, msha):
                raise Fail(
                    f"pr:land ran in guest {args.guest} but {branch} remains or {msha} is not on its main; "
                    "re-run pr:finish after fixing the guest"
                )
        # A project guest has no dotfiles main checkout here: its own pr:land fast-forwarded its main and ran its hooks.
        result = (
            0
            if guest_module().project_repo(args.guest)
            else finish_main_checkout(args, main_root, msha)
        )
        if land_error:
            raise Fail(
                "guest land reported failure after the merge; see full output above"
            )
        return result

    # The worktree is gone after a real land; read everything from the main checkout.
    if args.dry_run:
        say(
            f"would print the merge sha and `git -C {main_root}` branch/head after land"
        )
        return 0
    os.chdir(main_root)  # the worktree is gone after land
    final = gh_json(
        ["pr", "view", str(args.pr), "-R", repo["name"], "--json", "state,mergeCommit"]
    )
    if final.get("state") != "MERGED":
        raise Fail(f"PR #{args.pr} is {final.get('state')} after merge")
    msha = (final.get("mergeCommit") or {}).get("oid", "")
    cbranch = run(["git", "-C", main_root, "rev-parse", "--abbrev-ref", "HEAD"]).strip()
    chead = run(["git", "-C", main_root, "rev-parse", "HEAD"]).strip()
    say(f"merge sha {msha}; main checkout on {cbranch} at {chead}")
    if msha:
        ancestor = subprocess.run(
            ["git", "-C", main_root, "merge-base", "--is-ancestor", msha, chead],
            stdin=subprocess.DEVNULL,
            capture_output=True,
        )
        if ancestor.returncode != 0:
            raise Fail(
                f"merge commit {msha} is not an ancestor of the main checkout head"
            )
    if cbranch != "main":
        raise Fail(f"main checkout is on {cbranch}, not main")
    return 0


def find_proposal_id(out: str):
    """The proposal id from learn:propose output: parsed JSON first, the first `proposal_id` field otherwise."""
    try:
        stack = [json.loads(out)]
    except ValueError:
        stack = []
    while stack:
        node = stack.pop(0)
        if isinstance(node, dict):
            if isinstance(node.get("proposal_id"), str):
                return node["proposal_id"]
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    m = re.search(r'"proposal_id"\s*:\s*"([^"]+)"', out)
    return m.group(1) if m else ""


def _q(arg: str) -> str:
    return (
        arg
        if re.match(r"^[\w@%+=:,./-]+$", arg)
        else "'" + arg.replace("'", "'\\''") + "'"
    )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
