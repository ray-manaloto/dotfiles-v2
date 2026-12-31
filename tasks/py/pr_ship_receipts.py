#!/usr/bin/env python3
"""pr:ship pre-flight receipt gates (docs/pr-shipping-protocol.md, "pr:ship receipt gates").

Run by tasks/pr/ship before `shipkit pr ship`, so `--skip-local-gates` cannot skip it. Two gates:

* stale receipts (4c): accept original evidence across a proven main-only merge. Refuse other
  ancestor receipts. The push guard still validates the original report and passing verification.
* empty Errors table (4a): `.planning/<PLAN_ID>/task_plan.md` has an empty `## Errors Encountered` table
  while the recorded stage1 JSON block lists a critical/high/medium finding in any round, or the branch has
  more than MAX_FIX_COMMITS commits after its first. Prose in the report is never parsed.

Stdlib only. Exit 0 = pass, 1 = refused (reasons on stderr). With no receipt for HEAD and none for an
ancestor there is nothing to judge here: the hk pre-push `review-receipts` step owns that refusal.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import runpy
import shlex
import subprocess
import sys
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_FIX_COMMITS = 3
MIN_PROOF_LEN = 15  # Same threshold as the push guard and stream_state.
RECEIPT_FILENAME = "agy-code-review-receipt.json"
BLOCKING = ("critical", "high", "medium")
GUARD_REL = "unix/home/.gemini/config/hooks/agy-code-review-guard.py"
GUARD_CMD = "python3 -I -B ~/.gemini/config/hooks/agy-code-review-guard.py"
BLOCK_INFO = "json stage1-findings"
FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})\s*(.*)$")
MAIN = "refs/remotes/origin/main"
# Only these root formatting settings may change without invalidating pytest.
# Markdown is a suite input too: tests read runbooks from the actual checkout.
LINT_FILES = {
    b".editorconfig",
    b"_typos.toml",
    b"rumdl.toml",
    b"ryl.toml",
    b"tombi.toml",
}


def _git_env() -> dict[str, str]:
    """A hook's repository and pathspec overrides must not redirect the proof."""
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_")
        or k in {"GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"}
    }


def _git(root: Path, *args: str) -> tuple[int, str]:
    proc = subprocess.run(
        ["git", "-C", str(root), "--no-replace-objects", *args],
        env=_git_env(),
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    return proc.returncode, proc.stdout.strip()


def load_receipts(common_dir: Path) -> dict[str, dict[str, Any]]:
    path = common_dir / RECEIPT_FILENAME
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # fmt: skip
        return {}
    receipts = raw.get("receipts") if isinstance(raw, dict) else None
    if not isinstance(receipts, dict):
        return {}
    return {
        k: v if isinstance(v, dict) else {}
        for k, v in receipts.items()
        if isinstance(k, str)
    }


def _verified(entry: dict[str, Any]) -> bool:
    ver = entry.get("verification")
    cmds = ver.get("commands") if isinstance(ver, dict) else None
    return isinstance(cmds, list) and any(
        isinstance(c, dict) and c.get("exit_code") == 0 for c in cmds
    )


def _ns(entry: dict[str, Any]) -> int:
    val = entry.get("recorded_at_unix_ns")
    return val if isinstance(val, int) and not isinstance(val, bool) else 0


def config_string(text: str, table: str, key: str, literal: str) -> str | None:
    """Read a string setting. Empty means absent, None means ambiguous or malformed."""
    try:
        import tomllib
    except ImportError:
        # Limit legacy Python to simple generated tables and literal pins. Never
        # pick a setting from another table or a multiline string.
        section = pin = ""
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if '"""' in line or "'''" in line:
                return None
            if line.startswith("["):
                header = line.partition("#")[0].strip()
                if not header.endswith("]"):
                    return None
                section = header[1:-1].strip()
                if table == "ship" and section not in {"ship", "hooks", "worktree"}:
                    return None
                continue
            if table == "ship":
                # Shipkit accepts bare keys and multi-line lists of checks.
                # A check name, comment or hook command can mention the key.
                if not section or not re.match(r"""(?:\w+\s*=|["'\]])""", line):
                    return None
                if not re.match(rf"""(?:{key}|"{key}"|'{key}')\s*=""", line):
                    continue
                if section != table:
                    return None
            if section == table:
                match = re.fullmatch(
                    rf"""{key}\s*=\s*(['"])({literal})\1\s*(?:#.*)?""", line
                )
                if match:
                    if pin:
                        return None
                    pin = match[2]
                elif key in line:
                    return None
        return pin
    try:
        values = tomllib.loads(text).get(table, {})
    except tomllib.TOMLDecodeError:
        return None
    if not isinstance(values, dict):
        return None
    if key not in values:
        return ""
    pin = values[key]
    return pin.strip() if isinstance(pin, str) and pin.strip() else None


def _pinned_plan(text: str) -> str | None:
    return config_string(text, "env", "PLAN_ID", r"[A-Za-z0-9_.-]+")


def worktree_plan_id(root: Path, *, use_env: bool = True) -> str:
    """Prefer the pin. Never use the caller's PLAN_ID when scanning other worktrees."""
    try:
        pin = _pinned_plan((root / "mise.local.toml").read_text(encoding="utf-8"))
        if pin:
            return pin
        if pin is None and not use_env:
            return ""
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError):
        return ""
    if use_env and os.environ.get("PLAN_ID"):
        return os.environ["PLAN_ID"]
    # An existing PR can be reshipped without a pin. Require one unambiguous
    # local plan and let the caller verify its report, digest and commit.
    plans = root / ".planning"
    try:
        active = plans / ".active_plan"
        if active.is_file():
            return active.read_text(encoding="utf-8").strip()
        candidates = [p.name for p in plans.iterdir() if (p / "reviews").is_dir()]
    except (OSError, UnicodeError):
        return ""
    return candidates[0] if len(candidates) == 1 else ""


