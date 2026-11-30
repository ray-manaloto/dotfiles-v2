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
OFFLINE_MARKERS = (
    "error sending request",
    "dns error",
    "Unable to connect",
    "Connection refused",
)


def _validate(tmp_path: Path, text: str) -> subprocess.CompletedProcess[str]:
    scratch = tmp_path / "hk.pkl"
    scratch.write_text(text)
    env = {**os.environ, "HK_FILE": str(scratch)}
    result = subprocess.run(
        ["hk", "validate"],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
        env=env,
        timeout=120,
    )
    if result.returncode != 0 and any(m in result.stderr for m in OFFLINE_MARKERS):
        pytest.skip("hk.pkl imports are unreachable (offline)")
    return result


def _insert(text: str, anchor: str, line: str) -> str:
    assert anchor in text, f"anchor drifted in hk.pkl: {anchor!r}"
    return text.replace(anchor, anchor + line, 1)


@pytest.fixture(scope="module")
def baseline() -> str:
    if shutil.which("hk") is None:
        pytest.skip("hk is not installed")
    return HK_PKL.read_text()


def test_real_tree_is_in_parity(tmp_path: Path, baseline: str) -> None:
    result = _validate(tmp_path, baseline)
    assert result.returncode == 0, result.stderr


def test_step_only_in_fast_steps_fails_naming_the_step(
    tmp_path: Path, baseline: str
) -> None:
    result = _validate(tmp_path, _insert(baseline, FAST_ANCHOR, DUMMY))
    assert result.returncode != 0
    assert "pre-push parity" in result.stderr
    assert "dummy-step" in result.stderr


def test_exclusion_with_reason_or_wiring_passes(tmp_path: Path, baseline: str) -> None:
    red = _insert(baseline, FAST_ANCHOR, DUMMY)
    excluded = _insert(red, EXCLUDED_ANCHOR, '  ["dummy-step"] = "demo reason"\n')
    wired = _insert(red, STEPS_ANCHOR, '  ["dummy-step"] = fastSteps["dummy-step"]\n')
    for text in (excluded, wired):
        result = _validate(tmp_path, text)
        assert result.returncode == 0, result.stderr


def test_stale_or_unreasoned_exclusion_fails(tmp_path: Path, baseline: str) -> None:
    ghost = _insert(baseline, EXCLUDED_ANCHOR, '  ["ghost-step"] = "no such step"\n')
    result = _validate(tmp_path, ghost)
    assert result.returncode != 0
    assert "ghost-step" in result.stderr
    empty = _insert(
        _insert(baseline, FAST_ANCHOR, DUMMY),
        EXCLUDED_ANCHOR,
        '  ["dummy-step"] = ""\n',
    )
    result = _validate(tmp_path, empty)
    assert result.returncode != 0
    assert "pre-push parity" in result.stderr
