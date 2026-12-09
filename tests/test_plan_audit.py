"""pwf:landed-audit buckets plans by verified PR evidence and `--apply` touches merged-open only.

Fixtures only: throwaway `.planning` trees, a scratch git repo and a stubbed PR list; no real plan,
no `gh`, and stub planning-with-files scripts (so these tests run without PWF installed).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from tasks_py_loader import load_module

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "tasks/py/plan_audit.py"

PLAN = """# Task Plan: Fixture

## Phases

### Phase 1: Discovery
- **Status:** complete

### Phase 2: Implementation
- **Status:** in_progress

## Errors Encountered
"""
CLOSED = PLAN.replace("in_progress", "complete")
CARRIED = PLAN.replace(
    "- **Status:** in_progress\n",
    "- **Status:** in_progress\n- **Carried forward:** live deploy\n",
)
# A Carried forward line under a level-3 subsection of the phase, not under the phase itself.
CARRIED_SUB = PLAN.replace(
    "- **Status:** in_progress\n",
    "- **Status:** in_progress\n\n### Notes\n- **Carried forward:** live deploy\n",
)

PHASE_STATUS = r"""#!/bin/sh
f=".planning/$PLAN_ID/task_plan.md"
awk -v n="$1" '/^### Phase /{inp=($3==n":")} inp && /Status:/{sub(/Status:\*\* *[a-z_]+/,"Status:** complete")} {print}' "$f" > "$f.new" && mv "$f.new" "$f"
"""
ATTEST = "#!/bin/sh\nexit 0\n"
SET_ACTIVE = """#!/bin/sh
[ "$1" = "--archive" ] && [ "$3" = "--yes" ] || exit 2
mkdir -p .planning/.archive && mv ".planning/$2" ".planning/.archive/$2"
"""


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
        stdin=subprocess.DEVNULL,
    ).stdout.strip()


def _repo(tmp_path: Path) -> tuple:
    root = tmp_path / "main"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "commit", "-q", "--allow-empty", "-m", "merged work")
    return root, _git(root, "rev-parse", "HEAD")


def _plan(root: Path, plan_id: str, text: str) -> None:
    d = root / ".planning" / plan_id
    d.mkdir(parents=True)
    (d / "task_plan.md").write_text(text, encoding="utf-8")
    (d / "progress.md").write_text("# Progress\n", encoding="utf-8")


def _pr(number: int, branch: str, state: str, sha: str = "", merged: str = "") -> dict:
    return {
        "number": number,
        "state": state,
        "headRefName": branch,
        "mergeCommit": {"oid": sha} if sha else None,
        "mergedAt": merged,
    }


def _fixture(tmp_path: Path) -> tuple:
    root, sha = _repo(tmp_path)
    ids = {
        "closed": "2026-12-01-done",
        "merged": "2026-12-01-landed",
        "agent": "2026-12-01-agent-landed",
        "open": "2026-12-01-inflight",
        "closedpr": "2026-12-01-abandoned",
        "carried": "2026-12-01-carry",
        "unknown": "2026-12-01-orphan",
        "stale": "2026-12-01-reused",
        "dup1": "2026-11-30-twin",
        "dup2": "2026-12-01-twin",
        "unmergedbranch": "2026-12-01-wip",
        "offmain": "2026-12-01-offmain",
    }
    _plan(root, ids["closed"], CLOSED)
    for key in (
        "merged",
        "agent",
        "open",
        "closedpr",
        "unknown",
        "stale",
        "dup1",
        "dup2",
        "unmergedbranch",
        "offmain",
    ):
        _plan(root, ids[key], PLAN)
    _plan(root, ids["carried"], CARRIED)
    (root / ".planning" / ".archive" / "2020-01-01-old").mkdir(parents=True)
    (root / ".planning" / ".archive" / "2020-01-01-old" / "task_plan.md").write_text(
        PLAN
    )
    _git(root, "branch", "wt/wip")
    _git(root, "checkout", "-q", "wt/wip")
    _git(root, "commit", "-q", "--allow-empty", "-m", "unmerged commit")
    _git(root, "checkout", "-q", "main")
    prs = [
        # An older open PR on the same branch must not hide the newer merged one.
        _pr(9, "wt/landed", "OPEN"),
        _pr(10, "wt/landed", "MERGED", sha, "2026-12-01T10:00:00Z"),
        _pr(11, "agent/agent-landed", "MERGED", sha, "2026-12-01T10:00:00Z"),
        _pr(12, "wt/inflight", "OPEN"),
        _pr(13, "wt/abandoned", "CLOSED"),
        _pr(14, "wt/reused", "MERGED", sha, "2026-11-01T10:00:00Z"),
        _pr(15, "wt/twin", "MERGED", sha, "2026-12-01T10:00:00Z"),
        _pr(16, "wt/offmain", "MERGED", "f" * 40, "2026-12-01T10:00:00Z"),
        _pr(17, "wt/carry", "MERGED", sha, "2026-12-01T10:00:00Z"),
    ]
    return root, ids, prs, sha


def _audit(root: Path, prs: list, tmp_path: Path, *extra: str, env=None):
    prs_file = tmp_path / "prs.json"
    prs_file.write_text(json.dumps(prs), encoding="utf-8")
    full_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("PLAN_ID", "PLAN_AUDIT_ALLOW_PRS_JSON")
    }
    full_env.update(env or {})
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(SCRIPT),
            "--main-root",
            str(root),
            "--prs-json",
            str(prs_file),
            *extra,
        ],
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
        env=full_env,
    )


def _buckets(root: Path, prs: list, tmp_path: Path) -> dict:
    proc = _audit(root, prs, tmp_path, "--json")
    assert proc.returncode == 0, proc.stderr
    return {p["plan_id"]: p for p in json.loads(proc.stdout)["plans"]}


def test_every_plan_lands_in_exactly_one_bucket(tmp_path: Path) -> None:
    root, ids, prs, sha = _fixture(tmp_path)
    got = _buckets(root, prs, tmp_path)
    expected = {
        "closed": "closed",
        "merged": "merged-open",
        "agent": "merged-open",
        "open": "unmerged",
        "closedpr": "unmerged",
        "carried": "carried-forward",  # merged PR, but a Carried forward line wins
        "unknown": "unknown",
        "stale": "unknown",  # PR merged before the plan existed: a reused branch name
        "dup1": "unknown",  # two plans share one slug: ambiguous
        "dup2": "unknown",
        "unmergedbranch": "unmerged",  # branch with commits outside main, no PR
        "offmain": "unknown",  # merge commit not on main
    }
    assert {k: got[v]["bucket"] for k, v in ids.items()} == expected
    assert ".archive" not in "".join(got) and "2020-01-01-old" not in got
    assert got[ids["merged"]]["pr"] == 10
    assert got[ids["merged"]]["merge_sha"] == sha
    assert got[ids["agent"]]["merge_sha"] == sha
    assert got[ids["unknown"]]["merge_sha"] is None


def test_newest_pr_decides_and_a_name_alone_is_not_evidence(tmp_path: Path) -> None:
    root, ids, prs, _ = _fixture(tmp_path)
    # A later closed-unmerged PR on the same branch overrides an older merged one.
    prs.append(_pr(30, "wt/landed", "CLOSED"))
    got = _buckets(root, prs, tmp_path)
    assert got[ids["merged"]]["bucket"] == "unmerged"
    # No PR list entry at all: the plan name alone never proves a merge.
    assert _buckets(root, [], tmp_path)[ids["merged"]]["bucket"] == "unknown"


def test_preview_writes_nothing(tmp_path: Path) -> None:
    root, _ids, prs, _ = _fixture(tmp_path)

    def snapshot() -> dict:
        return {
            str(p): p.read_bytes() if p.is_file() else None
            for p in root.rglob("*")
            if ".git/" not in str(p)
        }

    before = snapshot()
    proc = _audit(root, prs, tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert "counts:" in proc.stdout and "preview only" in proc.stdout
    assert snapshot() == before


def test_apply_closes_and_archives_merged_open_only(tmp_path: Path) -> None:
    root, ids, prs, sha = _fixture(tmp_path)
    scripts = tmp_path / "pwf"
    scripts.mkdir()
    for name, body in (
        ("phase-status.sh", PHASE_STATUS),
        ("attest-plan.sh", ATTEST),
        ("set-active-plan.sh", SET_ACTIVE),
    ):
        (scripts / name).write_text(body, encoding="utf-8")
    # A live worktree for one merged-open plan: it must be skipped.
    _git(root, "worktree", "add", "-q", "-b", "wt/agent-landed", str(tmp_path / "wt"))
    live = tmp_path / "wt" / ".planning" / ids["agent"]
    live.mkdir(parents=True)
    (live / "task_plan.md").write_text(PLAN, encoding="utf-8")
    snapshot = {
        k: (root / ".planning" / v / "task_plan.md").read_text()
        for k, v in ids.items()
        if k != "merged"
    }
    proc = _audit(
        root,
        prs,
        tmp_path,
        "--apply",
        env={"PWF_SCRIPTS_DIR": str(scripts), "PLAN_AUDIT_ALLOW_PRS_JSON": "1"},
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert f"{ids['merged']}: closed and archived" in proc.stdout
    assert f"{ids['agent']}: skipped: its worktree still exists" in proc.stdout
    archived = root / ".planning" / ".archive" / ids["merged"]
    assert "in_progress" not in (archived / "task_plan.md").read_text()
    assert f"Landed: PR #10 merged {sha}" in (archived / "progress.md").read_text()
    assert not (root / ".planning" / ids["merged"]).exists()
    # Every other plan is byte-for-byte untouched.
    for key, text in snapshot.items():
        assert (root / ".planning" / ids[key] / "task_plan.md").read_text() == text, key


def test_apply_refuses_off_main(tmp_path: Path) -> None:
    root, _, prs, _ = _fixture(tmp_path)
    _git(root, "checkout", "-q", "-b", "other")
    proc = _audit(
        root, prs, tmp_path, "--apply", env={"PLAN_AUDIT_ALLOW_PRS_JSON": "1"}
    )
    assert proc.returncode == 1 and "branch main" in proc.stderr


def test_carried_forward_under_a_level_3_subsection_is_seen() -> None:
    """The phase block survives a `### Notes` subsection (the #338 HEADING gap)."""
    close = load_module("plan_close")
    assert close.parse_phases(CARRIED_SUB) == [
        (1, "complete", False, False),
        (2, "in_progress", True, False),
    ]
    assert close.parse_phases(CARRIED)[1][2] is True


def test_parse_phases_sees_open_items_with_any_list_marker() -> None:
    """phase-status.sh recognises `-`, `*`, `+` and numbered items; open detection must too."""
    close = load_module("plan_close")
    text = (
        "### Phase 1: Work\n"
        "* [ ] star\n"
        "1. [ ] numbered\n"
        "    - [ ] nested\n"
        "- [x] done\n"
        "- **Status:** pending\n"
    )
    assert close.parse_phases(text) == [(1, "pending", False, True)]


def test_doctor_check_warns_only_for_merged_open(tmp_path: Path, monkeypatch) -> None:
    doc = load_module("doctor_checks")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    root, ids, prs, _ = _fixture(tmp_path)
    prs_file = tmp_path / "prs.json"
    prs_file.write_text(json.dumps(prs), encoding="utf-8")

    def runner(cmd: list) -> str:
        return subprocess.run(
            [*cmd, "--prs-json", str(prs_file)],
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
        ).stdout

    warns, _ = doc.check_landed_plan_open_phases(root, runner=runner)
    assert any(ids["merged"] in w for w in warns) and not any(
        ids["open"] in w for w in warns
    )
    # Quiet once the audit is clean: nothing merged-open remains.
    clean = [p for p in prs if p["state"] != "MERGED"]
    prs_file.write_text(json.dumps(clean), encoding="utf-8")
    assert doc.check_landed_plan_open_phases(root, runner=runner)[0] == []
    # A failing audit (gh offline) skips instead of failing.
    assert doc.check_landed_plan_open_phases(root, runner=lambda c: "")[0] == []
    monkeypatch.setenv("CI", "1")
    assert doc.check_landed_plan_open_phases(root, runner=runner)[0] == []


def test_warn_mode_skips_when_gh_is_unavailable(tmp_path: Path) -> None:
    root, _ = _repo(tmp_path)
    env = {k: v for k, v in os.environ.items() if k != "PLAN_ID"}
    bin_dir = tmp_path / "gitonly"
    bin_dir.mkdir()
    (bin_dir / "git").symlink_to(shutil.which("git") or "git")
    env["PATH"] = str(bin_dir)
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), "--warn", "--main-root", str(root)],
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
        env=env,
    )
    assert proc.returncode == 0 and "skipped (gh is not installed)" in proc.stdout


