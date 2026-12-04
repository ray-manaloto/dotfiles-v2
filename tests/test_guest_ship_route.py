"""guest-ship-route: a project guest ships through the sanctioned task like the host (D46).

The doctor check probes live guests on pc; these tests cover its verdict logic on fixed reports.
"""

from __future__ import annotations

import runpy
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCTOR = runpy.run_path(str(REPO_ROOT / "tasks/doctor/guest-ship-route"))
judge = DOCTOR["judge"]
lease_write = DOCTOR["lease_write"]
AGENTS = {
    "leases": {
        "gh-core": {
            "repositories": ["core"],
            "permissions": {"contents": "write", "pull_requests": "write"},
        },
        "gh-ro": {"repositories": ["ro"], "permissions": {"contents": "read"}},
    }
}
GREEN = "repo=o/core\ntask=ok\ngh=ok\nlease_repo=ok\nengine=ok\n"


def test_green_report_has_no_problems() -> None:
    assert judge(GREEN, AGENTS) == []


def test_missing_ship_task_and_engine_refusal_are_named() -> None:
    report = GREEN.replace("task=ok", "task=missing").replace(
        "engine=ok", "engine=fail 1"
    )
    problems = judge(report, AGENTS)
    assert len(problems) == 2
    assert "no sanctioned ship task" in problems[0]
    assert "does not allow `mise run ship` (fail 1)" in problems[1]


def test_lease_must_cover_repo_with_write() -> None:
    assert lease_write("o/core", AGENTS)
    assert not lease_write("o/ro", AGENTS)
    assert not lease_write("o/other", AGENTS)
    problems = judge(GREEN.replace("o/core", "o/ro"), AGENTS)
    assert problems == [
        "agents.toml grants no contents and pull_requests write lease for o/ro"
    ]
