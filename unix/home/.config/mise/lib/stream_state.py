"""Derive each agent stream's state from worktree facts (docs/agent-streams.md, "Stream state").

One helper for every reader, so a state is computed the same way everywhere and never typed by hand:
`agents:launch` (refuses new work while finished work waits), `pr:reship` (re-ships a finished head with no
session), the doctor row `roster-state-drift` (a typed roster state that contradicts the derived one) and
ready:table's blocker owners.

States, in precedence order:

- `launched`: a live herdr tab is named <slug> or its `foreground.cwd` is inside the stream's worktree;
- `finished-unshipped`: the `wt/<slug>` worktree is clean, HEAD has a Stage 1 and a Stage 2 receipt, HEAD is not on
  the base branch, and no open PR already has HEAD as its head (no PR, or a stale PR);
- `staged`: the slug is queued in the committed roster and its worktree exists;
- `queued`: the slug is queued in the committed roster and has no worktree;
- `none`: anything else.

Facts are read only: `git` (worktree list, status, receipts in the git common dir, the per-worktree local-gate
receipt) and one `gh pr list` per repository. Stdlib only and 3.9-compatible: agents:launch runs it from the
sanctioned launcher's fixed PATH, which may resolve the system python3.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import runpy
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

STATES = ("launched", "staged", "queued", "finished-unshipped", "none")
FINISHED_WAIT_SECONDS = 3600
MERGED_LIMIT = 100  # merged PRs of one branch into main; a full page answers "unknown"
PR_LIMIT = (
    1000  # a full page means the list may be truncated: open_prs then answers "unknown"
)
MIN_PROOF_LEN = 15  # agy-code-review-guard.py MIN_PROOF_LEN (a test pins it equal)
RECEIPT_FILENAME = "agy-code-review-receipt.json"
GATE_RECEIPT = "dotfiles-local-gates-v2"
BASE_REF = "refs/remotes/origin/main"
GH_REPO = re.compile(
    r"^(?:[a-z+]+://)?(?:[^@/]+@)?github\.com[:/]+(?P<repo>[A-Za-z0-9._-]+/[A-Za-z0-9._-]+?)(?:\.git)?/?$"
)
ROSTER_ENV = "DOTFILES_ROSTER"

Runner = Callable[[Sequence[str]], "tuple[int, str]"]


def run(argv: Sequence[str], timeout: float = 60.0) -> tuple[int, str]:
    """Run a command without a shell; return (exit code, stdout)."""
    try:
        proc = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)
    return proc.returncode, proc.stdout


def roster_path() -> Path:
    """The typed roster the shepherd publishes (DOTFILES_ROSTER overrides the default)."""
    raw = os.environ.get(ROSTER_ENV, "")
    return (
        Path(raw).expanduser()
        if raw
        else Path.home() / ".local/state/dotfiles-v2/agent-streams/roster.md"
    )


def _real(path: str) -> str:
    return os.path.realpath(os.path.expanduser(path)) if path else ""


def inside(path: str, root: str) -> bool:
    path, root = _real(path), _real(root)
    return bool(path and root) and (
        path == root or path.startswith(root.rstrip("/") + "/")
    )


def worktrees(porcelain: str) -> list[dict]:
    """Every worktree from `git worktree list --porcelain`: path, head, branch (short), main (first entry), prunable
    (its directory is gone: it holds no work, and `git worktree prune` drops it)."""
    out = []
    for index, block in enumerate(porcelain.strip().split("\n\n")):
        fields = dict(
            [*line.split(" ", 1), ""][:2] for line in block.splitlines() if line
        )
        if not fields.get("worktree"):
            continue
        out.append(
            {
                "path": fields["worktree"],
                "head": fields.get("HEAD", ""),
                "branch": fields.get("branch", "").replace("refs/heads/", "", 1),
                "main": index == 0,
                "prunable": "prunable" in fields,
            }
        )
    return out


def load_receipts(common_dir: Path) -> dict | None:
    """The Stage 1/2 receipts shared by every worktree through the git common dir (read-only, never locked). {} when
    no receipt was ever recorded; None when the store cannot be read or parsed (the state is then unknown)."""
    try:
        raw = json.loads((common_dir / RECEIPT_FILENAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    receipts = raw.get("receipts") if isinstance(raw, dict) else None
    return receipts if isinstance(receipts, dict) else None


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _report_ok(report: object, worktree: str, head: str) -> bool:
    """The Stage 1 report the push gate re-checks: the file exists in the worktree, still has its recorded sha256, and
    names HEAD (agy-code-review-guard.py --check-push)."""
    if not isinstance(report, dict) or not report.get("path") or not worktree:
        return False
    path = Path(worktree) / str(report["path"])
    try:
        data = path.read_bytes()
    except OSError:
        return False
    return hashlib.sha256(data).hexdigest() == report.get(
        "sha256"
    ) and head in data.decode("utf-8", errors="replace")


def stage_receipts(
    receipts: dict, head: str, tree: str, worktree: str = ""
) -> tuple[bool, bool, int]:
    """(Stage 1 at HEAD, Stage 2 at HEAD, when the later of the two was recorded in epoch ns).

    Mirrors what the pre-push gate accepts, so a head counted finished can actually be pushed: the entry names this
    commit and tree; Stage 1's review report exists in the worktree unchanged and names HEAD; Stage 2 has a proof of
    MIN_PROOF_LEN characters and a passing --run command (evidence alone does not push), verified no earlier than
    Stage 1 was recorded."""
    entry = receipts.get(head) if head else None
    if (
        not isinstance(entry, dict)
        or entry.get("commit_sha") != head
        or entry.get("tree_sha") != tree
    ):
        return False, False, 0
    stage1 = _report_ok(entry.get("review_report"), worktree, head)
    recorded = _int(entry.get("recorded_at_unix_ns"))
    ver = entry.get("verification")
    ver = ver if isinstance(ver, dict) else {}
    verified = (
        _int(ver.get("verified_at_unix_ns"))
        if ver.get("verified_at") and isinstance(ver.get("verified_at"), str)
        else 0
    )
    commands = ver.get("commands")
    proof = ver.get("proof")
    stage2 = (
        stage1
        and isinstance(proof, str)
        and len(proof.strip()) >= MIN_PROOF_LEN
        and isinstance(commands, list)
        and any(isinstance(c, dict) and c.get("exit_code") == 0 for c in commands)
        and verified >= recorded
        and verified > 0
    )
    return stage1, stage2, max(recorded, verified)


def _pr_rows(
    runner: Runner, origin: str, state: str, limit: int, extra: Sequence[str] = ()
) -> list | None:
    """Same-repository PR rows (forks dropped) in `state`, or None when gh fails or the page may be truncated."""
    match = GH_REPO.search(origin.strip())
    if not match:
        return None
    code, out = runner(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            match.group("repo"),
            "--state",
            state,
            "--limit",
            str(limit),
            *extra,
            "--json",
            "number,headRefName,headRefOid,baseRefName,isCrossRepository",
        ]
    )
    try:
        rows = json.loads(out) if code == 0 else None
    except ValueError:
        rows = None
    if not isinstance(rows, list) or len(rows) >= limit:
        return None
    return [r for r in rows if isinstance(r, dict) and not r.get("isCrossRepository")]


def open_prs(runner: Runner, origin: str) -> dict | None:
    """{branch: {"number", "head", "base"}} for the open same-repository PRs of the origin's GitHub repository, or None when
    gh fails, the list may be truncated, or two open PRs share a head branch (the state is then unknown)."""
    rows = _pr_rows(runner, origin, "open", PR_LIMIT)
    if rows is None:
        return None
    out: dict = {}
    for r in rows:
        branch = str(r.get("headRefName"))
        if branch in out:
            return None
        out[branch] = {
            "number": r.get("number"),
            "head": str(r.get("headRefOid") or ""),
            "base": r["baseRefName"] if isinstance(r.get("baseRefName"), str) else "",
        }
    return out


def merged_into_main(
    runner: Runner, origin: str, branch: str, head: str
) -> bool | None:
    """Whether a same-repository PR from `branch` with head `head` was merged into main (a squash or rebase merge never
    puts the head on origin/main). Asked per branch, so no global page truncates it; None when gh fails or the
    branch's page is full. A PR merged into another branch (a stacked parent) is not shipped."""
    rows = _pr_rows(
        runner, origin, "merged", MERGED_LIMIT, ("--head", branch, "--base", "main")
    )
    if rows is None:
        return None
    return any(str(r.get("headRefOid") or "") == head for r in rows)


