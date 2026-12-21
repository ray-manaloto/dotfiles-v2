"""The mise-upgrade workflow's schedule and auto-merge decisions (tasks/py/mise_upgrade_policy.py)."""

from __future__ import annotations

import pytest
from tasks_py_loader import load_module

policy = load_module("mise_upgrade_policy")

TOOLS_BODY = """Upgrades tools.

| Tool | From | To | Release notes |
| --- | --- | --- | --- |
| ruff | 0.17.8 | 0.17.9 |  |
| fd | 10.2.0 | 10.3.0 | [10.3.0](https://example.com) |

| Dependency | From | To | File |
"""


def test_schedules_split_the_groups_and_dispatch_reaches_held_ones():
    assert "held-hk" not in policy.schedule_groups("scheduled")
    assert policy.schedule_groups("monthly") == ["codex-marketplaces"]
    assert policy.schedule_groups("dispatch", "held-*") == [
        name for name in policy.HELD if name.startswith("held-")
    ]
    assert policy.schedule_groups("dispatch", "") == policy.SCHEDULED + policy.MONTHLY
    with pytest.raises(ValueError, match="matches no group"):
        policy.schedule_groups("dispatch", "nope")


@pytest.mark.parametrize(
    ("branch", "body", "verdict"),
    [
        ("mise/upgrade-tools", TOOLS_BODY, "arm"),
        ("mise/upgrade-docker", "", "arm"),
        ("mise/upgrade-mise", "", "hold: a new mise release"),
        ("mise/upgrade-held-hk", "", "hold: knowledge-base-v2"),
        (
            "mise/upgrade-actions--github-actions/actions-checkout",
            "",
            "hold: github-actions/actions-checkout is a breaking",
        ),
        ("mise/upgrade-unknown", "", "hold: unknown is not a known group"),
        ("renovate/x", "", "hold: renovate/x is not a mise upgrade branch"),
        (
            "mise/upgrade-tools",
            TOOLS_BODY.replace("| 0.17.9 |", "| 1.0.0 |"),
            "hold: major tool update ruff",
        ),
        (
            "mise/upgrade-tools",
            TOOLS_BODY.replace("| 10.3.0 |", "| 11.0.0 |"),
            "hold: major tool update fd 10.2.0 -> 11.0.0",
        ),
    ],
)
def test_automerge_verdicts(branch, body, verdict):
    assert policy.automerge(branch, body).startswith(verdict)


def test_a_zero_major_minor_is_not_major_as_in_renovate():
    assert (
        policy.automerge(
            "mise/upgrade-tools", TOOLS_BODY.replace("| 0.17.9 |", "| 0.18.0 |")
        )
        == "arm"
    )


def test_dependency_table_majors_hold_and_commit_pins_do_not():
    body = (
        TOOLS_BODY
        + "| --- | --- | --- | --- |\n| node | 24.1.0 | 26.0.0 | Dockerfile |\n"
    )
    assert policy.tool_majors(body) == [("node", "24.1.0", "26.0.0")]
    assert policy.automerge("mise/upgrade-docker", body).startswith("hold: major")
    pins = (
        TOOLS_BODY
        + "| --- | --- | --- | --- |\n| a/b | 2451f63cd121 | 3cc19dff5008 | x.json |\n"
    )
    assert policy.tool_majors(pins) == []


def test_a_new_tool_is_not_a_major_update():
    body = TOOLS_BODY.replace("| ruff | 0.17.8 |", "| ruff | - |")
    assert policy.tool_majors(body) == []


def test_check_names_each_drift(tmp_path, monkeypatch):
    toml = tmp_path / "mise.toml"
    toml.write_text(
        '[deps.orphan.upgrade]\nplan = "p"\n[upgrade_prs.groups.extra]\ntools = ["x"]\n'
    )
    workflow = tmp_path / "w.yml"
    workflow.write_text("run: mise upgrade --pr\n")
    monkeypatch.setattr(policy, "HELD", [*policy.HELD, "held-hk"])
    monkeypatch.setattr(
        policy,
        "NO_AUTOMERGE",
        {k: v for k, v in policy.NO_AUTOMERGE.items() if k != "mise"},
    )
    problems = policy.check(toml, workflow)
    assert "extra: in mise.toml but in no schedule list" in problems
    assert "held-hk: listed 2 times" in problems
    assert "deps.orphan: custom provider in no upgrade group" in problems
    assert any(p.startswith("mise: auto-merged") for p in problems)
    assert any("does not call mise_upgrade_policy.py automerge" in p for p in problems)


LOCK_DIFF = """diff --git a/uv.lock b/uv.lock
--- a/uv.lock
+++ b/uv.lock
@@ -10,7 +10,7 @@
 [[package]]
 name = "pydantic"
-version = "2.14.4"
+version = "2.15.0"
 source = { registry = "https://pypi.org/simple" }
@@ -40,7 +40,7 @@
 [[package]]
 name = "ruff"
-version = "0.17.8"
+version = "0.18.0"
diff --git a/README.md b/README.md
-version = "1.0.0"
+version = "2.0.0"
"""


def test_uv_lock_majors_hold_the_python_group_and_minors_arm_it():
    assert policy.automerge("mise/upgrade-python", "", LOCK_DIFF) == "arm"
    major = LOCK_DIFF.replace('+version = "2.15.0"', '+version = "3.0.0"')
    assert policy.lock_majors(major) == [("pydantic", "2.14.4", "3.0.0")]
    assert policy.automerge("mise/upgrade-python", "", major).startswith(
        "hold: major uv.lock update pydantic 2.14.4 -> 3.0.0"
    )
