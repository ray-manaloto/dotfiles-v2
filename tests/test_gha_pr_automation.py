"""GHA PR-automation slice 1: mise-locked composite action and the pr-policy workflow.

Text/structural tests in the test_ci_changes style: the pins must match the workflows that
still install mise inline, the two converted jobs must use the local action, and pr-policy
must stay read-only (no checks: write, no pull_request_target, every third-party action
SHA-pinned).
"""

from __future__ import annotations

import re
from pathlib import Path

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
    # Same mise-action pin and mise version as the workflows still setting up mise inline.
    apt_bump = (ROOT / ".github/workflows/apt-bump.yml").read_text(encoding="utf-8")
    assert f"jdx/mise-action@{pin}" in apt_bump
    assert setup[0]["with"]["version"] == "2026.12.2"
    assert (
        setup[0]["with"]["install"] is False
    )  # the locked install below stays authoritative
    # Cache keyed on the mise.lock hash.
    assert "hashFiles('unix/home/.config/mise/mise.lock'" in ACTION_TEXT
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


def test_every_third_party_action_is_sha_pinned():
    for text, where in ((ACTION_TEXT, "action.yml"), (POLICY_TEXT, "pr-policy.yml")):
        for uses in re.findall(r"(?m)^\s*uses:\s*(\S+)\s*(?:#.*)?$", text):
            if uses.startswith(("$", "./")):
                continue  # local composite action
            name, _, pin = uses.partition("@")
            assert SHA_PIN.match(pin), f"{where}: {name} is not SHA-pinned ({pin!r})"
