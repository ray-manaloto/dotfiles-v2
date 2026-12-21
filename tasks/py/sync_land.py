"""Land one unattended, merged local PR on a scheduled sync-watch tick."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "unix/home/.config/mise/lib")
)
import lease
import lockstep_sync
import pr_finish
import pr_land_handoff
import sync_red

import agents_launch
import mise_staging_prune
import stream_state

BATCH = 20
REPO = "ray-manaloto/dotfiles-v2"


def output(root: Path, *argv: str) -> str:
    return subprocess.run(
        argv,
        cwd=root,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout


def git(root: Path, *args: str) -> str:
    return output(root, "git", *args).rstrip("\n")


def worktrees(root: Path) -> dict[str, tuple[Path, str]]:
    """Use NULs so a quoted path or newline cannot manufacture a branch or hide a lock."""
    blocks = git(root, "worktree", "list", "--porcelain", "-z").split("\0\0")
    if not blocks[0]:
        raise ValueError("missing primary worktree")
    trees = {}
    for index, block in enumerate(blocks):
        if not block:
            continue
        row = dict(field.partition(" ")[::2] for field in block.split("\0"))
        path = Path(row["worktree"])
        ref = row.get("branch", "")
        if index == 0:
            if path.resolve() != root or ref != "refs/heads/main":
                raise ValueError("expected the primary main checkout")
            continue
        if not ref.startswith("refs/heads/wt/") or "locked" in row or "prunable" in row:
            continue
        branch = ref.removeprefix("refs/heads/")
        if branch in trees:
            raise ValueError("duplicate worktree branch")
        if (
            path.is_absolute()
            and path.resolve() == path
            and pr_finish.FULL_SHA.fullmatch(row["HEAD"])
        ):
            trees[branch] = path, row["HEAD"]
    return trees


def merged_prs(root: Path, trees: dict[str, tuple[Path, str]]):
    """Query by local branch, not the latest page of merges. Never infer a PR from a commit subject."""
    branches = list(trees)
    for start in range(0, len(branches), BATCH):
        batch = branches[start : start + BATCH]
        fields = " ".join(
            f"b{i}:pullRequests(first:5, headRefName:{json.dumps(branch)}, states:[OPEN,MERGED])"
            "{pageInfo{hasNextPage} nodes{number state headRefName headRefOid baseRefName "
            "isCrossRepository mergeCommit{oid} commits(first:100){nodes{commit{committedDate}}}}}"
            for i, branch in enumerate(batch)
        )
        query = (
            "query($owner:String!,$repo:String!){repository(owner:$owner,name:$repo){nameWithOwner "
            + fields
            + "}}"
        )
        answer = json.loads(
            output(
                root,
                "shipkit-land-gh",
                "api",
                "graphql",
                "-F",
                "owner={owner}",
                "-F",
                "repo={repo}",
                "-f",
                "query=" + query,
            )
        )
        repo = answer["data"]["repository"]
        if answer.get("errors") or repo["nameWithOwner"] != REPO:
            raise ValueError("unverified GitHub repository")
        for i, branch in enumerate(batch):
            page = repo[f"b{i}"]
            if page["pageInfo"]["hasNextPage"] is not False:
                sys.stderr.write(
                    "sync:watch: skipped a reused branch with incomplete PR history\n"
                )
                continue
            path, head = trees[branch]
            rows = page["nodes"]
            if any(row["state"] != "MERGED" for row in rows):
                continue
            matches = [
                row
                for row in rows
                if row["isCrossRepository"] is False
                and row["baseRefName"] == "main"
                and row["headRefName"] == branch
                and row["headRefOid"] == head
            ]
            if len(matches) != 1:
                continue
            row = matches[0]
            pr, merge = row["number"], row["mergeCommit"]["oid"]
            if (
                type(pr) is not int
                or pr <= 0
                or not pr_finish.FULL_SHA.fullmatch(merge)
            ):
                raise ValueError("invalid merge identity")
            commits = [n["commit"] for n in row["commits"]["nodes"]]
            yield (
                pr,
                branch,
                path,
                head,
                merge,
                pr_finish.first_commit_ns({"commits": commits}),
            )


def occupied(tree: Path, slug: str) -> bool:
    """Count idle and done tabs until finished. Unknown inventory is never permission to remove."""
    inventory = json.loads(output(tree, "hc", "ls", "--json"))
    tabs = inventory if isinstance(inventory, list) else inventory["terminals"]
    if not isinstance(tabs, list):
        raise ValueError("invalid Herdr inventory")
    for tab in tabs:
        address = tab["address"]
        if not isinstance(address, str) or not address or address.startswith("-"):
            raise ValueError("invalid Herdr address")
        if "/" in address or tab["state"] == "finished":
            continue
        detail = json.loads(output(tree, "hc", "get", address, "--json"))
        if (
            tab["state"] != "live"
            or detail["address"] != address
            or detail["state"] != "live"
        ):
            raise ValueError("unverified Herdr terminal")
        cwd = detail["foreground"]["cwd"]
        if not isinstance(cwd, str) or not os.path.isabs(cwd):
            raise ValueError("unknown Herdr foreground")
        if detail.get("name") == slug or stream_state.launched(
            slug, str(tree), [(agents_launch.tab_name(tab.get("where")), cwd)]
        ):
            return True
        # An agent can start here, change directories and still resume in its launch tree.
        launches = [p for p in (tab.get("cwd"), detail.get("cwd")) if p is not None]
        if not launches or any(
            not isinstance(p, str) or not os.path.isabs(p) for p in launches
        ):
            raise ValueError("unknown Herdr launch directory")
        if any(stream_state.inside(p, str(tree)) for p in launches):
            return True

    # A native agent, a shell and a leased process (including a surviving group member
    # or its watchdog) all count. Inspect live kernel paths, never process-name guesses.
    refs = (
        mise_staging_prune._mac_process_refs()
        if sys.platform == "darwin"
        else mise_staging_prune._linux_process_refs(Path("/proc"))
    )
    return any(path.is_relative_to(tree) for _, path in refs)


def flag_lead(pr: int, reason: str) -> None:
    """Keep a private notice if the lead is away. Retry delivery, not a confirmed notification."""
    text = f"sync:watch: PR #{pr} needs the lead. {reason}\n"
    sys.stderr.write(text)
    try:
        notice = pr_land_handoff.journal(pr).with_suffix(".watch.md")
        sent = notice.with_suffix(".sent")
        if sent.is_file() and sent.read_text() == text:
            return
        notice.write_text(text)
        if sync_red.notify_lead(str(notice)) == "sent":
            sent.write_text(text)
    except (OSError, ValueError):
        sys.stderr.write(f"sync:watch: could not persist lead notice for #{pr}\n")


def reviewed_plan(
    root: Path, tree: Path, branch: str, head: str, pr: int, since: int | None
) -> str | None:
    """Use the same plan pin and review window as the lead and Shipkit."""
    common = git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if (
        Path(common).resolve() != root / ".git"
        or git(tree, "symbolic-ref", "HEAD") != "refs/heads/" + branch
        or git(tree, "rev-parse", "HEAD") != head
        or git(
            tree,
            "--no-optional-locks",
            "status",
            "--porcelain",
            "--untracked-files=all",
        )
    ):
        flag_lead(pr, "Changed or dirty worktree. Inspect it before landing.")
        return None
    plan = pr_finish.resolve_plan_id(str(tree))
    if since is None:
        flag_lead(pr, "Cannot verify the PR's first commit time.")
        return None
    if not pr_finish.review_satisfies_land(plan, branch[3:], since):
        flag_lead(
            pr, "Missing current post-task-learn review. Record it before landing."
        )
        return None
    plan_file = tree / ".planning" / plan / "task_plan.md"
    if not plan_file.is_file() or plan_file.resolve() != plan_file:
        flag_lead(pr, "Cannot verify the pinned plan.")
        return None
    return plan


@contextlib.contextmanager
def complete_handoff():
    """Defer a scheduler stop through the bounded land and queued sync handoff."""
    terminating = False

    def defer(*_):
        nonlocal terminating
        terminating = True

    previous = signal.signal(signal.SIGTERM, defer)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)
    if terminating:
        raise SystemExit(143)


def land(
    root: Path,
    tree: Path,
    pr: int,
    plan: str,
    branch: str,
    merge: str,
    locks: tuple[int, ...],
) -> int:
    """Use main's task and the linked tree as data. Never inherit a self-tab or a bypass."""
    if not lease.watcher_landing_enabled():
        return 1
    timeout = shutil.which("timeout")
    mise = shutil.which("mise")
    if (
        not timeout
        or not mise
        or not Path(timeout).is_absolute()
        or not Path(mise).is_absolute()
    ):
        flag_lead(pr, "Could not resolve timeout and mise before pr:land.")
        return 1
    env = {
        key: os.environ[key]
        for key in (*pr_finish.LAND_ENV_KEYS, "HC_SOCKET", "HC_SESSION")
        if key in os.environ
    }
    env.update(
        MISE_YES="1",
        DOTFILES_CALLER_DIR=str(tree),
        MISE_IGNORED_CONFIG_PATHS=str(tree),
        GIT_TERMINAL_PROMPT="0",
        PLAN_ID=plan,
        SHIPKIT_PLAN_ID=plan,
    )
    result = subprocess.run(
        [
            timeout,
            "-k",
            "30",
            "1500",
            # The bounded timeout process keeps the claims if the watcher
            # is killed. Close them before mise can pass them to any daemon.
            sys.executable,
            "-I",
            "-B",
            "-c",
            "import os, sys; os.closerange(3, int(sys.argv[1])); os.execv(sys.argv[2], sys.argv[2:])",
            str(max(locks, default=2) + 1),
            mise,
            "-C",
            str(root),
            "run",
            "pr:land",
            "--pr",
            str(pr),
        ],
        cwd=tree,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        pass_fds=locks,
        start_new_session=True,
    )
    # Child diagnostics can include private paths. Report the failed step and actual state.
    if result.returncode:
        flag_lead(
            pr,
            f"pr:land exited {result.returncode}. Check main and the post-land doctor.",
        )
        return 1
    if (
        tree.exists()
        or git(root, "branch", "--list", branch)
        or git(root, "symbolic-ref", "HEAD") != "refs/heads/main"
    ):
        flag_lead(pr, "pr:land did not finish worktree removal or main verification.")
        return 1
    try:
        git(root, "merge-base", "--is-ancestor", merge, "HEAD")
    except subprocess.CalledProcessError:
        flag_lead(pr, "Cannot confirm the merged commit on main after pr:land.")
        return 1
    sys.stdout.write(f"sync:watch: landed #{pr} on main, removed worktree and branch\n")
    return 0