def worktree_facts(
    runner: Runner,
    wt: dict,
    receipts: dict,
    prs: dict,
    origin: str = "",
) -> dict:
    """Everything the states need about one wt/* worktree. A read that fails sets "error" (the state is then unknown,
    never "nothing waiting")."""
    path = wt["path"]
    errors = []
    code, out = runner(["git", "-C", path, "rev-parse", "HEAD", "HEAD^{tree}"])
    head, tree = [*out.split(), "", ""][:2] if code == 0 else ("", "")
    if not head:
        errors.append("git rev-parse HEAD failed")
    code, status = runner(
        ["git", "-C", path, "status", "--porcelain=v1", "--untracked-files=all"]
    )
    if code != 0:
        errors.append("git status failed")
    # A commit between the two reads would pair the old HEAD's receipts with a clean tree: read HEAD again.
    again = runner(["git", "-C", path, "rev-parse", "HEAD"])
    if again[0] != 0:
        errors.append("git rev-parse HEAD failed")
    stable = bool(head) and again[0] == 0 and again[1].strip() == head
    clean = code == 0 and not status.strip() and stable
    source, source_tree = head, tree
    pr = prs.get(wt["branch"])
    # A new PR defaults to main. An existing PR needs a confirmed main target
    # before either its review or its local gates can use ancestor evidence.
    targets_main = pr is None or pr.get("base") == "main"
    here = Path(__file__).resolve()
    proof = {}
    in_repo = here.parts[-6:] == (
        "unix",
        "home",
        ".config",
        "mise",
        "lib",
        "stream_state.py",
    )
    if stable and targets_main and in_repo:
        helper = here.parents[5] / "tasks/py/pr_ship_receipts.py"
        if helper.is_file():
            proof = runpy.run_path(str(helper))
    if proof and head not in receipts and receipts:
        source = proof["stage_source"](Path(path), receipts, head)
        if source != head:
            rc, out = runner(["git", "-C", path, "rev-parse", f"{source}^{{tree}}"])
            source_tree = out.strip() if rc == 0 else ""
            entry = receipts[source]
            verification = proof["verification_for_tree"](Path(path), entry, tree)
            receipts = {source: dict(entry, verification=verification)}
    stage1, stage2, finished_ns = stage_receipts(receipts, source, source_tree, path)
    code, gate_path = runner(
        [
            "git",
            "-C",
            path,
            "rev-parse",
            "--path-format=absolute",
            "--git-path",
            GATE_RECEIPT,
        ]
    )
    if code != 0:
        errors.append("git rev-parse --git-path failed")
    gate_file = Path(gate_path.strip())
    if code == 0 and proof:
        gate = bool(proof["gate_source"](Path(path), gate_file, head))
    else:
        try:
            gate = (
                code == 0
                and bool(head)
                and gate_file.read_bytes() == (head + "\n").encode("ascii")
            )
        except OSError:
            gate = False
    if not gate and code == 0 and stable and in_repo:
        # A focused run (#1179) has its own receipt. It holds for this exact commit and target branch only.
        scope = here.parents[5] / "tasks/py/pytest_scope.py"
        if scope.is_file():
            focused = runpy.run_path(str(scope))
            gate = focused["qualifies"](
                Path(path),
                gate_file.with_name(focused["GATES_RECEIPT"]),
                head,
                pr["base"] if pr else "main",
            )
    ancestor = (
        runner(["git", "-C", path, "merge-base", "--is-ancestor", head, BASE_REF])[0]
        if head
        else 1
    )
    if ancestor not in (0, 1):
        errors.append("git merge-base failed")
    on_base = ancestor == 0
    # Any open same-repository PR whose head is HEAD ships it, whatever its branch is called.
    pr_at_head = bool(head) and any(p.get("head") == head for p in prs.values())
    if (
        origin
        and head
        and clean
        and stage1
        and stage2
        and not on_base
        and not pr_at_head
    ):
        merged = merged_into_main(runner, origin, wt["branch"], head)
        if merged is None:
            errors.append(
                f"cannot list merged PRs of {wt['branch']} (`gh pr list` failed or hit its limit)"
            )
        on_base = bool(merged)
    return {
        "path": path,
        "branch": wt["branch"],
        "slug": wt["branch"][3:] if wt["branch"].startswith("wt/") else "",
        "head": head,
        "clean": clean,
        "stage1": stage1,
        "stage2": stage2,
        "finished_ns": finished_ns,
        "gate": gate,
        "on_base": on_base,
        "pr": pr,
        "pr_at_head": pr_at_head,
        "error": "; ".join(dict.fromkeys(errors)),
    }


