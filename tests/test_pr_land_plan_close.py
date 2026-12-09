"""plan_close fail-closed rules (closing a landed plan's phases through the PWF writer).

The writer contract against the installed planning-with-files scripts, phase closure,
carried-forward and attestation repair live in doctor check `pwf-plan-close`
(tasks/py/pwf_plan_close_check.py): it is host state no pytest fixture can pin. These tests keep
the pure helper rules that never reach the writer: invalid PLAN_ID, no phases, and symlinked
plan or progress targets. Fixtures only: no real plan is read or written.
"""

import hashlib
import os
import pwd
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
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
