"""ship-protocol doctor check reads the evaluated pre-push hook, not hk.pkl text."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from tasks_py_loader import load_module

ROOT = Path(__file__).resolve().parents[1]
GATE = '  ["review-receipts"] = new Step {'
GATED_STEPS = ("review-receipts", "betterleaks-commits", "private-paths-outgoing")
HEADERS = {
    "review-receipts": GATE,
    "betterleaks-commits": '  ["betterleaks-commits"] = (Builtins.betterleaks) {',
    "private-paths-outgoing": '  ["private-paths-outgoing"] = new Step {',
}


def _run(tmp_path: Path, hk_text: str) -> list[str]:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    for entry in ROOT.iterdir():
        if entry.name not in {"hk.pkl", ".git"}:
            (repo / entry.name).symlink_to(entry)
    (repo / "hk.pkl").write_text(hk_text)
    mod = load_module("doctor_checks")
    errors, _ = mod.check_ship_protocol(repo)
    return [e for e in errors if "pre-push" in e]


def test_real_hk_pkl_has_the_gate(tmp_path: Path) -> None:
    assert _run(tmp_path, (ROOT / "hk.pkl").read_text()) == []


def test_step_name_only_in_a_comment_is_rejected(tmp_path: Path) -> None:
    text = (ROOT / "hk.pkl").read_text()
    assert GATE in text
    hollow = text.replace(
        GATE, '  // ["review-receipts"] "--check-push"\n  ["x-review"] = new Step {', 1
    )
    errors = _run(tmp_path, hollow)
    assert errors, "a comment must not satisfy the gate"


def test_gate_without_check_push_flag_is_rejected(tmp_path: Path) -> None:
    text = (ROOT / "hk.pkl").read_text()
    assert '"--check-push"' in text
    errors = _run(tmp_path, text.replace('"--check-push"', '"--noop"', 1))
    assert errors, "the gate must keep --check-push in its evaluated argv"


@pytest.mark.parametrize(
    "disabler",
    [
        'condition = "false"',
        'step_condition = "false"',
        'profiles = List("slow")',
        "profile_condition = \"profile('slow')\"",
        'required = List("NEVER_SET_ENV_VAR")',
        'glob = List("nothing-matches.xyz")',
        "allow_failure = true",
        'exclude = List("**")',
        "cache = true",
        'check_diff = "true"',
        'check_list_files = "true"',
        "check_failed_files = true",
        'fix = "true"',
        'prefix = "true"',
        'env { ["DOTFILES_OWNER_PUSH"] = "1" }',
        'depends = "no-core-worktree"',
        'shell = "true"',
    ],
)
def test_gate_disabled_by_hk_field_is_rejected(tmp_path: Path, disabler: str) -> None:
    text = (ROOT / "hk.pkl").read_text()
    assert GATE in text
    # Drop the Pkl-level throw so the doctor, not hk.pkl evaluation, is what refuses the gate.
    unthrown = text.replace(
        'if (prePushParityError == "") prePushSteps else throw(prePushParityError)',
        "prePushSteps",
        1,
    )
    assert unthrown != text
    gated = unthrown.replace(GATE, GATE + f"\n    {disabler}\n", 1)
    errors = _run(tmp_path, gated)
    assert any("disabled or neutralised" in e for e in errors), errors


def test_disabled_pre_push_hook_is_rejected(tmp_path: Path) -> None:
    text = (ROOT / "hk.pkl").read_text()
    anchor = '  ["pre-push"] {\n'
    assert anchor in text
    errors = _run(tmp_path, text.replace(anchor, anchor + "    enabled = false\n", 1))
    assert any("disabled" in e for e in errors), errors


def test_gate_without_hook_stdin_is_rejected(tmp_path: Path) -> None:
    text = (ROOT / "hk.pkl").read_text()
    start = text.index(GATE)
    stdin = '    stdin = "{{hook_stdin}}"\n'
    idx = text.index(stdin, start)
    errors = _run(tmp_path, text[:idx] + text[idx + len(stdin) :])
    assert any("pushed refs" in e for e in errors), errors


@pytest.mark.parametrize(
    "line",
    ["fix = true", "timeout = 5.s", 'env { ["HK_SKIP_STEPS"] = "review-receipts" }'],
)
def test_pre_push_hook_level_field_is_rejected(tmp_path: Path, line: str) -> None:
    text = (ROOT / "hk.pkl").read_text()
    anchor = '  ["pre-push"] {\n'
    errors = _run(tmp_path, text.replace(anchor, anchor + f"    {line}\n", 1))
    assert any("pre-push" in e for e in errors), errors


def test_pinned_hk_equals_gate_baseline_version() -> None:
    """A hk bump PR must regenerate GATE_INERT_BASELINE and GATE_INERT_BASELINE_HK with it."""
    mod = load_module("doctor_checks")
    assert mod._pinned_hk_version(ROOT) == mod.GATE_INERT_BASELINE_HK, (
        f"regenerate with `{mod.GATE_BASELINE_REGEN_CMD}` and update GATE_INERT_BASELINE_HK"
    )


@pytest.mark.parametrize("step", GATED_STEPS)
def test_regenerated_baseline_matches_the_dict(step: str) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    mod = load_module("doctor_checks")
    try:
        fresh = mod.regenerate_inert_baseline(mod.GATE_INERT_BASELINE_HK, step)
    except RuntimeError as exc:  # hk package not fetchable offline
        pytest.skip(f"cannot evaluate hk Config.pkl: {exc}")
    assert fresh == mod.GATE_INERT_BASELINE[step]


def test_pinned_version_drift_names_the_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    mod = load_module("doctor_checks")
    monkeypatch.setattr(mod, "_pinned_hk_version", lambda _root: "99.0.0")
    repo = tmp_path / "repo"
    repo.mkdir()
    for entry in ROOT.iterdir():
        if entry.name != ".git":
            (repo / entry.name).symlink_to(entry)
    errors, _ = mod.check_ship_protocol(repo)
    assert any(
        "hk is pinned to 99.0.0" in e
        and f"captured from hk {mod.GATE_INERT_BASELINE_HK}" in e
        and "gate-baseline" in e
        for e in errors
    ), errors


def test_hk_pkl_import_version_equals_gate_baseline_version() -> None:
    mod = load_module("doctor_checks")
    match = re.search(
        r"hk/releases/download/v([^/\s\"]+)/hk@", (ROOT / "hk.pkl").read_text()
    )
    assert match and match.group(1) == mod.GATE_INERT_BASELINE_HK


def test_regenerate_rejects_unknown_step_and_bad_version() -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    mod = load_module("doctor_checks")
    with pytest.raises(RuntimeError, match="unknown gated step"):
        mod.regenerate_inert_baseline("2.14.0", "nope")
    with pytest.raises(RuntimeError, match="plain hk version"):
        mod.regenerate_inert_baseline('2.14.0"\n', "review-receipts")


def test_hk_pkl_import_version_drift_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    mod = load_module("doctor_checks")
    text = (ROOT / "hk.pkl").read_text()
    drifted = text.replace(
        f"v{mod.GATE_INERT_BASELINE_HK}/hk@{mod.GATE_INERT_BASELINE_HK}",
        "v99.0.0/hk@99.0.0",
        1,
    )
    assert drifted != text
    repo = tmp_path / "repo"
    repo.mkdir()
    for entry in ROOT.iterdir():
        if entry.name not in {"hk.pkl", ".git"}:
            (repo / entry.name).symlink_to(entry)
    (repo / "hk.pkl").write_text(drifted)
    errors, _ = mod.check_ship_protocol(repo)
    assert any("hk package import is 99.0.0" in e for e in errors), errors


def _block(text: str, step: str) -> tuple[int, int]:
    """Span of the step's Pkl body in hk.pkl (header line to the next two-space-indented entry)."""
    start = text.index(HEADERS[step])
    end = text.index('\n  ["', start + len(HEADERS[step]))
    return start, end


