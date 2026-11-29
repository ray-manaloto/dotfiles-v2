"""api:autofix: paid generation stays behind the api ledger and the shared Responses adapter (D10 pilot)."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "tasks/api/autofix"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(TASK)],
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": "/nonexistent",
            **dict(a.split("=", 1) for a in args),
        },
        capture_output=True,
        text=True,
        check=False,
    )


def test_adapter_is_a_shared_pipeline_file() -> None:
    sync = (ROOT / "tasks/py/openai_review_sync.py").read_text()
    assert '"autofix_responses.py",' in sync
    assert (ROOT / ".github/openai-review/autofix_responses.py").is_file()


def test_paid_call_goes_through_the_openai_ledger_and_fnox() -> None:
    text = TASK.read_text()
    run = text.index('"${ledger_cli[@]}" run --pool openai')
    # The dry-run exit and the prompt-size cap both come before any reservation.
    assert text.index("usage_dry_run") < run
    assert text.index("max_prompt_bytes))") < run
    assert "-P api-coding --no-defaults proxy run --" in text[run:]
    # The patch is only written: apart from the hint it prints, nothing applies, commits or pushes it.
    body = text.replace("with: git apply --index", "")
    for forbidden in ("git apply", "git commit", "git push", "gh pr create"):
        assert forbidden not in body


def test_bad_flags_fail_before_any_network_call() -> None:
    bad_pr = _run("usage_pr=abc")
    assert (
        bad_pr.returncode == 2 and "--pr must be a pull request number" in bad_pr.stderr
    )
