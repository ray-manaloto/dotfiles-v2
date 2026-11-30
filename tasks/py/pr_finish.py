"""pr:finish: sanctioned merge, learn review and pr:land for one READY PR.

After `pr:ship` prints READY, the lead repeated the same script: merge with
`gh pr merge N --merge --match-head-commit <sha> --author-email <owner noreply>`, record each
learn proposal, record the review, run `pr:land`, then check the main checkout. This does it,
failing closed at each step and skipping the merge when the PR is already MERGED at the same sha.

The merge uses only the form the owner's auto-mode policy allows (never --admin, --auto,
--squash, --rebase or a force push). dcg screens the agent's own command line, so the
`mise run pr:finish` call is what it sees, not the `gh pr merge` this task runs.

`--proposals` is a JSON array of objects whose keys are the `learn:propose` flags in snake_case
(`dedup_key`, `title`, `summary`, `target_path`, `tier`, `retention_class`, `transcript_step`,
`plan_error_ref`, `transcript_path`, `plan_path`, `proposed_diff`, `proposal_id`, `notes`).

Runs under /usr/bin/python3 3.9 (py39-compat); stdlib only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

OWNER_EMAIL = "1428022+sortakool@users.noreply.github.com"
DEFAULT_REPO = "ray-manaloto/dotfiles-v2"
FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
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


class Fail(Exception):
    """A fail-closed stop with a human message."""


def say(msg: str) -> None:
    sys.stdout.write("pr:finish: " + msg + "\n")
    sys.stdout.flush()


def run(argv: list, cwd: str | None = None) -> str:
    """Run a read-only or mutating command, return stdout, raise Fail on a non-zero exit."""
    env = dict(os.environ, MISE_YES="1")
    proc = subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:600]
        raise Fail(f"`{' '.join(argv[:4])}` exited {proc.returncode}: {detail}")
    return proc.stdout


def gh_json(argv: list):
    out = run(["gh", *argv])
    try:
        return json.loads(out)
    except ValueError as exc:
        raise Fail(f"gh {argv[0]} returned non-JSON: {exc}") from None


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


def propose_argv(item: dict, plan_path: str) -> list:
    argv = ["mise", "run", "learn:propose"]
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


def merge_argv(pr: int, repo: str, sha: str) -> list:
    return [
        "gh",
        "pr",
        "merge",
        str(pr),
        "-R",
        repo,
        "--merge",
        "--match-head-commit",
        sha,
        "--author-email",
        OWNER_EMAIL,
    ]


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
) -> list:
    argv = [
        "mise",
        "run",
        "learn:record-review",
        "--plan-key",
        plan_key,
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


def check_pr(args, view: dict) -> bool:
    """Verify the PR. Returns True when it is already merged (merge skipped)."""
    head = view.get("headRefOid", "")
    if head != args.sha:
        raise Fail(
            f"PR head {head} != --sha {args.sha}; the head moved or the sha is wrong"
        )
    state = view.get("state")
    if state == "MERGED":
        verb = "would skip merge" if args.dry_run else "skipping merge"
        say(f"PR #{args.pr} already merged at {head}; {verb}")
        return True
    if state != "OPEN":
        raise Fail(f"PR #{args.pr} is {state}, not OPEN")
    checks = gh_json(
        [
            "pr",
            "checks",
            str(args.pr),
            "-R",
            args.repo,
            "--required",
            "--json",
            "name,bucket,state",
        ]
    )
    if not checks:
        raise Fail("no required checks reported; refusing to merge")
    bad = [
        "{}={}".format(c.get("name"), c.get("bucket"))
        for c in checks
        if c.get("bucket") not in PASSING_BUCKETS
    ]
    if bad:
        raise Fail("required checks not passing: " + ", ".join(bad))
    say("required checks pass: " + ", ".join(c["name"] for c in checks))
    if view.get("mergeable") != "MERGEABLE":
        raise Fail(
            "PR is not MERGEABLE (mergeable={}, mergeStateStatus={})".format(
                view.get("mergeable"), view.get("mergeStateStatus")
            )
        )
    return False


def bot_comment_count(args) -> int:
    out = run(
        [
            "gh",
            "api",
            "--paginate",
            f"repos/{args.repo}/pulls/{args.pr}/comments",
            "--jq",
            '.[] | select(.user.type=="Bot") | .user.login',
        ]
    )
    logins = [ln for ln in out.splitlines() if ln.strip()]
    who = f" ({', '.join(sorted(set(logins)))})" if logins else ""
    say(f"bot line comments on PR #{args.pr}: {len(logins)}{who}")
    return len(logins)


def main(argv: list) -> int:
    ap = argparse.ArgumentParser(prog="pr:finish")
    ap.add_argument("--pr", type=int, required=True)
    ap.add_argument("--sha", required=True)
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--proposals")
    ap.add_argument("--no-new-proposals", action="store_true")
    ap.add_argument("--reason", default="")
    ap.add_argument("--plan-error-ref", action="append", default=[])
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    try:
        return finish(args)
    except Fail as exc:
        sys.stderr.write(f"pr:finish: REFUSED: {exc}\n")
        return 1


def finish(args) -> int:
    if not FULL_SHA.match(args.sha):
        raise Fail("--sha must be the full 40-char lowercase sha")
    if bool(args.proposals) == bool(args.no_new_proposals):
        raise Fail(
            "pass exactly one of --proposals <file.json> or --no-new-proposals --reason <text>"
        )
    if args.no_new_proposals and len(args.reason.strip()) < 40:
        raise Fail("--no-new-proposals needs --reason of at least 40 characters")
    proposals = load_proposals(args.proposals) if args.proposals else []
    for label, val in [("--reason", args.reason.strip())] + [
        ("--plan-error-ref", r.strip()) for r in args.plan_error_ref
    ]:
        if val.startswith("-") or (label == "--plan-error-ref" and not val):
            raise Fail(f"{label} must be non-empty and not start with '-'")

    plan_id = os.environ.get("PLAN_ID", "")
    if not plan_id:
        raise Fail(
            "PLAN_ID is not set; run from the task worktree (mise.local.toml pins it)"
        )
    root = run(["git", "rev-parse", "--show-toplevel"]).strip()
    branch = run(["git", "-C", root, "rev-parse", "--abbrev-ref", "HEAD"]).strip()
    if not branch.startswith("wt/"):
        raise Fail(f"run from a wt/* task worktree (on {branch})")
    slug = branch[len("wt/") :]
    plan_key = f".planning/{plan_id}/task_plan.md"
    plan_file = Path(root) / plan_key
    if not plan_file.is_file():
        raise Fail(f"plan file {plan_key} not found")
    plan_bytes = plan_file.read_bytes()
    plan_sha = hashlib.sha256(plan_bytes).hexdigest()
    errors = count_plan_errors(plan_bytes.decode("utf-8", "replace"))
    if errors and not proposals and len(args.plan_error_ref) == 0:
        raise Fail(
            f"the plan logged {errors} error(s); a no_new_proposals review needs --plan-error-ref"
        )
    main_root = str(
        Path(
            run(
                [
                    "git",
                    "-C",
                    root,
                    "rev-parse",
                    "--path-format=absolute",
                    "--git-common-dir",
                ]
            ).strip()
        ).parent
    )

    view = gh_json(
        [
            "pr",
            "view",
            str(args.pr),
            "-R",
            args.repo,
            "--json",
            "state,headRefOid,headRefName,baseRefName,mergeable,mergeStateStatus,mergeCommit,url",
        ]
    )
    if view.get("headRefName") != branch or view.get("baseRefName") != "main":
        msg = (
            f"PR #{args.pr} is {view.get('headRefName')} -> {view.get('baseRefName')}, "
            f"not {branch} -> main; wrong --pr for this worktree"
        )
        if not args.dry_run:
            raise Fail(msg)
        say("WARNING (a real run would refuse): " + msg)
    merged = check_pr(args, view)
    bot_comment_count(args)

    def step(argv: list, cwd: str | None = None, label: str = "") -> str:
        if args.dry_run:
            say(
                "would run: "
                + " ".join(_q(a) for a in argv)
                + (f" (in {cwd})" if cwd else "")
            )
            return ""
        say("running: " + label if label else "running: " + " ".join(argv[:4]))
        return run(argv, cwd=cwd)

    if not merged:
        step(
            merge_argv(args.pr, args.repo, args.sha),
            label=f"sanctioned merge of #{args.pr}",
        )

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
    outcome = "proposed" if proposals else "no_new_proposals"
    tail = ": " + args.reason.strip() if args.reason else ""
    step_text = f"pr:finish #{args.pr} ({args.sha[:7]}){tail}"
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
            args.reason.strip(),
            args.plan_error_ref,
        ),
        cwd=root,
        label=f"learn:record-review ({outcome})",
    )
    step(["mise", "run", "pr:land", "--pr", str(args.pr)], cwd=root, label="pr:land")

    # The worktree is gone after a real land; read everything from the main checkout.
    if args.dry_run:
        say(
            f"would print the merge sha and `git -C {main_root}` branch/head after land"
        )
        return 0
    os.chdir(main_root)  # the worktree is gone after land
    final = gh_json(
        ["pr", "view", str(args.pr), "-R", args.repo, "--json", "state,mergeCommit"]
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