def test_apply_refuses_a_hand_supplied_pr_list(tmp_path: Path) -> None:
    root, _, prs, _ = _fixture(tmp_path)
    proc = _audit(root, prs, tmp_path, "--apply")
    assert proc.returncode == 2 and "live gh evidence" in proc.stderr


def test_review_hardening_cases(tmp_path: Path) -> None:
    root, sha = _repo(tmp_path)
    merged = _pr(1, "wt/reborn", "MERGED", sha, "2026-12-01T10:00:00Z")
    _plan(
        root, "2026-12-01-reborn", PLAN
    )  # merged PR, but the branch has newer commits
    _git(root, "branch", "wt/reborn")
    _git(root, "checkout", "-q", "wt/reborn")
    _git(root, "commit", "-q", "--allow-empty", "-m", "after the merge")
    _git(root, "checkout", "-q", "main")
    _plan(root, "2026-12-01-parked", PLAN.replace("in_progress", "blocked"))
    _plan(root, "2026-12-01-fork", PLAN)
    _plan(root, "2026-12-01-reused", PLAN)  # an archived plan already used this slug
    (root / ".planning/.archive/2026-11-01-reused").mkdir(parents=True)
    forkpr = dict(_pr(2, "wt/fork", "MERGED", sha, "2026-12-01T10:00:00Z"))
    forkpr["isCrossRepository"] = True
    prs = [
        merged,
        _pr(3, "wt/parked", "MERGED", sha, "2026-12-01T10:00:00Z"),
        forkpr,
        _pr(4, "wt/reused", "MERGED", sha, "2026-12-01T10:00:00Z"),
    ]
    got = _buckets(root, prs, tmp_path)
    assert got["2026-12-01-reborn"]["bucket"] == "unmerged"
    assert got["2026-12-01-parked"]["bucket"] == "carried-forward"
    assert got["2026-12-01-fork"]["bucket"] == "unknown"
    assert got["2026-12-01-reused"]["bucket"] == "unknown"


