"""GHA PR-automation slice 1: mise-locked composite action and the pr-policy workflow.

Text/structural tests in the test_ci_changes style: the pins must match the workflows that
still install mise inline, the two converted jobs must use the local action, and pr-policy
must stay read-only (no checks: write, no pull_request_target, every third-party action
SHA-pinned).
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
ACTION = ROOT / ".github/actions/mise-locked/action.yml"
ACTION_TEXT = ACTION.read_text(encoding="utf-8")
POLICY = ROOT / ".github/workflows/pr-policy.yml"
POLICY_TEXT = POLICY.read_text(encoding="utf-8")

SHA_PIN = re.compile(r"^[0-9a-f]{40}$")


def _steps(config: dict) -> list:
    return [s for job in config["jobs"].values() for s in job.get("steps", [])]


def test_mise_locked_action_shape_and_pins():
    config = yaml.safe_load(ACTION_TEXT)
    assert config["runs"]["using"] == "composite"
    assert config["inputs"]["working-directory"]["default"] == "."
    steps = config["runs"]["steps"]
    setup = [s for s in steps if str(s.get("uses", "")).startswith("jdx/mise-action@")]
    assert len(setup) == 1
    pin = setup[0]["uses"].split("@", 1)[1]
    assert SHA_PIN.match(pin), pin
    # Same mise-action pin and mise version as the workflows still setting up mise inline
    # (compared against apt-bump.yml, not a hardcoded copy that could drift on its own).
    apt_bump = (ROOT / ".github/workflows/apt-bump.yml").read_text(encoding="utf-8")
    assert f"jdx/mise-action@{pin}" in apt_bump
    apt_version = re.search(
        r"jdx/mise-action@" + re.escape(pin) + r"[^\n]*\n(?:.*\n)*?\s+version: (\S+)",
        apt_bump,
    )
    assert apt_version is not None
    assert setup[0]["with"]["version"] == apt_version.group(1)
    assert (
        setup[0]["with"]["install"] is False
    )  # the locked install below stays authoritative
    # Byte-identical to the inline steps it replaced: both converted jobs ran with cache: false.
    assert setup[0]["with"]["cache"] is False
    install = [s for s in steps if "run" in s]
    assert len(install) == 1
    run = install[0]["run"]
    assert "retry-on-download-mismatch.sh" in run
    assert "install --locked" in run
    assert "MISE_YES=1" in run
    assert install[0]["env"]["MISE_GITHUB_TOKEN"] == "${{ github.token }}"


def test_only_identical_workflows_converted():
    health = (ROOT / ".github/workflows/health.yml").read_text(encoding="utf-8")
    assert "$/.github/actions/mise-locked" in health
    assert "jdx/mise-action" not in health
    ci_text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    ci = yaml.safe_load(ci_text)
    bootstrap = ci["jobs"]["bootstrap-convergence"]["steps"]
    assert any(s.get("uses") == "$/.github/actions/mise-locked" for s in bootstrap), (
        "bootstrap-convergence must use the composite action"
    )
    # lint-and-test (extra `mise deps`) and the leak scan (betterleaks only) keep inline setup.
    assert ci_text.count("jdx/mise-action@") == 2
    lint_uses = [s.get("uses", "") for s in ci["jobs"]["lint-and-test"]["steps"]]
    assert "$/.github/actions/mise-locked" not in lint_uses


def test_pr_policy_triggers_jobs_and_permissions():
    config = yaml.safe_load(POLICY_TEXT)
    triggers = config[True]  # `on:` parses as the boolean True
    assert set(triggers) == {"workflow_call", "pull_request", "merge_group"}
    assert "advisory" in triggers["workflow_call"]["inputs"]
    assert set(config["jobs"]) == {"branch-and-plan", "receipts", "bots-settled"}
    for job in config["jobs"].values():
        perms = job.get("permissions", {})
        assert perms.get("contents") == "read"
        assert "checks" not in perms  # plain job status, no check runs created
    assert config["jobs"]["bots-settled"]["permissions"]["pull-requests"] == "read"
    # The digest step is non-blocking by construction, even if gh output is malformed
    # (step-level, the ci.yml precedent jactionlint pedantic accepts).
    bots_steps = config["jobs"]["bots-settled"]["steps"]
    assert any(s.get("continue-on-error") is True for s in bots_steps)
    assert "PR_POLICY_ADVISORY" in POLICY_TEXT
    assert "vars.PR_POLICY_ADVISORY" in POLICY_TEXT
    assert "pull_request_target" not in POLICY_TEXT


def test_pr_policy_job_bodies():
    config = yaml.safe_load(POLICY_TEXT)
    runs = " ".join(
        s.get("run", "") for s in _steps(config) if isinstance(s.get("run"), str)
    )
    # Branch convention, merge_group exemption, head-tree PLAN_ID read, receipts check mode.
    assert "wt/*" in runs
    assert "merge_group" in runs
    assert "mise.local.toml" in runs
    assert "pr_ship_receipts.py --repo ." in runs
    # Bots digest reads both comment surfaces and only ever writes a job summary.
    assert "issues/{pr}/comments" in runs
    assert "pulls/{pr}/comments" in runs
    assert "GITHUB_STEP_SUMMARY" in runs
    bots = config["jobs"]["bots-settled"]
    assert bots["if"]  # digest needs a PR number; absent on a bare merge_group call


# ------------------------------------------------------- advisory downgrade behaviour
# The YAML text tests above cannot see shell logic, so execute the real step bodies:
# every pr-policy failure class must exit non-zero enforcing and 0 in advisory mode.


def _step_run(job: str, name: str) -> str:
    config = yaml.safe_load(POLICY_TEXT)
    step = next(s for s in config["jobs"][job]["steps"] if s.get("name") == name)
    return step["run"]


def _run_bash(
    script: str, cwd: Path, tmp_path: Path, **env: str
) -> subprocess.CompletedProcess:
    full = {
        **os.environ,
        "PR_POLICY_ADVISORY": "false",
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        **env,
    }
    return subprocess.run(
        ["bash", "-c", script], cwd=cwd, env=full, capture_output=True, text=True
    )


BRANCH_STEP = "Head and base branches follow the wt/* convention"
PLAN_STEP = "PLAN_ID pin is visible for this head"
RECEIPTS_STEP = "Run the pr:ship receipt gates in check mode"


@pytest.mark.parametrize("advisory", ["true", "false"])
@pytest.mark.parametrize(
    ("head_ref", "base_ref", "good"),
    [
        ("main", "main", False),  # bad head
        ("wt/task", "feature", False),  # bad base
        ("wt/task", "main", True),
        ("wt/task", "wt/parent", True),
    ],
)
def test_branch_step_advisory_downgrade(tmp_path, advisory, head_ref, base_ref, good):
    r = _run_bash(
        _step_run("branch-and-plan", BRANCH_STEP),
        tmp_path,
        tmp_path,
        EVENT_NAME="pull_request",
        HEAD_REF=head_ref,
        BASE_REF=base_ref,
        PR_POLICY_ADVISORY=advisory,
    )
    assert (r.returncode == 0) == (good or advisory == "true"), r.stdout + r.stderr


@pytest.mark.parametrize("advisory", ["true", "false"])
def test_plan_step_present_but_unpinned_downgrades(tmp_path, advisory):
    (tmp_path / "mise.local.toml").write_text("[env]\n", encoding="utf-8")
    r = _run_bash(
        _step_run("branch-and-plan", PLAN_STEP),
        tmp_path,
        tmp_path,
        PR_TITLE="",
        PR_BODY="",
        PR_POLICY_ADVISORY=advisory,
    )
    # The SubQ S1 reproduction: warning printed, but advisory mode must still exit 0.
    assert (r.returncode == 0) == (advisory == "true"), r.stdout + r.stderr


def test_plan_step_pinned_passes_enforcing(tmp_path):
    (tmp_path / "mise.local.toml").write_text(
        '[env]\nPLAN_ID = "2026-12-08-gha-pr-automation"\n', encoding="utf-8"
    )
    r = _run_bash(
        _step_run("branch-and-plan", PLAN_STEP),
        tmp_path,
        tmp_path,
        PR_TITLE="",
        PR_BODY="",
    )
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("advisory", ["true", "false"])
def test_receipts_step_advisory_downgrades(tmp_path, advisory):
    stub = tmp_path / "tasks/py/pr_ship_receipts.py"
    stub.parent.mkdir(parents=True)
    stub.write_text("raise SystemExit(3)\n", encoding="utf-8")
    r = _run_bash(
        _step_run("receipts", RECEIPTS_STEP),
        tmp_path,
        tmp_path,
        PR_POLICY_ADVISORY=advisory,
    )
    assert (r.returncode == 0) == (advisory == "true"), r.stdout + r.stderr


def test_bots_digest_survives_malformed_gh_output(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "gh").write_text("#!/bin/sh\necho 'not json'\n", encoding="utf-8")
    (bindir / "gh").chmod(0o755)
    digest = next(
        s["run"] for s in yaml.safe_load(POLICY_TEXT)["jobs"]["bots-settled"]["steps"]
    )
    r = _run_bash(
        digest,
        tmp_path,
        tmp_path,
        PATH=f"{bindir}:{os.environ['PATH']}",
        GH_TOKEN="x",
        PR_NUMBER="9",
        REPO="o/r",
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "warning" in (r.stdout + r.stderr)


def test_every_third_party_action_is_sha_pinned():
    for text, where in ((ACTION_TEXT, "action.yml"), (POLICY_TEXT, "pr-policy.yml")):
        for uses in re.findall(r"(?m)^\s*uses:\s*(\S+)\s*(?:#.*)?$", text):
            if uses.startswith(("$", "./")):
                continue  # local composite action
            name, _, pin = uses.partition("@")
            assert SHA_PIN.match(pin), f"{where}: {name} is not SHA-pinned ({pin!r})"