def state_dir() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "agy-learn"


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


def matches_land(row: dict, plan_id: str, slug: str, since_ns: int | None) -> bool:
    """Match the same finished review in pr:ship and pr:finish as shipkit's has_review_for_land."""
    field, want = ("plan_id", plan_id) if plan_id else ("worktree_slug", slug)
    return (
        bool(want)
        and since_ns is not None
        and row.get(field) == want
        and isinstance(row.get("outcome"), str)
        and row["outcome"] in DONE_OUTCOMES
        and type(row.get("timestamp_unix_ns")) is int
        and row["timestamp_unix_ns"] >= since_ns
    )


def _learn_lines(body: str) -> Iterator[list[str]]:
    """Ignore examples in Markdown fences and comments in PR templates."""
    fence = ""
    for line in re.sub(r"<!--.*?(?:-->|\Z)", "", body, flags=re.S).splitlines():
        match = FENCE_RE.match(line)
        if fence:
            if match and match[1].startswith(fence) and not match[2].strip():
                fence = ""
        elif match:
            fence = match[1]
        elif line.startswith("- [x] post-task-learn "):
            yield line.split("|")


def _belongs_to_plan(row: dict, roots: set[Path], plan_id: str) -> bool:
    """The ledger is shared. An ID alone cannot identify a checkout."""
    key, repo = row.get("plan_key"), row.get("repo_root")
    if repo and (
        not isinstance(repo, str)
        or not Path(repo).is_absolute()
        or Path(repo).resolve() not in roots
    ):
        return False
    if not key:
        return bool(repo)
    if not isinstance(key, str):
        return False
    suffix = Path(".planning") / plan_id / "task_plan.md"
    path = Path(key)
    if not path.is_absolute():
        return bool(repo) and path == suffix
    return any(path.resolve() == base / suffix for base in roots)


def _learn_review(root: Path, since: int | None) -> tuple[str, set[str]]:
    """Name the latest review, keeping proposals from every review of this PR."""
    plan_id = worktree_plan_id(root)
    if not plan_id or since is None:
        raise ValueError("need a worktree plan and the PR's first commit time")
    roots = {root.resolve()}
    rc, listing = _git(root, "worktree", "list", "--porcelain", "-z")
    if not rc and listing.startswith("worktree "):
        roots.add(Path(listing.split("\0", 1)[0].removeprefix("worktree ")).resolve())
    reviews = []
    try:
        with (state_dir() / "reviews.jsonl").open(encoding="utf-8") as ledger:
            for line in ledger:
                if not line.strip():
                    continue
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError
                if matches_land(row, plan_id, "", since) and _belongs_to_plan(
                    row, roots, plan_id
                ):
                    reviews.append(row)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError("cannot read reviews.jsonl, check the learn ledger") from exc
    if not reviews:
        raise ValueError(
            "record a finished review for this plan after its first commit"
        )
    reviews.sort(key=lambda row: row["timestamp_unix_ns"])
    review_id = reviews[-1].get("review_id")
    if not isinstance(review_id, str) or not re.fullmatch(r"rev-[\w.-]+", review_id):
        raise ValueError("the finished review needs a review ID")
    proposals = set()
    unnamed = 0
    for review in reviews:
        ids = review.get("proposal_ids", [])
        count = review.get("survivor_count", 0)
        # Only rows older than record-review's ID requirement look like this. A later
        # addendum can supply the IDs, but must retain every ID already named here.
        if (
            ids == []
            and type(count) is int
            and count > 0
            and review["outcome"] in {"proposed", "applied"}
        ):
            unnamed = max(unnamed, count)
            continue
        if (
            not isinstance(ids, list)
            or not all(
                isinstance(pid, str) and re.fullmatch(r"prop-[\w.-]+", pid)
                for pid in ids
            )
            or len(set(ids)) != len(ids)
            or type(count) is not int
            or count not in (0, len(ids))
            or (review["outcome"] == "no_new_proposals") != (not ids)
        ):
            raise ValueError("record each surviving proposal ID on the review")
        if unnamed and len(ids) >= unnamed and proposals.issubset(ids):
            unnamed = 0
        proposals.update(ids)
    if unnamed:
        raise ValueError("record an addendum with each surviving proposal ID")
    return review_id, proposals


def require_gate_review(root: Path, base: str, *, allow_waiver: bool = True) -> None:
    """Check learning before local or remote shipping tests using this PR's commit window."""
    head_rc, head = _git(root, "rev-parse", "HEAD")
    rc, common = _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if head_rc or rc or not head or not common:
        raise ValueError("cannot identify the shipping worktree")
    if allow_waiver and _no_ai_waiver(Path(common), head):
        return
    base = base.removeprefix("refs/remotes/").removeprefix("origin/")
    ref = f"refs/remotes/origin/{base}"
    # The gate defaults to main. Match pr:ship on legacy repos with only master.
    if ref == MAIN and _git(root, "show-ref", "--verify", "--quiet", MAIN)[0] == 1:
        ref = "refs/remotes/origin/master"
    rc, dates = _git(root, "log", "--format=%ct", f"{ref}..{head}", "--")
    if rc or not dates:
        raise ValueError(f"need a commit on this branch after {ref} before final gates")
    _learn_review(root, min(map(int, dates.splitlines())) * 1_000_000_000)