def is_finished_unshipped(facts: dict) -> bool:
    pr = facts.get("pr")
    return bool(
        facts.get("head")
        and facts.get("clean")
        and facts.get("stage1")
        and facts.get("stage2")
        and not facts.get("on_base")
        and not facts.get("pr_at_head")
        and not (pr and pr.get("head") == facts.get("head"))
    )


def collect(runner: Runner, caller: Path) -> tuple[list[dict], str]:
    """Facts for every wt/* worktree of the caller's repository; (facts, error) where error names a failed read."""
    code, porcelain = runner(
        ["git", "-C", str(caller), "worktree", "list", "--porcelain"]
    )
    if code != 0:
        return [], f"{caller} is not in a git repository (git worktree list failed)"
    code, common = runner(
        [
            "git",
            "-C",
            str(caller),
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
        ]
    )
    receipts = load_receipts(Path(common.strip())) if code == 0 else None
    if receipts is None:
        return (
            [],
            f"cannot read the review receipts ({RECEIPT_FILENAME} in the git common dir)",
        )
    if (
        runner(
            ["git", "-C", str(caller), "rev-parse", "--verify", "--quiet", BASE_REF]
        )[0]
        != 0
    ):
        return (
            [],
            f"{BASE_REF} is missing (`git fetch origin main`); cannot tell merged work from unshipped",
        )
    _, origin = runner(
        ["git", "-C", str(caller), "config", "--get", "remote.origin.url"]
    )
    prs = open_prs(runner, origin)
    if prs is None:
        return [], "cannot list open PRs (`gh pr list` failed or hit its limit)"
    rows = [
        wt
        for wt in worktrees(porcelain)
        if not wt["main"]
        and wt["branch"].startswith("wt/")
        # Only a vanished directory holds no work; a prunable row whose directory exists (its .git file is gone)
        # stays, so its failed reads make the state unknown.
        and not (wt["prunable"] and not os.path.isdir(wt["path"]))
    ]
    facts = [worktree_facts(runner, wt, receipts, prs, origin.strip()) for wt in rows]
    broken = [f"{f['path']}: {f['error']}" for f in facts if f["error"]]
    if broken:
        return [], "cannot read " + "; ".join(broken)
    return facts, ""


