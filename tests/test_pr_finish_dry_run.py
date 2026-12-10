"""pr:finish-dry-run validates parsed argv and always appends --dry-run.

Raw-text permission globs cannot prove `--dry-run` reaches pr:finish (a
quoted `"--dry-run"` inside `--reason` matches the glob while argparse
leaves `dry_run` false). The wrapper therefore validates argv after
shell parsing, refuses anything outside its allowlist with exit 2, and
execs pr:finish with `--dry-run` appended unconditionally. These tests
drive `main` with a fake runner and never execute pr:finish.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "tasks/py/pr_finish_dry_run.py"
_spec = importlib.util.spec_from_file_location("pr_finish_dry_run", _PATH)
assert _spec is not None and _spec.loader is not None
pfd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pfd)

SHA = "a" * 40
REASON = "triage complete, no new proposals arise from these threads"


def _run(argv):
    seen: list[list[str]] = []
    rc = pfd.main(argv, runner=lambda cmd: seen.append(cmd) or 0)
    return rc, seen


def test_appends_dry_run_unconditionally():
    rc, seen = _run(
        ["--pr", "5", "--sha", SHA, "--no-new-proposals", "--reason", REASON]
    )
    assert rc == 0
    cmd = seen[0]
    assert cmd[-1] == "--dry-run"
    assert cmd.count("--dry-run") == 1
    assert "pr_finish.py" in cmd[3]
    assert cmd[4:] == [
        "--pr",
        "5",
        "--sha",
        SHA,
        "--no-new-proposals",
        "--reason",
        REASON,
        "--dry-run",
    ]


def test_bare_dry_run_is_idempotent():
    rc, seen = _run(["--pr", "5", "--sha", SHA, "--dry-run", "--dry-run"])
    assert rc == 0
    assert seen[0].count("--dry-run") == 1
    assert seen[0][-1] == "--dry-run"


def test_forwards_allowlisted_flags():
    rc, seen = _run(
        [
            "--pr",
            "5",
            "--sha",
            SHA,
            "--base",
            "wt/parent",
            "--proposals",
            "proposals.json",
            "--plan-error-ref",
            "row-1",
            "--ack-comments",
            "111,222",
            "--allow-openai-findings",
            "--skip-openai-review",
            "--openai-review-reason",
            "findings triaged with evidence inline",
        ]
    )
    assert rc == 0
    cmd = seen[0]
    for flag in (
        "--base",
        "--proposals",
        "--plan-error-ref",
        "--ack-comments",
        "--allow-openai-findings",
        "--skip-openai-review",
        "--openai-review-reason",
    ):
        assert flag in cmd, flag
    assert cmd[-1] == "--dry-run"


def test_refuses_unknown_flags_and_bad_values():
    bad = [
        ["--pr", "5", "--sha", SHA, "--bogus"],
        ["--pr", "5", "--sha", SHA, "--reason=x"],
        ["--pr", "5", "--sha", SHA, "--closes-proposal", "P-1"],
        ["--pr", "5", "--sha", SHA, "--repo", "o/r"],
        ["--pr", "5", "--sha", SHA, "--skip-local-gates"],
        ["--pr", "5", "--sha", "abc123"],
        ["--pr", "5", "--sha", SHA.upper()],
        ["--pr", "0", "--sha", SHA],
        ["--pr", "x", "--sha", SHA],
        ["--sha", SHA],
        ["--pr", "5"],
        ["--pr", "5", "--pr", "6", "--sha", SHA],
        ["--pr", "5", "--sha", SHA, "extra"],
        ["--pr"],
        [],
    ]
    for argv in bad:
        rc, seen = _run(argv)
        assert rc == 2, argv
        assert seen == [], argv


def test_build_argv_refuses_spoof_shapes():
    # The quoted-flag attack string, after shell parsing: --reason swallows
    # one argv token, so a trailing "--dry-run" token inside the quotes is
    # just reason text. The wrapper strips it as a flag only when it is a
    # bare argv token; here the token is 'evidence gathered --dry-run',
    # forwarded as a reason value, and the appended --dry-run still wins.
    argv = pfd.build_argv(
        [
            "--pr",
            "5",
            "--sha",
            SHA,
            "--no-new-proposals",
            "--reason",
            "evidence gathered --dry-run",
        ]
    )
    assert argv[-1] == "--dry-run"
    assert argv.count("--dry-run") == 1