def test_a_branch_checked_out_in_a_worktree_marks_the_plan_live(tmp_path: Path) -> None:
    root, sha = _repo(tmp_path)
    _plan(root, "2026-12-01-busy", PLAN)  # the worktree never copied the plan dir
    _git(root, "worktree", "add", "-q", "-b", "wt/busy", str(tmp_path / "busywt"))
    prs = [_pr(5, "wt/busy", "MERGED", sha, "2026-12-01T10:00:00Z")]
    got = _buckets(root, prs, tmp_path)["2026-12-01-busy"]
    assert got["live_worktree"] is True


def test_apply_reports_a_failing_close_and_exits_nonzero(tmp_path: Path) -> None:
    root, sha = _repo(tmp_path)
    _plan(root, "2026-12-01-boom", PLAN)
    scripts = tmp_path / "pwf"
    scripts.mkdir()
    (scripts / "phase-status.sh").write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    prs = [_pr(6, "wt/boom", "MERGED", sha, "2026-12-01T10:00:00Z")]
    env = {"PWF_SCRIPTS_DIR": str(scripts), "PLAN_AUDIT_ALLOW_PRS_JSON": "1"}
    proc = _audit(root, prs, tmp_path, "--apply", env=env)
    assert proc.returncode == 1 and "close failed" in proc.stdout
    assert (root / ".planning/2026-12-01-boom/task_plan.md").exists()


