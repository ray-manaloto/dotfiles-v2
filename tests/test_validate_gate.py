"""One validity gate, four callers: `mise run validate`, CI, pr:ship-gates and deps:bulk.

Ray (2026-12-07): the same gate everywhere. Each caller runs `hk check --all` and then
`mise doctor project` with live-host checks skipped, so a branch that passes one passes all four.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
HK = "hk check --all"
DOCTOR = "mise doctor project"


def _in_order(text: str, first: str, second: str) -> bool:
    i, j = text.find(first), text.find(second)
    return 0 <= i < j


def test_validate_task_runs_hk_then_repo_doctor():
    task = tomllib.loads((ROOT / "mise.toml").read_text(encoding="utf-8"))["tasks"][
        "validate"
    ]
    assert task["run"] == [HK, f"DOTFILES_DOCTOR_SCOPE=repo {DOCTOR}"]
    # A task-wide env would reach hk's pytest step and flip host-scope tests (#332).
    assert "env" not in task


def test_ci_runs_the_gate_in_one_job():
    config = yaml.safe_load(
        (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    )
    jobs = [
        job
        for job in config["jobs"].values()
        if any(HK in step.get("run", "") for step in job.get("steps", []))
    ]
    assert len(jobs) == 1
    runs = "\n".join(step.get("run", "") for step in jobs[0]["steps"])
    assert _in_order(runs, HK, DOCTOR)


def test_ship_gates_run_the_gate():
    source = (ROOT / "tasks/py/local_gate_receipt.py").read_text(encoding="utf-8")
    assert _in_order(source, '["hk", "check", "--all"', '["mise", "doctor", "project"]')
    assert '"DOTFILES_DOCTOR_SCOPE": "repo"' in source


def test_deps_bulk_runs_the_gate():
    source = (ROOT / "tasks/py/deps_bulk.py").read_text(encoding="utf-8")
    assert _in_order(
        source, '("hk", "check", "--all")', '("mise", "doctor", "project")'
    )
    assert (
        'DOTFILES_DOCTOR_SCOPE="repo"' in source
        or '"DOTFILES_DOCTOR_SCOPE": "repo"' in source
    )