def require_learn_checklist(root: Path, view: dict) -> None:
    """Check GitHub's actual PR body, including reships where --body-file has no effect."""
    review_id, missing = _learn_review(root, first_commit_ns(view))
    body = view.get("body")
    if not isinstance(body, str):
        raise ValueError("GitHub returned no PR body")
    lines = list(_learn_lines(body))
    if len(lines) != 1 or lines[0][0].strip() != f"- [x] post-task-learn {review_id}":
        raise ValueError(f"add one checked line for {review_id} to the PR body")
    entries = [item.strip() for item in lines[0][1:]]
    if not missing:
        if entries != ["no new proposals"]:
            raise ValueError(f"expected {review_id} | no new proposals")
        return
    for item in entries:
        pid, _, action = item.partition(" ")
        if pid not in missing or not (
            action in {"applied here", "queued"}
            or re.fullmatch(r"declined - \S.*", action)
        ):
            raise ValueError(
                "list each proposal once as applied here, queued or declined - <reason>"
            )
        missing.remove(pid)
    if missing:
        raise ValueError(
            "missing proposal dispositions for " + ", ".join(sorted(missing))
        )


def _in_plan(entry: dict[str, Any], plan_id: str) -> bool:
    report = entry.get("review_report")
    if not isinstance(report, dict):
        return False
    path = report.get("path")
    return (
        isinstance(path, str)
        and plan_id not in ("", ".", "..")
        and Path(path).parent.parts == (".planning", plan_id, "reviews")
        and report.get("plan_id", plan_id) == plan_id
    )


def newest_ancestor(
    root: Path,
    receipts: dict[str, dict[str, Any]],
    head: str,
    base: str | None,
    want_verified: bool,
) -> dict[str, Any] | None:
    """The newest receipt for one of THIS branch's own commits, recorded under THIS worktree's PLAN_ID.

    The receipt file is shared by every worktree through the git common dir, and `git merge origin/main`
    makes other branches' reviewed commits ancestors of HEAD, so "newest ancestor" alone can name another
    plan's report. Receipts of commits already on origin/main, or of another plan, never feed the hint.
    """
    best: dict[str, Any] | None = None
    plan_id = worktree_plan_id(root)
    rc, out = _git(root, "rev-list", f"{base}..{head}" if base else head)
    if rc:
        return None
    own = set(out.split())
    for sha, entry in receipts.items():
        if sha == head or (want_verified and not _verified(entry)):
            continue
        if sha not in own:
            continue
        if plan_id and not _in_plan(entry, plan_id):
            continue
        if _git(root, "merge-base", "--is-ancestor", sha, head)[0] != 0:
            continue
        if best is None or _ns(entry) >= _ns(best):
            best = dict(entry, commit_sha=sha)
    return best


