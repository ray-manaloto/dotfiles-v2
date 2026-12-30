"""The mise-upgrade workflow's schedule and auto-merge decisions (tasks/py/mise_upgrade_policy.py)."""

from __future__ import annotations

import io
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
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
        ("tip", "success", {"PR_MOVED": "yes"}, "arm"),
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
            "pr list") printf '1085\tmise/upgrade-python\tfalse\ttip\t%s\t%s\tCg==\n' "$DRAFT" "$COUNT" ;;
            "api -H") [[ "$3" == "Accept: application/vnd.github.diff" && "$4" == "repos/example/project/compare/main...tip" ]] ;;
            "pr diff") [[ "$PR_MOVED" != yes ]] ;;
            "api repos/example/project/compare/main...tip")
                [[ "$FILES" != error ]] && jq -n '{commits:[{sha:"tip"}],
                    files:(env.FILES | split("\n") | map({filename:., status:"modified"}))}' ;;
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
            "COUNT": str(len(changes.get("FILES", "uv.lock").splitlines())),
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


@pytest.mark.parametrize("failure", ["policy", "arm", "disarm"])
def test_arming_continues_after_an_error_and_fails_the_step(tmp_path, failure):
    """The first PR fails, but a later independent PR must still get its own decision."""
    (tmp_path / "heads.tsv").touch()
    fakes = r"""
    gh() {
        case "$1 $2" in
            "pr list")
                armed=false; draft=false
                if [[ "$FAILURE" == disarm ]]; then armed=true; draft=true; fi
                printf '1\tmise/upgrade-python\t%s\tfirst\t%s\t1\tCg==\n' "$armed" "$draft"
                printf '2\tmise/upgrade-python\tfalse\tsecond\tfalse\t1\tCg==\n' ;;
            "api -H") return 0 ;;
            "api repos/example/project/compare/"*)
                jq -n --arg sha "${2##*.}" '{commits:[{sha:$sha}],files:[{filename:"uv.lock",status:"modified"}]}' ;;
            "api repos/example/project/commits/"*) echo true ;;
            "pr merge") echo "$*"; [[ "${!#}" == 2 || "$FAILURE" == policy ]] ;;
            "pr diff") return 0 ;;
            *) exit 2 ;;
        esac
    }
    python3() {
        if [[ "$FAILURE" == policy && "$*" == *" first 1" ]]; then return 1; fi
        command python3 "$@"
    }
    """
    run = _upgrade_step(
        tmp_path,
        "mise-upgrade.yml",
        "upgrade",
        "Arm or disarm auto-merge",
        fakes,
        UPGRADE="success",
        FAILURE=failure,
    )
    assert run.returncode == 1
    if failure == "policy":
        assert "hold: cannot evaluate the merge policy" in run.stdout
    elif failure == "disarm":
        assert "pr merge --disable-auto 1" in run.stdout
    else:
        assert "pr merge --auto --merge --match-head-commit first 1" in run.stdout
    assert "pr merge --auto --merge --match-head-commit second 2" in run.stdout


BOX = "- [{}] <!-- mise rebase --> Tick to have mise redo this pull request\n"


