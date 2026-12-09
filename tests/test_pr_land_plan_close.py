"""pr:land closes the landed plan's phases (it used to leave them in_progress or pending).

shipkit copies `.planning/<PLAN_ID>` from the worktree into the main checkout while removing the
worktree, then runs the land-post hook. Nothing marked the phases complete, so every landed plan
stayed `in_progress`/`pending` and `set-active-plan.sh --archive` warned. The end-to-end test runs
the real `tasks/pr/land` with real shipkit and a `gh` stub; the helper tests pin the fail-closed
and carried-forward rules. Fixtures only: no real plan is read or written.
"""

import hashlib
import json
import os
import pwd
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_pr_land import FAKE_MISE, LAND, _copy_shipkit_hooks, _write_gh_stub

REPO_ROOT = LAND.parents[2]
HELPER = REPO_ROOT / "tasks/py/plan_close.py"
PLAN_ID = "2026-12-01-fixture-plan"
OTHER_ID = "2026-11-30-other-plan"

PLAN = """# Task Plan: Fixture

## Goal
Fixture goal

## Current Phase
Phase 2

## Phases

### Phase 1: Discovery
- [x] Done
- **Status:** complete

### Phase 2: Implementation
- [ ] Execute
- **Status:** in_progress

### Phase 3: Delivery
- [ ] Deliver
- **Status:** pending

## Errors Encountered
| Error | Resolution |
|-------|------------|
"""

CARRIED = PLAN.replace(
    "- [ ] Deliver\n",
    "- [ ] Deliver\n- **Carried forward:** live deploy tracked in issue 123\n",
)


def _pwf_scripts() -> Path:
    """The installed planning-with-files scripts, as pwf:status finds them."""
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)  # the test HOME is a throwaway
    candidates = [
        home
        / ".local/share/agy-pwf/current/.agents/skills/planning-with-files/scripts",
        home / ".agents/skills/planning-with-files/scripts",
    ]
    for cand in candidates:
        if (cand / "phase-status.sh").is_file():
            return cand
    pytest.skip("planning-with-files scripts are not installed")


def _statuses(plan: Path) -> list:
    return [
        line.split("**Status:**")[1].strip()
        for line in plan.read_text(encoding="utf-8").splitlines()
        if "**Status:**" in line
    ]


def _attest(plan_dir: Path) -> None:
    digest = hashlib.sha256((plan_dir / "task_plan.md").read_bytes()).hexdigest()
    (plan_dir / ".attestation").write_text(digest + "\n", encoding="utf-8")


def _make_plan(root: Path, plan_id: str, text: str) -> Path:
    plan_dir = root / ".planning" / plan_id
    plan_dir.mkdir(parents=True)
    (plan_dir / "task_plan.md").write_text(text, encoding="utf-8")
    (plan_dir / "progress.md").write_text("# Progress\n", encoding="utf-8")
    _attest(plan_dir)
    return plan_dir


def _run_helper(root: Path, plan_id: str, scripts: Path, *extra: str):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PLAN")}
    env["PWF_SCRIPTS_DIR"] = str(scripts)
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(HELPER),
            "--main-root",
            str(root),
            "--plan-id",
            plan_id,
            "--pr",
            "7",
            "--merge-sha",
            "a" * 40,
            *extra,
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )


def test_pr_land_marks_landed_plan_phases_complete(tmp_path):
    scripts = _pwf_scripts()
    origin, main, feature, bin_dir = (
        tmp_path / n for n in ("origin", "main", "feature", "bin")
    )
    bin_dir.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{env['PATH']}",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        XDG_STATE_HOME=str(tmp_path / "state"),
        PLAN_ID=PLAN_ID,
        usage_pr="1",
    )
    for key in ("usage_skip_learn_check", "FAKE_SYNC_FAIL", "PWF_PLAN_ROOT"):
        env.pop(key, None)

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=f@example.com", *args],
            cwd=tmp_path,
            env=env,
            text=True,
        ).strip()

    git("init", "-q", "-b", "main", str(origin))
    _copy_shipkit_hooks(origin)
    helper = origin / "tasks/py/plan_close.py"
    helper.parent.mkdir(parents=True, exist_ok=True)
    if HELPER.is_file():
        shutil.copyfile(HELPER, helper)
    (origin / ".gitignore").write_text(".planning/\n", encoding="utf-8")
    (origin / "uv.lock").write_text("v1\n", encoding="utf-8")
    (origin / "pyproject.toml").write_text("v1\n", encoding="utf-8")
    git("-C", str(origin), "add", ".")
    git("-C", str(origin), "commit", "-q", "-m", "Merged PR")
    merged = git("-C", str(origin), "rev-parse", "HEAD")
    git("clone", "-q", str(origin), str(main))
    git("-C", str(main), "worktree", "add", "-q", "-b", "wt/fixture", str(feature))

    reviews = tmp_path / "state" / "agy-learn" / "reviews.jsonl"
    reviews.parent.mkdir(parents=True)
    reviews.write_text(
        json.dumps(
            {"plan_id": PLAN_ID, "outcome": "no_new_proposals", "timestamp_unix_ns": 1}
        )
        + "\n",
        encoding="utf-8",
    )
    _write_gh_stub(bin_dir, merged)
    log, stamp = tmp_path / "mise.log", tmp_path / "venv.stamp"
    stamp.write_text("v1\nv1", encoding="utf-8")
    mise = bin_dir / "mise"
    mise.write_text(
        FAKE_MISE.replace("{log}", str(log)).replace("{stamp}", str(stamp)),
        encoding="utf-8",
    )
    mise.chmod(0o755)
    hc = bin_dir / "hc"
    hc.write_text("#!/bin/sh\necho '[]'\n", encoding="utf-8")
    hc.chmod(0o755)
    fixture_scripts = Path(env["HOME"]) / ".agents/skills/planning-with-files/scripts"
    fixture_scripts.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(scripts, fixture_scripts)

    # The worktree's plan has open phases; an unrelated plan already sits in main.
    _make_plan(feature, PLAN_ID, PLAN)
    other = _make_plan(main, OTHER_ID, PLAN)
    other_before = (other / "task_plan.md").read_bytes()

    result = subprocess.run(
        ["bash", str(LAND)],
        cwd=feature,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert not feature.exists(), out

    kept = main / ".planning" / PLAN_ID
    assert (kept / "task_plan.md").is_file(), out
    assert _statuses(kept / "task_plan.md") == ["complete"] * 3, out
    progress = (kept / "progress.md").read_text(encoding="utf-8")
    assert f"merged {merged}" in progress and "PR #1" in progress, progress
    attested = (kept / ".attestation").read_text(encoding="utf-8").strip()
    assert attested == hashlib.sha256((kept / "task_plan.md").read_bytes()).hexdigest()
    assert (other / "task_plan.md").read_bytes() == other_before


def test_plan_close_is_idempotent(tmp_path):
    scripts = _pwf_scripts()
    plan_dir = _make_plan(tmp_path, PLAN_ID, PLAN)
    first = _run_helper(tmp_path, PLAN_ID, scripts)
    assert first.returncode == 0, first.stdout + first.stderr
    snapshot = {p.name: p.read_bytes() for p in plan_dir.iterdir() if p.is_file()}
    second = _run_helper(tmp_path, PLAN_ID, scripts)
    assert second.returncode == 0, second.stdout + second.stderr
    assert snapshot == {
        p.name: p.read_bytes() for p in plan_dir.iterdir() if p.is_file()
    }
    assert _statuses(plan_dir / "task_plan.md") == ["complete"] * 3
    assert (plan_dir / "progress.md").read_text().count("merged " + "a" * 40) == 1


def test_plan_close_keeps_carried_forward_phase(tmp_path):
    scripts = _pwf_scripts()
    plan_dir = _make_plan(tmp_path, PLAN_ID, CARRIED)
    result = _run_helper(tmp_path, PLAN_ID, scripts)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _statuses(plan_dir / "task_plan.md") == ["complete", "complete", "pending"]
    assert "carried forward" in (result.stdout + result.stderr).lower()


def test_plan_close_ticks_unchecked_items_before_completing(tmp_path):
    """planning-with-files 3.30 refuses `complete` on a phase with an open item."""
    scripts = _pwf_scripts()
    if "unchecked checklist item" not in (scripts / "phase-status.sh").read_text():
        pytest.skip("planning-with-files < 3.30 does not refuse open checklist items")
    plan_dir = _make_plan(tmp_path, PLAN_ID, PLAN)
    result = _run_helper(tmp_path, PLAN_ID, scripts)
    assert result.returncode == 0, result.stdout + result.stderr
    text = (plan_dir / "task_plan.md").read_text(encoding="utf-8")
    assert "- [ ]" not in text
    assert text.count("- [x]") == 3


@pytest.mark.parametrize(
    "plan_id",
    ["", "../escape", "missing-plan", "bad id", "-rf"],
    ids=["empty", "traversal", "missing", "space", "dash"],
)
def test_plan_close_fails_closed_and_never_touches_other_plans(tmp_path, plan_id):
    scripts = _pwf_scripts()
    other = _make_plan(tmp_path, OTHER_ID, PLAN)
    before = (other / "task_plan.md").read_bytes()
    result = _run_helper(tmp_path, plan_id, scripts)
    assert result.returncode != 0, result.stdout + result.stderr
    assert (other / "task_plan.md").read_bytes() == before


def test_plan_close_refuses_plan_without_phases(tmp_path):
    scripts = _pwf_scripts()
    plan_dir = _make_plan(tmp_path, PLAN_ID, "# Task Plan\n\nno phases here\n")
    result = _run_helper(tmp_path, PLAN_ID, scripts)
    assert result.returncode != 0, result.stdout + result.stderr
    assert (plan_dir / "task_plan.md").read_text() == "# Task Plan\n\nno phases here\n"


def test_plan_close_symlinked_progress_leaves_plan_untouched(tmp_path):
    scripts = _pwf_scripts()
    plan_dir = _make_plan(tmp_path, PLAN_ID, PLAN)
    target = tmp_path / "elsewhere.md"
    target.write_text("keep\n", encoding="utf-8")
    (plan_dir / "progress.md").unlink()
    (plan_dir / "progress.md").symlink_to(target)
    before = {p.name: p.read_bytes() for p in plan_dir.iterdir() if p.is_file()}
    result = _run_helper(tmp_path, PLAN_ID, scripts)
    assert result.returncode != 0, result.stdout + result.stderr
    assert before == {p.name: p.read_bytes() for p in plan_dir.iterdir() if p.is_file()}
    assert target.read_text(encoding="utf-8") == "keep\n"


def test_plan_close_repairs_stale_attestation_on_rerun(tmp_path):
    scripts = _pwf_scripts()
    plan_dir = _make_plan(tmp_path, PLAN_ID, PLAN)
    assert _run_helper(tmp_path, PLAN_ID, scripts).returncode == 0
    attestation = plan_dir / ".attestation"
    attestation.write_text("0" * 64 + "\n", encoding="utf-8")
    plan_file = plan_dir / "task_plan.md"
    os.utime(attestation, ns=(1, 1))  # older than the plan, as after a failed attest
    again = _run_helper(tmp_path, PLAN_ID, scripts)
    assert again.returncode == 0, again.stdout + again.stderr
    digest = hashlib.sha256(plan_file.read_bytes()).hexdigest()
    assert attestation.read_text(encoding="utf-8").strip() == digest


def test_plan_close_ignores_plan_reached_through_symlinked_planning_dir(tmp_path):
    scripts = _pwf_scripts()
    outside = tmp_path / "outside"
    plan_dir = _make_plan(outside, PLAN_ID, PLAN)
    root = tmp_path / "root"
    root.mkdir()
    (root / ".planning").symlink_to(outside / ".planning")
    before = {p.name: p.read_bytes() for p in plan_dir.iterdir() if p.is_file()}
    result = _run_helper(root, PLAN_ID, scripts)
    assert result.returncode != 0, result.stdout + result.stderr
    assert before == {p.name: p.read_bytes() for p in plan_dir.iterdir() if p.is_file()}