def launched(slug: str, worktree: str, tabs: Sequence[tuple[str, str]]) -> bool:
    """tabs: (tab name, foreground.cwd) of every live local tab."""
    return any(
        name == slug or (worktree and cwd and inside(cwd, worktree))
        for name, cwd in tabs
    )


def derive(
    slug: str,
    facts: dict | None,
    queued: Sequence[str],
    tabs: Sequence[tuple[str, str]],
) -> str:
    worktree = facts["path"] if facts else ""
    if launched(slug, worktree, tabs):
        return "launched"
    if facts and is_finished_unshipped(facts):
        return "finished-unshipped"
    if slug in queued:
        return "staged" if facts else "queued"
    return "none"


def finished_waiting(
    all_facts: Sequence[dict],
    tabs: Sequence[tuple[str, str]],
    now_ns: int,
    exclude: str = "",
    wait_seconds: int = FINISHED_WAIT_SECONDS,
) -> list[dict]:
    """finished-unshipped worktrees with no live session, finished more than wait_seconds ago."""
    return [
        f
        for f in all_facts
        if f["slug"] != exclude
        and is_finished_unshipped(f)
        and not launched(f["slug"], f["path"], tabs)
        and (
            now_ns - f["finished_ns"] > wait_seconds * 1_000_000_000
            or f["finished_ns"] > now_ns
        )
    ]


