"""gh:dispatch dispatches only allowlisted workflows, inputs and refs, and refuses the rest with exit 2."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "tasks/py/gh_dispatch.py"
_spec = importlib.util.spec_from_file_location("gh_dispatch", _PATH)
assert _spec and _spec.loader
gd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gd)

WORKFLOWS = gd.load_allowlist()
SHA = "a" * 40


def test_seeded_allowlist_matches_the_workflows_that_need_dispatch():
    assert {
        "openai-pr-review.yml",
        "apt-mirror.yml",
        "ci.yml",
        "snapshot-canary.yml",
    } <= set(WORKFLOWS)
    assert set(WORKFLOWS["openai-pr-review.yml"]["inputs"]) == {
        "pr_number",
        "expected_head",
    }


@pytest.mark.parametrize(
    ("workflow", "ref", "fields"),
    [
        ("openai-pr-review.yml", "main", ["pr_number=564"]),
        ("openai-pr-review.yml", "main", ["pr_number=564", f"expected_head={SHA}"]),
        ("ci.yml", "main", ["block_snapshot=true", "cold_image_build=false"]),
        ("apt-mirror.yml", "main", []),
        ("snapshot-canary.yml", "main", ["pin=20261201T192657Z", "fail_bps=1"]),
        ("webclaw-browser-release.yml", "main", ["version=0.7.7"]),
        ("webclaw-browser-release.yml", "main", ["version=0.7.7", "force=true"]),
    ],
)
def test_allowed_requests_validate(workflow, ref, fields):
    inputs = gd.validate(WORKFLOWS, workflow, ref, fields)
    assert inputs == dict(f.split("=", 1) for f in fields)


@pytest.mark.parametrize(
    ("workflow", "ref", "fields", "why"),
    [
        ("claude-pr-review.yml", "main", [], "not in gh-dispatch-allowlist"),
        ("../ci.yml", "main", [], "not in gh-dispatch-allowlist"),
        ("ci.yml", "wt/x", [], "--ref"),
        ("ci.yml", "main", ["evil=1"], "takes no input"),
        ("apt-mirror.yml", "main", ["ref=main"], "takes no input"),
        ("openai-pr-review.yml", "main", ["pr_number=5x"], "does not match"),
        ("openai-pr-review.yml", "main", ["pr_number=5\n"], "does not match"),
        ("openai-pr-review.yml", "main", ["allow_private_diff=true"], "takes no input"),
        ("openai-pr-review.yml", "main", ["pr_number"], "key=value"),
        (
            "openai-pr-review.yml",
            "main",
            ["pr_number=1", "pr_number=2"],
            "more than once",
        ),
        ("ci.yml", "main", ["block_snapshot=yes"], "does not match"),
    ],
)
def test_refused_requests(workflow, ref, fields, why):
    with pytest.raises(gd.Refused, match=why):
        gd.validate(WORKFLOWS, workflow, ref, fields)


def test_main_refuses_with_exit_2(capsys):
    assert gd.main(["--workflow", "ci.yml", "-f", "evil=1"]) == 2
    assert "refused" in capsys.readouterr().err


def test_dispatch_builds_a_pinned_hostname_api_call(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["env"] = cmd, kw["env"]
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"workflow_run_id": 7}), ""
        )

    monkeypatch.setattr(gd.subprocess, "run", fake_run)
    gd.dispatch(
        "openai-pr-review.yml", "main", {"pr_number": "564"}, gh="/t/gh", env={"A": "b"}
    )
    cmd = seen["cmd"]
    assert cmd[:4] == ["/t/gh", "api", "--hostname", "github.com"]
    assert (
        "repos/ray-manaloto/dotfiles-v2/actions/workflows/openai-pr-review.yml/dispatches"
        in cmd
    )
    assert "inputs[pr_number]=564" in cmd and "ref=main" in cmd
    assert seen["env"] == {"A": "b"}


def test_allowlist_rejects_a_different_repository(tmp_path):
    bad = tmp_path / "a.json"
    bad.write_text(json.dumps({"repository": "evil/x", "workflows": {}}))
    with pytest.raises(gd.Refused, match="repository must be"):
        gd.load_allowlist(bad)


def test_every_workflow_dispatches_only_on_main():
    # The allow runs the checkout's own allowlist, so a widened ref_pattern must fail the gates, not slip through.
    assert {w["ref_pattern"] for w in WORKFLOWS.values()} == {"^main$"}


def test_malformed_allowlist_is_a_refusal_not_a_traceback(tmp_path):
    for body in ("", "[]", "{not json"):
        bad = tmp_path / "a.json"
        bad.write_text(body)
        with pytest.raises(gd.Refused):
            gd.load_allowlist(bad)
    with pytest.raises(gd.Refused):
        gd.load_allowlist(tmp_path / "missing.json")