def test_unreadable_worktree_listing_marks_every_plan_live(
    tmp_path: Path, monkeypatch
) -> None:
    root, ids, prs, _ = _fixture(tmp_path)
    mod = load_module("plan_audit")
    monkeypatch.setattr(mod, "live_worktree_slugs", lambda _root: None)
    rows = {r["plan_id"]: r for r in mod.audit(root, prs)}
    assert rows[ids["merged"]]["bucket"] == "merged-open"
    assert rows[ids["merged"]]["live_worktree"] is True


def test_failed_archive_is_retried_by_the_next_apply(tmp_path: Path) -> None:
    root, ids, prs, _sha = _fixture(tmp_path)
    bad, good = tmp_path / "bad", tmp_path / "good"
    for d, set_active in ((bad, "#!/bin/sh\nexit 1\n"), (good, SET_ACTIVE)):
        d.mkdir()
        for name, body in (
            ("phase-status.sh", PHASE_STATUS),
            ("attest-plan.sh", ATTEST),
            ("set-active-plan.sh", set_active),
        ):
            (d / name).write_text(body, encoding="utf-8")
    env = {"PLAN_AUDIT_ALLOW_PRS_JSON": "1"}
    first = _audit(
        root, prs, tmp_path, "--apply", env={**env, "PWF_SCRIPTS_DIR": str(bad)}
    )
    assert first.returncode == 1 and "archive failed" in first.stdout
    # The close succeeded and the archive did not: closed, unarchived, report-visible.
    assert _buckets(root, prs, tmp_path)[ids["merged"]]["bucket"] == "closed-unarchived"
    warn = _audit(root, prs, tmp_path, "--warn")
    assert f"{ids['merged']} is closed but still unarchived" in warn.stdout
    second = _audit(
        root, prs, tmp_path, "--apply", env={**env, "PWF_SCRIPTS_DIR": str(good)}
    )
    assert second.returncode == 0, second.stderr + second.stdout
    assert f"{ids['merged']}: archived" in second.stdout
    assert (root / ".planning" / ".archive" / ids["merged"]).is_dir()
    assert not (root / ".planning" / ids["merged"]).exists()
    # A plan that is merely closed, with no verified landing, is never archived.
    assert (root / ".planning" / ids["closed"]).is_dir()


