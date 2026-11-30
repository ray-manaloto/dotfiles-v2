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


SHELL_ANCHOR = '  ["shell"] = (shellGroup) {\n    steps {\n'
SUB = '      ["dummy-sub"] = new Step { check = "true" }\n'
HK_WIRE = '  ["hk"] = fastSteps["hk"]\n'


def test_new_sub_step_in_excluded_group_fails_naming_group_and_sub_step(
    tmp_path: Path, baseline: str
) -> None:
    result = _validate(tmp_path, _insert(baseline, SHELL_ANCHOR, SUB))
    assert result.returncode != 0
    assert "pre-push parity" in result.stderr
    assert "shell/dummy-sub" in result.stderr


def test_sub_step_listed_in_members_passes(tmp_path: Path, baseline: str) -> None:
    red = _insert(baseline, SHELL_ANCHOR, SUB)
    listed = red.replace(
        '["shell"] = Set("shfmt", "shellcheck", "shellcheck-pc-imports")',
        '["shell"] = Set("shfmt", "shellcheck", "shellcheck-pc-imports", "dummy-sub")',
        1,
    )
    assert listed != red
    result = _validate(tmp_path, listed)
    assert result.returncode == 0, result.stderr


def test_group_exclusion_without_member_list_or_with_gone_member_fails(
    tmp_path: Path, baseline: str
) -> None:
    no_list = baseline.replace(
        '["shell"] = Set("shfmt"', '["shell-x"] = Set("shfmt"', 1
    )
    result = _validate(tmp_path, no_list)
    assert result.returncode != 0
    assert "shell" in result.stderr
    gone = baseline.replace(
        '["tombi"] = Set("tombi", "tombi-format")',
        '["tombi"] = Set("tombi", "tombi-format", "ghost")',
        1,
    )
    assert gone != baseline
    result = _validate(tmp_path, gone)
    assert result.returncode != 0
    assert "tombi/ghost" in result.stderr


def test_wired_group_with_fewer_members_than_fast_steps_fails(
    tmp_path: Path, baseline: str
) -> None:
    assert HK_WIRE in baseline
    trimmed = baseline.replace(
        HK_WIRE,
        '  ["hk"] = new Group {\n    steps {\n'
        '      ["hk-validate"] = (fastSteps["hk"] as Group).steps["hk-validate"]\n'
        "    }\n  }\n",
        1,
    )
    result = _validate(tmp_path, trimmed)
    assert result.returncode != 0
    assert "hk/pkl" in result.stderr


@pytest.mark.parametrize(
    "disabler",
    [
        'profiles = List("slow")',
        "profile_condition = \"profile('slow')\"",
        'condition = "false"',
        'step_condition = "false"',
        "allow_failure = true",
        "cache = true",
        'required = List("FOO")',
    ],
)
def test_wired_step_hk_can_skip_is_refused(
    tmp_path: Path, baseline: str, disabler: str
) -> None:
    gated = _insert(
        baseline,
        STEPS_ANCHOR,
        f'  ["dummy-step"] = new Step {{ check = "true"; {disabler} }}\n',
    )
    red = _insert(gated, FAST_ANCHOR, DUMMY)
    result = _validate(tmp_path, red)
    assert result.returncode != 0
    assert "can skip" in result.stderr
    assert "dummy-step" in result.stderr


def test_skippable_sub_step_in_wired_group_is_refused(
    tmp_path: Path, baseline: str
) -> None:
    gated = baseline.replace(
        HK_WIRE,
        '  ["hk"] = (fastSteps["hk"] as Group) {\n'
        '    steps { ["pkl"] { condition = "false" } }\n  }\n',
        1,
    )
    assert gated != baseline
    result = _validate(tmp_path, gated)
    assert result.returncode != 0
    assert "hk/pkl" in result.stderr