def sweep(root: Path) -> int:
    """Skip a busy tree, retry next tick, and leave sync scheduling independent of land errors."""
    if not lease.watcher_landing_enabled():
        return 0
    root = root.resolve()
    errors = (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
        pr_finish.Fail,
    )
    try:
        if lockstep_sync.guest_signal():
            return 0
        if lockstep_sync.runner_active():
            sys.stdout.write("sync:watch: deferred land during lock-step sync\n")
            return 0
        if lockstep_sync.read_dirty() is not None:
            # A killed watcher can leave a pending trigger after timeout has
            # released its last lock. Give it to the normal runner first.
            runner, status = lockstep_sync.acquire_run_lock(None, wait=False)
            if runner is None:
                return 0 if status == lockstep_sync.EX_BUSY else 1
            lockstep_sync._release_run_lock(runner, root, "main")
            return 0
        candidates = list(merged_prs(root, worktrees(root)))
    except errors as exc:
        sys.stderr.write(
            f"sync:watch: cannot verify merged worktrees ({type(exc).__name__})\n"
        )
        return 1
    rc = 0
    for pr, branch, tree, head, merge, since in candidates:
        try:
            with pr_finish.land_claim(root, pr, watcher=True) as claims:
                if worktrees(root).get(branch) != (tree, head):
                    continue  # Already landed by the lead, moved or locked.
                journal = pr_land_handoff.journal(pr)
                marker_path = tree / ".git"
                if (
                    not marker_path.is_file()
                    or marker_path.is_symlink()
                    or (tree / "mise.local.toml").is_symlink()
                ):
                    flag_lead(pr, "Cannot verify the linked Git file and plan pin.")
                    continue
                with pr_land_handoff.claim(journal), marker_path.open("rb") as marker:
                    fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if journal.exists():
                        flag_lead(pr, "Existing Herdr handoff. Check pr:land --resume.")
                        continue
                    if lease.protects_worktree(os.fstat(marker.fileno())):
                        sys.stdout.write(
                            f"sync:watch: skipped #{pr}, outstanding lease\n"
                        )
                        continue
                    if occupied(tree, branch[3:]):
                        sys.stdout.write(
                            f"sync:watch: skipped #{pr}, live tab or process\n"
                        )
                        continue
                    plan = reviewed_plan(root, tree, branch, head, pr, since)
                    if not plan:
                        continue
                    if (
                        worktrees(root).get(branch) != (tree, head)
                        or not os.path.samestat(
                            os.fstat(marker.fileno()), marker_path.lstat()
                        )
                        or pr_finish.resolve_plan_id(str(tree)) != plan
                    ):
                        continue
                    # The early runner check is only a fast path. Take its actual lock
                    # before changing main. land-after queues sync via the dirty marker,
                    # and the normal release hands that request to the detached runner
                    # after the doctor, so Pitchfork refresh cannot stop a land mid-run.
                    with complete_handoff():
                        runner, status = lockstep_sync.acquire_run_lock(
                            None, wait=False
                        )
                        if runner is None:
                            return rc if status == lockstep_sync.EX_BUSY else 1
                        try:
                            locks = (*claims, marker.fileno(), runner)
                            return (
                                land(root, tree, pr, plan, branch, merge, locks) or rc
                            )
                        finally:
                            lockstep_sync._release_run_lock(runner, root, "main")
        except (pr_finish.LandClaimed, BlockingIOError):
            sys.stdout.write(
                f"sync:watch: skipped #{pr}, active claim, launch or lease\n"
            )
        except errors as exc:
            rc = 1
            flag_lead(
                pr,
                f"Could not verify the worktree or live sessions ({type(exc).__name__}).",
            )
    return rc