def test_landed_marker_pr_outside_the_list_is_looked_up_and_guarded() -> None:
    mod = load_module("plan_audit")
    sha = "a" * 40
    landed = f"- Landed: PR #7 merged {sha[:9]} (plan closed by pr:land)\n"
    pr = _pr(7, "wt/outside", "MERGED", sha, "2026-12-01T10:00:00Z")

    def classify(plan_id, progress, prs, lookup):
        return mod.classify(
            plan_id,
            CLOSED,
            prs,
            {"outside": 1},
            progress=progress,
            lookup_pr_fn=lookup,
            on_main_fn=lambda _sha: True,
            branch_state_fn=lambda _names: "merged",
        )["bucket"]

    pid = "2026-12-01-outside"
    # Absent from the bulk list: looked up by number, then verified like any listed PR.
    assert classify(pid, landed, [], lambda n: pr if n == 7 else None) == (
        "closed-unarchived"
    )
    # A failed lookup, an undated plan and a PR with no merge date all stay merely closed.
    assert classify(pid, landed, [], lambda _n: None) == "closed"
    assert classify("outside", landed, [pr], None) == "closed"
    assert classify(pid, landed, [{**pr, "mergedAt": ""}], None) == "closed"


def test_undated_plan_never_classifies_as_merged_open() -> None:
    mod = load_module("plan_audit")
    sha = "b" * 40
    pr = _pr(8, "wt/legacy", "MERGED", sha, "2026-12-01T10:00:00Z")
    row = mod.classify(
        "legacy",
        PLAN,
        [pr],
        {"legacy": 1},
        on_main_fn=lambda _sha: True,
        branch_state_fn=lambda _names: "merged",
    )
    assert row["bucket"] == "unknown" and "cannot be tied" in row["evidence"]
