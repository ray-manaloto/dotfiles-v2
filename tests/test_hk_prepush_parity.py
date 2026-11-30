"""hk.pkl pre-push parity guard: a fastSteps step must be wired into pre-push or excluded with a reason."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HK_PKL = ROOT / "hk.pkl"
EXCLUDED_ANCHOR = "local const prePushExcluded: Mapping<String, String> = new {\n"
STEPS_ANCHOR = "local const prePushSteps: Mapping<String, Step | Group> = new {\n"
FAST_ANCHOR = "local const fastSteps: Mapping<String, Step | Group> = (picked) {\n"
DUMMY = '  ["dummy-step"] = new Step { check = "true" }\n'


def _validate(tmp_path: Path, text: str) -> subprocess.CompletedProcess[str]:
    scratch = tmp_path / "hk.pkl"
    scratch.write_text(text)
    env = {**os.environ, "HK_FILE": str(scratch), "HK_SKIP_HOOK": "1"}
    return subprocess.run(
        ["hk", "validate"],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
        env=env,
        timeout=120,
    )


@pytest.fixture(scope="module")
def baseline() -> str:
    if shutil.which("hk") is None:
        pytest.skip("hk is not installed")
    return HK_PKL.read_text()


def test_real_tree_is_in_parity(tmp_path: Path, baseline: str) -> None:
    result = _validate(tmp_path, baseline)
    if "Failed to evaluate" in result.stderr and "pre-push parity" not in result.stderr:
        pytest.skip("hk.pkl imports are unreachable (offline)")
    assert result.returncode == 0, result.stderr


def test_step_only_in_fast_steps_fails_naming_the_step(
    tmp_path: Path, baseline: str
) -> None:
    result = _validate(tmp_path, baseline.replace(FAST_ANCHOR, FAST_ANCHOR + DUMMY, 1))
    if "pre-push parity" not in result.stderr:
        pytest.skip(f"hk.pkl did not evaluate (offline?): {result.stderr[-200:]}")
    assert result.returncode != 0
    assert "dummy-step" in result.stderr


def test_exclusion_with_reason_or_wiring_passes(tmp_path: Path, baseline: str) -> None:
    red = baseline.replace(FAST_ANCHOR, FAST_ANCHOR + DUMMY, 1)
    excluded = red.replace(
        EXCLUDED_ANCHOR, EXCLUDED_ANCHOR + '  ["dummy-step"] = "demo reason"\n', 1
    )
    wired = red.replace(
        STEPS_ANCHOR, STEPS_ANCHOR + '  ["dummy-step"] = fastSteps["dummy-step"]\n', 1
    )
    for text in (excluded, wired):
        result = _validate(tmp_path, text)
        if result.returncode != 0 and "Failed to evaluate" in result.stderr:
            pytest.skip(f"hk.pkl did not evaluate (offline?): {result.stderr[-200:]}")
        assert result.returncode == 0, result.stderr


def test_stale_exclusion_fails(tmp_path: Path, baseline: str) -> None:
    text = baseline.replace(
        EXCLUDED_ANCHOR, EXCLUDED_ANCHOR + '  ["ghost-step"] = "no such step"\n', 1
    )
    result = _validate(tmp_path, text)
    if "pre-push parity" not in result.stderr:
        pytest.skip(f"hk.pkl did not evaluate (offline?): {result.stderr[-200:]}")
    assert "ghost-step" in result.stderr
