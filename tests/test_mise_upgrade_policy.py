"""The mise-upgrade workflow's schedule and auto-merge decisions (tasks/py/mise_upgrade_policy.py)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml
from tasks_py_loader import load_module

policy = load_module("mise_upgrade_policy")

TOOLS_BODY = """Upgrades tools.

| Tool | From | To | Release notes |
| --- | --- | --- | --- |
| ruff | 0.17.8 | 0.17.9 |  |
| fd | 10.2.0 | 10.3.0 | [10.3.0](https://example.com) |

| Dependency | From | To | File |
"""


@pytest.mark.parametrize(
    ("before", "outcome", "changes", "verdict"),
    [
        (
            "old",
            "failure",
            {},
            "hold: upgrade ended in failure after the head changed",
        ),
        ("", "failure", {}, "hold: upgrade ended in failure with no recorded head"),
        ("tip", "failure", {}, "arm"),
        ("old", "success", {}, "arm"),
        (
            "tip",
            "success",
            {"OWNED": "false"},
            "hold: the branch tip is not mise's own commit",
        ),
        ("tip", "success", {"OWNED": "error"}, "hold: cannot read the branch tip"),
        ("tip", "success", {"DRAFT": "true"}, "hold: draft, or its base is not main"),
        (
            "tip",
            "success",
            {"FILES": "error"},
            "hold: cannot read the list of changed files",
        ),
        ("tip", "success", {"FILES": ""}, "hold: the list of changed files is empty"),
        (
            "tip",
            "success",
            {"FILES": "uv.lock\n.github/workflows/ci.yml"},
            "hold: needs a person's yes (D198): .github/workflows/ci.yml",
        ),
    ],
)
def test_arming_reports_its_final_decision(tmp_path, before, outcome, changes, verdict):
    """A failed group must not mask a hold or block an unchanged eligible tip."""
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github/workflows/mise-upgrade.yml").read_text())
    steps = workflow["jobs"]["upgrade"]["steps"]
    script = next(
        step["run"] for step in steps if step.get("name") == "Arm or disarm auto-merge"
    )
    (tmp_path / "heads.tsv").write_text(f"1085\t{before}\tfalse\n" if before else "")
    fake_gh = r"""
    gh() {
        case "$1 $2" in
            "pr list") printf '1085\tmise/upgrade-python\tfalse\ttip\t%s\tCg==\n' "$DRAFT" ;;
            "pr diff") return 0 ;;
            "api repos/example/project/compare/main...tip") [[ "$FILES" != error ]] && printf '%s' "$FILES" ;;
            "api repos/example/project/commits/tip") [[ "$OWNED" != error ]] && echo "$OWNED" ;;
            "pr merge") echo "$*" ;;
            *) exit 2 ;;
        esac
    }
    """
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", fake_gh + script],
        cwd=root,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_REPOSITORY": "example/project",
            "UPGRADE": outcome,
            "OWNED": "true",
            "DRAFT": "false",
            "FILES": "uv.lock",
        }
        | changes,
        check=True,
        capture_output=True,
        text=True,
    )
    expected = [f"#1085 mise/upgrade-python (armed=false): {verdict}"]
    if verdict == "arm":
        expected.append("pr merge --auto --merge --match-head-commit tip 1085")
    assert result.stdout.splitlines() == expected


BOX = "- [{}] <!-- mise rebase --> Tick to have mise redo this pull request\n"


@pytest.mark.parametrize(
    ("body", "author", "comment", "redone", "code"),
    [
        (BOX.format("x"), "upgrade[bot]", "", True, 0),
        ("No box.", "upgrade[bot]", BOX.format("x"), True, 0),
        ("No box.", "upgrade[bot]", BOX.format(" "), False, 0),
        ("No box.", "stranger", BOX.format("x"), False, 0),
        ("No box.", "", "", False, 1),
        (BOX.format("x"), "", "", True, 1),
    ],
    ids=[
        "description",
        "comment",
        "unticked",
        "someone-else",
        "unreadable",
        "description-unreadable-comments",
    ],
)
def test_a_ticked_rebase_box_is_read_in_both_places(
    tmp_path, body, author, comment, redone, code
):
    """mise 2026.12.16 moved the box from the description to a comment by the App; the groups run either way."""
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github/workflows/mise-upgrade.yml").read_text())
    script = next(
        step["run"]
        for step in workflow["jobs"]["upgrade"]["steps"]
        if step.get("id") == "upgrade"
    )
    fakes = r"""
    git() { :; }
    # The runner's bash has mapfile, macOS /bin/bash 3.2 does not.
    type mapfile >/dev/null 2>&1 || mapfile() { cat >/dev/null; groups=(--group=tools); }
    mise() { echo "mise $*" | cut -d' ' -f1-5; }
    gh() {
        case "$1 $2" in
            "pr list") printf '7\t%s\n' "$(printf '%s' "$BODY" | base64 | tr -d '\n')" ;;
            "api --paginate")
                [[ "$3" == "repos/example/project/issues/7/comments?per_page=100" && "$4" == --jq && -n "$AUTHOR" ]] || return 1
                jq -n '[{user: {login: env.AUTHOR}, body: env.COMMENT}]' | jq -r "$5" ;;
            *) exit 2 ;;
        esac
    }
    """
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", fakes + script],
        cwd=root,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_REPOSITORY": "example/project",
            "GITHUB_EVENT_NAME": "schedule",
            "APP_LOGIN": "app/upgrade",
            "BODY": body,
            "AUTHOR": author,
            "COMMENT": comment,
        },
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == code, result.stderr
    lines = result.stdout.splitlines()
    assert ("mise upgrade --pr --pr-rebase 7" in lines) is redone
    assert lines[-1].startswith("mise upgrade --pr --group=")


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
    assert policy.automerge(branch, body, "", ["uv.lock"]).startswith(verdict)


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        "docker/ubuntu/Dockerfile",
        "hk.pkl",
        "mise.toml",
        "pyproject.toml",
        "unix/home/.config/mise/assets/apm/apm.yml",
        "unix/home/.config/mise/assets/claude/settings-common.json",
        "unix/home/.config/mise/conf.d/doctor-host.toml",
        "unix/home/.config/mise/conf.d/dotfiles.toml",
        "unix/home/.config/mise/lib/mise_config_files.py",
        "a/file/nobody/listed",
    ],
)
def test_one_path_outside_the_version_files_holds(path):
    pins = [
        "unix/home/.config/mise/config.toml",
        "unix/home/.config/mise/config.container.toml",
        "unix/home/.config/mise/mise.pc.lock",
        "unix/home/.config/mise/locks/npm-ctx7/0.13.8/package.json",
    ]
    assert policy.automerge("mise/upgrade-tools", TOOLS_BODY, "", pins) == "arm"
    assert policy.automerge("mise/upgrade-tools", TOOLS_BODY, "", [*pins, path]) == (
        f"hold: needs a person's yes (D198): {path}"
    )


def test_runtime_hook_changes_need_a_second_reviewer():
    fragment = "unix/home/.config/mise/conf.d/dotfiles.toml"
    assert policy.risky([fragment]) == [fragment]


def test_a_zero_major_minor_is_not_major_as_in_renovate():
    assert (
        policy.automerge(
            "mise/upgrade-tools",
            TOOLS_BODY.replace("| 0.17.9 |", "| 0.18.0 |"),
            "",
            ["uv.lock"],
        )
        == "arm"
    )


def test_dependency_table_majors_hold_and_commit_pins_do_not():
    body = (
        TOOLS_BODY
        + "| --- | --- | --- | --- |\n| node | 24.1.0 | 26.0.0 | Dockerfile |\n"
    )
    assert policy.tool_majors(body) == [("node", "24.1.0", "26.0.0")]
    assert policy.automerge("mise/upgrade-docker", body, "", ["uv.lock"]).startswith(
        "hold: major"
    )
    pins = (
        TOOLS_BODY
        + "| --- | --- | --- | --- |\n| a/b | 2451f63cd121 | 3cc19dff5008 | x.json |\n"
    )
    assert policy.tool_majors(pins) == []


def test_majors_hold_in_the_tables_of_mise_2026_12_18():
    """That release adds columns, links and a lockfile table, and shows an action's tag instead of its commit."""
    body = """| Tool | From | To | Release notes |
| --- | --- | --- | --- |
| ruff | 0.17.8 | 0.17.9 | [0.17.9](https://example.com/2) |
| fd | 10.2.0 | 11.0.0 | [11.0.0](https://example.com/11) |

| Dependency | From | To | Release | Files |
| --- | --- | --- | --- | --- |
| actions/checkout | v5.0.0 | v6.0.0 | [v6.0.0](https://example.com/v6) | `.github/workflows/a.yml`, `b.yml` |
| actions/cache | v5.0.0 | v5.1.0 | [v5.1.0](https://example.com/v5) | `.github/workflows/a.yml` and 2 more |

### Lockfile changes

| Package | From | To | Lockfile |
| --- | --- | --- | --- |
| `dep` | `1.0.0` | [`2.0.0`](https://example.com/dep) | `bun.lock` |

### Files
"""
    assert policy.tool_majors(body) == [
        ("fd", "10.2.0", "11.0.0"),
        ("actions/checkout", "v5.0.0", "v6.0.0"),
    ]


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
    assert policy.automerge("mise/upgrade-python", "", LOCK_DIFF, ["uv.lock"]) == "arm"
    major = LOCK_DIFF.replace('+version = "2.15.0"', '+version = "3.0.0"')
    assert policy.lock_majors(major) == [("pydantic", "2.14.4", "3.0.0")]
    assert policy.automerge("mise/upgrade-python", "", major, ["uv.lock"]).startswith(
        "hold: major uv.lock update pydantic 2.14.4 -> 3.0.0"
    )