def _mutate(step: str, kind: str) -> str:
    text = (ROOT / "hk.pkl").read_text()
    # Drop the Pkl-level throw so the doctor, not hk.pkl evaluation, is what refuses the gate.
    unthrown = text.replace(
        'if (prePushParityError == "") prePushSteps else throw(prePushParityError)',
        "prePushSteps",
        1,
    )
    assert unthrown != text
    start, end = _block(unthrown, step)
    body = unthrown[start:end]
    header = HEADERS[step]
    inserts = {
        "check_diff": 'check_diff = "true"',
        "prefix": 'prefix = "true;"',
        "shell": 'shell = "true"',
        "depends": 'depends = "no-core-worktree"',
        "fix": 'fix = "true"',
        "condition": 'condition = "false"',
        "glob": 'glob = List("nothing-matches.xyz")',
        "allow_failure": "allow_failure = true",
        # Empty values still skip a step in hk 2.14 (probed with a failing check).
        "glob_empty_str": 'glob = ""',
        "glob_empty_list": "glob = List()",
        "types_empty": "types = List()",
        "exclude_empty_str": 'exclude = ""',
        "profile_condition_empty": 'profile_condition = ""',
        "workspace_indicator_empty": 'workspace_indicator = ""',
        "required_env": 'required = List("NEVER_SET_ENV_VAR")',
    }
    if kind in inserts:
        body = body.replace(header, header + f"\n    {inserts[kind]}", 1)
    elif kind == "env":
        if "env {" in body:
            body = body.replace(
                '["BETTERLEAKS_CONFIG"] = ".betterleaks.toml"',
                '["BETTERLEAKS_CONFIG"] = "/dev/null"',
                1,
            )
        else:
            body = body.replace(header, header + '\n    env { ["X"] = "1" }', 1)
    elif kind == "argv":
        if step == "private-paths-outgoing":
            body = body.replace("--outgoing", "--noop", 1)
        elif step == "betterleaks-commits":
            body = body.replace('"{{hook_args}}"', '"--noop"', 1)
        else:
            body = body.replace('"--check-push"', '"--check-push", "--noop"', 1)
    elif kind == "stdin":
        body = body.replace('    stdin = "{{hook_stdin}}"\n', "", 1)
    elif kind == "exclusive":
        body = body.replace("exclusive = true", "exclusive = false", 1)
    else:
        raise AssertionError(kind)
    assert body != unthrown[start:end], (step, kind)
    return unthrown[:start] + body + unthrown[end:]