def describe(facts: dict) -> str:
    pr = facts.get("pr")
    where = f"PR #{pr['number']} head {pr['head'][:8]}" if pr else "no open PR"
    gate = "gate receipt at HEAD" if facts.get("gate") else "no gate receipt at HEAD"
    return f"{facts['path']} ({facts['branch']} at {facts['head'][:8]}; Stage 1+2 at HEAD; {gate}; {where})"


# --- typed roster ------------------------------------------------------------------------------------------------

# The first word of a typed state cell, and the derived states it is compatible with. A cell whose first word is not
# listed claims nothing (a note); "hold" says only "not running and not finished".
TYPED = {
    "launched": {"launched"},
    "running": {"launched"},
    "working": {"launched"},
    "staged": {"staged"},
    "queued": {"queued", "staged"},
    "hold": {"queued", "staged", "none"},
    "held": {"queued", "staged", "none"},
    "waiting": {"queued", "staged", "none"},
    "finished-unshipped": {"finished-unshipped"},
    "none": {"none"},
}
NEEDS_GATES = re.compile(r"needs\s+(?:local\s+)?gates", re.IGNORECASE)
_CELL_WORD = re.compile(r"[A-Za-z][A-Za-z-]*")
_SLUG = re.compile(r"[a-z0-9][a-z0-9_.:-]*")


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def stream_slug(cell: str) -> str:
    """`vm:rc`, `wt/vm-rc`, `**vm-rc**` -> vm-rc; empty when the cell does not start with a stream name."""
    text = cell.strip().strip("*`").strip()
    text = text[3:] if text.startswith("wt/") else text
    match = _SLUG.match(text.lower())
    return match.group(0).replace(":", "-").rstrip(".-") if match else ""


def parse_roster(text: str) -> list[dict]:
    """Rows of every markdown table whose header has `stream` and `state` columns: slug, typed cell, line number."""
    rows: list[dict] = []
    cols: tuple[int, int] | None = None
    for number, line in enumerate(text.splitlines(), 1):
        if not line.lstrip().startswith("|"):
            cols = None
            continue
        cells = _cells(line)
        lowered = [c.strip("*`_ ").lower() for c in cells]
        if "stream" in lowered and "state" in lowered:
            cols = (lowered.index("stream"), lowered.index("state"))
            continue
        if cols is None or all(set(c) <= set("-: ") for c in cells):
            continue
        if max(cols) >= len(cells):
            continue
        slug = stream_slug(cells[cols[0]])
        if slug:
            rows.append({"slug": slug, "typed": cells[cols[1]], "line": number})
    return rows


def typed_word(cell: str) -> str:
    match = _CELL_WORD.search(cell.strip("*` "))
    return match.group(0).lower() if match else ""


def roster_drift(
    text: str,
    label: str,
    all_facts: Sequence[dict],
    queued: Sequence[str],
    tabs: Sequence[tuple[str, str]],
) -> tuple[list[str], int]:
    """(one line per typed roster row that contradicts its derived state, rows checked)."""
    by_slug = {f["slug"]: f for f in all_facts}
    rows = parse_roster(text)
    out = []
    for row in rows:
        facts = by_slug.get(row["slug"])
        why = drift(row, derive(row["slug"], facts, queued, tabs), facts)
        if why:
            out.append(f"{label}:{row['line']} {row['slug']}: {why}")
    return out, len(rows)


def drift(row: dict, derived: str, facts: dict | None) -> str:
    """Why a typed roster row contradicts the derived facts; empty when it does not."""
    word = typed_word(row["typed"])
    allowed = TYPED.get(word)
    if allowed is not None and derived not in allowed:
        return f"typed {row['typed']!r} but derived {derived}" + (
            f": {describe(facts)}" if facts and derived == "finished-unshipped" else ""
        )
    if facts and facts.get("gate") and NEEDS_GATES.search(row["typed"]):
        return (
            f"typed {row['typed']!r} but the local-gate receipt is at HEAD "
            f"{facts['head'][:8]} ({facts['path']})"
        )
    return ""