@pytest.mark.parametrize(
    ("event", "every", "expected"),
    [
        ("repository_dispatch", "1", "true"),
        ("repository_dispatch", "2", "false"),
        ("schedule", "2", "false"),
        ("workflow_dispatch", "2", "true"),
    ],
)
# altitude-ok: execute the real cadence script with a fake clock and synthetic GitHub events.
def test_hourly_cadence_at_03_utc(tmp_path, event, every, expected):
    workflow = (
        Path(__file__).resolve().parents[1] / ".github/workflows/mise-upgrade.yml"
    )
    script = yaml.safe_load(workflow.read_text())["jobs"]["gate"]["steps"][0]["run"]
    output = tmp_path / "output"
    subprocess.run(
        ["bash", "-e", "-c", "date() { echo 03; }\n" + script],
        env={"GITHUB_EVENT_NAME": event, "EVERY": every, "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        check=True,
    )
    assert output.read_text() == f"due={expected}\n"


@pytest.mark.parametrize("event", ["schedule", "repository_dispatch"])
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
# altitude-ok: run the workflow's rebase and group selection logic against fake pull requests.
def test_a_ticked_rebase_box_is_read_in_both_places(
    tmp_path, event, body, author, comment, redone, code
):
    """mise 2026.12.16 moved the box from the description to a comment by the App; the groups run either way."""
    (tmp_path / "heads.tsv").write_text("")
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github/workflows/mise-upgrade.yml").read_text())
    script = next(
        step["run"]
        for step in workflow["jobs"]["upgrade"]["steps"]
        if step.get("id") == "upgrade"
    )
    fakes = r"""
    git() { :; }
    date() { echo 02; }
    # The runner's bash has mapfile, macOS /bin/bash 3.2 does not.
    type mapfile >/dev/null 2>&1 || mapfile() { cat >/dev/null; groups=(--group=tools); }
    mise() { echo "mise $*"; }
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
            "GITHUB_EVENT_NAME": event,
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
    assert "--group=codex-marketplaces" not in lines[-1]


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
        ("mise/upgrade-mise", "", "arm"),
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


def _ci_diff(path, old, new, header="index 1..2 100644"):
    changed = "".join(f"-{line}\n" for line in old) + "".join(f"+{x}\n" for x in new)
    return (
        f"diff --git a/{path} b/{path}\n{header}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -1,3 +1,3 @@ jobs:\n context\n{changed} context\n"
    )


CI = ".github/workflows/ci.yml"
LOCK = ".github/workflows/actions.lock"
IMAGE = "docker/ubuntu/Dockerfile"
RUNNER = "unix/home/.config/mise/assets/pc/gha-runner.Dockerfile"
USES = f"        uses: jdx/mise-action@{'a' * 40} # v5.7.0"
USES_NEW = f"        uses: jdx/mise-action@{'b' * 40} # v5.7.1"
FROM = f"FROM ghcr.io/jdx/mise:2026.12.18@sha256:{'a' * 64} AS mise"
APM = "unix/home/.config/mise/assets/apm/apm.yml"
CATALOG = "    - ray-manaloto/skills/catalog#v1.1.0"
CATALOG_NEW = "    - ray-manaloto/skills/catalog#v1.2.0"


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (CI, [USES], [USES_NEW]),
        # mise's first release of a year is not a major update.
        (CI, ["          version: 2026.12.18"], ["          version: 2027.1.0"]),
        (
            LOCK,
            [f"        - 'a/b@{'a' * 40}'", "        ref: 'v1.2.3'"],
            [f"        - 'a/b@{'b' * 40}'", "        ref: 'v1.3.0'"],
        ),
        (IMAGE, [FROM], [FROM.replace("12.18", "12.20").replace("a" * 64, "b" * 64)]),
        (
            RUNNER,
            [f"ARG MISE_VERSION=2026.12.18@sha256:{'a' * 64}"],
            [f"ARG MISE_VERSION=2026.12.20@sha256:{'b' * 64}"],
        ),
    ],
)
def test_a_ci_file_in_which_only_pins_move_arms(path, old, new):
    diff = _ci_diff(path, old, new)
    assert policy.automerge("mise/upgrade-mise", "", diff, [path]) == "arm"
    # The diff has to show every changed CI file.
    other = ".github/workflows/health.yml"
    assert policy.automerge("mise/upgrade-mise", "", diff, [path, other]) == (
        f"hold: needs a person's yes (D198): {other}"
    )


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (CI, [USES], [USES_NEW.replace("jdx/", "other/")]),
        (CI, [USES], [USES_NEW, "        run: extra"]),
        (CI, [USES, "        if: always()"], [USES_NEW]),
        (CI, [], [USES_NEW]),
        (CI, [USES], [f"{USES_NEW}\r        run: extra"]),
        (CI, [USES], [f"{USES_NEW}\x0c run: extra"]),
        (CI, [USES], ["        uses: jdx/mise-action@main # v5.7.1"]),
        (CI, ["  min_version: 2026.12.18"], ["  min_version: 2026.12.20"]),
        (CI, ["  contents: read"], ["  contents: write"]),
        (IMAGE, [FROM], [FROM.replace("ghcr.io/jdx", "ghcr.io/other")]),
        (IMAGE, [FROM], ["FROM ghcr.io/jdx/mise:2026.12.20 AS mise"]),
        # Other code under the same version, or an older version, is no update (D411).
        (CI, [USES], [USES.replace("a" * 40, "b" * 40)]),
        (CI, [USES], [USES_NEW.replace("5.7.1", "5.7.0.0")]),
        (CI, [USES_NEW], [USES]),
        (CI, ["  version: 2026.12.18"], ["  version: 2026.12.9"]),
        (IMAGE, [FROM], [FROM.replace("a" * 64, "b" * 64)]),
        (LOCK, [f"        - 'a/b@{'a' * 40}'"], [f"        - 'a/b@{'b' * 40}'"]),
        (
            LOCK,
            [f"        commit: 'sha1-{'a' * 40}'"],
            [f"        commit: 'sha1-{'b' * 40}'"],
        ),
        ("hk.pkl", ["  version: 1.2.3"], ["  version: 1.2.4"]),
    ],
)
def test_any_other_change_in_a_ci_file_waits(
    path, old, new, tmp_path, capsys, monkeypatch
):
    # Through the command, as the workflow calls it: reading the file must not hide a character.
    (tmp_path / "pr.diff").write_bytes(_ci_diff(path, old, new).encode())
    head = "a" * 40
    files = [{"filename": path, "status": "modified"}]
    (tmp_path / "pr.json").write_text(
        json.dumps({"files": files, "commits": [{"sha": head}]}), encoding="utf-8"
    )
    args = [str(tmp_path / "pr.diff"), str(tmp_path / "pr.json"), head, "1"]
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert policy.main(["automerge", "mise/upgrade-mise", *args]) == 0
    assert capsys.readouterr().out == f"hold: needs a person's yes (D198): {path}\n"


@pytest.mark.parametrize(
    ("group", "path", "old", "new"),
    [
        (
            "docker",
            IMAGE,
            f"FROM ubuntu:26.10@sha256:{'a' * 64} AS development",
            f"FROM ubuntu:26.10@sha256:{'b' * 64} AS development",
        ),
        (
            "gha-runner",
            RUNNER,
            f"ARG RUNNER_VERSION=2.339.1@sha256:{'a' * 64}",
            f"ARG RUNNER_VERSION=2.339.2@sha256:{'b' * 64}",
        ),
        ("gha-runner", RUNNER, "ARG UV_VERSION=0.14.0", "ARG UV_VERSION=0.14.1"),
    ],
)
def test_other_image_pins_wait_alone_and_next_to_a_ci_pin(group, path, old, new):
    hold = f"hold: needs a person's yes (D198): {path}"
    diff = _ci_diff(path, [old], [new])
    assert policy.automerge(f"mise/upgrade-{group}", "", diff, [path]) == hold
    both = _ci_diff(CI, [USES], [USES_NEW]) + diff
    assert policy.automerge("mise/upgrade-mise", "", both, [CI, path]) == hold


def test_the_next_release_of_the_skills_catalog_arms():
    diff = _ci_diff(APM, [CATALOG], [CATALOG_NEW])
    assert policy.automerge("mise/upgrade-apm-catalog", "", diff, [APM]) == "arm"
    major = _ci_diff(APM, [CATALOG], [CATALOG_NEW.replace("v1.2", "v2.0")])
    assert policy.automerge("mise/upgrade-apm-catalog", "", major, [APM]) == (
        f"hold: major update {APM} v1.1.0 -> v2.0.0"
    )


@pytest.mark.parametrize(
    ("old", "new", "paths"),
    [
        ([CATALOG_NEW], [CATALOG], [APM]),
        ([CATALOG], [CATALOG], [APM]),
        ([CATALOG], [CATALOG_NEW, "    - other/plugin#v1.0.0"], [APM]),
        ([CATALOG], [CATALOG_NEW.replace("ray-manaloto", "other")], [APM]),
        ([CATALOG], [CATALOG_NEW.replace("/catalog", "/catalog-live")], [APM]),
        ([CATALOG], ["    - ray-manaloto/skills/catalog#main"], [APM]),
        ([CATALOG], [f"{CATALOG_NEW}-rc.1"], [APM]),
        ([CATALOG], [CATALOG_NEW], [APM, "uv.lock"]),
    ],
)
def test_any_other_change_of_the_apm_list_waits(old, new, paths):
    diff = _ci_diff(APM, old, new)
    verdict = policy.automerge("mise/upgrade-apm-catalog", "", diff, paths)
    assert verdict.startswith(f"hold: needs a person's yes (D198): {APM}")


def test_the_catalog_tag_does_not_carry_another_file():
    diff = _ci_diff(APM, [CATALOG], [CATALOG_NEW])
    assert policy.automerge("mise/upgrade-apm-catalog", "", diff, [APM, "hk.pkl"]) == (
        "hold: needs a person's yes (D198): hk.pkl"
    )


def test_a_ci_pin_next_to_a_version_file_waits():
    diff = _ci_diff(CI, [USES], [USES_NEW])
    assert policy.automerge("mise/upgrade-actions", "", diff, [CI, "uv.lock"]) == (
        f"hold: needs a person's yes (D198): {CI}"
    )


def test_a_ci_pin_update_waits_for_a_major_or_a_changed_file_mode():
    major = _ci_diff(CI, [USES], [USES_NEW.replace("v5.7.1", "v6.0.0")])
    assert policy.automerge("mise/upgrade-actions", "", major, [CI]) == (
        f"hold: major update {CI} v5.7.0 -> v6.0.0"
    )
    mode = _ci_diff(CI, [USES], [USES_NEW], "old mode 100644\nnew mode 100755")
    assert policy.automerge("mise/upgrade-mise", "", mode, [CI]).startswith("hold")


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
    problems = policy.check(toml, workflow)
    assert "extra: in mise.toml but in no schedule list" in problems
    assert "held-hk: listed 2 times" in problems
    assert "deps.orphan: custom provider in no upgrade group" in problems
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


APT_DIFF = """diff --git a/docker/ubuntu/Dockerfile b/docker/ubuntu/Dockerfile
--- a/docker/ubuntu/Dockerfile
+++ b/docker/ubuntu/Dockerfile
@@ -1 +1 @@
-ARG APT_MIRROR_IMAGE=ghcr.io/ray-manaloto/dotfiles-v2-apt-mirror:20261201T192657Z@sha256:{a}
+ARG APT_MIRROR_IMAGE=ghcr.io/ray-manaloto/dotfiles-v2-apt-mirror:20261225T052747Z@sha256:{b}
diff --git a/unix/home/.config/mise/config.container.toml b/unix/home/.config/mise/config.container.toml
--- a/unix/home/.config/mise/config.container.toml
+++ b/unix/home/.config/mise/config.container.toml
@@ -9 +9,2 @@ APT::Snapshot context
-"apt:sudo" = "1.9.17p2-7ubuntu5"
+"apt:sudo:amd64" = {{ version = "1.9.17p2-7ubuntu5.1", os = "linux/x64" }}
+"apt:sudo:arm64" = {{ version = "1.9.17p2-7ubuntu5", os = "linux/arm64" }}
diff --git a/{conf} b/{conf}
--- a/{conf}
+++ b/{conf}
@@ -3 +3 @@
-APT::Snapshot "20261201T192657Z";
+APT::Snapshot "20261225T052747Z";
""".format(a="a" * 64, b="b" * 64, conf=policy.APT_SNAPSHOT)
APT_PATHS = [
    policy.APT_DOCKERFILE,
    "unix/home/.config/mise/config.container.toml",
    policy.APT_SNAPSHOT,
]


def test_only_the_apt_group_may_merge_the_dockerfile_and_only_its_own_lines():
    """D287: the right to merge a mirror digest belongs to this group alone, and to nothing else in those files."""

    def verdict(group="apt", diff=APT_DIFF, paths=APT_PATHS):
        return policy.automerge(f"mise/upgrade-{group}", "", diff, paths)

    assert verdict() == "arm"
    for group in policy.SCHEDULED + policy.MONTHLY + policy.HELD:
        if group != "apt":
            assert verdict(group).startswith("hold: "), group
    assert (
        verdict(paths=APT_PATHS[1:]) == "hold: waits for the digest of its apt mirror"
    )
    assert "D198" in verdict(paths=[*APT_PATHS, "uv.lock"])
    assert verdict(diff="").startswith("hold: ")
    for line in (
        "+RUN curl https://example.com",
        "+++ RUN true",
        "--- old",
        '+ruff = "1"',
        "+ARG APT_MIRROR_IMAGE=ghcr.io/someone/else:20261225T052747Z@sha256:"
        + "b" * 64,
        '+"apt:curl" = "latest" # "',
    ):
        assert verdict(diff=APT_DIFF + line + "\n").startswith("hold: not an apt"), line


@pytest.mark.parametrize(
    ("days", "heads", "argv", "runs"),
    [
        (2, "", ["scheduled"], True),
        (0, "", ["scheduled"], False),
        (0, "", ["dispatch"], True),
        (2, "7\tabc\tfalse\tmise/upgrade-apt\n", ["scheduled"], False),
        (2, "7\tabc\tfalse\tmise/upgrade-apt\n", ["dispatch", "apt"], False),
        (2, "7\tabc\tfalse\tmise/upgrade-tools\n", ["scheduled"], True),
    ],
)
def test_the_apt_group_waits_for_its_interval_and_its_open_pull_request(
    tmp_path, monkeypatch, capsys, days, heads, argv, runs
):
    monkeypatch.setattr(policy, "snapshot_days", lambda: days)
    (tmp_path / "heads.tsv").write_text(heads)
    assert policy.main(["groups", argv[0], str(tmp_path / "heads.tsv"), *argv[1:]]) == 0
    out = capsys.readouterr().out.splitlines()
    assert ("--group=apt" in out) is runs
    assert ("--group=tools" in out) is (argv[1:] == [])


def test_the_snapshot_age_is_read_from_its_file(tmp_path):
    conf = tmp_path / policy.APT_SNAPSHOT
    conf.parent.mkdir(parents=True)
    stamp = datetime.now(UTC) - timedelta(days=15)
    conf.write_text(f'// x\nAPT::Snapshot "{stamp:%Y%m%dT%H%M%SZ}";\n')
    assert 14.9 < policy.snapshot_days(tmp_path) < 15.1
    conf.write_text("nothing\n")
    with pytest.raises(ValueError, match="no APT::Snapshot"):
        policy.snapshot_days(tmp_path)


def _upgrade_step(tmp_path, workflow, job, step_id, fakes, **env):
    root = Path(__file__).resolve().parents[1]
    steps = yaml.safe_load((root / ".github/workflows" / workflow).read_text())["jobs"][
        job
    ]["steps"]
    script = next(
        step["run"] for step in steps if step_id in (step.get("id"), step["name"])
    )
    return subprocess.run(
        ["bash", "-eo", "pipefail", "-c", fakes + script],
        cwd=root if job == "upgrade" else tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "CLAUDE_CONFIG_DIR": str(tmp_path / "claude"),
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "GITHUB_REPOSITORY": "example/project",
            "APP_LOGIN": "app/upgrade",
        }
        | env,
        capture_output=True,
        text=True,
        check=False,
    )


_HEAD = "a" * 40
_APT_PR = {
    "number": 7,
    "headRefName": "mise/upgrade-apt",
    "headRefOid": _HEAD,
    "baseRefName": "main",
    "author": {"login": "app/upgrade"},
    "isCrossRepository": False,
    "isDraft": False,
    "changedFiles": 1,
}
_SNAPSHOT = {"filename": policy.APT_SNAPSHOT, "status": "modified"}


def test_comparison_binds_the_file_count_and_tip_before_expanding_renames():
    files = [{"filename": f"p{i}", "status": "modified"} for i in range(299)]
    files[0] = dict(_SNAPSHOT, status="renamed", previous_filename="outside")
    comparison = {"commits": [{"sha": _HEAD}], "files": files}
    paths = policy.compare_paths(comparison, _HEAD, "299")
    assert len(paths) == 300 and paths[:2] == [policy.APT_SNAPSHOT, "outside"]
    with pytest.raises(ValueError, match="selected head"):
        policy.compare_paths(comparison, "b" * 40, "299")
    files.append({"filename": "last", "status": "added"})
    with pytest.raises(ValueError, match="incomplete"):
        policy.compare_paths(comparison, _HEAD, "300")


_CAPTURE = r"""
gh() {
    case "$1 $2" in
        "pr list")
            if [[ -n "$SEARCH_LAG" && "$*" == *" --app "* ]]; then
                echo '[]' | jq -r "${!#}"
                return
            fi
            local response=before
            if [[ -f "$RUNNER_TEMP/listed" ]]; then response=after; fi
            touch "$RUNNER_TEMP/listed"
            # gh limits results before it runs the client's jq filter.
            [[ "$*" =~ --limit[[:space:]]+([0-9]+) ]] || return 2
            jq -r ".[:${BASH_REMATCH[1]}] | (${!#})" "$RUNNER_TEMP/$response" ;;
        "api repos/example/project/compare/main...$HEAD")
            cat "$RUNNER_TEMP/compare" ;;
        *) exit 2 ;;
    esac
}
git() {
    case "$1" in
        fetch) [[ "${!#}" == "$HEAD" ]] ;;
        show) case "$2" in
            "$HEAD:"*apt-snapshot.conf) echo 'APT::Snapshot "20261225T052747Z";' ;;
            "$HEAD:docker/ubuntu/Dockerfile") echo "ARG APT_MIRROR_IMAGE=example:20261201T192657Z@sha256:old" ;;
            *) exit 2 ;;
        esac ;;
        log) printf 'Mise-Upgrade-Branch: mise/upgrade-apt\nMise-Upgrade-Tree: tree\n' ;;
        cat-file) printf 'tree tree\nparent other\n\n' ;;
        rev-parse) echo tree ;;
        grep) return 1 ;;
        *) exit 2 ;;
    esac
}
"""


@pytest.mark.parametrize(
    ("files", "pr", "after", "eligible"),
    [
        ([_SNAPSHOT], {}, {}, True),
        (
            [{"filename": "tasks/other", "status": "added"}, _SNAPSHOT],
            {"changedFiles": 2},
            {},
            False,
        ),
        ([dict(_SNAPSHOT, status="renamed", previous_filename="other")], {}, {}, False),
        ([dict(_SNAPSHOT, status="renamed")], {}, {}, "error"),
        ([_SNAPSHOT], {}, {"headRefOid": "b" * 40}, False),
        ([_SNAPSHOT], {}, {"number": 8}, False),
        ([_SNAPSHOT], {"isDraft": True}, {}, False),
        ([_SNAPSHOT], {"baseRefName": "other"}, {}, False),
        ([_SNAPSHOT], {"isCrossRepository": True}, {}, False),
        ([_SNAPSHOT], {"author": {"login": "other"}}, {}, False),
        ([_SNAPSHOT], {"headRefName": "mise/upgrade-tools"}, {}, False),
        ([_SNAPSHOT], {"headRefOid": "not-a-sha"}, {}, False),
        ([_SNAPSHOT], {"isDraft": None}, {}, False),
        ([_SNAPSHOT], {"changedFiles": 2}, {}, "error"),
        ([_SNAPSHOT] * 300, {"changedFiles": 300}, {}, "error"),
        ([_SNAPSHOT] * 2, {"changedFiles": 2}, {}, "error"),
        ([{"status": "modified"}], {}, {}, "error"),
        ([dict(_SNAPSHOT, filename=policy.APT_SNAPSHOT + "\n")], {}, {}, "error"),
        (
            [_SNAPSHOT, dict(_SNAPSHOT, filename=policy.APT_DOCKERFILE)],
            {"changedFiles": 2},
            {},
            False,
        ),
        ([], {"changedFiles": 0}, {}, False),
        (None, {}, {}, "error"),
    ],
    ids=[
        "clean",
        "earlier-path",
        "rename",
        "missing-old-name",
        "moved",
        "replaced",
        "draft",
        "base",
        "fork",
        "author",
        "branch",
        "invalid-sha",
        "missing-draft",
        "partial",
        "limit",
        "duplicate",
        "missing-name",
        "newline",
        "early-dockerfile",
        "empty",
        "failed",
    ],
)
def test_apt_capture_checks_the_whole_pr_before_emitting_a_ref(
    tmp_path, files, pr, after, eligible
):
    (tmp_path / "before").write_text(json.dumps([_APT_PR | pr]))
    (tmp_path / "after").write_text(json.dumps([_APT_PR | pr | after]))
    if files is not None:
        (tmp_path / "compare").write_text(
            json.dumps({"commits": [{"sha": "c" * 40}, {"sha": _HEAD}], "files": files})
        )
    output = tmp_path / "output"
    output.touch()
    run = _upgrade_step(
        tmp_path, "mise-upgrade.yml", "upgrade", "apt", _CAPTURE, HEAD=_HEAD
    )
    assert run.returncode == (1 if eligible == "error" else 0), run.stderr
    assert output.read_text() == (f"ref={_HEAD}\n" if eligible is True else "")
    if eligible is not True:
        assert "hold:" in run.stdout + run.stderr


@pytest.mark.parametrize(
    ("forks", "count", "expected"),
    [
        (0, 0, "hold"),
        (0, 1, "capture"),
        (0, 2, "error"),
        (1, 1, "capture"),
        (2, 1, "capture"),
        (2, 0, "hold"),
        (98, 1, "capture"),
        (99, 1, "error"),
        (100, 1, "error"),
    ],
)
def test_apt_capture_needs_a_unique_live_pr_even_before_search_indexes_it(
    tmp_path, forks, count, expected
):
    other_prs = [
        dict(_APT_PR, number=10 + i, isCrossRepository=True, author={"login": "other"})
        for i in range(forks)
    ]
    for file in ("before", "after"):
        (tmp_path / file).write_text(json.dumps(other_prs + [_APT_PR] * count))
    (tmp_path / "compare").write_text(
        json.dumps({"commits": [{"sha": _HEAD}], "files": [_SNAPSHOT]})
    )
    (tmp_path / "output").touch()
    run = _upgrade_step(
        tmp_path,
        "mise-upgrade.yml",
        "upgrade",
        "apt",
        _CAPTURE,
        HEAD=_HEAD,
        SEARCH_LAG="1",
    )
    assert run.returncode == (1 if expected == "error" else 0), run.stderr
    assert (tmp_path / "output").read_text() == (
        f"ref={_HEAD}\n" if expected == "capture" else ""
    )


_REPORT = r"""
gh() {
    case "$1 $2" in
        "pr list")
            if [[ "$*" == *"--json mergeable "* ]]; then echo MERGEABLE
            elif [[ -f alerts ]]; then cat alerts; fi ;;
        "run list") cat runs ;;
        "run view") jq -r "${!#}" "$3.json" ;;
        "issue list") if [[ -z "$NEW_ISSUE" ]]; then echo 7; fi ;;
        "issue view") jq -Rs '{body:.}' previous | jq -r "${!#}" ;;
        "issue edit"|"issue create") cat body.md ;;
        "issue close") echo closed ;;
        *) exit 2 ;;
    esac
}
"""

_UPGRADE = "Open mise upgrade pull requests"
_MIRROR = "Publish the apt mirror"
_ARM = _MIRROR + " / Capture (arm64)"
_AMD = _MIRROR + " / Capture (amd64)"
_PUBLISH = _MIRROR + " / Publish"
_DIGEST = "Commit the mirror digest"
_PUBLISHED = dict.fromkeys((_UPGRADE, _ARM, _AMD, _PUBLISH, _DIGEST), "success")
_IDLE = {_UPGRADE: "success", _MIRROR: "skipped", _DIGEST: "skipped"}
_INTERRUPTED = _PUBLISHED | {_ARM: "cancelled", _PUBLISH: "skipped", _DIGEST: "skipped"}


def _jobs(tmp_path, number, results):
    jobs = [
        {
            "name": name,
            "status": "completed",
            "conclusion": value,
            "url": f"https://example.com/runs/{number}/job/{i}",
        }
        for i, (name, value) in enumerate(results.items())
    ]
    conclusion = (
        "cancelled" if not jobs or "cancelled" in results.values() else "success"
    )
    (tmp_path / f"{number}.json").write_text(
        json.dumps({"conclusion": conclusion, "jobs": jobs})
    )
    return jobs


@pytest.mark.parametrize(
    ("latest", "expected"),
    [
        (_INTERRUPTED, _ARM),
        (_PUBLISHED | {_DIGEST: "timed_out"}, _DIGEST),
        (_PUBLISHED | {_DIGEST: "cancelled"}, _DIGEST),
        (_INTERRUPTED | {_UPGRADE: "cancelled"}, _ARM),
        (_INTERRUPTED | {_ARM: "action_required"}, _ARM),
        (_INTERRUPTED | {_ARM: "failure"}, _ARM),
        (_IDLE | {_UPGRADE: "skipped", "Cadence": "timed_out"}, "Cadence"),
        (_IDLE | {_UPGRADE: "skipped", "Cadence": "cancelled"}, "Cadence"),
        (_IDLE | {_UPGRADE: "skipped", "Cadence": "action_required"}, "Cadence"),
        (_IDLE | {_UPGRADE: "skipped", "Cadence": "skipped"}, "previous"),
        (_IDLE | {"Cadence": "success"}, "closed"),
        (_IDLE | {_UPGRADE: "skipped"}, "previous"),
        (_IDLE | {_UPGRADE: "cancelled"}, "previous"),
        (_IDLE, "closed"),
        (_PUBLISHED, "closed"),
        (_INTERRUPTED | {_AMD: None}, "unknown"),
        (_PUBLISHED | {_DIGEST: ""}, "unknown"),
        ({_UPGRADE: "success", _ARM: "success", _DIGEST: "success"}, "unknown"),
        ({k: v for k, v in _PUBLISHED.items() if k != _PUBLISH}, "unknown"),
        ({k: v for k, v in _PUBLISHED.items() if k != _DIGEST}, "unknown"),
        (_PUBLISHED | {_DIGEST: "skipped"}, "unknown"),
        ({}, "previous"),
    ],
)
def test_apt_report_preserves_the_decisive_job(tmp_path, latest, expected):
    (tmp_path / "runs").write_text("2\n1\n")
    jobs = _jobs(tmp_path, 2, latest)
    previous = _jobs(tmp_path, 1, _INTERRUPTED)
    run = _upgrade_step(
        tmp_path, "mise-upgrade-report.yml", "report-failures", None, _REPORT
    )
    if expected == "unknown":
        assert run.returncode == 1
        assert "incomplete" in run.stdout + run.stderr
        assert "closed" not in run.stdout and not (tmp_path / "body.md").exists()
        return
    assert run.returncode == 0, run.stderr
    if expected == "closed":
        assert run.stdout.strip() == "closed"
        return
    if expected == "previous":
        jobs, expected = previous, _ARM
    job = next(j for j in jobs if j["name"] == expected)
    assert (
        f"- {expected} ended {job['conclusion']} ({job['url']})"
        in run.stdout.splitlines()
    )


@pytest.mark.parametrize("new_issue", [False, True])
def test_apt_report_keeps_old_evidence_and_known_pr_alerts_when_jobs_are_missing(
    tmp_path, new_issue
):
    (tmp_path / "runs").write_text("1\n")
    _jobs(tmp_path, 1, {_UPGRADE: "success"})
    (tmp_path / "alerts").write_text("- #45 tools failed\n")
    old = "Previous capture failed (https://example.com/job/3)"
    (tmp_path / "previous").write_text(old + "\n")
    for attempt in range(2):
        run = _upgrade_step(
            tmp_path,
            "mise-upgrade-report.yml",
            "report-failures",
            None,
            _REPORT,
            NEW_ISSUE="1" if new_issue and not attempt else "",
        )
        assert run.returncode == 1
        body = (tmp_path / "body.md").read_text()
        assert body in run.stdout and "closed" not in run.stdout
        assert (old in body) == (not new_issue)
        assert body.count("#45 tools failed") == 1 and "incomplete" in body
        (tmp_path / "previous").write_text(body)


def test_apt_report_all_cadence_skips_leave_the_issue_open(tmp_path):
    (tmp_path / "runs").write_text("1\n")
    _jobs(tmp_path, 1, _IDLE | {_UPGRADE: "skipped"})
    run = _upgrade_step(
        tmp_path, "mise-upgrade-report.yml", "report-failures", None, _REPORT
    )
    assert run.returncode == 0 and "closed" not in run.stdout
    assert not (tmp_path / "body.md").exists()