def _git_raw(root: Path, *args: str) -> bytes | None:
    proc = subprocess.run(
        ["git", "-C", str(root), "--no-replace-objects", *args],
        env=_git_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    return proc.stdout if proc.returncode == 0 else None


def _branch_diff(root: Path, base: str, head: str) -> bytes | None:
    """Compare complete old/new modes, object IDs and path bytes, including gitlinks."""
    return _git_raw(
        root,
        "diff-tree",
        "--no-commit-id",
        "--raw",
        "--no-renames",
        "--no-abbrev",
        "-r",
        "-z",
        "--ignore-submodules=none",
        base,
        head,
        "--",
    )


def _branch_history(root: Path, base: str, head: str) -> bytes | None:
    """Raw changed entries across every commit in `base..head`."""
    return _git_raw(
        root,
        "log",
        "--raw",
        "--no-renames",
        "--no-abbrev",
        "--cc",
        "--root",
        "--ignore-submodules=none",
        "-z",
        "--format=",
        f"{base}..{head}",
        "--",
    )


def _same_inputs(root: Path, old: str, second: str, diff: bytes, suite: bool) -> bool:
    """Main's changes and the PR's gate definitions must be independent."""
    changes = _branch_diff(root, old, second)
    if not changes:
        return changes == b""  # An empty delta is safe, an unreadable delta is not.
    # With rename detection disabled, each record has one path. A move, deletion
    # or type change can break a new link on the PR. Never exempt a symlink.
    fields = changes.removesuffix(b"\0").split(b"\0")
    if len(fields) % 2:
        return False
    names = set()
    for record, path in zip(fields[::2], fields[1::2]):
        if not record.startswith((b":000000 100644 ", b":100644 100644 ")):
            return False
        if b"/" in path or not (
            path.endswith(b".txt") or (suite and path in LINT_FILES)
        ):
            return False
        names.add(os.fsdecode(path).casefold())
    # Even notes can fail under a new spelling policy or a new test on the PR.
    # A new name on one branch can also differ only by case from one on the other.
    for path in diff.removesuffix(b"\0").split(b"\0")[1::2]:
        top = os.fsdecode(path.partition(b"/")[0]).casefold()
        if (
            top in names
            or top.startswith(".")
            or top.endswith((".toml", ".pkl", ".lock", ".ini", ".cfg"))
            or top
            in {
                "mise",
                "tasks",
                "tests",
                "tools",
                "unix",
                "libexec",
                "schemas",
                "inventory",
                "conftest.py",
            }
        ):
            return False
    return True


def main_merge_sources(
    root: Path, head: str, base: str | None = MAIN, *, gate: str = ""
) -> Iterator[tuple[str, str]]:
    """Yield (prior head, prior merge base) for each consecutive, equivalent merge.

    Never skip an intervening edit, even if later reverted. Require a unique base on
    each side and pin main for the walk. A clean automerge alone is insufficient:
    disjoint edits to one file still change the PR's old and new blob IDs.
    """
    if base not in (MAIN, "origin/main", "main") or not re.fullmatch(
        "[0-9a-f]{40}", head
    ):
        return

    def git(*args: str) -> str:
        rc, out = _git(root, *args)
        return "" if rc else out

    # Most worktrees have a normal commit at HEAD. Stop after one read in that case.
    parts = git("rev-list", "--parents", "-n", "1", "HEAD").split()
    if (
        len(parts) != 3
        or parts[0] != head
        or not git("branch", "--show-current").startswith("wt/")
        or git("rev-parse", "--is-shallow-repository") != "false"
        or _git(
            root, "for-each-ref", "--count=1", "--format=%(refname)", "refs/replace"
        )
        != (0, "")
    ):
        return
    main = git("rev-parse", "--verify", MAIN + "^{commit}")
    while main and len(parts) == 3 and parts[0] == head:
        _, first, second = parts
        if git("merge-base", "--all", main, head) != second:
            return
        old = git("merge-base", "--all", first, second)
        if not re.fullmatch("[0-9a-f]{40}", old) or old in (first, second):
            return
        diff = _branch_diff(root, old, first)
        if not diff or diff != _branch_diff(root, second, head):
            return
        tree = git("rev-parse", f"{head}^{{tree}}")
        if not tree or git("merge-tree", "--write-tree", first, second) != tree:
            return
        if gate and not _same_inputs(
            root, old, second, diff, gate == "dotfiles-local-pytest-v2"
        ):
            return
        yield first, old
        head = first
        parts = git("rev-list", "--parents", "-n", "1", head).split()


def stage_source(
    root: Path,
    receipts: dict,
    head: str,
    base: str | None = MAIN,
) -> str:
    """Select Stage 1 only. Never skip a newer or damaged receipt."""
    if receipts and head not in receipts:
        for source, _ in main_merge_sources(root, head, base):
            if source not in receipts:
                continue
            plan_id = worktree_plan_id(root, use_env=False)
            entry = receipts[source]
            if (
                not isinstance(entry, dict)
                or not _in_plan(entry, plan_id)
                or entry.get("commit_sha") != source
            ):
                break
            # Stage 1 can stand alone, but reject damaged original evidence.
            # Push and reship independently check Stage 2 on the outgoing tree.
            if "verification" not in entry:
                return source
            if not _verified(entry):
                break
            verification = entry["verification"]
            verified = verification.get("verified_at_unix_ns")
            proof = verification.get("proof")
            if (
                isinstance(verified, int)
                and not isinstance(verified, bool)
                and 0 < _ns(entry) <= verified
                and isinstance(verification.get("verified_at"), str)
                and verification["verified_at"]
                and isinstance(proof, str)
                and len(proof.strip()) >= MIN_PROOF_LEN
            ):
                return source
            break
    return head


def verification_for_tree(root: Path, entry: dict, tree: str) -> dict | None:
    """Only a run on this exact tree qualifies (D133). The source report never moves."""
    merged = entry.get("merged_verification")
    if tree and isinstance(merged, dict) and merged.get("tree_sha") == tree:
        sha = merged.get("commit_sha")
        if (
            isinstance(sha, str)
            and re.fullmatch("[0-9a-f]{40}", sha)
            and _git(root, "rev-parse", "--verify", f"{sha}^{{commit}}^{{tree}}")
            == (0, tree)
        ):
            return merged
        return None
    return entry.get("verification") if tree and entry.get("tree_sha") == tree else None


def gate_source(root: Path, receipt: Path, head: str, base: str = MAIN) -> str:
    """The commit this worktree actually tested. A miss never creates evidence."""
    try:
        raw = receipt.read_bytes()
    except OSError:
        return ""
    if not head or not re.fullmatch(rb"[0-9a-f]{40}\n", raw):
        return ""
    source = raw[:-1].decode("ascii")
    if source == head:
        return source
    for prior, _ in main_merge_sources(root, head, base, gate=receipt.name):
        if prior == source:
            return source
    return ""


def prior_review(root: Path, head: str, rounds: list, base: str = MAIN) -> dict | None:
    """Look up an actual Codex round by both original keys, including blocking rounds."""
    if rounds:
        for source, old_base in main_merge_sources(root, head, base):
            rc, tree = _git(root, "rev-parse", f"{source}^{{tree}}")
            if rc or not tree:
                return None
            for row in reversed(rounds):
                if isinstance(row, dict) and row.get("key") == f"{tree}:{old_base}":
                    return row if row.get("status") == "reviewed" else None
    return None


def unreviewed_commits(
    root: Path, reviewed: str, head: str, base: str | None = "origin/main"
) -> list[str]:
    """Commits on HEAD's first-parent chain after `reviewed` that are not a clean merge of origin/main.

    Walking the first-parent chain (not "everything not on origin/main") means a commit of this
    branch still counts after it lands on origin/main, and HEAD fast-forwarded to origin/main is not
    mistaken for an empty delta. A chain that never passes through `reviewed` fails closed.
    Without an origin ref every commit counts.
    """
    rc, whole = _git(root, "rev-list", "--first-parent", head)
    if rc != 0 or reviewed not in whole.split():
        return ["<unknown>"]  # fail closed: cannot prove the delta is merge-only
    rc, out = _git(root, "rev-list", "--first-parent", f"{reviewed}..{head}")
    if rc != 0:
        return ["<unknown>"]
    for source, _ in main_merge_sources(root, head, base):
        if source == reviewed:
            return []
    return out.split()


def fresh_review_lines(
    head: str, reviewed: str, commits: list[str], base: str = "origin/main"
) -> list[str]:
    if commits == ["<unknown>"]:
        what = "commits after it that git could not list, so none can be shown to be reviewed"
    else:
        shown = ", ".join(c[:7] for c in commits[:5]) + (
            ", ..." if len(commits) > 5 else ""
        )
        what = f"{len(commits)} commit(s) after it that no review covered ({shown})"
    return [
        f"The Stage 1 receipt was recorded for {reviewed[:7]}, but HEAD {head[:7]} has {what}. "
        "A fresh review round is required: "
        "changing the old report's `head` would attach its verdict to code it never reviewed, so no "
        "head-bump command is offered. Run, in order:",
        f"   1. review exactly HEAD (`mise run review:stage1 --head {head} --base {shlex.quote(base)} [--round N]`); fix every critical, high or medium finding;",
        "   2. commit the fixes, then review that exact commit again; repeat until a round has none open;",
        f"   3. {GUARD_CMD} --print-template --head <the reviewed commit> --review-report .planning/<PLAN_ID>/reviews/stage1.md "
        "and add a round for the new commits (keep the earlier rounds);",
        "   4. --record --review-report <that report> --summary ..., then --verify --run ... --proof ... for that same commit.",
    ]


def push_would_pass(root: Path, branch: str, head: str, base: str) -> bool:
    """The hk pre-push receipts step is the authority (docs-only branches pass it with no receipts)."""
    # Under dotfiles-sanctioned the guard comes from the trusted export (DOTFILES_TRUSTED_ROOT, set by the launcher),
    # never from the caller worktree being shipped; `root` is then only the repository the guard inspects.
    guard = Path(os.environ.get("DOTFILES_TRUSTED_ROOT") or root) / GUARD_REL
    if not guard.is_file():
        return False
    line = f"refs/heads/{branch} {head} refs/heads/{branch} {'0' * 40}\n"
    env = dict(
        os.environ,
        DOTFILES_PR_SHIP="1",
        DOTFILES_PR_BASE=base.removeprefix("refs/remotes/origin/"),
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(guard), "--check-push", "--repo", str(root)],
        input=line,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    return proc.returncode == 0


def check_stale(
    root: Path, common_dir: Path, head: str, branch: str, base: str | None
) -> list[str]:
    receipts = load_receipts(common_dir)
    cur = receipts.get(head)
    cur_ok = bool(cur) and isinstance(cur.get("review_report"), dict)  # type: ignore[union-attr]
    if cur_ok and _verified(cur):  # type: ignore[arg-type]
        return []
    if push_would_pass(root, branch, head, base or "refs/remotes/origin/main"):
        return []
    if not cur_ok:
        s1 = newest_ancestor(root, receipts, head, base, want_verified=False)
        if s1 is None:
            return []  # nothing recorded on this lineage: the pre-push step reports it
        delta = unreviewed_commits(root, s1["commit_sha"], head, base)
        if delta:
            return fresh_review_lines(
                head, s1["commit_sha"], delta, base or "origin/main"
            )
        return [
            f"Cannot validate the original review at {s1['commit_sha'][:7]} and Stage 2 on HEAD {head[:7]}. "
            "Keep the original report intact. Run --verify --run ... --proof ... on the merged tree. "
            "Do not relabel the original report."
        ]
    s2 = newest_ancestor(root, receipts, head, base, want_verified=True)
    if s2 is None:
        return []
    return [
        f"HEAD {head[:7]} has a Stage 1 receipt but its Stage 2 receipt was recorded for ancestor {s2['commit_sha'][:7]}. "
        "Run --verify --run ... --proof ... for the newly recorded review."
    ]


def extract_block(text: str) -> Any | None:
    lines = text.replace("\r\n", "\n").split("\n")
    idx = 0
    while idx < len(lines):
        m = FENCE_RE.match(lines[idx])
        idx += 1
        if not m or m.group(2).strip() != BLOCK_INFO:
            continue
        body: list[str] = []
        while idx < len(lines):
            line = lines[idx]
            idx += 1
            close = FENCE_RE.match(line)
            if (
                close
                and close.group(1)[0] == m.group(1)[0]
                and not close.group(2).strip()
            ):
                try:
                    return json.loads("\n".join(body))
                except ValueError:
                    return None
            body.append(line)
        return None
    return None


def blocking_findings(block: Any) -> list[str]:
    out: list[str] = []
    rounds = block.get("rounds") if isinstance(block, dict) else None
    for rnd in rounds if isinstance(rounds, list) else []:
        for f in rnd.get("findings", []) if isinstance(rnd, dict) else []:
            if isinstance(f, dict) and f.get("severity") in BLOCKING:
                out.append(
                    f"round {rnd.get('round')} {f.get('id')} [{f.get('severity')}] {f.get('disposition')}"
                )
    return out


def errors_table_rows(text: str) -> int | None:
    """Data rows in the `## Errors Encountered` table; None when the section is absent."""
    lines = text.replace("\r\n", "\n").split("\n")
    start = next(
        (
            i
            for i, ln in enumerate(lines)
            if re.match(r"^##\s+Errors Encountered\b", ln)
        ),
        None,
    )
    if start is None:
        return None
    rows = 0
    header_seen = False
    for ln in lines[start + 1 :]:
        s = ln.strip()
        if re.match(r"^#{1,2}\s", s):
            break
        if not s.startswith("|"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c) and any(cells):
            continue  # separator
        if not header_seen:
            header_seen = True
            continue
        if any(cells):
            rows += 1
    return rows


def check_errors_table(
    root: Path, common_dir: Path, head: str, base: str | None
) -> list[str]:
    receipts = load_receipts(common_dir)
    entry = receipts.get(stage_source(root, receipts, head, base))
    report = entry.get("review_report") if entry else None
    if not isinstance(report, dict) or not report.get("path"):
        return []
    rpath = root / str(report["path"])
    try:
        block = extract_block(rpath.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return []
    found = blocking_findings(block)
    fixes = 0
    if base:
        rc, count = _git(root, "rev-list", "--count", "--no-merges", f"{base}..{head}")
        if rc or not count.isdigit():
            return [f"cannot count commits relative to {base}"]
        fixes = max(int(count) - 1, 0)
    reasons: list[str] = []
    if found:
        reasons.append(
            f"the recorded stage1 report lists critical/high/medium finding(s): {'; '.join(found[:5])}"
        )
    if fixes > MAX_FIX_COMMITS:
        reasons.append(
            f"the branch has {fixes} commits after its first (more than {MAX_FIX_COMMITS})"
        )
    if not reasons:
        return []
    plan_id = str(report.get("plan_id") or Path(str(report["path"])).parts[1])
    plan = Path(".planning") / plan_id / "task_plan.md"
    try:
        rows = errors_table_rows(
            (root / plan).read_text(encoding="utf-8", errors="replace")
        )
    except OSError:
        rows = None
    if rows:
        return []
    why = (
        "has no `## Errors Encountered` section"
        if rows is None
        else "has an empty `## Errors Encountered` table (header row, no data rows)"
    )
    return [
        f"{plan} {why}, but {' and '.join(reasons)}.",
        f"   Add one row per mistake, failed attempt or review finding to {plan}, e.g.",
        "   | <what went wrong, e.g. the medium finding F1> | <how it was resolved, e.g. fixed in <sha>> |",
        "   A clean first-round review (no critical/high/medium finding, at most "
        f"{MAX_FIX_COMMITS} fix commits) may leave the table empty.",
    ]


def depletion_reviewer(record: dict[str, Any], head: str) -> str | None:
    if (
        record.get("verdict") != "REROUTED"
        or record.get("reason") != "quota-depleted"
        or record.get("sha") != head
    ):
        return None
    depleted = record.get("depleted")
    if not isinstance(depleted, dict):
        return None
    for reset in depleted.values():
        if reset is None:
            continue
        if not isinstance(reset, str):
            return None
        # Python 3.9 accepts explicit UTC offsets but not the Z suffix.
        stamp = reset[:-1] + "+00:00" if reset.endswith("Z") else reset
        try:
            if datetime.fromisoformat(stamp).tzinfo is None:
                return None
        except ValueError:
            return None
    return {
        frozenset({"agy"}): "codex",
        frozenset({"codex"}): "agy",
        frozenset({"agy", "codex"}): "claude",
    }.get(frozenset(depleted))


def no_ai_record(common: Path, head: str) -> Path:
    """Written by the owner's `pr:ship --no-ai` for exactly this commit."""
    return common / "prepush-review" / f"no-ai-{head}.json"


def _no_ai_waiver(common: Path, head: str) -> bool:
    waived = no_ai_record(common, head)
    try:
        return json.loads(waived.read_bytes())["commit"] == head
    except FileNotFoundError:
        return False
    except (OSError, ValueError, LookupError, TypeError) as exc:
        raise ValueError(
            f"unreadable --no-ai record {waived.name}: run the same pr:ship again"
        ) from exc


def draft_receipt_error(
    root: Path,
    common: Path,
    head: str,
    *,
    merge: bool = False,
    base: str | None = MAIN,
) -> str:
    """Verify the Stage 1 report and its review route at promotion and merge."""
    try:
        if _no_ai_waiver(common, head):
            return ""
    except ValueError as exc:
        return str(exc)
    receipts = load_receipts(common)
    head = stage_source(root, receipts, head, base)
    entry = receipts.get(head, {})
    report = entry.get("review_report")
    if not isinstance(report, dict) or not isinstance(report.get("path"), str):
        return f"record Stage 1 for {head} before promotion or merge"
    path = root / report["path"]
    queue = Path.home() / "dev/tmp/agy-review-queue"
    records = {}
    for result in queue.glob(f"*-{head[:8]}.result.json"):
        raw = result.read_bytes()
        records[hashlib.sha256(raw).hexdigest()] = json.loads(raw)
    results = records.values()
    pool = path.name.startswith("agy-stage1-")
    passes = [result for result in results if result.get("verdict") == "PASS"]
    rc, tree = _git(root, "rev-parse", "--verify", f"{head}^{{tree}}")
    if (
        rc
        or not tree
        or entry.get("commit_sha") != head
        or entry.get("tree_sha") != tree
        or not path.is_file()
        or hashlib.sha256(path.read_bytes()).hexdigest() != report.get("sha256")
    ):
        return f"record Stage 1 for {head} before promotion or merge"
    if "quota_reroute_sha256" in report:
        bound = records.get(report["quota_reroute_sha256"], {})
        reviewer = depletion_reviewer(bound, head)
        if reviewer and reviewer == report.get("engine"):
            return ""
        return "the quota reroute bound to Stage 1 is missing, changed or invalid"
    if pool or passes:
        expected = f"agy-stage1-{head}.md"
        if (
            path.name == expected
            and path.resolve().name == expected
            and any(
                result.get("sha") == head
                and Path(result.get("report") or "").name == expected
                and (root / (result.get("report") or "")).resolve() == path.resolve()
                for result in passes
            )
        ):
            return ""
        return "agy PASS requires the full commit SHA and its matching full-SHA report path"
    if any(result.get("verdict") == "REROUTED" for result in results):
        for digest, record in records.items():
            reviewer = depletion_reviewer(record, head)
            if reviewer and reviewer == report.get("engine"):
                if not merge:
                    guard = runpy.run_path(
                        str(Path(__file__).resolve().parents[2] / GUARD_REL)
                    )
                    guard["bind_quota_reroute"](common, head, report, digest)
                return ""
        return "quota fallback requires exact-head depletion provenance matching the review engine"
    summary = entry.get("summary", "")
    timeout = re.fullmatch(
        r"review:stage1 fallback: agy request unclaimed for ([0-9]{1,12}) seconds",
        summary,
    )
    if timeout and int(timeout[1]) > 1800:
        return ""
    codex_session = any(
        os.environ.get(k) for k in ("CODEX_THREAD_ID", "CODEX_SESSION_ID")
    )
    required = report.get("pool_requested", False)
    if (
        required
        or (not merge and codex_session)
        or summary.startswith("review:stage1 fallback:")
    ):
        return "review requires an exact-head agy PASS, an unclaimed timeout, or the recorded quota fallback engine"
    return ""


def _ready_warnings(
    prs: list, branches: dict[str, str], common: Path, receipts: dict
) -> list[str]:
    """Verify READY evidence as at merge, without binding or changing any receipt."""
    warnings = []
    if len(prs) >= 500:
        warnings.append("500 or more open PRs, only the first 500 were checked")
    for pr in prs:
        branch, head = pr["headRefName"], pr["headRefOid"]
        if pr["isDraft"] or pr["isCrossRepository"] or branch not in branches:
            continue
        path = branches[branch]
        if path and Path(path).is_dir():
            root = Path(path)
            base = (
                MAIN
                if pr.get("baseRefName") == "main" and head not in receipts
                else None
            )
            if (
                _git(root, "rev-parse", "HEAD") == (0, head)
                and not draft_receipt_error(root, common, head, merge=True, base=base)
                and _git(root, "rev-parse", "HEAD") == (0, head)
            ):
                continue
        warnings.append(
            f"#{pr['number']} {branch} is READY at {head[:12]} with no Stage 1 receipt for that head (missing or invalid evidence)"
        )
    return warnings


def ready_pr_receipts(root: Path) -> int:
    """Warn-only doctor. A recorded canary uses the same comparison without live GitHub access."""
    canary = os.environ.get("DOTFILES_DOCTOR_CANARY") == "1" and root.parts[-5:] == (
        "tests",
        "fixtures",
        "doctor-canaries",
        "ready-pr-receipts",
        "tree",
    )
    prefix = "ready-pr-receipts:"
    reading = "recorded READY data"
    try:
        if canary:
            data = json.loads((root / "facts.json").read_bytes())
            warnings = _ready_warnings(
                data["prs"], data["branches"], root, data["receipts"]
            )
        elif os.environ.get("CI") or os.environ.get("DOTFILES_DOCTOR_SCOPE") == "repo":
            sys.stdout.write(f"{prefix} skipped (CI or DOTFILES_DOCTOR_SCOPE=repo)\n")
            return 0
        else:
            reading = "the shared receipt store"
            rc, path = _git(
                root, "rev-parse", "--path-format=absolute", "--git-common-dir"
            )
            if rc or not path:
                raise ValueError("cannot locate the shared receipt store")
            common = Path(path)
            store = common / RECEIPT_FILENAME
            try:
                receipts = json.loads(store.read_bytes()).get("receipts", {})
            except FileNotFoundError:
                receipts = {}
            if not isinstance(receipts, dict):
                raise ValueError("not a receipt map")
            reading = "local wt/* branches"
            rc, listing = _git(
                root,
                "for-each-ref",
                "--format=%(refname:lstrip=2)%00%(worktreepath)",
                "refs/heads/wt",
            )
            if rc:
                raise ValueError("cannot list local wt/* branches")
            branches = dict(row.split("\0", 1) for row in listing.splitlines())
            reading = "open PRs (gh pr list)"
            result = subprocess.run(
                [
                    "gh",
                    "pr",
                    "list",
                    "--state",
                    "open",
                    "--limit",
                    "500",
                    "--json",
                    "number,headRefName,headRefOid,baseRefName,isDraft,isCrossRepository",
                ],
                cwd=root,
                env=_git_env(),
                capture_output=True,
                stdin=subprocess.DEVNULL,
                check=False,
                timeout=45,
            )
            if result.returncode:
                raise ValueError("gh pr list failed")
            prs = json.loads(result.stdout)
            if not isinstance(prs, list):
                raise ValueError("not a PR list")
            reading = "READY branch or receipt data"
            warnings = _ready_warnings(prs, branches, common, receipts)
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        AttributeError,
        KeyError,
        TypeError,
    ) as exc:
        warnings = [f"cannot read {reading} ({type(exc).__name__})"]
    for warning in warnings:
        sys.stdout.write(f"WARN {prefix} {warning}\n")
    if not warnings:
        sys.stdout.write(
            f"{prefix} OK, every READY PR on a local wt/* branch has its Stage 1 receipt\n"
        )
    return int(canary and bool(warnings))


def worktree_plan_error(root: Path) -> str | None:
    """Run the same plan validation before both the expensive shipping gates and the push."""
    assets = Path(__file__).resolve().parents[2] / "unix/home/.config/mise/assets"
    try:
        check = runpy.run_path(str(assets / "hooks/portable-learn-hook.py"))
        pid = worktree_plan_id(root)
        if not check["_valid_slug"](pid):
            raise ValueError("missing plan")
        problem = check["plan_gaps"](root, root / ".planning" / pid, timeout=20)
    except subprocess.TimeoutExpired:
        problem = "Plan check timed out. Retry pr:ship when local load subsides."
    except (FileNotFoundError, KeyError, subprocess.CalledProcessError):
        problem = (
            "Plan check failed. Restore the injector with mise run bootstrap:agy-pwf."
        )
    except Exception as exc:
        problem = f"Plan check failed ({type(exc).__name__}). Check PLAN_ID, plan files, request files, ledger JSON and the local decision list."
    return problem


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--draft-receipt", action="store_true")
    modes.add_argument("--merge-receipt", metavar="SHA")
    modes.add_argument("--ready-pr-receipts", action="store_true")
    modes.add_argument("--record-no-ai", metavar="REASON")
    parser.add_argument(
        "--base",
        help="Target branch on origin (default: main, or master for legacy repos)",
    )
    args = parser.parse_args()
    if args.ready_pr_receipts:
        return ready_pr_receipts(Path(args.repo).resolve())
    rc, top = _git(Path(args.repo), "rev-parse", "--show-toplevel")
    if rc != 0:
        if args.draft_receipt or args.merge_receipt:
            return 4
        return 0
    root = Path(top)
    _, head = _git(root, "rev-parse", "HEAD")
    _, branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    _, common = _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not head or not branch.startswith("wt/") or not common:
        if args.draft_receipt or args.merge_receipt or args.record_no_ai is not None:
            return 4
        return 0
    if (
        (root / ".mode").exists()
        and not (args.draft_receipt or args.merge_receipt)
        and (problem := worktree_plan_error(root))
    ):
        sys.stderr.write(f"pr:ship: REFUSED before push: {problem}\n")
        return 1
    if args.record_no_ai is not None:
        reason = " ".join(args.record_no_ai.split())
        if not reason:
            return 4
        path = no_ai_record(Path(common), head)
        path.parent.mkdir(parents=True, exist_ok=True)
        at = datetime.now(timezone.utc).isoformat()
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"commit": head, "reason": reason, "at": at}))
        tmp.replace(path)
        return 0
    bases = [args.base] if args.base is not None else ["main", "master"]
    for name in bases:
        base = f"refs/remotes/origin/{name}"
        if (
            name != branch
            and _git(root, "check-ref-format", base)[0] == 0
            and _git(root, "show-ref", "--verify", "--quiet", base)[0] == 0
        ):
            break
    else:
        if args.base is not None and not args.merge_receipt:
            parser.error(
                "expected an existing remote-tracking base distinct from the current branch"
            )
        base = None
    if args.draft_receipt or args.merge_receipt:
        if args.merge_receipt and args.merge_receipt != head:
            sys.stderr.write(
                "pr:finish: local HEAD differs from the requested merge SHA\n"
            )
            return 4
        try:
            error = draft_receipt_error(
                root, Path(common), head, merge=bool(args.merge_receipt), base=base
            )
        except (
            OSError,
            AttributeError,
            KeyError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as exc:
            error = f"unreadable draft promotion receipt: {exc}"
        if error:
            sys.stderr.write(f"pr:ship: {error}\n")
            return 4
        if _git(root, "rev-parse", "HEAD") != (0, head):
            sys.stderr.write("pr:ship: local HEAD moved during receipt verification\n")
            return 4
        return 0
    # The sanctioned launcher runs this file from its verified export, before
    # invoking any project gate. A normal ship cannot reuse an earlier owner waiver.
    if (root / ".mode").exists():
        try:
            if not base:
                raise ValueError("fetch the remote base before shipping")
            require_gate_review(root, base, allow_waiver=False)
        except ValueError as exc:
            sys.stderr.write(f"pr:ship: REFUSED before push: post-task-learn: {exc}\n")
            return 1
    problems = check_stale(root, Path(common), head, branch, base)
    if not problems:
        problems = check_errors_table(root, Path(common), head, base)
    if problems:
        sys.stderr.write("pr:ship: REFUSED before push (receipt gates)\n")
        for p in problems:
            sys.stderr.write(p + "\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