CASES = [
    (step, kind)
    for step in GATED_STEPS
    for kind in (
        "check_diff",
        "prefix",
        "shell",
        "depends",
        "fix",
        "condition",
        "glob",
        "allow_failure",
        "glob_empty_str",
        "glob_empty_list",
        "types_empty",
        "exclude_empty_str",
        "profile_condition_empty",
        "workspace_indicator_empty",
        "required_env",
        "env",
        "argv",
        "stdin",
    )
    if not (step == "private-paths-outgoing" and kind == "stdin")
] + [("review-receipts", "exclusive"), ("private-paths-outgoing", "exclusive")]
FIELD_FOR = {
    "argv": "check",
    "glob_empty_str": "glob",
    "glob_empty_list": "glob",
    "exclude_empty_str": "exclude",
    "required_env": "required",
}


@pytest.mark.parametrize(("step", "kind"), CASES)
def test_every_gated_step_is_allowlisted(tmp_path: Path, step: str, kind: str) -> None:
    errors = _run(tmp_path, _mutate(step, kind))
    field = FIELD_FOR.get(kind, kind)
    if kind.endswith("_empty"):
        field = kind.removesuffix("_empty")
    # review-receipts keeps its dedicated argv/stdin messages; every other field comes from the allowlist.
    specific = {
        ("review-receipts", "argv"): "argv must be exactly",
        ("review-receipts", "stdin"): "must read the pushed refs",
    }.get((step, kind))
    if specific:
        assert any(f"pre-push {step}" in e and specific in e for e in errors), errors
    else:
        pattern = rf"pre-push {step} step is disabled or neutralised by hk fields \([^)]*\b{field}\b"
        assert any(re.search(pattern, e) for e in errors), errors


def test_gated_steps_have_baselines() -> None:
    mod = load_module("doctor_checks")
    assert set(mod.GATE_INERT_BASELINE) == set(GATED_STEPS) == set(mod.GATE_STEPS)
    assert set(mod.GATE_BASELINE_STEP_PKL) == set(GATED_STEPS)


@pytest.mark.parametrize(
    "line",
    [
        'skip_steps = List("review-receipts", "betterleaks-commits", "private-paths-outgoing")',
        'skip_hooks = List("pre-push")',
        'exclude = List("**")',
        'profiles = List("slow")',
    ],
)
def test_top_level_skip_setting_is_rejected(tmp_path: Path, line: str) -> None:
    text = (ROOT / "hk.pkl").read_text()
    errors = _run(tmp_path, text + f"\n{line}\n")
    key = line.split(" ", 1)[0]
    assert any(f"top-level {key}" in e for e in errors), errors


@pytest.mark.parametrize(
    "extra", ['["OWNER_MARKER"] = "1"', '["PATH"] = "/nonexistent"']
)
def test_top_level_env_injection_is_rejected(tmp_path: Path, extra: str) -> None:
    text = (ROOT / "hk.pkl").read_text()
    anchor = 'env { ["GIT_OPTIONAL_LOCKS"] = "0" }'
    assert anchor in text
    errors = _run(tmp_path, text.replace(anchor, anchor[:-2] + f"\n  {extra}\n}}", 1))
    assert any("top-level env" in e for e in errors), errors


def _linked_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    for entry in ROOT.iterdir():
        if entry.name != ".git":
            (repo / entry.name).symlink_to(entry)
    return repo


@pytest.mark.parametrize("name", ["hk.local.pkl", "hk.toml"])
def test_shadowing_hk_config_is_rejected(tmp_path: Path, name: str) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    repo = _linked_repo(tmp_path)
    (repo / name).write_text("")
    errors, _ = load_module("doctor_checks").check_ship_protocol(repo)
    assert any(f"{name} overrides hk.pkl" in e for e in errors), errors


def test_git_config_hk_skip_is_rejected(tmp_path: Path) -> None:
    if shutil.which("pkl") is None:
        pytest.skip("pkl is not installed")
    repo = _linked_repo(tmp_path)
    for cmd in (
        ["git", "init", "-q", str(repo)],
        ["git", "-C", str(repo), "config", "hk.skipSteps", "review-receipts"],
    ):
        subprocess.run(cmd, check=True)
    _, err = load_module("doctor_checks")._evaluated_pre_push_steps(repo)
    assert "hk.skipsteps" in err.lower(), err
